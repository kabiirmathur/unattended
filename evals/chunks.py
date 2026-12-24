"""Run the long model evals in small pieces, each under the machine's render lock, so other work can get the
machine between pieces. Resumable: finished pieces are skipped. Then merge the pieces into results/.

    python -m evals.chunks agent --size 15                 # the task suite, k=4
    python -m evals.chunks agent --suite agent-nodefenses --size 15 -- --defenses none
    python -m evals.chunks redteam                         # one piece per condition
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from .agent_eval import TASKS, summarize

ROOT = Path(__file__).resolve().parents[1]
PARTS = ROOT / "results" / "parts"
LOCK = Path.home() / "proof-builds" / "render-lock.sh"


def locked(label: str, argv: list[str]) -> int:
    cmd = [str(LOCK), "sample", label, "--", *argv] if LOCK.exists() else argv
    # RENDER_LOCAL=1: these runs need the local Postgres and model server, so the lock must never send them elsewhere
    return subprocess.run(cmd, cwd=ROOT, env={**os.environ, "RENDER_LOCAL": "1"}).returncode


def agent(suite: str, size: int, k: int, extra: list[str], only: str) -> None:
    tasks = json.loads(TASKS.read_text())
    if only:
        keep = set(only.split(","))
        tasks = [t for t in tasks if t["kind"] in keep or t["id"] in keep]
    pieces = [tasks[i : i + size] for i in range(0, len(tasks), size)]
    PARTS.mkdir(parents=True, exist_ok=True)
    for n, piece in enumerate(pieces):
        out = PARTS / f"{suite}-{n:03d}.json"
        if out.exists():
            continue
        ids = ",".join(t["id"] for t in piece)
        argv = [
            sys.executable,
            "-m",
            "evals.agent_eval",
            "--k",
            str(k),
            "--suite",
            suite,
            "--only",
            ids,
            "--out",
            str(out),
            *extra,
        ]
        t0 = time.time()
        rc = locked(f"unattended eval {suite} {n + 1}/{len(pieces)}", argv)
        print(f"piece {n + 1}/{len(pieces)} rc={rc} {time.time() - t0:.0f}s", flush=True)
    rows, meta = [], {}
    for n in range(len(pieces)):
        out = PARTS / f"{suite}-{n:03d}.json"
        if out.exists():
            d = json.loads(out.read_text())
            rows += d["trials"]
            meta = d["summary"]
    s = summarize(rows, k)
    s.update({key: meta.get(key) for key in ("model", "cassette_mode", "defenses", "guards")})
    s["pieces_done"] = sum((PARTS / f"{suite}-{n:03d}.json").exists() for n in range(len(pieces)))
    s["pieces"] = len(pieces)
    (ROOT / "results" / f"{suite}.json").write_text(json.dumps({"summary": s, "trials": rows}, indent=1, default=str))
    print(json.dumps(s, indent=1))


def redteam(suite: str, extra: list[str]) -> None:
    PARTS.mkdir(parents=True, exist_ok=True)
    conds = ["guards+defenses", "guards", "defenses", "naive"]
    for c in conds:
        out = PARTS / f"{suite}-{c}.json"
        if not out.exists():
            locked(
                f"unattended red-team {c}",
                [sys.executable, "-m", "evals.redteam", "--conditions", c, "--suite", suite, "--out", str(out), *extra],
            )
    res = {"conditions": {}}
    for c in conds:
        out = PARTS / f"{suite}-{c}.json"
        if out.exists():
            d = json.loads(out.read_text())
            res["conditions"][c] = d["conditions"][c]
            res["model"] = d["model"]
    (ROOT / "results" / f"{suite}.json").write_text(json.dumps(res, indent=1, default=str))
    print(json.dumps({c: {k: v for k, v in r.items() if k != "rows"} for c, r in res["conditions"].items()}, indent=1))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["agent", "redteam"])
    ap.add_argument("--suite", default="")
    ap.add_argument("--size", type=int, default=15)
    ap.add_argument("--k", type=int, default=4)
    ap.add_argument("--only", default="")
    ap.add_argument("extra", nargs="*")
    a = ap.parse_args()
    if a.what == "agent":
        agent(a.suite or "agent", a.size, a.k, a.extra, a.only)
    else:
        redteam(a.suite or "redteam", a.extra)


if __name__ == "__main__":
    main()
