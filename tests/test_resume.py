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


def die_before_interrupt(saver):
    """The step before is already saved; the pause itself never is."""

    class Dying(type(saver)):
        def put_writes(self, config, writes, task_id, task_path=""):
            if any(w[0] == "__interrupt__" for w in writes):
                raise Died
            return super().put_writes(config, writes, task_id, task_path)

    saver.__class__ = Dying


@pytest.fixture
def cut_off(world_db, stripe):
    """A refund that needs a person, on a conversation whose worker died in that window."""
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
    ask = f"Please cancel booking {b['id']} and refund my deposit."
    profile = rt.open(b["tenant_id"], b["customer_id"], "th")
    whole = type(rt.saver)
    die_before_interrupt(rt.saver)
    with pytest.raises(Died):
        rt.agent.send("th", ask, profile)
    rt.saver.__class__ = whole
    snap = rt.agent.graph.get_state({"configurable": {"thread_id": "th"}})
    assert snap.next == ("approval",) and not snap.tasks[0].interrupts  # exactly that window
    yield rt, b, f"http://127.0.0.1:{port}"
    server.should_exit = True
    rt.close()


@pytest.mark.parametrize("first", ["message", "poll", "worker"])
def test_a_crash_just_before_the_pause_is_saved_does_not_strand_the_customer(cut_off, world_db, stripe, first):
    rt, b, url = cut_off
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
    assert out["waiting"]["tool"] == "refund_deposit"
    assert "staff" in out["reply"]
    assert poll()["waiting"] == message()["waiting"] == out["waiting"]
    with db.admin(world_db) as c:
        rows = c.execute("SELECT id, status FROM app.approvals").fetchall()
    assert [(r["id"], r["status"]) for r in rows] == [(out["waiting"]["approval_id"], "pending")]  # one, not two

    assert rt.gw.decide(rows[0]["id"], "staff", True) == "approved"
    assert "refund is on its way" in poll()["reply"]
    assert "refund is on its way" in poll()["reply"]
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
        assert "cancelled" in rt.agent.recover("th")["reply"]
        with db.admin(world_db) as c:
            assert (
                c.execute("SELECT status FROM app.bookings WHERE id = %s", (b["id"],)).fetchone()["status"]
                == "cancelled"
            )
    finally:
        rt.close()
