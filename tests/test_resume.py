"""A worker dies between two saves that belong together, and the next one has to pick the conversation up."""

from __future__ import annotations

import threading
import time

import pytest
import uvicorn
from fastapi.testclient import TestClient

from unattended import chat, db, gateway, world
from unattended.agent import Agent, unfinished
from unattended.payments import Provider, Worker
from unattended.runtime import Runtime
from unattended.scripted import ScriptedLLM

from .conftest import needs_pg

pytestmark = needs_pg


class Died(BaseException):
    pass


KINDS = {"confirm": ("confirm", "confirmation_id"), "approval": ("waiting", "approval_id")}


def die_before_pause(saver, field: str):
    """The step before is already saved; the pause itself never is."""

    class Dying(type(saver)):
        def put_writes(self, config, writes, task_id, task_path=""):
            if any(ch == "__interrupt__" and field in v[0].value for ch, v in writes):
                raise Died
            return super().put_writes(config, writes, task_id, task_path)

    saver.__class__ = Dying


def yes_to_all(rt: Runtime, thread: str) -> int:
    key = rt.client_keys[thread]
    asked = rt.gw.questions(key)
    for q in asked:
        rt.gw.answer(key, q["id"], q["code"], True)
    return len(asked)


@pytest.fixture(params=["confirm", "approval"])
def cut_off(request, world_db, stripe):
    """A refund that needs a person, on a conversation whose worker died in that window of this step."""
    world.clone(world_db, stripe)
    rt = Runtime(world_db, ScriptedLLM())
    port = world.free_port()
    server = uvicorn.Server(uvicorn.Config(gateway.make_app(rt.gw), port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.01)
    with db.admin(world_db) as c:
        b = c.execute(
            """SELECT b.id, b.tenant_id, b.customer_id, p.provider_id FROM app.bookings b JOIN app.payments p ON p.booking_id = b.id
               JOIN app.tenants t ON t.id = b.tenant_id JOIN app.slots s ON s.id = b.slot_id
               WHERE b.status = 'booked' AND p.amount_cents > t.approval_over_cents AND s.starts_at > '2027-01-08' ORDER BY s.starts_at DESC LIMIT 1"""
        ).fetchone()
    profile = rt.open(b["tenant_id"], b["customer_id"], "th")
    whole = type(rt.saver)
    die_before_pause(rt.saver, KINDS[request.param][1])
    with pytest.raises(Died):
        out = rt.agent.send("th", f"Please cancel booking {b['id']} and refund my deposit.", profile)
        while "confirm" in out:  # the customer says yes to the cancellation, then to the refund
            assert yes_to_all(rt, "th") == 1
            out = rt.agent.carry_on("th")
    rt.saver.__class__ = whole
    snap = rt.agent.graph.get_state({"configurable": {"thread_id": "th"}})
    assert snap.next == (request.param,) and not snap.tasks[0].interrupts  # exactly that window
    yield rt, b, f"http://127.0.0.1:{port}", *KINDS[request.param]
    server.should_exit = True
    rt.close()


@pytest.mark.parametrize("first", ["message", "poll", "worker"])
def test_a_crash_just_before_the_pause_is_saved_does_not_strand_the_customer(cut_off, world_db, stripe, first):
    rt, b, url, kind, field = cut_off
    auth = {"Authorization": f"Bearer {rt.keys['th']}"}
    http = TestClient(chat.make_app(world_db, url, ScriptedLLM()))

    def message():
        r = http.post("/chat", json={"thread": "th", "message": "Hello? Any news?"}, headers=auth)
        assert r.status_code == 200
        return r.json()

    def poll():
        r = http.get("/chat/th", headers=auth)
        assert r.status_code == 200
        return r.json()

    def worker():
        return Agent(ScriptedLLM(), rt.saver, rt.agent.client_for).send("th", "Hello? Any news?")

    out = {"message": message, "poll": poll, "worker": worker}[first]()
    assert out[kind]["tool"] == ("cancel" if kind == "confirm" else "refund_deposit")
    assert poll()[kind] == message()[kind] == out[kind]  # still waiting for the same thing
    with db.admin(world_db) as c:
        table = "confirmations" if kind == "confirm" else "approvals"
        open_rows = c.execute(f"SELECT id FROM app.{table} WHERE status = 'pending'").fetchall()
    assert [r["id"] for r in open_rows] == [out[kind][field]]  # one, not two

    while "confirm" in out:
        assert yes_to_all(rt, "th") == 1
        out = poll()
    assert rt.gw.decide(out["waiting"]["approval_id"], "staff", True) == "approved"
    assert "refund is on its way" in poll()["reply"]
    assert "refund is on its way" in poll()["reply"]
    with db.admin(world_db) as c:
        n = c.execute(
            "SELECT (SELECT count(*) FROM app.approvals) AS a, (SELECT count(*) FROM app.confirmations) AS q"
        ).fetchone()
    assert (n["a"], n["q"]) == (1, 2)  # one approval; one question for the cancellation and one for the refund
    w = Worker(world_db, Provider(stripe.ns(world_db)), "t")
    try:
        w.run(until_empty=True, idle_s=0.01)
        assert len(w.p.refunds_for(b["provider_id"])) == 1
    finally:
        w.pool.close()


def test_a_crash_just_after_the_message_is_saved_does_not_drop_it(world_db):
    """The first bug the crash test found: nothing is "next" in the saved state, yet nothing was done either."""
    rt = Runtime(world_db, ScriptedLLM())
    whole, start_saved = type(rt.saver), threading.Event()

    class Dying(whole):
        def put(self, config, checkpoint, metadata, new_versions):
            if metadata["source"] == "loop":  # the checkpoint that would schedule the first real step
                assert start_saved.wait(5)
                raise Died
            return super().put(config, checkpoint, metadata, new_versions)

        def put_writes(self, config, writes, task_id, task_path=""):
            super().put_writes(config, writes, task_id, task_path)
            start_saved.set()

    try:
        with db.admin(world_db) as c:
            b = c.execute("SELECT * FROM app.bookings WHERE status = 'booked' ORDER BY id LIMIT 1").fetchone()
        profile = rt.open(b["tenant_id"], b["customer_id"], "th")
        rt.saver.__class__ = Dying
        with pytest.raises(Died):
            rt.agent.send("th", f"Please cancel booking {b['id']}.", profile)
        rt.saver.__class__ = whole
        snap = rt.agent.graph.get_state({"configurable": {"thread_id": "th"}})
        assert snap.next == () and unfinished(snap)
        out = rt.agent.recover("th")
        assert out["confirm"]["tool"] == "cancel" and yes_to_all(rt, "th") == 1
        assert "cancelled" in rt.agent.carry_on("th")["reply"]
        with db.admin(world_db) as c:
            assert (
                c.execute("SELECT status FROM app.bookings WHERE id = %s", (b["id"],)).fetchone()["status"]
                == "cancelled"
            )
    finally:
        rt.close()
