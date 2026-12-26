"""Fresh worlds on demand: a seeded template database, cloned per test run, with its own card-processor ledger.

Cloning a small Postgres database from a template takes a fraction of a second, so every eval trial starts from
exactly the same state, as tau-bench resets its database per task.
"""

from __future__ import annotations

import contextlib
import json
import socket
import threading
import time
from pathlib import Path

import httpx
import psycopg
import uvicorn

from . import db, seed
from .config import ROOT
from .payments import Provider, Worker

TEMPLATE = "ua_template"
RUNS = ROOT / "runs"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeStripe:
    """The local Stripe stand-in, served from a thread of this process."""

    def __init__(self, path: Path | None = None, port: int = 0):
        from .fakestripe import make_app

        RUNS.mkdir(exist_ok=True)
        self.port = port or free_port()
        self.path = path or RUNS / "fakestripe.db"
        self.server = uvicorn.Server(
            uvicorn.Config(make_app(str(self.path)), host="127.0.0.1", port=self.port, log_level="warning")
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        for _ in range(200):
            try:
                httpx.get(f"{self.base}/healthz", timeout=1)
                break
            except httpx.HTTPError:
                time.sleep(0.02)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def ns(self, name: str) -> str:
        return f"{self.base}/{name}"

    def clone(self, src: str, dst: str) -> None:
        httpx.post(f"{self.base}/_clone", json={"from": src, "to": dst}, timeout=30).raise_for_status()

    def ledger(self, ns: str) -> dict:
        return httpx.get(f"{self.base}/{ns}/_ledger", timeout=30).json()

    def fault(self, **kw) -> None:
        httpx.post(f"{self.base}/_fault", json=kw, timeout=5).raise_for_status()

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5)


def build_template(stripe: FakeStripe, seed_n: int = 7, name: str = TEMPLATE) -> None:
    """Schema, seeded world, and every seeded deposit charged through the real payments code."""
    db.create(name, drop=True)
    # An empty ledger too. Setting up again a day later, the old idempotency keys are forgotten: every deposit would double.
    stripe.clone("", name)
    with db.admin(name) as c:
        seed.load(c, seed.build(seed_n))
    w = Worker(name, Provider(stripe.ns(name)), "seed")
    w.run(until_empty=True, idle_s=0.01)
    w.pool.close()
    with db.admin(name) as c:
        bad = c.execute("SELECT count(*) AS n FROM app.payments WHERE status <> 'succeeded'").fetchone()["n"]
        assert bad == 0, f"{bad} seeded deposits did not settle"


def clone(name: str, stripe: FakeStripe | None = None) -> str:
    """A new database copied from the template (and a copy of its ledger). Returns its name."""
    for attempt in range(20):
        try:
            with psycopg.connect(db.admin_dsn(), autocommit=True) as c:
                c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
                c.execute(f'CREATE DATABASE "{name}" TEMPLATE {TEMPLATE}')
            break
        except psycopg.errors.ObjectInUse:  # another clone is reading the template right now
            time.sleep(0.05 * (attempt + 1))
    else:
        raise RuntimeError("template stayed busy")
    if stripe:
        stripe.clone(TEMPLATE, name)
        with db.admin(name) as c:
            row = c.execute("SELECT provider_id FROM app.payments WHERE provider_id IS NOT NULL LIMIT 1").fetchone()
        if row and row["provider_id"] not in json.dumps(stripe.ledger(name)):
            db.drop(name)
            raise RuntimeError(
                f"{TEMPLATE} was built by another checkout, so it doesn't match this one's card ledger: run `unattended setup`"
            )
    return name


@contextlib.contextmanager
def fresh(name: str, stripe: FakeStripe | None = None, keep: bool = False):
    clone(name, stripe)
    try:
        yield name
    finally:
        if not keep:
            db.drop(name)
