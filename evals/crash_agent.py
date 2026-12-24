"""An agent worker for the crash test. It is killed at random and started again, many times.

It works through every conversation in the plan, picking up each one from its last checkpoint: a turn that was
cut off half way is finished (recover), a turn waiting for the customer or staff is resumed once they answer, and the next
customer message is sent only when the previous turn is complete.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import signal
import threading
import time
from pathlib import Path

import httpx

from unattended import obs
from unattended.agent import Agent, AgentConfig, unfinished, waiting_on
from unattended.client import Http
from unattended.runtime import checkpointer
from unattended.scripted import ScriptedLLM


def step(agent, http, gws, keys, t, done) -> bool:
    th = t["thread"]
    cfg = {"configurable": {"thread_id": th}}
    snap = agent.graph.get_state(cfg)
    consumed = snap.values.get("turn", 0) if snap.values else 0
    if w := waiting_on(snap):
        kind, what = w
        path = (
            f"confirmations/{what['confirmation_id']}/status"
            if kind == "confirm"
            else f"approvals/{what['approval_id']}"
        )
        try:
            st = (
                http.get(f"{random.choice(gws)}/{path}", headers={"Authorization": f"Bearer {keys[th]}"})
                .json()
                .get("status")
            )
        except (httpx.HTTPError, ValueError):
            return False
        if kind == "confirm" and st and st != "pending":
            agent.carry_on(th)
            return True
        if kind == "waiting" and st in ("approved", "denied"):
            agent.resume(th, st == "approved")
            return True
        return False
    if unfinished(snap):
        print(f"RECOVER {th} at {list(snap.next) or [t.name for t in snap.tasks]}", flush=True)
        agent.recover(th)
        return True
    elif consumed < len(t["messages"]):
        agent.send(th, t["messages"][consumed], t["profile"])
        return True
    else:
        done[th] = snap.values.get("reply", "")

    return False


def crashy(saver):
    """Fault injection: sometimes die in the two narrow windows behind the bugs in docs/incident-review.md. In both,
    LangGraph has saved something that looks like progress, and the step it points to never ran:
      * a new message and its start step are saved, so `next` is empty, but the first real step isn't scheduled yet
      * "the confirm (or approval) step is next" is saved, but not the pause that says what it is waiting for"""
    start_rate = float(os.environ.get("UA_CRASH_AFTER_INPUT", "0"))
    pause_rate = float(os.environ.get("UA_CRASH_BEFORE_PAUSE", "0"))
    base = type(saver)
    start_saved = threading.Event()  # LangGraph saves the start step and the next checkpoint in parallel

    def die(where: str):
        print(f"CRASH {where}", flush=True)
        os.kill(os.getpid(), signal.SIGKILL)

    class Crashy(base):
        first = None  # the checkpoint that would schedule this turn's first real step

        def put(self, config, checkpoint, metadata, new_versions):
            if metadata.get("source") == "input":
                Crashy.first = metadata["step"] + 1
                start_saved.clear()
            elif metadata.get("step") == Crashy.first and random.random() < start_rate and start_saved.wait(5):
                die("after input")
            return super().put(config, checkpoint, metadata, new_versions)

        def put_writes(self, config, writes, task_id, task_path=""):
            if any(w[0] == "__interrupt__" for w in writes) and random.random() < pause_rate:
                die("before pause")
            super().put_writes(config, writes, task_id, task_path)
            if "__start__" in task_path:
                start_saved.set()

    saver.__class__ = Crashy
    return saver


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--plan", required=True)
    ap.add_argument("--gateways", required=True, help="comma-separated base URLs")
    a = ap.parse_args()
    obs.setup("crash-agent")
    plan = json.loads(Path(a.plan).read_text())
    gws = a.gateways.split(",")
    keys = {t["thread"]: t["key"] for t in plan["threads"]}
    clients: dict = {}

    def client_for(th: str) -> Http:
        g = random.choice(gws)  # like a load balancer: any gateway worker may get any call
        return clients.setdefault((g, th), Http(g, keys[th], timeout=3))

    agent = Agent(ScriptedLLM(think_ms=15), crashy(checkpointer(a.db)), client_for, AgentConfig())
    http = httpx.Client(timeout=3)
    out = Path(a.plan).with_name("progress.json")
    print("READY", flush=True)  # importing takes a second or more; a kill before this point tests nothing
    random.shuffle(plan["threads"])  # a worker lives a second or two: always starting at the top would starve the rest
    done: dict = {}  # finished in this worker's lifetime; the next worker works it out again from the checkpoints
    while True:
        moved = False
        for t in [t for t in plan["threads"] if t["thread"] not in done]:
            try:
                moved |= step(agent, http, gws, keys, t, done)
            except Exception as e:  # a gateway that is down right now: the step is retried from its checkpoint
                print(f"{t['thread']}: {type(e).__name__}: {str(e)[:120]}", flush=True)
                time.sleep(0.05)
        tmp = out.with_suffix(".tmp")
        tmp.write_text(json.dumps({"pid": os.getpid(), "done": done}))
        os.replace(tmp, out)
        if len(done) == len(plan["threads"]):
            obs.flush()
            return
        if not moved:
            time.sleep(0.1)


if __name__ == "__main__":
    main()
