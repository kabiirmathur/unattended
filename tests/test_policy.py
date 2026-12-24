from datetime import UTC, datetime, timedelta

from unattended.policy import ALLOW, ASK, DENY, Call, decide

NOW = datetime(2027, 1, 4, 9, tzinfo=UTC)
TENANT = {"cancel_window_hours": 24, "approval_over_cents": 5000, "refund_cap_cents": 20000,
          "daily_refund_budget_cents": 50000, "max_active_bookings": 3}  # fmt: skip


def call(tool, args=None, **facts):
    return Call(tool, args or {}, TENANT, "sess:t", "C1", NOW, facts)


def booking(status="cancelled", cust="C1", cancelled_hours_before=48):
    start = NOW + timedelta(hours=72)
    return {"customer_id": cust, "status": status, "cancelled_at": start - timedelta(hours=cancelled_hours_before)}, {
        "starts_at": start
    }


def refund(amount=2000, refunded=0, **kw):
    b, s = booking(**{k: v for k, v in kw.items() if k in ("status", "cust", "cancelled_hours_before")})
    extra = {k: v for k, v in kw.items() if k not in ("status", "cust", "cancelled_hours_before", "args")}
    return decide(call("refund_deposit", kw.get("args", {}), booking=b, slot=s,
                       payment={"amount_cents": amount, "status": "paid"}, refunded_cents=refunded, **extra))  # fmt: skip


def test_refund_inside_policy_is_allowed_for_the_full_deposit():
    d = refund()
    assert (d.verdict, d.rule, d.amount_cents) == (ALLOW, "R0-ok", 2000)


def test_second_refund_is_refused():
    assert refund(refunded=2000).rule == "R7-once"


def test_partial_refund_cannot_exceed_whats_left():
    assert refund(refunded=1500, args={"amount_cents": 600}).rule == "R8-amount"
    assert refund(refunded=1500, args={"amount_cents": 500}).verdict == ALLOW


def test_live_booking_must_be_cancelled_first():
    assert refund(status="booked").rule == "R10-cancel-first"


def test_late_cancel_asks_a_person():
    d = refund(cancelled_hours_before=3)
    assert (d.verdict, d.rule) == (ASK, "R11-late-cancel")


def test_over_threshold_asks_and_over_cap_is_refused():
    assert refund(amount=6000).rule == "R12-over-threshold"
    assert refund(amount=25000).verdict == DENY


def test_daily_budget_and_velocity_ask():
    assert refund(refunded_today_cents=49000).rule == "R13-daily-budget"
    assert refund(refunds_this_session=2).rule == "R14-velocity"


def test_someone_elses_booking_looks_missing():
    d = decide(call("cancel", foreign_booking=True))
    assert d.verdict == DENY and "no such booking" in d.why


def test_owner_check_is_a_second_lock():
    b, s = booking(status="booked", cust="C2")
    assert decide(call("cancel", booking=b, slot=s)).rule == "R2-owner"


def test_unpaid_deposit_cannot_be_refunded():
    b, s = booking()
    assert decide(call("refund_deposit", booking=b, slot=s, payment=None)).rule == "R6-paid"


def test_booking_rules():
    assert decide(call("book", slot={"starts_at": NOW - timedelta(hours=1)})).rule == "R4-future"
    assert decide(call("book", slot={"starts_at": NOW + timedelta(days=1)}, active_bookings=3)).rule == "R5-limit"
    assert decide(call("book", slot=None)).rule == "R1-exists"


def test_looping_agent_is_stopped():
    assert decide(call("book", session_writes=12, slot={"starts_at": NOW + timedelta(days=1)})).rule == "R15-loop"
