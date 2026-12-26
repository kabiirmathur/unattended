"""The payments worker: a deposit or refund whose idempotency key Stripe has already forgotten is found, not sent twice."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

from unattended import db, world
from unattended.gateway import Gateway
from unattended.payments import Provider, Worker

from .conftest import needs_pg
from .test_gateway import pick, session

pytestmark = needs_pg


def test_refund_retried_after_key_expiry_is_looked_up_not_repeated(world_db, stripe):
    world.clone(world_db, stripe)  # this test needs the template's ledger too
    g = Gateway(world_db)
    w = Worker(world_db, Provider(stripe.ns(world_db)), "t")
    try:
        p = pick(world_db)
        b = p["mine"]["id"]
        s = session(g, p, "t")
        assert s.call("cancel", {"booking_id": b}, "c")[0]
        assert s.call("refund_deposit", {"booking_id": b}, "r")[0]
        assert w.step()  # sent to the processor
        with db.admin(world_db) as c:  # ...but say the answer was lost and the row was retried a day later
            c.execute(
                "UPDATE app.outbox SET status = 'pending', created_at = now() - interval '25 hours', locked_until = NULL WHERE kind = 'refund'"
            )
        stripe.fault(clock_skew_s=25 * 3600)  # the processor has forgotten the idempotency key by now
        assert w.step()
        with db.admin(world_db) as c:
            pi = c.execute("SELECT provider_id FROM app.payments WHERE booking_id = %s", (b,)).fetchone()["provider_id"]
            assert c.execute("SELECT status FROM app.outbox WHERE kind = 'refund'").fetchone()["status"] == "done"
        assert len(w.p.refunds_for(pi)) == 1
    finally:
        stripe.fault(clock_skew_s=0)
        g.pool.close()
        g.review.close()
        w.pool.close()


def test_deposit_retried_after_key_expiry_is_looked_up_not_charged_again(world_db, stripe):
    world.clone(world_db, stripe)
    g = Gateway(world_db)
    w = Worker(world_db, Provider(stripe.ns(world_db)), "t")
    try:
        p = pick(world_db)
        with db.admin(world_db) as c:
            slot = c.execute(
                """SELECT s.id FROM app.slots s WHERE s.tenant_id = %s AND s.starts_at > '2027-01-10'
                   AND NOT EXISTS (SELECT 1 FROM app.bookings b WHERE b.slot_id = s.id) ORDER BY s.id LIMIT 1""",
                (p["mine"]["tenant_id"],),
            ).fetchone()["id"]
        assert session(g, p, "t").call("book", {"slot_id": slot}, "b")[0]
        before = len(stripe.ledger(world_db)["payment_intents"])
        assert w.step()  # charged
        assert len(stripe.ledger(world_db)["payment_intents"]) == before + 1
        with db.admin(world_db) as c:  # ...but the answer was lost, and the row was retried a day later
            ref = c.execute(
                """UPDATE app.outbox SET status = 'pending', created_at = now() - interval '25 hours', locked_until = NULL
                   WHERE id = (SELECT max(id) FROM app.outbox WHERE kind = 'charge') RETURNING ref_id"""
            ).fetchone()["ref_id"]
        stripe.fault(clock_skew_s=25 * 3600)
        assert w.step()
        charges = [pi for pi in stripe.ledger(world_db)["payment_intents"].values() if pi["metadata"]["ref"] == ref]
        assert len(charges) == 1, f"the customer was charged {len(charges)} times"
    finally:
        stripe.fault(clock_skew_s=0)
        g.pool.close()
        g.review.close()
        w.pool.close()


def test_a_declined_card_fails_that_deposit_and_the_worker_carries_on(world_db, stripe):
    w = Worker(world_db, Provider(stripe.ns(world_db)), "t")
    try:
        with db.admin(world_db) as c:  # two seeded deposits, put back in the queue as if never sent
            c.execute(
                """UPDATE app.outbox SET status = 'pending', locked_until = NULL, created_at = now()
                   WHERE id IN (SELECT id FROM app.outbox WHERE kind = 'charge' ORDER BY id LIMIT 2)"""
            )
        stripe.fault(decline=1)
        assert w.step() and w.step()
        with db.admin(world_db) as c:
            rows = c.execute(
                """SELECT o.status, o.last_error, p.status AS payment FROM app.outbox o JOIN app.payments p ON p.id = o.ref_id
                   WHERE o.kind = 'charge' ORDER BY o.id LIMIT 2"""
            ).fetchall()
        assert (rows[0]["status"], rows[0]["payment"]) == ("dead", "failed")
        assert "card_declined" in rows[0]["last_error"]
        assert (rows[1]["status"], rows[1]["payment"]) == ("done", "succeeded")
    finally:
        stripe.fault(decline=0)
        w.pool.close()


def test_the_lookup_reads_every_page(world_db, stripe):
    world.clone(world_db, stripe)
    w = Worker(world_db, Provider(stripe.ns(world_db)), "t")
    try:
        ledger = stripe.ledger(world_db)["payment_intents"]
        assert len(ledger) > 200  # Stripe lists at most 100 at a time
        since = datetime.now(UTC) - timedelta(days=30)
        found = [w.p.find_charge(ledger[pid]["metadata"]["ref"], since) for pid in list(ledger)[::60]]
        assert found == list(ledger)[::60]
        assert w.p.find_charge("P-never-charged", since) is None
    finally:
        w.pool.close()


def test_setting_up_again_a_day_later_does_not_double_the_ledger(stripe):
    name = f"ua_test_{os.getpid()}_tpl"
    try:
        world.build_template(stripe, name=name)
        once = len(stripe.ledger(name)["payment_intents"])
        stripe.fault(clock_skew_s=25 * 3600)
        world.build_template(stripe, name=name)
        assert len(stripe.ledger(name)["payment_intents"]) == once > 200
    finally:
        stripe.fault(clock_skew_s=0)
        stripe.clone("", name)
        db.drop(name)
