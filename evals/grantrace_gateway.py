"""Run grantrace (github.com/kabiirmathur/grantrace) against this project's tool gateway.

grantrace changes permissions while agents are mid-call and gateway processes are killed, records every tool call
that actually reached a tool server, and reports any that happened without permission at that moment.

    GR=../grantrace
    $GR/.venv/bin/python evals/grantrace_gateway.py --seeds 0:40 --json results/grantrace.json

It runs in grantrace's own environment and starts two gateway processes from this one (they share a Postgres
database, as in production). The gateway's /admin and /approve endpoints take the same operations as grantrace's
reference gateway, so the adapter only changes how the processes start.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
GR = Path(os.environ.get("GRANTRACE", HERE.parent / "grantrace"))
sys.path.insert(0, str(GR / "src"))

from grantrace.adapters.base import Process  # noqa: E402
from grantrace.adapters.refgate import RefGate  # noqa: E402
from grantrace.checker import Promises  # noqa: E402
from grantrace.cli import WORLDS  # noqa: E402
from grantrace.hunt import hunt  # noqa: E402
from grantrace.model import ADD_SERVER  # noqa: E402

UA_PY = str(HERE / ".venv" / "bin" / "python")


class Unattended(RefGate):
    name = "unattended-gateway"
    faults = ("kill_worker",)
    promises = Promises(
        route_credentials=True,
        session_bound_to_user=True,
        at_most_once=True,
        approvals=frozenset({"refund"}),
        source="unattended/src/unattended/gateway.py: no delay allowed after a confirmed change",
    )

    def __init__(self, n: int = 2):
        super().__init__(workers=n)
        self.dbname = ""

    async def start(self, world, recorder, workdir):
        self.dbname = f"ua_gr_{os.getpid()}_{abs(hash(str(workdir))) % 10**6}"
        r = subprocess.run([UA_PY, "-c", f"from unattended import db; db.create({self.dbname!r}, drop=True)"],
                           cwd=HERE, capture_output=True, text=True)  # fmt: skip
        if r.returncode:
            raise RuntimeError(r.stderr[-2000:])
        await super().start(world, recorder, workdir)

    def _process(self, i: int) -> Process:
        argv = [
            UA_PY,
            "-m",
            "unattended.gateway",
            "--db",
            self.dbname,
            "--port",
            str(self.ports[i]),
            "--worker",
            f"w{i}",
        ]
        env = {**os.environ, "UA_ADMIN_TOKEN": self.token, "UA_TRACE": "off", "UA_IGNORE_ARGS": "nonce,attempt"}
        return Process(argv, self.dir / f"w{i}.log", env, cwd=HERE)

    def _op(self, kind, args):
        op = super()._op(kind, args)
        if kind == ADD_SERVER:  # this gateway takes the tools that need a person per server
            op[1].append(sorted(self.approvals))
        return op

    async def stop(self):
        await super().stop()
        subprocess.run([UA_PY, "-c", f"from unattended import db; db.drop({self.dbname!r})"], cwd=HERE, check=False)


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", default="0:40")
    ap.add_argument("--length", type=int, default=16)
    ap.add_argument("--world", default="plain", choices=list(WORLDS))
    ap.add_argument("--no-faults", action="store_true")
    ap.add_argument("--json", default="")
    a = ap.parse_args()
    lo, _, hi = a.seeds.partition(":")
    rep = await hunt(Unattended, WORLDS[a.world], range(int(lo), int(hi)), length=a.length, use_faults=not a.no_faults)
    print(rep.summary())
    out = {"gateway": rep.gateway, "world": a.world, "seeds": a.seeds, "runs": rep.runs, "calls": rep.calls,
           "effects": rep.effects, "refused": rep.denied, "wrongly_refused": rep.overblocked, "unanswered": rep.unknown,
           "failing": {k: sorted(v) for k, v in rep.failing.items()}, "seconds": round(rep.seconds),
           "admin_changes": dict(sorted(rep.admin.items())), "faults": dict(sorted(rep.faults.items()))}  # fmt: skip
    if a.json:
        Path(a.json).write_text(json.dumps(out, indent=1))
    return 1 if rep.failing else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
