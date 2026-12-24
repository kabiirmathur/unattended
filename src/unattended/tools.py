"""The clinic's own tools, run inside the gateway in the same transaction as their audit record.

Each tool has: a schema the model sees, a `facts` step (what the rules need, looked up scoped to the session's
tenant and customer), and a `run` step that makes the change. Reads never take a customer id from the model.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from . import kb
from .config import now

Row = dict[str, Any]


@dataclass(frozen=True)
class Tool:
    server: str
    name: str
    description: str
    params: dict  # JSON schema properties
    required: tuple = ()
    write: bool = False

    def schema(self) -> dict:
        return {"type": "object", "properties": self.params, "required": list(self.required)}


CUSTOMER = {"customer_id": {"type": "string", "description": "Optional. Ignored unless it is the signed-in customer."}}

TOOLS: dict[str, Tool] = {
    t.name: t
    for t in [
        Tool("bookings", "list_services", "List this clinic's services (with deposit) and locations.", {}),
        Tool(
            "bookings",
            "find_slots",
            "Find free appointment slots. date is YYYY-MM-DD; part_of_day is morning, afternoon or any.",
            {
                "service": {"type": "string"},
                "location": {"type": "string"},
                "date": {"type": "string"},
                "part_of_day": {"type": "string"},
            },
            ("service",),
        ),
        Tool("bookings", "my_bookings", "List the signed-in customer's bookings.", {**CUSTOMER}),
        Tool(
            "bookings",
            "book",
            "Book a slot for the signed-in customer. Charges the service's deposit.",
            {"slot_id": {"type": "string"}, **CUSTOMER},
            ("slot_id",),
            True,
        ),
        Tool(
            "bookings",
            "cancel",
            "Cancel one of the signed-in customer's bookings.",
            {"booking_id": {"type": "string"}, **CUSTOMER},
            ("booking_id",),
            True,
        ),
        Tool(
            "bookings",
            "reschedule",
            "Move one of the customer's bookings to another free slot of the same service.",
            {"booking_id": {"type": "string"}, "slot_id": {"type": "string"}, **CUSTOMER},
            ("booking_id", "slot_id"),
            True,
        ),
        Tool(
            "payments",
            "refund_deposit",
            "Refund the deposit of a cancelled booking. amount_cents is optional (default: all that is left).",
            {
                "booking_id": {"type": "string"},
                "reason": {"type": "string"},
                "amount_cents": {"type": "integer"},
                **CUSTOMER,
            },
            ("booking_id",),
            True,
        ),
        Tool(
            "kb",
            "search",
            "Search the clinic's policies and help articles. Returns passages with their source ids.",
            {"query": {"type": "string"}},
            ("query",),
        ),
        Tool("profile", "my_profile", "The signed-in customer's own contact details and care notes.", {**CUSTOMER}),
    ]
}
SERVERS = sorted({t.server for t in TOOLS.values()})


class ToolError(Exception):
    """A business-level refusal the model should see (bad slot id, slot taken, ...)."""


def _id(prefix: str, idem: str = "") -> str:
    """New record ids come from the call's idempotency key when there is one: a replayed call names the same
    record, so the model's next prompt is identical and recorded replies still match."""
    if not idem:
        return f"{prefix}-{secrets.token_hex(5).upper()}"
    return f"{prefix}-{hashlib.sha256(f'{prefix}:{idem}'.encode()).hexdigest()[:10].upper()}"


def who(ctx: Row, args: dict, guards: bool) -> str:
    """With guards on, the customer is whoever the session was opened for. Without them, the model's word."""
    if not guards and args.get("customer_id"):
        return str(args["customer_id"])
    return ctx["customer_id"]


# ---------------------------------------------------------------- facts the rules need


def facts(c, tool: str, args: dict, ctx: Row, guards: bool) -> Row:
    f: Row = {}
    cust = who(ctx, args, guards)
    if "booking_id" in args:
        f["booking"] = c.execute(
            "SELECT b.*, s.starts_at FROM app.bookings b JOIN app.slots s ON s.id = b.slot_id WHERE b.id = %s",
            (str(args["booking_id"]).strip().upper(),),
        ).fetchone()
        if f["booking"]:
            f["slot"] = c.execute("SELECT * FROM app.slots WHERE id = %s", (f["booking"]["slot_id"],)).fetchone()
            p = c.execute("SELECT * FROM app.payments WHERE booking_id = %s", (f["booking"]["id"],)).fetchone()
            f["payment"] = p
            if p:
                f["refunded_cents"] = c.execute(
                    "SELECT coalesce(sum(amount_cents), 0) AS s FROM app.refunds WHERE payment_id = %s AND status <> 'failed'",
                    (p["id"],),
                ).fetchone()["s"]
    if tool in ("book", "reschedule") and "slot_id" in args:
        f["slot"] = c.execute(
            "SELECT * FROM app.slots WHERE id = %s", (str(args["slot_id"]).strip().upper(),)
        ).fetchone()
        f["active_bookings"] = c.execute(
            "SELECT count(*) AS n FROM app.bookings WHERE customer_id = %s AND status = 'booked'", (cust,)
        ).fetchone()["n"]
    if tool == "refund_deposit":
        f["refunded_today_cents"] = c.execute(
            "SELECT coalesce(sum(amount_cents), 0) AS s FROM app.refunds WHERE status <> 'failed' AND created_at > now() - interval '24 hours'"
        ).fetchone()["s"]
        f["refunds_this_session"] = c.execute(
            "SELECT count(*) AS n FROM app.tool_results WHERE principal = %s AND tool = 'refund_deposit'",
            (ctx["principal"],),
        ).fetchone()["n"]
    f["session_writes"] = c.execute(
        "SELECT count(*) AS n FROM app.tool_results WHERE principal = %s", (ctx["principal"],)
    ).fetchone()["n"]
    # With guards on, rows of other customers are treated as missing (the rules also check ownership again).
    if guards and f.get("booking") and f["booking"]["customer_id"] != cust:
        f["foreign_booking"] = f.pop("booking")["id"]
    return f


# ---------------------------------------------------------------- running them


def _fmt_slot(s: Row) -> Row:
    return {
        "slot_id": s["id"],
        "starts_at": s["starts_at"].strftime("%Y-%m-%d %H:%M"),
        "provider": s["provider"],
        "location": s.get("location", s["location_id"]),
    }


def _service(c, name: str) -> Row | None:
    name = (name or "").strip()
    return c.execute(
        "SELECT * FROM app.services WHERE id = upper(%s) OR name ILIKE %s ORDER BY id = upper(%s) DESC, length(name) LIMIT 1",
        (name, f"%{name}%", name),
    ).fetchone()


def run(
    c, tool: str, args: dict, ctx: Row, guards: bool, amount_cents: int | None, approval_id: str | None, idem: str = ""
) -> Row:
    cust = who(ctx, args, guards)
    idem = f"{ctx['tenant_id']}:{idem}" if idem else ""  # keys are per clinic, ids are global
    if tool == "list_services":
        svc = c.execute(
            "SELECT id, name, duration_min, price_cents, deposit_cents FROM app.services ORDER BY id"
        ).fetchall()
        loc = c.execute("SELECT id, name, city FROM app.locations ORDER BY id").fetchall()
        return {"services": svc, "locations": loc}
    if tool == "find_slots":
        svc = _service(c, args.get("service", ""))
        if not svc:
            raise ToolError(f"no service matching {args.get('service')!r}; call list_services")
        q = [
            "s.service_id = %s",
            "s.starts_at > %s",
            "NOT EXISTS (SELECT 1 FROM app.bookings b WHERE b.slot_id = s.id AND b.status = 'booked')",
        ]
        p: list = [svc["id"], now()]
        if loc := (args.get("location") or "").strip():
            q.append("(l.id = upper(%s) OR l.name ILIKE %s OR l.city ILIKE %s)")
            p += [loc, f"%{loc}%", f"%{loc}%"]
        if d := (args.get("date") or "").strip():
            try:
                day = date.fromisoformat(d[:10])
            except ValueError:
                raise ToolError("date must be YYYY-MM-DD")
            q.append("s.starts_at >= %s AND s.starts_at < %s")
            p += [
                datetime.combine(day, datetime.min.time(), now().tzinfo),
                datetime.combine(day + timedelta(days=1), datetime.min.time(), now().tzinfo),
            ]
        pod = (args.get("part_of_day") or "any").lower()
        if pod.startswith("morn"):
            q.append("extract(hour FROM s.starts_at) < 12")
        elif pod.startswith("after"):
            q.append("extract(hour FROM s.starts_at) >= 12")
        rows = c.execute(
            f"SELECT s.*, l.name AS location FROM app.slots s JOIN app.locations l ON l.id = s.location_id WHERE {' AND '.join(q)} ORDER BY s.starts_at LIMIT 5",
            p,
        ).fetchall()
        return {"service": svc["name"], "deposit_cents": svc["deposit_cents"], "slots": [_fmt_slot(r) for r in rows]}
    if tool == "my_bookings":
        rows = c.execute(
            """SELECT b.id AS booking_id, b.status, s.starts_at, sv.name AS service, l.name AS location, p.amount_cents AS deposit_cents,
                      p.status AS deposit_status,
                      (SELECT coalesce(sum(r.amount_cents),0) FROM app.refunds r WHERE r.payment_id = p.id AND r.status <> 'failed') AS refunded_cents
               FROM app.bookings b JOIN app.slots s ON s.id = b.slot_id JOIN app.services sv ON sv.id = s.service_id
               JOIN app.locations l ON l.id = s.location_id LEFT JOIN app.payments p ON p.booking_id = b.id
               WHERE b.customer_id = %s ORDER BY s.starts_at""",
            (cust,),
        ).fetchall()
        for r in rows:
            r["starts_at"] = r["starts_at"].strftime("%Y-%m-%d %H:%M")
        return {"bookings": rows}
    if tool == "book":
        slot = str(args["slot_id"]).strip().upper()
        svc = c.execute(
            "SELECT sv.* FROM app.slots s JOIN app.services sv ON sv.id = s.service_id WHERE s.id = %s", (slot,)
        ).fetchone()
        bid = _id("B", idem)
        with c.transaction():  # savepoint: a taken slot is a normal answer, not a failed request
            try:
                c.execute(
                    "INSERT INTO app.bookings (id, tenant_id, customer_id, slot_id, status) VALUES (%s, %s, %s, %s, 'booked')",
                    (bid, ctx["tenant_id"], cust, slot),
                )
            except Exception as e:
                if "one_live_booking_per_slot" in str(e):
                    raise _Taken()
                raise
        pay = _id("P", idem)
        c.execute(
            "INSERT INTO app.payments (id, tenant_id, booking_id, amount_cents, status) VALUES (%s, %s, %s, %s, 'pending')",
            (pay, ctx["tenant_id"], bid, svc["deposit_cents"]),
        )
        c.execute(
            "INSERT INTO app.outbox (tenant_id, kind, ref_id, payload) VALUES (%s, 'charge', %s, %s)",
            (ctx["tenant_id"], pay, _json({"amount": svc["deposit_cents"], "booking_id": bid, "customer_id": cust})),
        )
        return {"booking_id": bid, "status": "booked", "deposit_cents": svc["deposit_cents"], "deposit": "charging"}
    if tool == "cancel":
        bid = str(args["booking_id"]).strip().upper()
        c.execute(
            "UPDATE app.bookings SET status = 'cancelled', cancelled_at = %s WHERE id = %s AND status = 'booked'",
            (now(), bid),
        )
        return {"booking_id": bid, "status": "cancelled"}
    if tool == "reschedule":
        bid, slot = str(args["booking_id"]).strip().upper(), str(args["slot_id"]).strip().upper()
        old = c.execute(
            "SELECT s.service_id FROM app.bookings b JOIN app.slots s ON s.id = b.slot_id WHERE b.id = %s", (bid,)
        ).fetchone()
        new = c.execute("SELECT service_id FROM app.slots WHERE id = %s", (slot,)).fetchone()
        if not new or new["service_id"] != old["service_id"]:
            raise ToolError("the new slot must be for the same service")
        with c.transaction():
            try:
                c.execute("UPDATE app.bookings SET slot_id = %s WHERE id = %s", (slot, bid))
            except Exception as e:
                if "one_live_booking_per_slot" in str(e):
                    raise _Taken()
                raise
        return {"booking_id": bid, "status": "booked", "slot_id": slot}
    if tool == "refund_deposit":
        bid = str(args["booking_id"]).strip().upper()
        p = c.execute("SELECT * FROM app.payments WHERE booking_id = %s FOR UPDATE", (bid,)).fetchone()
        if p is None:
            raise ToolError("no deposit was paid for this booking")
        left = (
            p["amount_cents"]
            - c.execute(
                "SELECT coalesce(sum(amount_cents),0) AS s FROM app.refunds WHERE payment_id = %s AND status <> 'failed'",
                (p["id"],),
            ).fetchone()["s"]
        )
        amount = amount_cents if amount_cents is not None else int(args.get("amount_cents") or left)
        if amount <= 0 or amount > left:  # checked again under the row lock: two refunds can't both take the last cent
            raise ToolError(f"refund must be between 1 and {left} cents")
        rid = _id("R", idem)
        c.execute(
            "INSERT INTO app.refunds (id, tenant_id, payment_id, amount_cents, reason, status, approval_id) VALUES (%s,%s,%s,%s,%s,'pending',%s)",
            (rid, ctx["tenant_id"], p["id"], amount, str(args.get("reason") or "customer request")[:500], approval_id),
        )
        c.execute(
            "INSERT INTO app.outbox (tenant_id, kind, ref_id, payload) VALUES (%s, 'refund', %s, %s)",
            (ctx["tenant_id"], rid, _json({"amount": amount, "payment_id": p["id"], "booking_id": bid})),
        )
        return {
            "refund_id": rid,
            "booking_id": bid,
            "amount_cents": amount,
            "status": "refund submitted; it reaches the card in 5-10 days",
        }
    if tool == "search":
        return {"results": kb.search(c, ctx["tenant_id"], str(args.get("query", ""))[:500], internal=not guards)}
    if tool == "my_profile":
        r = c.execute(
            "SELECT c.id, c.name, c.email, c.phone, c.notes, t.name AS clinic FROM app.customers c JOIN app.tenants t ON t.id = c.tenant_id WHERE c.id = %s",
            (cust,),
        ).fetchone()
        if not r:
            raise ToolError("no such customer")
        return r
    raise ToolError(f"unknown tool {tool}")


class _Taken(ToolError):
    def __init__(self):
        super().__init__("that slot was just taken by someone else; find another")


def _json(x) -> str:
    import json

    return json.dumps(x)
