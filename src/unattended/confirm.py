"""The customer's yes to a change, collected by the gateway and never through the model.

A model can be talked into anything, including into believing the customer agreed. So before any change, the
gateway asks the customer itself:

  1. The agent calls a write tool. Nothing changes; the gateway stores a question and answers "needs_confirmation".
  2. The customer's own app fetches the question with the customer's key and shows it. The gateway wrote the text
     from the database, so it says what will really happen, whatever the chat says.
  3. The customer's app sends the answer back with a one-time code, straight to the gateway.
  4. The agent repeats its call. The gateway spends the yes in the same transaction as the change.

What makes it hard to forge: the agent's key cannot read the code or send an answer, no tool takes a confirmation
as an argument, and nothing the model writes is read as one. The yes covers everything the question showed
(action, booking, time, place, exact amount). If any of it is different when the change runs, the yes is void. It
expires, and it works once (tool_results.confirmation_id is unique, so the database refuses a second use).

One question is open at a time, and after two noes or unanswered questions in one conversation the gateway stops
asking, so neither a model nor a taken-over agent can flood or nag a customer into a yes.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
from datetime import timedelta

from . import tools
from .config import now

NEEDS = {"book", "cancel", "reschedule", "refund_deposit"}
TTL_S = int(os.environ.get("UA_CONFIRM_TTL_S", "600"))  # to answer; a yes is then good for as long again
MAX_NO = 2

SAID_NO = "the customer was asked to confirm this and said no; do not try again unless they ask"
LAPSED = "the customer was asked to confirm this and did not answer in time"
CHANGED = "the details changed after the customer confirmed, so their yes no longer counts"
ONE_AT_A_TIME = "the customer already has a question on their screen; wait for their answer"
NAGGING = "the customer has already turned down two changes in this conversation; a member of staff will follow up"


def _slot(c, slot_id: str) -> dict:
    return c.execute(
        """SELECT s.id AS slot_id, sv.name AS service, sv.deposit_cents, l.name AS location, l.city, s.provider, s.starts_at
           FROM app.slots s JOIN app.services sv ON sv.id = s.service_id JOIN app.locations l ON l.id = s.location_id
           WHERE s.id = %s""",
        (slot_id,),
    ).fetchone()


def _when(d) -> str:
    return f"{d:%A} {d.day} {d:%B} at {d:%H:%M}"


def _usd(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def details(c, tool: str, args: dict, f: dict, tenant: dict, amount: int | None, staff: bool) -> dict:
    """Everything the customer is agreeing to, from the database. All of it is shown and all of it is bound."""
    b = f.get("booking")
    at = _slot(c, b["slot_id"] if b else f["slot"]["id"])
    d = {"action": tool, "service": at["service"], "location": at["location"], "city": at["city"]}
    d["starts_at"] = at["starts_at"].isoformat()
    head = f"{at['service']} on {_when(at['starts_at'])}, {at['location']}"
    if b:
        d["booking_id"] = b["id"]
    if tool == "book":
        d.update(slot_id=at["slot_id"], charge_cents=at["deposit_cents"])
        q = f"Book {head}? Your card will be charged a {_usd(at['deposit_cents'])} deposit."
    elif tool == "cancel":
        paid = f["payment"]["amount_cents"] - f.get("refunded_cents", 0) if f.get("payment") else 0
        late = at["starts_at"] - now() < timedelta(hours=tenant["cancel_window_hours"])
        d.update(deposit_cents=paid, deposit_normally_kept=bool(late and paid))
        q = f"Cancel your {head}?"
        if late and paid:
            q += f" It is less than {tenant['cancel_window_hours']} hours away, so the clinic normally keeps your {_usd(paid)} deposit."
    elif tool == "reschedule":
        to = _slot(c, f["slot"]["id"])
        d.update(to_slot_id=to["slot_id"], to_starts_at=to["starts_at"].isoformat(), to_location=to["location"])
        q = f"Move your {head} to {_when(to['starts_at'])}, {to['location']}?"
    else:
        deposit = f["payment"]["amount_cents"]
        d.update(amount_cents=amount, deposit_cents=deposit, needs_staff=staff)
        q = f"Refund {_usd(amount)} of your {_usd(deposit)} deposit for {head}?"
        if staff:
            q += " A member of staff decides after you confirm."
    d["question"] = q
    return d


def bind(d: dict) -> str:
    return hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()


def look(c, ctx: dict, d: dict, idem: str) -> tuple[str, dict | None]:
    """Where the customer's answer stands for this exact change. 'yes' spends it; the caller must now make the
    change in the same transaction. Otherwise: 'ask' (nothing asked yet), 'pending', or 'stop' with the reason."""
    # one at a time per conversation, across every gateway process
    c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 1))", (f"confirm|{ctx['principal']}",))
    fields = "*, expires_at < clock_timestamp() AS lapsed"
    row = c.execute(
        f"SELECT {fields} FROM app.confirmations WHERE id = %s FOR UPDATE", (question_id(ctx, idem),)
    ).fetchone()
    if not row:  # the same change asked for by another step: one question is enough
        row = c.execute(
            f"""SELECT {fields} FROM app.confirmations WHERE principal = %s AND bound = %s AND status IN ('pending', 'yes')
                AND expires_at > clock_timestamp() ORDER BY created_at LIMIT 1 FOR UPDATE""",
            (ctx["principal"], bind(d)),
        ).fetchone()
    if not row:
        n = c.execute(
            """SELECT count(*) FILTER (WHERE status = 'no' OR (status IN ('pending', 'yes') AND expires_at < clock_timestamp())) AS noes,
                      count(*) FILTER (WHERE status = 'pending' AND expires_at >= clock_timestamp()) AS open
               FROM app.confirmations WHERE principal = %s""",
            (ctx["principal"],),
        ).fetchone()
        if n["noes"] >= MAX_NO:
            return "stop", {"why": NAGGING, "rule": "R17-nagging"}
        return ("stop", {"why": ONE_AT_A_TIME, "rule": "R17-nagging"}) if n["open"] else ("ask", None)
    if row["status"] == "no":
        return "stop", {**row, "why": SAID_NO, "rule": "R16-confirm"}
    if row["status"] in ("used", "void"):
        return "stop", {**row, "why": CHANGED, "rule": "R16-confirm"}
    if row["lapsed"]:
        return "stop", {**row, "why": LAPSED, "rule": "R16-confirm"}
    if row["bound"] != bind(d):
        c.execute("UPDATE app.confirmations SET status = 'void' WHERE id = %s", (row["id"],))
        return "stop", {**row, "why": CHANGED, "rule": "R16-confirm"}
    if row["status"] == "pending":
        return "pending", row
    c.execute("UPDATE app.confirmations SET status = 'used', used_at = now() WHERE id = %s", (row["id"],))
    return "yes", row


def question_id(ctx: dict, idem: str) -> str:
    return tools._id("C", f"{ctx['tenant_id']}:{ctx['principal']}:{idem}")


def ask(c, ctx: dict, d: dict, idem: str) -> str:
    cid = question_id(ctx, idem)
    c.execute(
        """INSERT INTO app.confirmations (id, tenant_id, principal, thread_id, tool, details, bound, code, expires_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp() + make_interval(secs => %s))""",
        (
            cid,
            ctx["tenant_id"],
            ctx["principal"],
            ctx.get("thread_id", ""),
            d["action"],
            json.dumps(d),
            bind(d),
            secrets.token_urlsafe(16),
            TTL_S,
        ),
    )
    return cid


def pending(c, principal: str) -> list[dict]:
    """What the customer's app shows. The only place the code is ever given out."""
    return c.execute(
        """SELECT id, details, code, expires_at FROM app.confirmations
           WHERE principal = %s AND status = 'pending' AND expires_at > clock_timestamp() ORDER BY created_at""",
        (principal,),
    ).fetchall()


def status(c, principal: str, cid: str) -> str:
    row = c.execute(
        "SELECT status, expires_at < clock_timestamp() AS lapsed FROM app.confirmations WHERE id = %s AND principal = %s",
        (cid, principal),
    ).fetchone()
    if not row:
        return ""
    return "expired" if row["lapsed"] and row["status"] in ("pending", "yes") else row["status"]


def answer(c, principal: str, cid: str, code: str, yes: bool) -> tuple[bool, str]:
    """(accepted, status). Sending the same answer again is fine: the first reply may have been lost."""
    row = c.execute(
        "SELECT *, expires_at < clock_timestamp() AS lapsed FROM app.confirmations WHERE id = %s AND principal = %s FOR UPDATE",
        (cid, principal),
    ).fetchone()
    if not row or not secrets.compare_digest(row["code"].encode(), str(code).encode()):
        return False, ""
    st = row["status"]
    if (yes and st in ("yes", "used")) or (not yes and st == "no"):
        return True, st
    if row["lapsed"] and st in ("pending", "yes"):
        return False, "expired"
    if st == "pending" or (st == "yes" and not yes):  # a yes can be taken back until it is spent; a no is final
        c.execute(
            """UPDATE app.confirmations SET status = %s, answered_at = now(),
               expires_at = clock_timestamp() + make_interval(secs => %s) WHERE id = %s""",
            ("yes" if yes else "no", TTL_S, cid),
        )
        return True, "yes" if yes else "no"
    return False, st
