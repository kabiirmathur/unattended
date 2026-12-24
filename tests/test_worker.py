"""The payments worker: a refund whose idempotency key Stripe has already forgotten is found, not sent twice."""

from __future__ import annotations

from unattended import db, world
from unattended.client import InProcess
from unattended.gateway import Gateway
from unattended.payments import Provider, Worker

from .conftest import needs_pg
from .test_gateway import pick

pytestmark = needs_pg


def test_refund_retried_after_key_expiry_is_looked_up_not_repeated(world_db, stripe):
    world.clone(world_db, stripe)  # this test needs the template's ledger too
    g = Gateway(world_db)
    w = Worker(world_db, Provider(stripe.ns(world_db)), "t")
    try:
        p = pick(world_db)
        b = p["mine"]["id"]
        s = InProcess(g, g.open_session(p["mine"]["tenant_id"], p["mine"]["customer_id"], "t"))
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
