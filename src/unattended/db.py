"""Database setup and connections."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .config import S, env

SCHEMA = Path(__file__).with_name("schema.sql")
ROLES = ("ua_gateway", "ua_agent", "ua_review")


def dsn(role: str, db: str | None = None) -> str:
    return S.dsn(role, env("UA_ROLE_PASSWORD"), db)


def admin_dsn(db: str | None = None) -> str:
    base = S.pg_admin_dsn
    if db is None:
        return base
    return psycopg.conninfo.make_conninfo(base, dbname=db)


def create(db: str | None = None, drop: bool = False) -> str:
    """Create the database from scratch. Returns its name."""
    name = db or S.db_name
    with psycopg.connect(admin_dsn(), autocommit=True) as c:
        if drop:
            c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        exists = c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone()
        if exists:
            return name
        c.execute(f'CREATE DATABASE "{name}"')
    with psycopg.connect(admin_dsn(name), autocommit=True) as c:
        c.execute(SCHEMA.read_text())
        pw = env("UA_ROLE_PASSWORD")
        if pw:
            for r in ROLES:
                c.execute(
                    psycopg.sql.SQL("ALTER ROLE {} PASSWORD {}").format(
                        psycopg.sql.Identifier(r), psycopg.sql.Literal(pw)
                    )
                )
    return name


def drop(db: str) -> None:
    with psycopg.connect(admin_dsn(), autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')


def pool(role: str, db: str | None = None, size: int = 8) -> ConnectionPool:
    p = ConnectionPool(
        dsn(role, db), min_size=1, max_size=size, kwargs={"row_factory": dict_row, "autocommit": False}, open=False
    )
    p.open(wait=True, timeout=10)
    return p


@contextlib.contextmanager
def tx(p: ConnectionPool, tenant: str) -> Iterator[psycopg.Connection]:
    """One transaction, scoped to one tenant by row-level security."""
    with p.connection() as c:
        with c.transaction():
            c.execute("SELECT set_config('app.tenant', %s, true)", (tenant,))
            yield c


def admin(db: str | None = None) -> psycopg.Connection:
    return psycopg.connect(admin_dsn(db or S.db_name), autocommit=True, row_factory=dict_row, options="-c TimeZone=UTC")
