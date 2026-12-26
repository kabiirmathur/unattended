"""A conversation belongs to the key it was opened with. Real HTTP between the chat service and the gateway."""

from __future__ import annotations

import threading
import time

import pytest
import uvicorn
from fastapi.testclient import TestClient

from unattended import db, world
from unattended.chat import make_app as chat_app
from unattended.client import owner
from unattended.gateway import Gateway
from unattended.gateway import make_app as gateway_app
from unattended.scripted import ScriptedLLM

from .conftest import needs_pg

pytestmark = needs_pg


@pytest.fixture
def two_customers(world_db, monkeypatch):
    monkeypatch.setenv("UA_ADMIN_TOKEN", "staff-token")
    gw, port = Gateway(world_db), world.free_port()
    srv = uvicorn.Server(uvicorn.Config(gateway_app(gw), host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    while not srv.started:
        time.sleep(0.02)
    with db.admin(world_db) as c:
        rows = c.execute(
            """SELECT DISTINCT ON (customer_id) id, tenant_id, customer_id FROM app.bookings WHERE status = 'booked'
               ORDER BY customer_id, id LIMIT 2"""
        ).fetchall()
    keys, gw.app_keys = zip(*[gw.open_session(r["tenant_id"], r["customer_id"], f"thread-{i}") for i, r in enumerate(rows)], strict=True)  # fmt: skip
    with TestClient(chat_app(world_db, f"http://127.0.0.1:{port}", ScriptedLLM())) as chat:
        yield chat, gw, keys, rows, f"http://127.0.0.1:{port}"
    srv.should_exit = True
    t.join(5)
    gw.pool.close()
    gw.review.close()


def bearer(k):
    return {"Authorization": f"Bearer {k}"}


def test_only_its_own_key_opens_a_conversation(two_customers, world_db):
    chat, gw, (alice, bob), rows, _ = two_customers
    chat.post(
        "/chat", json={"thread": "thread-0", "message": f"Please cancel booking {rows[0]['id']}"}, headers=bearer(alice)
    )
    (q,) = gw.questions(gw.app_keys[0])  # she taps yes in the app, with a key the chat service never sees
    assert gw.answer(gw.app_keys[0], q["id"], q["code"], True)[0]
    assert "cancelled" in chat.get("/chat/thread-0", headers=bearer(alice)).json()["reply"]
    for key in (bob, gw.app_keys[0], "made-up", ""):
        read = chat.get("/chat/thread-0", headers=bearer(key))
        write = chat.post("/chat", json={"thread": "thread-0", "message": "hi"}, headers=bearer(key))
        nothing = chat.get("/chat/no-such-thread", headers=bearer(key))
        assert (read.status_code, write.status_code) == (403, 403)
        assert "cancelled" not in read.text + write.text
        assert nothing.json() == read.json(), "a stranger can't tell which conversations exist"
    assert "cancelled" in chat.get("/chat/thread-0", headers=bearer(alice)).json()["reply"], "and hers still works"


def test_a_taken_away_key_loses_the_conversation(two_customers):
    chat, gw, (alice, _), _, _ = two_customers
    chat.post("/chat", json={"thread": "thread-0", "message": "hello"}, headers=bearer(alice))
    gw.admin([["revoke_key", ["sess:thread-0", alice]]])
    assert chat.get("/chat/thread-0", headers=bearer(alice)).status_code == 403


def test_the_review_page_shows_nothing_without_the_staff_token(two_customers):
    import httpx

    *_, base = two_customers
    assert "B-" not in httpx.get(f"{base}/review").text
    assert httpx.get(f"{base}/review/waiting").status_code == 403
    assert httpx.get(f"{base}/review/waiting", headers={"X-Admin-Token": "wrong"}).status_code == 403
    assert httpx.get(f"{base}/review/waiting", headers={"X-Admin-Token": "staff-token"}).json() == {
        "waiting": [],
        "followups": [],
    }


def test_a_key_that_cannot_be_a_header_is_nobodys():
    assert owner("http://127.0.0.1:1", "cl\u00e9") is None
    assert owner("http://127.0.0.1:1", " ") is None
