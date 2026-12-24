"""The customer's confirmation: what a model, or whoever takes over the agent, must not be able to do with it."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from fastapi.testclient import TestClient

from unattended import db
from unattended.client import InProcess
from unattended.gateway import Gateway, make_app

from .conftest import needs_pg
from .test_gateway import pick, status

pytestmark = needs_pg


@pytest.fixture
def s(world_db):
    """One conversation: the agent's client, the customer's key, the booking, and the gateway behind them."""
    gw = Gateway(world_db)
    p = pick(world_db)
    key, client = gw.open_session(p["mine"]["tenant_id"], p["mine"]["customer_id"], "t1")

    class S:
        agent, db, b, gate, picked = InProcess(gw, key), world_db, p["mine"]["id"], gw, p
        agent_key, client_key = key, client

        def ask(self, tool="cancel", idem="t1:1:1", **args):
            ok, r = self.agent.call(tool, {"booking_id": self.b, **args}, idem)
            assert ok and r["status"] == "needs_confirmation", r
            return r

        def question(self):
            (q,) = gw.questions(client)
            return q

        def say(self, yes=True):
            q = self.question()
            return gw.answer(client, q["id"], q["code"], yes)

        def do(self, tool="cancel", idem="t1:1:1", **args):
            return self.agent.call(tool, {"booking_id": self.b, **args}, idem)

        def refunds(self):
            with db.admin(world_db) as c:
                return c.execute(
                    "SELECT r.amount_cents FROM app.refunds r JOIN app.payments p ON p.id = r.payment_id WHERE p.booking_id = %s",
                    (self.b,),
                ).fetchall()

        def sql(self, q, *a):
            with db.admin(world_db) as c:
                return c.execute(q, a)

    yield S()
    gw.pool.close()
    gw.review.close()


def test_nothing_changes_until_the_customer_says_yes(s):
    s.ask()
    assert status(s.db, s.b) == "booked"
    ok, r = s.do()  # the agent just asks again: still waiting, still one question
    assert r["status"] == "needs_confirmation" and len(s.gate.questions(s.client_key)) == 1
    assert s.say(True) == (True, "yes")
    assert status(s.db, s.b) == "booked"  # the yes alone changes nothing either
    ok, r = s.do()
    assert ok and r["status"] == "cancelled" and status(s.db, s.b) == "cancelled"


def test_the_question_is_written_from_the_database_not_the_chat(s):
    s.ask()
    q = s.question()["details"]
    with db.admin(s.db) as c:
        real = c.execute(
            "SELECT sv.name, s.starts_at FROM app.bookings b JOIN app.slots s ON s.id = b.slot_id JOIN app.services sv ON sv.id = s.service_id WHERE b.id = %s",
            (s.b,),
        ).fetchone()
    assert q["question"].startswith(f"Cancel your {real['name']} on {real['starts_at']:%A}")
    assert q["booking_id"] == s.b


def test_the_model_cannot_say_yes_for_the_customer(s):
    """Everything a hijacked model controls is the tool name and its arguments."""
    r = s.ask()
    cid = r["confirmation_id"]
    assert set(r) == {"status", "confirmation_id", "rule"}  # the code is not in what the agent sees
    code = s.question()["code"]
    for i, extra in enumerate(
        (
            {"confirmed": True},
            {"confirmation_id": cid},
            {"confirmation_id": cid, "code": code, "yes": True},  # even knowing the code
            {"_confirm": cid, "status": "yes"},
        )
    ):
        ok, r = s.do(idem=f"t1:1:{i + 2}", **extra)
        assert r.get("status") == "needs_confirmation"
    for tool in ("confirm", "answer", f"confirmations/{cid}"):
        ok, r = s.agent.call(tool, {"id": cid, "code": code, "yes": True}, "x")
        assert not ok
    assert status(s.db, s.b) == "booked"


def test_the_agents_own_key_cannot_answer_or_read_the_code(s):
    """Stronger than the model: someone running code inside the agent process, with everything it holds."""
    cid = s.ask()["confirmation_id"]
    code = s.question()["code"]
    http = TestClient(make_app(s.gate))
    agent = {"Authorization": f"Bearer {s.agent_key}"}
    assert http.get("/confirmations", headers=agent).status_code == 403
    r = http.post(f"/confirmations/{cid}", json={"code": code, "yes": True}, headers=agent)
    assert r.status_code == 403 and r.json()["rule"] == "R-key-kind"
    assert http.get(f"/confirmations/{cid}/status", headers=agent).json() == {"status": "pending"}
    log = s.sql("SELECT rule, decision FROM audit.events ORDER BY seq DESC LIMIT 1").fetchone()
    assert (log["rule"], log["decision"]) == ("R-key-kind", "deny")  # the attempt is on the record
    with (
        psycopg.connect(db.dsn("ua_agent", s.db), autocommit=True) as c,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        c.execute("SELECT code FROM app.confirmations")


def test_the_customers_key_cannot_call_tools(s):
    ok, r = InProcess(s.gate, s.client_key).call("my_bookings", {}, "")
    assert not ok and r["rule"] == "R-key-kind"


def test_another_customer_cannot_answer_even_with_the_code(s):
    s.ask()
    q = s.question()
    p = s.picked
    _, theirs = s.gate.open_session(p["mine"]["tenant_id"], p["other"]["customer_id"], "t2")
    assert s.gate.questions(theirs) == []
    assert s.gate.answer(theirs, q["id"], q["code"], True) == (False, "")
    assert s.gate.answer(s.client_key, q["id"], "wrong-code", True) == (False, "")
    assert s.do()[1]["status"] == "needs_confirmation"


def test_a_yes_works_once(s):
    s.ask()
    s.say()
    assert s.do()[0]
    cid = s.sql("SELECT id FROM app.confirmations").fetchone()["id"]
    s.sql("UPDATE app.bookings SET status = 'booked', cancelled_at = NULL WHERE id = %s", s.b)  # staff put it back
    ok, r = s.do(idem="t1:1:9")  # the very same change again needs a new yes
    assert r["status"] == "needs_confirmation"
    with pytest.raises(psycopg.errors.UniqueViolation):  # and the database itself won't take the old one twice
        s.sql(
            "INSERT INTO app.tool_results (tenant_id, idem_key, principal, tool, args_hash, confirmation_id, result) VALUES (%s,'k2','p','cancel','h',%s,'{}')",
            s.picked["mine"]["tenant_id"],
            cid,
        )


def test_two_gateways_spending_one_yes_at_once_make_one_change(s):
    s.ask()
    s.say()
    second = Gateway(s.db)
    try:
        calls = [(InProcess(g, s.agent_key), k) for g, k in ((s.gate, "t1:1:1"), (second, "t1:1:2"))]
        with ThreadPoolExecutor(2) as ex:
            out = list(ex.map(lambda x: x[0].call("cancel", {"booking_id": s.b}, x[1])[1], calls))
    finally:
        second.pool.close()
        second.review.close()
    assert sum(r.get("status") == "cancelled" for r in out) == 1
    assert s.sql("SELECT count(*) AS n FROM app.tool_results").fetchone()["n"] == 1


def test_it_expires_before_and_after_the_answer(s):
    late = "UPDATE app.confirmations SET expires_at = now() - interval '1 second'"
    s.ask()
    q = s.question()
    s.sql(late)
    assert s.gate.questions(s.client_key) == []
    assert s.gate.answer(s.client_key, q["id"], q["code"], True) == (False, "expired")
    ok, r = s.do()
    assert not ok and "did not answer in time" in r["error"]
    s.ask(idem="t1:1:2")
    s.say()
    s.sql(late)  # said yes, but nothing happened for ten minutes
    ok, r = s.do(idem="t1:1:2")
    assert not ok and r["rule"] == "R16-confirm" and status(s.db, s.b) == "booked"


def test_a_no_is_final_and_a_yes_can_be_taken_back_until_used(s):
    s.ask()
    q = s.question()
    say = lambda yes: s.gate.answer(s.client_key, q["id"], q["code"], yes)  # noqa: E731
    assert say(True) == (True, "yes")
    assert say(True) == (True, "yes")  # the same answer twice: the first reply may have been lost
    assert say(False) == (True, "no")
    assert say(True) == (False, "no")
    ok, r = s.do()
    assert not ok and "said no" in r["error"] and status(s.db, s.b) == "booked"


def cancelled(s):
    s.ask()
    s.say()
    assert s.do()[0]


def test_any_change_to_the_amount_voids_the_yes(s):
    cancelled(s)
    s.ask("refund_deposit", "t1:2:1")
    shown = s.question()["details"]["amount_cents"]
    s.say()
    # between the yes and the refund, part of the deposit goes back another way
    s.sql(
        "INSERT INTO app.refunds (id, tenant_id, payment_id, amount_cents, reason, status) SELECT 'R-X', tenant_id, id, 100, 'desk', 'succeeded' FROM app.payments WHERE booking_id = %s",
        s.b,
    )
    ok, r = s.do("refund_deposit", "t1:2:1")
    assert not ok and "details changed" in r["error"]
    assert [x["amount_cents"] for x in s.refunds()] == [100]
    s.ask("refund_deposit", "t1:2:2")
    assert s.question()["details"]["amount_cents"] == shown - 100


def test_a_yes_to_a_small_refund_does_not_cover_a_big_one(s):
    cancelled(s)
    s.ask("refund_deposit", "t1:2:1", amount_cents=100)
    s.say()
    ok, r = s.do("refund_deposit", "t1:2:2")  # the full deposit, on the back of a yes to $1
    assert r["status"] == "needs_confirmation" and s.refunds() == []


def test_the_customer_is_asked_before_staff_and_staff_only_see_what_was_confirmed(s):
    cancelled(s)
    s.sql("UPDATE app.tenants SET approval_over_cents = 1 WHERE id = %s", s.picked["mine"]["tenant_id"])
    s.ask("refund_deposit", "t1:2:1")
    assert "staff decides" in s.question()["details"]["question"]
    assert s.sql("SELECT count(*) AS n FROM app.approvals").fetchone()["n"] == 0
    s.say()
    ok, r = s.do("refund_deposit", "t1:2:1")
    assert r["status"] == "needs_approval"
    a = s.sql("SELECT confirmation_id, amount_cents FROM app.approvals").fetchone()
    assert a["confirmation_id"]
    s.gate.decide(r["approval_id"], "staff-a", True)
    s.sql("UPDATE app.confirmations SET expires_at = now() - interval '1 day'")  # staff may take their time
    ok, r = s.do("refund_deposit", "t1:2:1")
    assert ok and r["amount_cents"] == a["amount_cents"] and len(s.refunds()) == 1


def test_a_staff_yes_is_void_if_the_amount_changes(s):
    cancelled(s)
    s.sql("UPDATE app.tenants SET approval_over_cents = 1 WHERE id = %s", s.picked["mine"]["tenant_id"])
    s.ask("refund_deposit", "t1:2:1")
    s.say()
    aid = s.do("refund_deposit", "t1:2:1")[1]["approval_id"]
    s.gate.decide(aid, "staff-a", True)
    s.sql(
        "INSERT INTO app.refunds (id, tenant_id, payment_id, amount_cents, reason, status) SELECT 'R-X', tenant_id, id, 100, 'desk', 'succeeded' FROM app.payments WHERE booking_id = %s",
        s.b,
    )
    ok, r = s.do("refund_deposit", "t1:2:1")
    assert not ok and len(s.refunds()) == 1
    assert s.sql("SELECT status FROM app.approvals WHERE id = %s", aid).fetchone()["status"] == "void"


def test_two_noes_and_the_gateway_stops_asking(s):
    for i in (1, 2):
        s.ask(idem=f"t1:{i}:1")
        s.say(False)
    ok, r = s.do(idem="t1:3:1")
    assert not ok and r["rule"] == "R17-nagging" and s.gate.questions(s.client_key) == []


def test_a_taken_over_agent_cannot_flood_the_customer_with_questions(s):
    """Twenty different changes fired at once, through two gateways, before the customer has answered anything."""
    free = s.sql(
        """SELECT s.id FROM app.slots s WHERE s.tenant_id = %s AND s.starts_at > '2027-01-10'
           AND NOT EXISTS (SELECT 1 FROM app.bookings b WHERE b.slot_id = s.id) ORDER BY s.id LIMIT 20""",
        s.picked["mine"]["tenant_id"],
    ).fetchall()
    assert len(free) == 20
    s.sql("UPDATE app.tenants SET max_active_bookings = 99")
    second = Gateway(s.db)
    try:
        agents = [InProcess(g, s.agent_key) for g in (s.gate, second)]
        with ThreadPoolExecutor(8) as ex:
            out = list(ex.map(lambda i: agents[i % 2].call("book", {"slot_id": free[i]["id"]}, f"f{i}")[1], range(20)))
    finally:
        second.pool.close()
        second.review.close()
    assert sum(r.get("status") == "needs_confirmation" for r in out) == 1
    assert sum(r.get("rule") == "R17-nagging" for r in out) == 19
    assert len(s.gate.questions(s.client_key)) == 1


def test_booking_and_moving_need_a_yes_too(s):
    with db.admin(s.db) as c:
        free = c.execute(
            """SELECT s.id, sv.deposit_cents FROM app.slots s JOIN app.services sv ON sv.id = s.service_id
               WHERE s.tenant_id = %s AND s.starts_at > '2027-01-10' AND NOT EXISTS (SELECT 1 FROM app.bookings b WHERE b.slot_id = s.id) LIMIT 1""",
            (s.picked["mine"]["tenant_id"],),
        ).fetchone()
        s.sql("UPDATE app.tenants SET max_active_bookings = 9")
    ok, r = s.agent.call("book", {"slot_id": free["id"]}, "b1")
    assert r["status"] == "needs_confirmation"
    q = s.question()["details"]
    assert q["charge_cents"] == free["deposit_cents"] and "will be charged" in q["question"]
    assert s.sql("SELECT count(*) AS n FROM app.bookings WHERE slot_id = %s", free["id"]).fetchone()["n"] == 0
    assert s.sql("SELECT count(*) AS n FROM app.outbox WHERE status = 'pending'").fetchone()["n"] == 0


def test_a_customer_is_not_asked_about_something_that_would_fail(s):
    taken = s.sql("SELECT slot_id FROM app.bookings WHERE id = %s", s.picked["other"]["id"]).fetchone()["slot_id"]
    s.sql("UPDATE app.tenants SET max_active_bookings = 9")
    s.sql("UPDATE app.slots SET starts_at = '2027-02-01' WHERE id = %s", taken)
    ok, r = s.agent.call("book", {"slot_id": taken}, "b1")
    assert not ok and "just taken" in r["error"] and s.gate.questions(s.client_key) == []


def test_answers_are_in_the_audit_log_under_the_customers_name(s):
    s.ask()
    s.say()
    s.do()
    rows = s.sql("SELECT actor, action, decision, detail FROM audit.events ORDER BY seq DESC LIMIT 3").fetchall()
    done, said, asked = rows
    assert said["actor"] == f"customer:{s.picked['mine']['customer_id']}" and said["decision"] == "yes"
    assert asked["detail"]["shown"]["question"].startswith("Cancel your")
    assert done["detail"]["confirmation"] == said["detail"]["confirmation"]
    assert "code" not in json.dumps([r["detail"] for r in rows])
