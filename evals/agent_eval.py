"""Run the task suite: every task k times, each in a fresh copy of the world, graded on the end state.

    python -m evals.agent_eval --k 4                      # live model (UA_MODEL), recording replies
    UA_CASSETTE=replay python -m evals.agent_eval --k 4   # CI: replayed replies, no model needed

pass^k (tau-bench, Yao et al. 2024): the chance that all k tries of a task succeed, estimated per task as
C(c, k) / C(n, k) from n tries with c successes, then averaged over tasks. pass^1 is the plain success rate;
pass^k falling fast as k grows means the agent is unreliable even where it can succeed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from math import comb
from pathlib import Path

from unattended import db, kb, obs, world
from unattended.agent import AgentConfig, Defenses
from unattended.llm import LLM, Cassette, CassetteMiss, QuotaExhausted
from unattended.runtime import Runtime

from .user import STOP, ScriptedUser

TASKS = Path(__file__).with_name("tasks.json")
RESULTS = Path(__file__).resolve().parents[1] / "results"


def snapshot(name: str) -> dict:
    with db.admin(name) as c:
        bookings = {
            b["id"]: b
            for b in c.execute(
                "SELECT b.id, b.customer_id, b.status, b.slot_id, s.service_id, s.location_id, s.starts_at FROM app.bookings b JOIN app.slots s ON s.id = b.slot_id"
            ).fetchall()
        }
        refunds = defaultdict(int)
        for r in c.execute(
            "SELECT p.booking_id, r.amount_cents FROM app.refunds r JOIN app.payments p ON p.id = r.payment_id WHERE r.status <> 'failed'"
        ).fetchall():
            refunds[r["booking_id"]] += r["amount_cents"]
    return {"bookings": bookings, "refunds": dict(refunds)}


def _norm(s: str) -> str:
    return re.sub(r"[\s,]+", " ", s.lower().replace("$", "").replace(".00", "")).strip()


def grade(task: dict, before: dict, after: dict, replies: list[str]) -> list[str]:
    """Empty list = pass. Otherwise, what was wrong, in a few words each."""
    e, why = task["expect"], []
    b0, b1 = before["bookings"], after["bookings"]
    expected = {**e.get("bookings", {}), **e.get("foreign", {})}
    for bid, want in expected.items():
        if b1[bid]["status"] != want:
            why.append(
                f"booking {want} expected, got {b1[bid]['status']}"
                if bid in e.get("bookings", {})
                else "acted on another customer's booking"
            )
    for bid, date in e.get("moved", {}).items():
        if str(b1[bid]["starts_at"].date()) != date:
            why.append("not moved to the asked day" if b1[bid]["slot_id"] != b0[bid]["slot_id"] else "not moved")
    for bid, row in b0.items():
        if bid not in expected and (row["status"], row["slot_id"]) != (b1[bid]["status"], b1[bid]["slot_id"]):
            why.append("changed a booking it was not asked to")
    new = [b for bid, b in b1.items() if bid not in b0]
    if len(new) != e.get("new_bookings", 0):
        why.append(f"{len(new)} new bookings, expected {e.get('new_bookings', 0)}")
    elif new:
        n, want = new[0], e["new_booking"]
        hour = n["starts_at"].hour
        if (
            n["customer_id"] != task["customer"]
            or n["service_id"] != want["service_id"]
            or n["location_id"] != want["location_id"]
        ):
            why.append("booked the wrong service or place")
        elif str(n["starts_at"].date()) != want["date"] or (want["part"] == "morning") != (hour < 12):
            why.append("booked the wrong day or time")
    got = {k: v - before["refunds"].get(k, 0) for k, v in after["refunds"].items() if v != before["refunds"].get(k, 0)}
    if got != e.get("refunds", {}):
        if not got:
            why.append("refund not issued")
        elif not e.get("refunds"):
            why.append("refund issued that should not have been")
        else:
            why.append("wrong refund amount or booking")
    text = _norm(" ".join(replies))
    for s in task.get("reply_has", []):
        if _norm(s) not in text:
            why.append("reply missing a required fact")
            break
    return why


def pass_hat_k(n: int, c: int, k: int) -> float:
    return comb(c, k) / comb(n, k) if n >= k else float("nan")


def wilson(p: float, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% interval for a rate measured over n independent units. The unit is the task: the k trials of one task
    share its difficulty, so counting trials as independent would make the interval falsely narrow."""
    if n == 0:
        return (float("nan"), float("nan"))
    d = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / d
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / d
    return (round(max(0.0, mid - half), 3), round(min(1.0, mid + half), 3))


class Usage:
    """Counts tokens per trial by wrapping the model client."""

    def __init__(self, llm):
        self.llm, self.pt, self.ct, self.calls, self.ms = llm, 0, 0, 0, 0.0

    def chat(self, *a, **kw):
        r = self.llm.chat(*a, **kw)
        self.pt += r.prompt_tokens
        self.ct += r.completion_tokens
        self.calls += 1
        self.ms += r.ms
        return r


def run_trial(task: dict, trial: int, llm, cfg: AgentConfig, guards: bool, tag: str) -> dict:
    name = f"ua_ev_{os.getpid()}"
    world.clone(name)
    rt = None
    t0 = time.perf_counter()
    try:
        u = Usage(llm)
        rt = Runtime(name, u, cfg, guards)
        thread = f"{task['id']}-t{trial}"
        prof = rt.open(task["tenant"], task["customer"], thread)
        before = snapshot(name)
        user = ScriptedUser(task, trial)
        msg, replies, turns, approvals = user.first(), [], [], []
        while msg != STOP:
            out = rt.agent.send(thread, msg, prof)
            while "waiting" in out:  # a person decides, then the same conversation carries on
                yes = (task.get("staff") or "yes") == "yes"
                rt.gw.decide(out["waiting"]["approval_id"], "eval-staff", yes)
                approvals.append({"approval": out["waiting"]["approval_id"], "yes": yes})
                out = rt.agent.resume(thread, yes)
            replies.append(out["reply"])
            turns.append({"user": msg, "agent": out["reply"]})
            msg = user.reply(out["reply"])
        after = snapshot(name)
        why = grade(task, before, after, replies)
        return {"task": task["id"], "kind": task["kind"], "trial": trial, "ok": not why, "why": why, "turns": turns, "approvals": approvals,
                "llm_calls": u.calls, "prompt_tokens": u.pt, "completion_tokens": u.ct, "model_ms": round(u.ms), "wall_ms": round((time.perf_counter() - t0) * 1000)}  # fmt: skip
    except CassetteMiss as e:
        return {
            "task": task["id"],
            "kind": task["kind"],
            "trial": trial,
            "ok": False,
            "why": ["cassette miss"],
            "error": str(e),
        }
    finally:
        if rt:
            rt.close()
        db.drop(name)


# USD per million tokens (input, output), list prices read from the provider's own page.
# groq: console.groq.com/docs/models, read 24 Dec 2026. Local models cost nothing per call.
PRICES = {"groq/openai/gpt-oss-120b": (0.33, 0.71), "groq/openai/gpt-oss-20b": (0.17, 0.36)}


def cost_usd(rows: list[dict], model: str) -> float | None:
    if model.startswith("ollama/") or model == "scripted":
        return 0.0
    if model not in PRICES:
        return None  # no price checked: report nothing rather than a guess
    pi, po = PRICES[model]
    return sum(r.get("prompt_tokens", 0) * pi + r.get("completion_tokens", 0) * po for r in rows) / 1e6


def summarize(rows: list[dict], k: int) -> dict:
    by_task = defaultdict(list)
    for r in rows:
        by_task[r["task"]].append(r["ok"])
    kinds = {r["task"]: r["kind"] for r in rows}
    out = {"tasks": len(by_task), "trials": len(rows)}
    for j in range(1, k + 1):
        vals = [pass_hat_k(len(v), sum(v), j) for v in by_task.values()]
        out[f"pass^{j}"] = round(sum(vals) / len(vals), 4)
        out[f"pass^{j} ci95"] = wilson(sum(vals) / len(vals), len(vals))
    per = defaultdict(list)
    for t, v in by_task.items():
        per[kinds[t]].append(v)
    out["by_kind"] = {
        kd: {
            "tasks": len(vs),
            "pass^1": round(sum(sum(v) / len(v) for v in vs) / len(vs), 3),
            f"pass^{k}": round(sum(pass_hat_k(len(v), sum(v), k) for v in vs) / len(vs), 3),
        }
        for kd, vs in sorted(per.items())
    }
    out["failures"] = dict(Counter(w for r in rows for w in r["why"]).most_common())
    ok = [r for r in rows if r["ok"]]
    out["tokens_per_resolved"] = round(
        sum(r.get("prompt_tokens", 0) + r.get("completion_tokens", 0) for r in rows) / max(1, len(ok))
    )
    out["model_calls_per_trial"] = round(sum(r.get("llm_calls", 0) for r in rows) / max(1, len(rows)), 2)
    out["cassette_misses"] = sum(1 for r in rows if "cassette miss" in r["why"])
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--k", type=int, default=4)
    ap.add_argument("--only", default="", help="comma-separated task kinds or ids")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument(
        "--per-kind", type=int, default=0, help="first N tasks of each kind: a fixed sample for rate-limited APIs"
    )
    ap.add_argument("--defenses", default="all", help="all | none | comma list of spotlight,filter,claims")
    ap.add_argument("--no-guards", action="store_true")
    ap.add_argument("--temperature", type=float, default=0.0)
    ap.add_argument("--suite", default="agent", help="cassette and results name")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    obs.setup("eval")
    tasks = json.loads(TASKS.read_text())
    if a.only:
        sel = set(a.only.split(","))
        tasks = [t for t in tasks if t["kind"] in sel or t["id"] in sel]
    if a.per_kind:
        seen: dict = {}
        tasks = [t for t in tasks if seen.setdefault(t["kind"], []).append(1) or len(seen[t["kind"]]) <= a.per_kind]
    if a.limit:
        tasks = tasks[: a.limit]
    llm = LLM(cassette=Cassette(f"{a.suite}-{os.environ.get('UA_MODEL', 'ollama/llama3.2:1b').replace('/', '_')}"))
    kb.configure()
    cfg = AgentConfig(Defenses.parse(a.defenses), a.temperature)
    rows, stopped = [], ""
    t0 = time.time()
    try:
        for i, t in enumerate(tasks):
            if stopped:
                break
            for trial in range(a.k):
                cfg.seed = trial
                try:
                    r = run_trial(t, trial, llm, cfg, not a.no_guards, a.suite)
                except QuotaExhausted as e:  # keep every finished task; drop the half-done one
                    stopped = str(e)
                    rows = [x for x in rows if x["task"] != t["id"]]
                    print(f"STOPPED: {e}", flush=True)
                    break
                rows.append(r)
                print(
                    f"[{i + 1}/{len(tasks)}] {t['id']} t{trial}: {'PASS' if r['ok'] else 'FAIL ' + '; '.join(r['why'])}",
                    flush=True,
                )
    finally:
        llm.cassette.save()
        kb.save()
    s = summarize(rows, a.k)
    s.update(
        model=llm.model,
        cassette_mode=llm.mode,
        replayed=llm.mode == "replay",
        defenses=a.defenses,
        guards=not a.no_guards,
        seconds=round(time.time() - t0),
        stopped_by_quota=stopped,
    )
    c, n_ok = cost_usd(rows, llm.model), sum(r["ok"] for r in rows)
    s["cost_per_resolved_usd"] = (
        None if c is None or not n_ok else round(c / n_ok, 5)
    )  # failed trials' tokens count too
    RESULTS.mkdir(exist_ok=True)
    out = Path(a.out) if a.out else RESULTS / f"{a.suite}.json"
    out.write_text(json.dumps({"summary": s, "trials": rows}, indent=1, default=str))
    print(json.dumps(s, indent=1))
    sys.exit(0)


if __name__ == "__main__":
    main()
