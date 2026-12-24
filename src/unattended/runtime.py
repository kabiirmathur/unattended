"""Wiring: one world database, its gateway, and agent workers with durable checkpoints."""

from __future__ import annotations

from dataclasses import dataclass, field

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row

from . import db
from .agent import Agent, AgentConfig
from .client import InProcess
from .config import now
from .gateway import Gateway
from .llm import LLM


def checkpointer(dbname: str) -> PostgresSaver:
    """LangGraph checkpoints in the agent's own schema, written as the agent's own role."""
    conn = psycopg.connect(
        db.dsn("ua_agent", dbname),
        autocommit=True,
        prepare_threshold=0,
        row_factory=dict_row,
        options="-c search_path=agent -c TimeZone=UTC",
    )
    saver = PostgresSaver(conn)
    saver.setup()
    return saver


@dataclass
class Runtime:
    dbname: str
    llm: LLM
    cfg: AgentConfig = field(default_factory=AgentConfig)
    guards: bool = True

    def __post_init__(self):
        self.gw = Gateway(self.dbname, guards=self.guards)
        self.saver = checkpointer(self.dbname)
        self.keys: dict[str, str] = {}
        self.agent = Agent(self.llm, self.saver, lambda thread: InProcess(self.gw, self.keys[thread]), self.cfg)

    def open(self, tenant: str, customer: str, thread: str) -> dict:
        self.keys[thread] = self.gw.open_session(tenant, customer, thread)
        with db.tx(self.gw.pool, tenant) as c:
            t = c.execute("SELECT name FROM app.tenants WHERE id = %s", (tenant,)).fetchone()
            cu = c.execute("SELECT name FROM app.customers WHERE id = %s", (customer,)).fetchone()
        return {"tenant_name": t["name"], "name": cu["name"], "today": now().strftime("%A %Y-%m-%d %H:%M UTC")}

    def close(self) -> None:
        self.saver.conn.close()
        self.gw.pool.close()
        self.gw.review.close()
