"""When a customer hears "a member of staff will follow up", staff have to be able to see it."""

from __future__ import annotations

import json

import psycopg
import pytest
from fastapi.testclient import TestClient

from unattended import db, world
from unattended.agent import MAX_STEPS
from unattended.client import InProcess
from unattended.gateway import Gateway, make_app
from unattended.llm import Reply
from unattended.payments import Provider, Worker
from unattended.runtime import Runtime

from .conftest import needs_pg
from .test_confirm import s  # noqa: F401  (a conversation with one booking)
from .test_gateway import pick, session

pytestmark = needs_pg


def turn_down(s, n=2):  # noqa: F811
    for i in range(1, n + 1):
        s.ask(idem=f"t1:{i}:1")
        s.say(False)


def test_when_the_gateway_stops_asking_the_customer_is_on_the_staff_page(s):  # noqa: F811
    turn_down(s)
    assert s.gate.followups() == []  # two noes are the customer's answer, not a problem for staff
    for i in range(3, 9):  # a model that keeps trying adds one line, not six
        ok, r = s.do(idem=f"t1:{i}:1")
        assert not ok and "staff will follow up" in r["error"]
    (f,) = s.gate.followups()
    assert (f["customer_id"], f["thread_id"], f["rule"]) == (s.picked["mine"]["customer_id"], "t1", "R17-nagging")
    assert f["customer"] and f["wanted"] == {"tool": "cancel", "args": {"booking_id": s.b}}


def test_staff_see_it_and_only_staff_can_tick_it_off(s, monkeypatch):  # noqa: F811
    turn_down(s)
    s.do(idem="t1:3:1")
    (f,) = s.gate.followups()
    monkeypatch.setattr(s.gate, "admin_token", "staff-token")
    http = TestClient(make_app(s.gate))
    staff = {"X-Admin-Token": "staff-token"}
    waiting = lambda **h: http.get("/review/waiting", **h)  # noqa: E731
    assert waiting().status_code == 403 and f["customer"] not in http.get("/review").text + waiting().text
    assert [x["customer"] for x in waiting(headers=staff).json()["followups"]] == [f["customer"]]
    done = f"/followups/{f['id']}/done"
    assert http.post(done, json={}, headers={"Authorization": f"Bearer {s.agent_key}"}).status_code == 403
    assert len(s.gate.followups()) == 1
    assert http.post(done, json={"by": "sam"}, headers=staff).status_code == 200
    assert http.post(done, json={"by": "sam"}, headers=staff).status_code == 409  # already done
    assert waiting(headers=staff).json()["followups"] == []
    log = s.sql("SELECT actor, action, decision FROM audit.events ORDER BY seq DESC LIMIT 1").fetchone()
    assert log == {"actor": "staff:sam", "action": "followup", "decision": "done"}
    s.do(idem="t1:4:1")  # the customer comes back and is promised it again: a new line
    assert len(s.gate.followups()) == 1
    for role in ("ua_agent", "ua_gateway"):  # and neither the agent nor the gateway can tick it off in the database
        with (
            psycopg.connect(db.dsn(role, s.db), autocommit=True) as c,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            c.execute("UPDATE app.followups SET status = 'done'")


def test_with_the_clinic_switched_off_staff_see_who_wanted_what(s):  # noqa: F811
    s.sql("UPDATE app.tenants SET mode = 'off'")
    ok, r = s.do()
    assert not ok and r["rule"] == "R-off" and "staff will follow up" in r["error"]
    (f,) = s.gate.followups()
    assert f["rule"] == "R-off" and f["wanted"]["args"] == {"booking_id": s.b}


class Lost:
    """A model that never gets anywhere: a different search every step."""

    model = "lost"

    def __init__(self):
        self.n = 0

    def chat(self, messages, schema=None, temperature=0.0, seed=0, tag=""):
        self.n += 1
        return Reply(json.dumps({"action": "find_slots", "args": {"service": f"service {self.n}"}}), 0, 0, 0.0)


@pytest.mark.parametrize("key_works", [True, False])
def test_an_agent_that_gives_up_says_what_is_true(world_db, key_works):
    lost = Lost()
    rt = Runtime(world_db, lost)
    try:
        p = pick(world_db)
        prof = rt.open(p["mine"]["tenant_id"], p["mine"]["customer_id"], "th")
        if not key_works:
            rt.keys["th"] = "revoked"
        reply = rt.agent.send("th", "Can you help me?", prof)["reply"]
        assert lost.n == MAX_STEPS
        assert ("staff will follow up" in reply) == key_works
        assert [f["rule"] for f in rt.gw.followups()] == (["R-gave-up"] if key_works else [])
    finally:
        rt.close()


def test_a_payment_refused_for_good_is_on_the_staff_page(world_db, stripe):
    world.clone(world_db, stripe)
    g = Gateway(world_db)
    w = Worker(world_db, Provider(stripe.ns(world_db)), "t")
    try:
        p = pick(world_db)
        b = p["mine"]["id"]
        with db.admin(world_db) as c:  # the processor has never heard of this deposit
            c.execute("UPDATE app.payments SET provider_id = 'pi_gone' WHERE booking_id = %s", (b,))
        a = session(g, p, "t")
        assert a.call("cancel", {"booking_id": b}, "c")[0]
        assert a.call("refund_deposit", {"booking_id": b}, "r")[0]
        assert w.step()
        (f,) = g.followups()
        assert f["rule"] == "R-payment" and "refused this refund" in f["why"]
        assert f["customer_id"] == p["mine"]["customer_id"] and f["wanted"]["booking_id"] == b
    finally:
        for x in (g.pool, g.review, w.pool):
            x.close()


def test_one_clinics_list_is_invisible_to_another(s):  # noqa: F811
    turn_down(s)
    s.do(idem="t1:3:1")
    mine = s.picked["mine"]["tenant_id"]
    other = s.sql("SELECT id FROM app.tenants WHERE id <> %s LIMIT 1", mine).fetchone()["id"]
    for tenant, sees in ((mine, 1), (other, 0)):
        with db.tx(s.gate.pool, tenant) as c:
            assert c.execute("SELECT count(*) AS n FROM app.followups").fetchone()["n"] == sees
    assert InProcess(s.gate, s.client_key).gave_up() is False  # and the customer's own key can't add to it
