"""What staff have to pick up themselves.

Whenever the customer is about to hear "a member of staff will follow up", or the card processor refuses a payment for
good, a row is written here in the same transaction. So the promise and the task are saved together or not at all, and
the staff page (/review) shows it until someone marks it done. One open item per conversation (or payment) and reason:
a model that keeps trying can't fill the page.
"""

from __future__ import annotations

from psycopg.types.json import Jsonb

from . import tools


def need(c, tenant: str, about: str, rule: str, why: str, customer: str = "", thread: str = "", wanted=None) -> None:
    """`about` is the conversation or the payment; `wanted` is what was being attempted, for whoever picks it up."""
    c.execute(
        """INSERT INTO app.followups (id, tenant_id, about, customer_id, thread_id, rule, why, wanted)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (tenant_id, about, rule) WHERE status = 'open' DO NOTHING""",
        (tools._id("F"), tenant, about, customer, thread, rule, why, Jsonb(wanted or {})),
    )
