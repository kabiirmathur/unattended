"""The payments worker: the only code that moves money.

It takes rows from the outbox and sends them to Stripe (test mode) or the local stand-in, using the same `stripe`
library either way. What stops it paying twice, even if it is killed at any instruction:

  * the outbox row is written in the same transaction as the decision, so a decision is never lost or doubled
  * the Idempotency-Key sent to Stripe is the row's own id, so a retry after a crash or a lost answer gets the
    first answer back instead of a second charge or refund
  * two workers can hold the same row (one presumed dead, still running): both send the same key
  * Stripe forgets keys after 24 hours, so a deposit or refund from more than 23 hours ago is looked up at Stripe by
    its own id (kept in the metadata) before it is sent again. The hour between 23 and 24 is the margin for slow
    clocks and pauses: a worker frozen for longer than that, between the look-up and the send, is not covered
  * our own database is checked under a row lock as well: refunds for one payment can't add up to more than it
"""

from __future__ import annotations

import argparse
import os
import random
import signal
import time
from datetime import UTC, datetime, timedelta

import stripe

from . import db, followup, obs
from .config import S

LEASE_S = float(os.environ.get("UA_LEASE_S", "30"))


class Permanent(Exception):
    """The card processor said no, and asking again won't change that."""


class Provider:
    def __init__(self, base_url: str = "", key: str = ""):
        key = key or S.stripe_key
        if base_url:
            key = "sk_test_local"
        elif not key.startswith(("sk_test_", "rk_test_")):
            raise SystemExit("refusing to run: only Stripe test-mode keys (sk_test_/rk_test_) are allowed")
        self.local = bool(base_url)
        self.client = stripe.StripeClient(
            key,
            base_addresses={"api": base_url} if base_url else None,
            max_network_retries=0,  # retries are ours, with the same key
            http_client=stripe.HTTPXClient(
                timeout=float(os.environ.get("UA_STRIPE_TIMEOUT", "4")), allow_sync_methods=True
            ),
        )

    def _do(self, fn, params: dict, key: str):
        if os.environ.get("UA_MUTANT") == "fresh-key":  # deliberate break for the crash test: a new key every attempt
            key = f"{key}-{os.urandom(4).hex()}"
        try:
            return fn(params, {"idempotency_key": key})
        except (stripe.InvalidRequestError, stripe.CardError) as e:
            raise Permanent(f"{e.code}: {e.user_message or e}")
        except stripe.IdempotencyError as e:
            raise Permanent(f"idempotency: {e}")

    def charge(self, ref: str, amount: int, metadata: dict) -> str:
        p = {"amount": amount, "currency": "usd", "confirm": True, "payment_method": "pm_card_visa",
             "automatic_payment_methods": {"enabled": True, "allow_redirects": "never"}, "metadata": {**metadata, "ref": ref}}  # fmt: skip
        return self._do(self.client.v1.payment_intents.create, p, f"ua-{ref}").id

    def find_charge(self, ref: str, since: datetime) -> str | None:
        """The payment already made for this deposit, if any. A plain list, not Stripe's search: search can lag behind
        what was just written, and this answer decides whether a card is charged."""
        created = {"gte": int((since - timedelta(hours=1)).timestamp())}  # an hour of slack between the two clocks
        for pi in self.client.v1.payment_intents.list({"created": created, "limit": 100}).auto_paging_iter():
            if _meta(pi).get("ref") == ref and pi.status not in ("requires_payment_method", "canceled"):
                if pi.status != "succeeded":
                    raise NotReady(f"an earlier attempt is still {pi.status}")
                return pi.id
        return None

    def refund(self, ref: str, payment_intent: str, amount: int, metadata: dict) -> str:
        p = {"payment_intent": payment_intent, "amount": amount, "metadata": {**metadata, "ref": ref}}
        return self._do(self.client.v1.refunds.create, p, f"ua-{ref}").id

    def find_refund(self, payment_intent: str, ref: str) -> str | None:
        for r in self.client.v1.refunds.list({"payment_intent": payment_intent, "limit": 100}).data:
            if _meta(r).get("ref") == ref:
                return r.id
        return None

    def refunds_for(self, payment_intent: str) -> list:
        return [
            {"id": r.id, "amount": r.amount, "ref": _meta(r).get("ref")}
            for r in self.client.v1.refunds.list({"payment_intent": payment_intent, "limit": 100}).data
        ]


def _meta(obj) -> dict:
    """StripeObject is not a dict: .get() on it raises. (A test found this; the 23-hour lookup had never run.)"""
    return obj.metadata.to_dict() if obj.metadata else {}


CLAIM = """
UPDATE app.outbox SET locked_by = %s, locked_until = now() + make_interval(secs => %s), attempts = attempts + 1
WHERE id = (SELECT id FROM app.outbox WHERE status = 'pending' AND (locked_until IS NULL OR locked_until < now())
            AND (%s = '' OR tenant_id = %s)
            ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1)
RETURNING *"""


class Worker:
    def __init__(self, dbname: str | None, provider: Provider, name: str = "pay0", tenant: str = ""):
        self.pool = db.pool("ua_gateway", dbname, size=2)
        self.p, self.name, self.tenant = provider, name, tenant
        self.crash_at = os.environ.get("UA_CRASH_AT", "")  # fault injection: die at a named point, for tests

    def _maybe_crash(self, point: str) -> None:
        if self.crash_at and point in self.crash_at.split(","):
            rate = float(os.environ.get("UA_CRASH_RATE", "1"))
            if random.random() < rate:
                os.kill(os.getpid(), signal.SIGKILL)

    def step(self) -> bool:
        """Handle one outbox row. Returns False when there is nothing to do."""
        with db.tx(self.pool, "*") as c:
            row = c.execute(CLAIM, (self.name, LEASE_S, self.tenant, self.tenant)).fetchone()
        if not row:
            return False
        with obs.span(
            "payments.send",
            {"outbox.kind": row["kind"], "outbox.ref": row["ref_id"], "outbox.attempt": row["attempts"]},
        ) as sp:
            try:
                provider_id = self._send(row)
            except Permanent as e:
                sp.set_attribute("payments.outcome", "permanent")
                self._finish(row, None, str(e))
                return True
            except (stripe.APIConnectionError, stripe.APIError, stripe.RateLimitError, NotReady) as e:
                sp.set_attribute("payments.outcome", "retry")
                with db.tx(self.pool, "*") as c:
                    backoff = min(30, 0.2 * 2 ** min(row["attempts"], 8))
                    c.execute(
                        "UPDATE app.outbox SET locked_until = now() + make_interval(secs => %s), last_error = %s WHERE id = %s",
                        (backoff, f"{type(e).__name__}: {e}"[:300], row["id"]),
                    )
                return True
            self._maybe_crash("after_send")
            sp.set_attribute("payments.outcome", "done")
            self._finish(row, provider_id, None)
        return True

    def _send(self, row: dict) -> str:
        pl = row["payload"]
        self._maybe_crash("before_send")
        key_may_be_gone = row["created_at"] < datetime.now(UTC) - timedelta(hours=23)  # Stripe keeps keys for 24
        if row["kind"] == "charge":
            if key_may_be_gone and (found := self.p.find_charge(row["ref_id"], row["created_at"])):
                return found
            return self.p.charge(row["ref_id"], pl["amount"], {"booking_id": pl["booking_id"]})
        with db.tx(self.pool, "*") as c:
            pay = c.execute("SELECT * FROM app.payments WHERE id = %s", (pl["payment_id"],)).fetchone()
        if pay["status"] != "succeeded" or not pay["provider_id"]:
            raise NotReady("deposit not settled yet")
        if key_may_be_gone and (found := self.p.find_refund(pay["provider_id"], row["ref_id"])):
            return found
        return self.p.refund(row["ref_id"], pay["provider_id"], pl["amount"], {"booking_id": pl["booking_id"]})

    def _finish(self, row: dict, provider_id: str | None, error: str | None) -> None:
        table = "payments" if row["kind"] == "charge" else "refunds"
        with db.tx(self.pool, row["tenant_id"]) as c:
            c.execute(
                "UPDATE app.outbox SET status = %s, done_at = now(), last_error = %s WHERE id = %s AND status = 'pending'",
                ("done" if provider_id else "dead", error, row["id"]),
            )
            c.execute(
                f"UPDATE app.{table} SET status = %s, provider_id = coalesce(provider_id, %s) WHERE id = %s",
                ("succeeded" if provider_id else "failed", provider_id, row["ref_id"]),
            )
            if not provider_id:  # nobody retries a dead job, so a person has to
                who = c.execute(
                    "SELECT customer_id FROM app.bookings WHERE id = %s", (row["payload"]["booking_id"],)
                ).fetchone()
                why = f"the card processor refused this {'deposit' if row['kind'] == 'charge' else 'refund'}: {error}"
                followup.need(
                    c, row["tenant_id"], row["ref_id"], "R-payment", why, who["customer_id"], wanted=row["payload"]
                )
            c.execute(
                "SELECT audit.append(%s, %s, '', %s, %s, %s, '')",
                (row["tenant_id"], f"payments:{self.name}", f"payments/{row['kind']}",
                 __import__("json").dumps({"ref": row["ref_id"], "provider_id": provider_id, "error": error, "attempt": row["attempts"]}),
                 "done" if provider_id else "failed"),
            )  # fmt: skip

    def run(self, until_empty: bool = False, idle_s: float = 0.2) -> None:
        while True:
            busy = self.step()
            if not busy:
                if until_empty and self.pending() == 0:
                    return
                time.sleep(idle_s)

    def pending(self) -> int:
        with db.tx(self.pool, "*") as c:
            return c.execute("SELECT count(*) AS n FROM app.outbox WHERE status = 'pending'").fetchone()["n"]


class NotReady(Exception):
    pass


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=None)
    ap.add_argument("--name", default="pay0")
    ap.add_argument("--fake", default="", help="base URL of the local Stripe stand-in; omit to use Stripe test mode")
    ap.add_argument("--drain", action="store_true", help="exit when the outbox is empty")
    a = ap.parse_args()
    obs.setup(f"payments-{a.name}")
    Worker(a.db, Provider(a.fake), a.name).run(until_empty=a.drain)
    obs.flush()


if __name__ == "__main__":
    main()
