"""Shared fixtures. Tests that need Postgres skip cleanly when it isn't there (unit tests still run)."""

from __future__ import annotations

import os

import psycopg
import pytest

from unattended import db, world

os.environ.setdefault("UA_TRACE", "off")


def _pg_ok() -> bool:
    try:
        with psycopg.connect(db.admin_dsn(), connect_timeout=2):
            return True
    except psycopg.Error:
        return False


PG = _pg_ok()
needs_pg = pytest.mark.skipif(not PG, reason="needs Postgres (see README: make setup)")


@pytest.fixture(scope="session")
def stripe():
    s = world.FakeStripe()
    yield s
    s.stop()


@pytest.fixture(scope="session")
def template(stripe):
    if not PG:
        pytest.skip("needs Postgres")
    with db.admin("postgres") as c:
        have = c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (world.TEMPLATE,)).fetchone()
    if not have:
        world.build_template(stripe)
    return world.TEMPLATE


@pytest.fixture
def world_db(template, request):
    name = (
        f"ua_test_{os.getpid()}_{request.node.name[:20].lower()}".replace("[", "_").replace("]", "_").replace("-", "_")
    )
    world.clone(name)
    yield name
    db.drop(name)
