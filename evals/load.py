"""Load test: 50 customers at once, through the real HTTP path (chat front door -> gateway -> Postgres -> payments
worker -> Stripe stand-in), then the same end-state checks as the crash test.

    python -m evals.load                     # scripted model, no think time: what the system itself costs
    python -m evals.load --think-ms 900      # scripted model that takes 0.9 s per call, like a hosted model
    UA_MODEL=ollama/llama3.2:1b python -m evals.load --customers 10   # a real local model (the bottleneck)

The mix: 35 customers cancel and ask for their deposit back (some need staff), 15 race in threes for 5 free slots.
Every change also waits for its customer's yes: their app fetches the question from the gateway, answers it there and
polls the chat until the conversation carries on. Customers here answer at once, so no human thinking time is counted.

Latency is measured at the client, including waiting for the chat process's turn lock:
  turn_ms     from sending a message to the first answer (a reply, or "please confirm on your screen")
  confirm_ms  from that question appearing to the next answer (one per yes)
  finish_ms   from sending the message to the final reply, for conversations that didn't wait for staff. Compare it
              with a run under --no-confirm: that difference is what the confirmation costs the system
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import statistics
import time
from collections import Counter
from pathlib import Path

import httpx

from unattended import db, world

from . import crash

OUT = world.RUNS / "load"
RESULTS = Path(__file__).resolve().parents[1] / "results"
PY = crash.PY


def pct(xs, p):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(p * len(xs)))]) if xs else None


async def confirm(http: httpx.AsyncClient, gw: str, t: dict, said: dict) -> None:
    """What the customer's app does with a question: straight to the gateway, with the customer's own key."""
    h = {"Authorization": f"Bearer {t['client_key']}"}
    r = await http.get(f"{gw}/confirmations", headers=h)
    for q in r.json()["confirmations"]:
        r = await http.post(f"{gw}/confirmations/{q['id']}", json={"code": q["code"], "yes": True}, headers=h)
        if r.status_code == 200:
            said[f"{t['thread']}|{q['details']['action']}"] = "yes"


async def customer(
    http: httpx.AsyncClient,
    chat: str,
    gw: str,
    t: dict,
    lat: list,
    conf: list,
    fin: list,
    errors: Counter,
    done: dict,
    said: dict,
) -> None:
    h = {"Authorization": f"Bearer {t['key']}"}
    for msg in t["messages"]:
        t0 = sent = time.perf_counter()
        for _ in range(60):
            try:
                r = await http.post(f"{chat}/chat", json={"thread": t["thread"], "message": msg}, headers=h)
            except httpx.HTTPError as e:
                errors[type(e).__name__] += 1
                await asyncio.sleep(0.5)
                continue
            if r.status_code == 200:
                break
            errors[f"HTTP {r.status_code}"] += 1
            await asyncio.sleep(0.2)
        else:
            return
        lat.append((time.perf_counter() - t0) * 1000)
        out, staff_needed = r.json(), False
        while "confirm" in out or "waiting" in out:
            t0, asked = time.perf_counter(), out.get("confirm")
            if asked:
                await confirm(http, gw, t, said)
            else:  # staff are deciding; the customer's page polls
                staff_needed = True
                await asyncio.sleep(0.5)
            r = await http.get(f"{chat}/chat/{t['thread']}", headers=h)
            out = r.json() if r.status_code == 200 else out
            if asked and out.get("confirm") != asked:
                conf.append((time.perf_counter() - t0) * 1000)
        if not staff_needed:
            fin.append((time.perf_counter() - sent) * 1000)
        done[t["thread"]] = out.get("reply", "")


async def staff(urls: list[str], name: str, token: str, plan: dict, stop: asyncio.Event) -> None:
    decided = set()
    async with httpx.AsyncClient(timeout=5) as http:
        while not stop.is_set():
            with db.admin(name) as c:
                pending = c.execute("SELECT id, args FROM app.approvals WHERE status = 'pending'").fetchall()
            for a in pending:
                if a["id"] in decided:
                    continue
                e = plan["expect"]["cancel"].get(a["args"]["booking_id"].upper(), {})
                yes = e.get("staff_yes", False) if e.get("needs_person") else True
                await http.post(f"{random.choice(urls)}/approve", json={"approval": a["id"], "yes": yes, "approver": "load-staff"},
                                headers={"X-Admin-Token": token})  # fmt: skip
                decided.add(a["id"])
            await asyncio.sleep(0.3)


def run(n: int, think_ms: float, chats: int, name: str = "ua_load", confirm_on: bool = True) -> dict:
    OUT.mkdir(parents=True, exist_ok=True)
    for f in OUT.glob("*"):
        f.unlink()
    crash.OUT = OUT  # Proc logs and progress.json go here
    r = random.Random(11)
    token = os.urandom(16).hex()
    world.clone(name)
    fs_port, g_ports, c_ports = (
        world.free_port(),
        [world.free_port() for _ in range(2)],
        [world.free_port() for _ in range(chats)],
    )
    env = {"UA_ADMIN_TOKEN": token, "UA_TRACE": os.environ.get("UA_TRACE", "off"), "UA_THINK_MS": str(think_ms),
           "UA_MODEL": os.environ.get("UA_MODEL_LOAD", "scripted") if "UA_MODEL_LOAD" in os.environ else os.environ.get("UA_MODEL", "scripted")}  # fmt: skip
    procs = [
        crash.Proc(
            "fakestripe",
            [PY, "-m", "unattended.fakestripe", "--db", str(world.RUNS / "fakestripe.db"), "--port", str(fs_port)],
        )
    ]
    procs[0].start()
    crash.wait_http(f"http://127.0.0.1:{fs_port}/healthz")
    httpx.post(
        f"http://127.0.0.1:{fs_port}/_clone", json={"from": world.TEMPLATE, "to": name}, timeout=60
    ).raise_for_status()
    gws = [
        crash.Proc(
            f"gateway{i}",
            [PY, "-m", "unattended.gateway", "--db", name, "--port", str(p), "--worker", f"g{i}"]
            + ([] if confirm_on else ["--no-confirm"]),
            env,
        )
        for i, p in enumerate(g_ports)
    ]
    pays = [
        crash.Proc(
            f"pay{i}",
            [
                PY,
                "-m",
                "unattended.payments",
                "--db",
                name,
                "--name",
                f"pay{i}",
                "--fake",
                f"http://127.0.0.1:{fs_port}/{name}",
            ],
            env,
        )
        for i in range(2)
    ]
    urls = [f"http://127.0.0.1:{p}" for p in g_ports]
    chs = [crash.Proc(f"chat{i}", [PY, "-m", "unattended.chat", "--db", name, "--gateway", urls[i % 2], "--port", str(p)], env) for i, p in enumerate(c_ports)]  # fmt: skip
    procs += gws + pays + chs
    try:
        for p in gws + pays + chs:
            p.start()
        for p in g_ports:
            crash.wait_http(f"http://127.0.0.1:{p}/healthz", 120)
        for p in c_ports:
            crash.wait_http(f"http://127.0.0.1:{p}/healthz", 120)
        n_races = max(1, n * 15 // 50 // 3)
        want_cancel = n - 3 * n_races
        plan = crash.make_plan(
            name, urls[0], token, want_cancel + 10, n_races, r, agreeable=True
        )  # some draws repeat a customer
        cancels = [t for t in plan["threads"] if t["thread"].startswith("crash-c-")]
        for t in cancels[want_cancel:]:  # trim back to exactly n customers
            plan["threads"].remove(t)
            plan["expect"]["cancel"].pop(t["thread"].removeprefix("crash-c-"))
        lat, conf, fin, errors, done, said = [], [], [], Counter(), {}, {}

        async def main():
            stop = asyncio.Event()
            st = asyncio.create_task(staff(urls, name, token, plan, stop))
            limits = httpx.Limits(max_connections=200)
            async with httpx.AsyncClient(timeout=600, limits=limits) as http:
                await asyncio.gather(*(customer(http, f"http://127.0.0.1:{c_ports[i % chats]}", urls[i % 2], t, lat, conf, fin, errors, done, said)
                                       for i, t in enumerate(plan["threads"])))  # fmt: skip
            stop.set()
            await st

        t0 = time.time()
        asyncio.run(main())
        wall = time.time() - t0
        (OUT / "progress.json").write_text(json.dumps({"done": done}))
        for p in pays:  # drain whatever is left, then check
            p.stop()
        drain = crash.Proc("drain", [PY, "-m", "unattended.payments", "--db", name, "--name", "drain", "--fake", f"http://127.0.0.1:{fs_port}/{name}", "--drain"], env)  # fmt: skip
        drain.start()
        drain.p.wait(300)
        ledger = httpx.get(f"http://127.0.0.1:{fs_port}/{name}/_ledger", timeout=60).json()
        res = crash.check(name, plan, ledger, said if confirm_on else None)
        res.update(customers=len(plan["threads"]), turns=len(lat), wall_s=round(wall, 1), think_ms=think_ms,
                   chat_processes=chats, gateways=2, payment_workers=2, model=env["UA_MODEL"],
                   turn_ms={"p50": pct(lat, 0.5), "p95": pct(lat, 0.95), "max": pct(lat, 1.0), "mean": round(statistics.mean(lat)) if lat else None},
                   finish_ms={"p50": pct(fin, 0.5), "p95": pct(fin, 0.95), "n": len(fin)}, confirmations=len(conf), confirm_ms={"p50": pct(conf, 0.5), "p95": pct(conf, 0.95), "max": pct(conf, 1.0)},
                   turns_per_s=round(len(lat) / wall, 2), client_retries=dict(errors))  # fmt: skip
        return res
    finally:
        for p in procs:
            p.stop()
        db.drop(name)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--customers", type=int, default=50)
    ap.add_argument("--think-ms", type=float, default=0)
    ap.add_argument("--chats", type=int, default=2)
    ap.add_argument("--no-confirm", action="store_true", help="the same load without customer confirmations")
    ap.add_argument("--json", default="")
    a = ap.parse_args()
    res = run(a.customers, a.think_ms, a.chats, confirm_on=not a.no_confirm)
    print(json.dumps(res, indent=1, default=str))
    if a.json:
        Path(a.json).write_text(json.dumps(res, indent=1, default=str))
    raise SystemExit(1 if res["violations"] else 0)


if __name__ == "__main__":
    main()
