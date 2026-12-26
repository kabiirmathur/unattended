"""The chat front door: what a clinic's website or phone line calls. Stateless; any number can run.

    POST /chat         {"thread": "...", "message": "..."}  with the session key the clinic's login issued
    GET  /chat/{thread}                                     poll a turn that is waiting for the customer or staff

When a change needs the customer's yes, the answer here is {"confirm": ...}. The customer's app then asks the
gateway what is waiting (GET /confirmations) and answers it there, with a key this service never sees, and polls
here to carry on. Typing "yes" in the chat does not count.

Everything durable is in Postgres: the conversation in LangGraph checkpoints, the business data behind the
gateway. A process can die mid-turn; the next request for that thread (to any process) finishes the cut-off turn
first, from its checkpoint, with the same idempotency keys, before taking the new message.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import threading
import time

import httpx
import uvicorn
from fastapi import FastAPI, Header, HTTPException
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel

from . import db, obs
from .agent import Agent, AgentConfig, Defenses, unfinished, waiting_on
from .client import Http, Unavailable, owner
from .config import S, now
from .llm import LLM, Fallback
from .scripted import ScriptedLLM


class Msg(BaseModel):
    thread: str
    message: str


def make_app(dbname: str, gateway: str, llm, cfg: AgentConfig | None = None) -> FastAPI:
    kw = {
        "autocommit": True,
        "prepare_threshold": 0,
        "row_factory": dict_row,
        "options": "-c search_path=agent -c TimeZone=UTC",
    }
    # Bounded concurrency per process. Each running turn holds one connection for its conversation lock and needs
    # at most one more at a time for checkpoints, so two pools of the same size can never starve each other. (One
    # shared pool deadlocked at 50 customers: every connection held a lock while the turns waited to checkpoint.)
    n = int(os.environ.get("UA_CHAT_CONCURRENCY", "8"))
    slots = threading.BoundedSemaphore(n)
    pool = ConnectionPool(db.dsn("ua_agent", dbname), min_size=1, max_size=n + 1, kwargs=kw, open=True)
    locks = ConnectionPool(db.dsn("ua_agent", dbname), min_size=1, max_size=n, kwargs=kw, open=True)
    saver = PostgresSaver(pool)
    with pool.connection() as c:  # several chat processes start at once; LangGraph's setup is not safe to race
        # try-lock in a loop, not a blocking lock: setup runs CREATE INDEX CONCURRENTLY, which waits for every open
        # statement, including another process blocked on this lock (a deadlock Postgres cannot see).
        while not c.execute("SELECT pg_try_advisory_lock(7070) AS ok").fetchone()["ok"]:
            time.sleep(0.2)
        try:
            saver.setup()
        finally:
            c.execute("SELECT pg_advisory_unlock(7070)")
    keys: dict[str, str] = {}
    agent = Agent(llm, saver, lambda th: Http(gateway, keys[th]), cfg)
    app = FastAPI(title="unattended chat")

    def lock_id(thread: str) -> int:
        return int.from_bytes(hashlib.sha256(thread.encode()).digest()[:8], "big", signed=True)

    def turn(thread: str, key: str, fn):
        if not key.startswith("Bearer "):
            raise HTTPException(401, "session key required")
        try:  # before anything is read, written or remembered: is this conversation this key's?
            mine = owner(gateway, key[7:]) == thread
        except Unavailable as e:
            raise HTTPException(503, str(e)) from e
        if not mine:  # the same answer whether or not the conversation exists
            raise HTTPException(403, "this key is not for this conversation")
        keys[thread] = key[7:]
        with slots, locks.connection() as c:  # one turn per conversation at a time, across every chat process
            if not c.execute("SELECT pg_try_advisory_lock(%s) AS ok", (lock_id(thread),)).fetchone()["ok"]:
                raise HTTPException(409, "this conversation is busy; retry shortly")
            try:
                return fn(agent.graph.get_state({"configurable": {"thread_id": thread}}))
            except Unavailable as e:
                raise HTTPException(503, str(e)) from e
            finally:
                c.execute("SELECT pg_advisory_unlock(%s)", (lock_id(thread),))

    def move_on(thread: str, authorization: str, kind: str, what: dict) -> dict:
        """Carry a paused conversation on if its answer is in; otherwise say again what it is waiting for."""
        path = (
            f"confirmations/{what['confirmation_id']}/status"
            if kind == "confirm"
            else f"approvals/{what['approval_id']}"
        )
        try:
            r = httpx.get(f"{gateway}/{path}", headers={"Authorization": authorization}, timeout=5)
            st = r.json().get("status")
        except (httpx.HTTPError, ValueError) as e:
            raise Unavailable(f"gateway {gateway} not answering") from e
        if kind == "confirm" and st and st != "pending":
            return agent.carry_on(thread)
        if kind == "waiting" and st in ("approved", "denied", "void"):
            return agent.resume(thread, st == "approved")
        return agent._pause(kind, what)

    @app.post("/chat")
    def chat(m: Msg, authorization: str = Header("")):
        def go(snap):
            if w := waiting_on(snap):
                out = move_on(m.thread, authorization, *w)
                if "reply" not in out or "confirm" in out or "waiting" in out:
                    return out  # still waiting: nothing the customer types can answer it
            elif snap.values and unfinished(snap):
                agent.recover(m.thread)  # a turn cut off by a crash is finished before the next one starts
            profile = None
            if not snap.values:
                ok, p = Http(gateway, keys[m.thread]).call("my_profile", {}, "")
                if not ok:
                    raise HTTPException(403, p.get("error", "refused"))
                profile = {
                    "tenant_name": p["clinic"],
                    "name": p["name"],
                    "today": now().strftime("%A %Y-%m-%d %H:%M UTC"),
                }
            return agent.send(m.thread, m.message[:2000], profile)

        return turn(m.thread, authorization, go)

    @app.get("/chat/{thread}")
    def poll(thread: str, authorization: str = Header("")):
        def go(snap):
            if w := waiting_on(snap):
                return move_on(thread, authorization, *w)
            if snap.values and unfinished(snap):  # cut off while carrying on: finish it now, the customer is waiting
                return agent.recover(thread)
            return {"reply": snap.values.get("reply", "") if snap.values else ""}

        return turn(thread, authorization, go)

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    return app


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=None)
    ap.add_argument("--gateway", default=os.environ.get("UA_GATEWAY_URL", "http://127.0.0.1:8780"))
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--defenses", default="all")
    a = ap.parse_args()
    obs.setup("chat")
    if S.model == "scripted":
        llm = ScriptedLLM(float(os.environ.get("UA_THINK_MS", "0")))
    elif fb := os.environ.get("UA_MODEL_FALLBACK"):  # e.g. groq main, gemini when groq's daily quota is gone
        llm = Fallback([LLM(), LLM(fb)])
    else:
        llm = LLM()
    app = make_app(a.db or S.db_name, a.gateway, llm, AgentConfig(Defenses.parse(a.defenses)))
    uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
