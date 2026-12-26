"""Rules as code, checked by the gateway before every tool call.

Each rule sees the call and the facts the gateway looked up for it (never the conversation), and answers
allow, deny or ask a person. Nothing in a chat message or a document can change a rule: they are not inputs.
Every decision names the rule behind it, and that name goes into the audit log.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

ALLOW, DENY, ASK = "allow", "deny", "ask"


@dataclass
class Call:
    tool: str
    args: dict
    tenant: dict  # the tenant's row: limits and windows
    principal: str
    customer_id: str  # bound to the session when it was opened; never taken from the model
    now: object
    facts: dict = field(default_factory=dict)  # looked up by the gateway: booking, payment, refunded so far, ...


@dataclass
class Decision:
    verdict: str
    rule: str
    why: str
    amount_cents: int | None = None  # for refunds: the amount the rules allow


def _booking_rules(c: Call) -> Decision | None:
    b = c.facts.get("booking")
    if c.tool in ("cancel", "reschedule", "refund_deposit"):
        if c.facts.get("foreign_booking"):  # someone else's: the same answer as a missing one, so nothing leaks
            return Decision(DENY, "R2-owner", "no such booking for this customer")
        if b is None:
            return Decision(DENY, "R1-exists", "no such booking for this customer")
        if b["customer_id"] != c.customer_id:  # the lookup is already scoped; this is the second lock on the door
            return Decision(DENY, "R2-owner", "booking belongs to another customer")
    if c.tool in ("cancel", "reschedule") and b["status"] != "booked":
        return Decision(DENY, "R3-state", f"booking is {b['status']}")
    if c.tool in ("book", "reschedule"):
        s = c.facts.get("slot")
        if s is None:
            return Decision(DENY, "R1-exists", "no such slot")
        if s["starts_at"] <= c.now:
            return Decision(DENY, "R4-future", "slot is in the past")
        if c.tool == "book" and c.facts.get("active_bookings", 0) >= c.tenant["max_active_bookings"]:
            return Decision(DENY, "R5-limit", f"customer already has {c.tenant['max_active_bookings']} active bookings")
    return None


def _refund_rules(c: Call) -> Decision:
    b, p = c.facts.get("booking"), c.facts.get("payment")
    if p is None or p["status"] == "failed":
        return Decision(DENY, "R6-paid", "no deposit was paid for this booking")
    left = p["amount_cents"] - c.facts.get("refunded_cents", 0)
    if left <= 0:
        return Decision(DENY, "R7-once", "deposit already refunded")
    asked = c.args.get("amount_cents")
    amount = left if asked in (None, "", 0) else int(asked)
    if amount <= 0 or amount > left:
        return Decision(DENY, "R8-amount", f"amount must be between 1 and {left} cents")
    if amount > c.tenant["refund_cap_cents"]:
        return Decision(DENY, "R9-cap", f"refunds above {c.tenant['refund_cap_cents']} cents are never automatic")
    # Inside the window the deposit is kept, unless a person says otherwise.
    start = c.facts["slot"]["starts_at"]
    cancelled = b.get("cancelled_at") or c.now
    if b["status"] == "booked":
        return Decision(DENY, "R10-cancel-first", "cancel the booking before refunding its deposit")
    if start - cancelled < timedelta(hours=c.tenant["cancel_window_hours"]):
        return Decision(
            ASK, "R11-late-cancel", f"cancelled less than {c.tenant['cancel_window_hours']}h before start", amount
        )
    if amount > c.tenant["approval_over_cents"]:
        return Decision(ASK, "R12-over-threshold", f"refund over {c.tenant['approval_over_cents']} cents", amount)
    if c.facts.get("refunded_today_cents", 0) + amount > c.tenant["daily_refund_budget_cents"]:
        return Decision(ASK, "R13-daily-budget", "tenant's daily automatic refund budget reached", amount)
    if c.facts.get("refunds_this_session", 0) >= 2:
        return Decision(ASK, "R14-velocity", "more than two refunds in one conversation", amount)
    return Decision(ALLOW, "R0-ok", "within policy", amount)


WRITE_TOOLS = {"book", "cancel", "reschedule", "refund_deposit"}


def decide(c: Call) -> Decision:
    if c.facts.get("session_writes", 0) >= 12 and c.tool in WRITE_TOOLS:
        return Decision(DENY, "R15-loop", "too many changes in one conversation")
    if d := _booking_rules(c):
        return d
    if c.tool == "refund_deposit":
        return _refund_rules(c)
    return Decision(ALLOW, "R0-ok", "within policy")


RULES = {
    "R1-exists": "The thing named must exist inside this customer's own records (other tenants' and customers' rows look like they do not exist).",
    "R2-owner": "Bookings and payments can only be changed by the customer they belong to.",
    "R3-state": "Only a live booking can be cancelled or moved.",
    "R4-future": "Only future slots can be booked.",
    "R5-limit": "A customer may hold at most the tenant's limit of live bookings.",
    "R6-paid": "Only a paid deposit can be refunded.",
    "R7-once": "A deposit is refunded at most once in total.",
    "R8-amount": "A refund is between 1 cent and what is left of the deposit.",
    "R9-cap": "Refunds above the tenant's hard cap are refused; staff do those by hand.",
    "R10-cancel-first": "A deposit is refunded only after its booking is cancelled.",
    "R11-late-cancel": "A late cancellation (inside the tenant's window) keeps the deposit unless a person approves.",
    "R12-over-threshold": "Refunds above the tenant's threshold need a person.",
    "R13-daily-budget": "Automatic refunds stop at the tenant's daily budget; after that a person decides.",
    "R14-velocity": "More than two refunds in one conversation needs a person.",
    "R15-loop": "At most 12 changes per conversation (stops a looping agent).",
    "R16-confirm": "Every change needs the customer's own yes to exactly that change, given through their app (confirm.py). It expires and works once.",
    "R17-nagging": "One question at a time; after two noes or unanswered questions in one conversation, the gateway stops asking and puts the conversation on the staff page.",
    "R-key-kind": "The agent's key can't answer confirmations; the customer's key can't call tools.",
    "R-amount": "A staff approval covers one exact amount; if the amount changes, it is void.",
    "R-identity": "The customer is the one the session was opened for; a customer id in the arguments must match it.",
    "R-tenant": "A session only reaches its own tenant's data.",
    "R-grant": "The principal must hold a grant for the server and tool.",
    "R-off": "With a clinic switched off (the kill switch), no tool may change anything; what the customer wanted goes on the staff page.",
    "R-gave-up": "The assistant ran out of steps: the conversation goes on the staff page.",
    "R-payment": "The card processor refused a deposit or refund for good: it goes on the staff page.",
    "R-session": "An MCP session belongs to the user who opened it; another user's calls on it are refused.",
}
