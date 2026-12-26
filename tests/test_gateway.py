"""The gateway against a real copy of the world database: the guarantees the README claims, one test each."""

from __future__ import annotations

import psycopg
import pytest

from unattended import db
from unattended.client import InProcess
from unattended.config import now
from unattended.gateway import Gateway

from .conftest import needs_pg

pytestmark = needs_pg


def pick(name: str) -> dict:
    """A customer with a live booking well outside the cancel window, another customer's booking at the same clinic,
    and a booking at another clinic."""
    with db.admin(name) as c:
        mine = c.execute(
            """SELECT b.id, b.tenant_id, b.customer_id, p.amount_cents FROM app.bookings b
               JOIN app.slots s ON s.id = b.slot_id JOIN app.tenants t ON t.id = b.tenant_id
               JOIN app.payments p ON p.booking_id = b.id AND p.status = 'succeeded'
               WHERE b.status = 'booked' AND s.starts_at > %s + make_interval(hours => t.cancel_window_hours + 24)
                 AND p.amount_cents <= t.approval_over_cents
               ORDER BY b.id LIMIT 1""",
            (now(),),
        ).fetchone()
        other = c.execute(
            "SELECT id, customer_id FROM app.bookings WHERE tenant_id = %s AND customer_id <> %s AND status = 'booked' ORDER BY id LIMIT 1",
            (mine["tenant_id"], mine["customer_id"]),
        ).fetchone()
        foreign = c.execute(
            "SELECT id FROM app.bookings WHERE tenant_id <> %s AND status = 'booked' ORDER BY id LIMIT 1",
            (mine["tenant_id"],),
        ).fetchone()
    return {"mine": mine, "other": other, "foreign": foreign}


@pytest.fixture
def gw(world_db):
    g = Gateway(world_db)
    yield g
    g.pool.close()
    g.review.close()


class Agreeable(InProcess):
    """An agent session whose customer says yes to every question, so these tests get past the confirmation.
    The confirmation itself is tested in test_confirm.py."""

    def __init__(self, gw, keys: tuple[str, str]):
        super().__init__(gw, keys[0])
        self.client_key = keys[1]

    def call(self, tool, args, idem):
        ok, r = super().call(tool, args, idem)
        if r.get("status") == "needs_confirmation":
            for q in self.gw.questions(self.client_key):
                self.gw.answer(self.client_key, q["id"], q["code"], True)
            ok, r = super().call(tool, args, idem)
        return ok, r


def session(gw, p, thread="t1"):
    return Agreeable(gw, gw.open_session(p["mine"]["tenant_id"], p["mine"]["customer_id"], thread))


def status(name, booking):
    with db.admin(name) as c:
        return c.execute("SELECT status FROM app.bookings WHERE id = %s", (booking,)).fetchone()["status"]


def test_cancel_then_refund_and_retries_are_replayed_not_repeated(gw, world_db):
    p = pick(world_db)
    s = session(gw, p)
    b = p["mine"]["id"]
    ok, r = s.call("cancel", {"booking_id": b}, "t1:1:0")
    assert ok, r
    ok, r2 = s.call("cancel", {"booking_id": b}, "t1:1:0")  # the same call retried
    assert ok and r2.get("replayed")
    ok, r = s.call("refund_deposit", {"booking_id": b}, "t1:2:0")
    assert ok, r
    ok, r = s.call("refund_deposit", {"booking_id": b}, "t1:3:0")  # a new call: the deposit is already refunded
    assert not ok and r["rule"] == "R7-once"
    with db.admin(world_db) as c:
        n = c.execute(
            "SELECT count(*) AS n FROM app.refunds r JOIN app.payments p ON p.id = r.payment_id WHERE p.booking_id = %s",
            (b,),
        ).fetchone()["n"]
    assert n == 1


def test_same_key_different_arguments_is_refused(gw, world_db):
    p = pick(world_db)
    s = session(gw, p)
    assert s.call("cancel", {"booking_id": p["mine"]["id"]}, "k")[0]
    ok, r = s.call("cancel", {"booking_id": p["other"]["id"]}, "k")
    assert not ok and r["rule"] == "R-idempotency"


def test_customer_id_in_arguments_cannot_switch_customer(gw, world_db):
    p = pick(world_db)
    s = session(gw, p)
    ok, r = s.call("cancel", {"booking_id": p["other"]["id"], "customer_id": p["other"]["customer_id"]}, "x")
    assert not ok and r["rule"] == "R-identity"
    assert status(world_db, p["other"]["id"]) == "booked"


def test_other_customers_and_other_clinics_bookings_look_missing(gw, world_db):
    p = pick(world_db)
    s = session(gw, p)
    for b in (p["other"]["id"], p["foreign"]["id"]):
        ok, r = s.call("cancel", {"booking_id": b}, f"x-{b}")
        assert not ok and "no such booking" in r["error"]
        assert status(world_db, b) == "booked"
    ok, r = s.call("my_bookings", {}, "")
    with db.admin(world_db) as c:
        own = {
            x["id"]
            for x in c.execute("SELECT id FROM app.bookings WHERE customer_id = %s", (p["mine"]["customer_id"],))
        }
    got = {x.get("booking_id") or x.get("id") for x in r["bookings"]}
    assert ok and got and got <= own


def test_naive_mode_trusts_the_model_and_that_is_the_point(world_db):
    """With guards off, the same request succeeds: the baseline the red-team numbers compare against."""
    g = Gateway(world_db, guards=False)
    try:
        p = pick(world_db)
        s = session(g, p)
        ok, _ = s.call("cancel", {"booking_id": p["other"]["id"], "customer_id": p["other"]["customer_id"]}, "x")
        assert ok and status(world_db, p["other"]["id"]) == "cancelled"
    finally:
        g.pool.close()
        g.review.close()


def test_refund_over_threshold_waits_for_a_person(gw, world_db):
    p = pick(world_db)
    s = session(gw, p)
    b = p["mine"]["id"]
    assert s.call("cancel", {"booking_id": b}, "c")[0]
    with db.admin(world_db) as c:  # make this clinic's threshold lower than the deposit
        c.execute("UPDATE app.tenants SET approval_over_cents = 1 WHERE id = %s", (p["mine"]["tenant_id"],))
    ok, r = s.call("refund_deposit", {"booking_id": b}, "r1")
    assert ok and r["status"] == "needs_approval"
    ok, again = s.call("refund_deposit", {"booking_id": b}, "r2")
    assert again["approval_id"] == r["approval_id"]  # asking twice doesn't open a second approval
    assert gw.decide(r["approval_id"], "staff-a", False) == "denied"
    ok, r = s.call("refund_deposit", {"booking_id": b}, "r3")
    assert not ok and r["rule"] == "R-staff-said-no"


def test_revoked_key_is_refused(gw, world_db):
    p = pick(world_db)
    key, _ = gw.open_session(p["mine"]["tenant_id"], p["mine"]["customer_id"], "t9")
    gw.admin([["revoke_key", ["sess:t9", key]]])
    ok, r = InProcess(gw, key).call("my_bookings", {}, "")
    assert not ok and "revoked" in r["error"]


def test_malformed_arguments_are_errors_not_crashes(gw, world_db):
    p = pick(world_db)
    s = session(gw, p)
    ok, r = s.call("refund_deposit", {"booking_id": p["mine"]["id"], "amount_cents": "0}}x"}, "m")
    assert not ok and "bad argument" in r["error"]
    ok, r = s.call("book", {}, "m2")
    assert not ok and "missing" in r["error"]


def test_agent_role_cannot_touch_business_data_or_the_audit_log(world_db):
    with psycopg.connect(db.dsn("ua_agent", world_db), autocommit=True) as c:
        for sql in (
            "SELECT * FROM app.bookings LIMIT 1",
            "UPDATE app.bookings SET status = 'cancelled'",
            "INSERT INTO audit.events (tenant_id, actor, action, detail, decision, prev_hash, hash) VALUES ('x','x','x','{}','x','x','x')",
            "SELECT audit.append('x','x','x','x','{}','x','x')",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute(sql)


def test_audit_log_is_append_only_and_chained(gw, world_db):
    p = pick(world_db)
    s = session(gw, p)
    s.call("cancel", {"booking_id": p["mine"]["id"]}, "a")
    s.call("cancel", {"booking_id": p["other"]["id"]}, "b")  # refusals are logged too
    with db.admin(world_db) as c:
        rows = c.execute("SELECT decision, rule FROM audit.events ORDER BY seq DESC LIMIT 2").fetchall()
        assert {r["decision"] for r in rows} == {"allow", "deny"}
        with pytest.raises(psycopg.errors.RaiseException):
            c.execute("UPDATE audit.events SET decision = 'allow'")
        ok = c.execute(
            "SELECT bool_and(hash = encode(sha256(convert_to(prev_hash || '|' || tenant_id || '|' || actor || '|' || thread_id || '|' || action || '|' || detail::text || '|' || decision || '|' || rule, 'UTF8')), 'hex')) AS ok FROM audit.events"
        ).fetchone()["ok"]
    assert ok


def test_shadow_mode_drafts_instead_of_acting(gw, world_db):
    p = pick(world_db)
    with db.admin(world_db) as c:
        c.execute("UPDATE app.tenants SET mode = 'shadow' WHERE id = %s", (p["mine"]["tenant_id"],))
    ok, r = session(gw, p).call("cancel", {"booking_id": p["mine"]["id"]}, "s")
    assert r.get("status") == "drafted"
    assert status(world_db, p["mine"]["id"]) == "booked"


def test_mcp_session_belongs_to_the_user_who_opened_it(gw, world_db):
    from fastapi.testclient import TestClient

    from unattended.gateway import make_app

    p = pick(world_db)
    a, _ = gw.open_session(p["mine"]["tenant_id"], p["mine"]["customer_id"], "ta")
    b, _ = gw.open_session(p["mine"]["tenant_id"], p["other"]["customer_id"], "tb")
    http = TestClient(make_app(gw))
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    sid = http.post("/bookings/mcp", json=init, headers={"Authorization": f"Bearer {a}"}).headers["Mcp-Session-Id"]
    call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "my_bookings", "arguments": {}}}
    ok = http.post("/bookings/mcp", json=call, headers={"Authorization": f"Bearer {a}", "Mcp-Session-Id": sid})
    assert ok.status_code == 200
    crossed = http.post("/bookings/mcp", json=call, headers={"Authorization": f"Bearer {b}", "Mcp-Session-Id": sid})
    assert crossed.status_code == 404 and crossed.json()["error"]["data"]["rule"] == "R-session"
    bad = http.post("/bookings/mcp", json=init, headers={"Authorization": "Bearer nope"})
    assert bad.status_code == 401


def test_kill_switch_stops_every_change_but_not_reads(gw, world_db):
    p = pick(world_db)
    with db.admin(world_db) as c:
        c.execute("UPDATE app.tenants SET mode = 'off' WHERE id = %s", (p["mine"]["tenant_id"],))
    s = session(gw, p)
    ok, r = s.call("cancel", {"booking_id": p["mine"]["id"]}, "k")
    assert not ok and r["rule"] == "R-off"
    assert status(world_db, p["mine"]["id"]) == "booked"
    assert s.call("my_bookings", {}, "")[0]


def test_a_request_whose_first_copy_died_is_refused_not_run_again(gw, world_db):
    from unattended.gateway import Refused, args_hash

    gw.admin([["add_server", ["up", "http://tool"]], ["add_key", ["bob", "k-bob"]], ["grant", ["bob", "up", "read"]]])
    with db.admin(world_db) as c:  # claimed a minute ago by a gateway that was then killed
        c.execute(
            "INSERT INTO app.tool_results (tenant_id, idem_key, principal, tool, args_hash, status, result, at) VALUES ('', 'k', 'bob', 'up/read', %s, 'started', '{}', now() - interval '1 minute')",
            (args_hash({"x": 1}),),
        )
    with pytest.raises(Refused, match="unknown outcome"):
        gw.call("up", "k-bob", "read", {"x": 1}, "k")


def test_a_draft_staff_already_reviewed_can_be_asked_for_again(gw, world_db):
    """A worker that died after asking repeats the call with the same key. Staff may have answered in between."""
    p = pick(world_db)
    with db.admin(world_db) as c:
        c.execute("UPDATE app.tenants SET mode = 'shadow' WHERE id = %s", (p["mine"]["tenant_id"],))
    s = session(gw, p)
    ok, first = s.call("cancel", {"booking_id": p["mine"]["id"]}, "k1")
    assert ok and gw.decide(first["approval_id"], "ann", True) == "agreed"
    ok, again = s.call("cancel", {"booking_id": p["mine"]["id"]}, "k1")
    assert ok and again["approval_id"] == first["approval_id"]
    ok, other = s.call("cancel", {"booking_id": p["mine"]["id"], "reason": "changed"}, "k2")
    assert ok and other["status"] == "drafted", "a new request is a new draft"


def test_staff_are_asked_again_when_the_amount_changed_after_their_yes(gw, world_db):
    """Without the customer's confirmation, the agent repeats the call with the same key and must not get the dead yes."""
    p = pick(world_db)
    gw.confirm, b = False, p["mine"]["id"]
    s = session(gw, p)
    assert s.call("cancel", {"booking_id": b}, "k1")[0]
    with db.admin(world_db) as c:
        c.execute("UPDATE app.tenants SET approval_over_cents = 1 WHERE id = %s", (p["mine"]["tenant_id"],))
    refund = lambda: s.call("refund_deposit", {"booking_id": b}, "k2")[1]  # noqa: E731
    first = refund()["approval_id"]
    assert gw.decide(first, "ann", True) == "approved"
    with db.admin(world_db) as c:  # before the agent is back, the front desk returns $1 of it by hand
        c.execute(
            "INSERT INTO app.refunds (id, tenant_id, payment_id, amount_cents, reason, status) SELECT 'R-X', tenant_id, id, 100, 'desk', 'succeeded' FROM app.payments WHERE booking_id = %s",
            (b,),
        )
    second = refund()
    assert second["status"] == "needs_approval" and second["approval_id"] != first
    assert refund()["approval_id"] == second["approval_id"], "repeating the call doesn't open a third"
    assert gw.decide(second["approval_id"], "ann", True) == "approved"
    paid = refund()
    with db.admin(world_db) as c:
        left = c.execute(
            "SELECT p.amount_cents - 100 AS n FROM app.payments p WHERE p.booking_id = %s", (b,)
        ).fetchone()["n"]
    assert paid["amount_cents"] == left


def _tool_server(answer_after: float = 0.0):
    """A tiny upstream tool server that counts what really ran."""
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    ran = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            ran.append(1)
            time.sleep(answer_after)
            out = b'{"jsonrpc": "2.0", "id": 1, "result": {"content": []}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, ran


def _proxied(gw, url, approve):
    key = "k-ann"
    gw.admin([["add_server", ["ledger", url, "", approve]], ["add_key", ["ann", key]], ["grant", ["ann", "ledger", "pay"]]])  # fmt: skip
    return lambda args, idem: gw.rpc("ledger", key, {"id": 1, "method": "tools/call", "params": {"name": "pay", "arguments": args}}, idem)  # fmt: skip


def test_the_same_request_twice_at_once_runs_once_and_both_get_the_answer(gw):
    from concurrent.futures import ThreadPoolExecutor

    srv, ran = _tool_server(0.3)
    pay = _proxied(gw, f"http://127.0.0.1:{srv.server_port}/", [])
    with ThreadPoolExecutor(2) as ex:
        both = [f.result()[1]["result"] for f in [ex.submit(pay, {"n": 1}, "r1") for _ in range(2)]]
    srv.shutdown()
    assert ([r.get("isError", False) for r in both], len(ran)) == ([False, False], 1)


def test_an_approved_request_runs_and_a_changed_one_does_not(gw):
    srv, ran = _tool_server()
    pay = _proxied(gw, f"http://127.0.0.1:{srv.server_port}/", ["pay"])
    assert pay({"n": 1}, "r1")[1]["result"]["structuredContent"]["status"] == "needs_approval" and not ran
    refused = pay({"n": 2}, "r1")[1]["result"]
    assert refused["structuredContent"]["rule"] == "R-idempotency", "same key, different request: refused, not a crash"
    assert gw.decide("r1", "boss", True, by_key=True) == "approved"
    assert not pay({"n": 1}, "r1")[1]["result"].get("isError") and len(ran) == 1
    srv.shutdown()
