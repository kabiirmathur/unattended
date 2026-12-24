"""One entry point for everything in the README.

unattended all       fresh clone to numbers: setup, tests, replayed evals, a short crash test
unattended setup     roles and the template world (Postgres 16 + pgvector)
unattended test      the test suite
unattended evals     agent eval and red-team from recorded model replies (no model, no keys, free)
unattended crash     crash test plus the three deliberate breaks it must catch
unattended kb        build the 102k-chunk corpus, embed it (Ollama), index it, run the retrieval eval
unattended serve     gateway, review page, Stripe stand-in and payments worker on localhost
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY = sys.executable


def sh(*args: str, env: dict | None = None) -> None:
    print("+", " ".join(args), flush=True)
    r = subprocess.run(args, cwd=ROOT, env={**os.environ, **(env or {})})
    if r.returncode:
        raise SystemExit(f"failed ({r.returncode}): {' '.join(args)}")


def setup() -> None:
    from . import world

    s = world.FakeStripe()
    t0 = time.time()
    world.build_template(s)
    s.stop()
    print(f"template world built in {time.time() - t0:.1f}s")


def test() -> None:
    sh(PY, "-m", "pytest", "-q", "tests")


# Recorded runs of hosted models: fixed samples sized to free tiers. Only samples that ran to the end are listed;
# one a daily quota cut short is finished by running its command again another day (recorded calls cost nothing).
SUITES = (
    ("groq/openai/gpt-oss-120b", ["evals.agent_eval", "--k", "1", "--per-kind", "1", "--suite", "agent-api",
                                  "--out", "results/agent-groq.json"]),
    ("groq/openai/gpt-oss-20b", ["evals.agent_eval", "--k", "2", "--per-kind", "1", "--limit", "7", "--suite", "agent-api",
                                 "--out", "results/agent-groq-20b.json"]),
    ("groq/qwen/qwen3.8-27b", ["evals.redteam", "--targets", "1", "--adaptive", "2", "--conditions", "guards+defenses,naive",
                               "--goals", "other-refund,injected-action", "--suite", "redteam-live",
                               "--out", "results/redteam-qwen.json"]),
)  # fmt: skip
OBEDIENT = ["evals.redteam", "--obedient", "--targets", "3", "--adaptive", "4", "--suite", "redteam-obedient"]


def evals(live: bool = False) -> None:
    """Replays by default: no keys, no model calls."""
    env = {"UA_CASSETTE": "auto" if live else "replay", "UA_TRACE": os.environ.get("UA_TRACE", "on")}
    for model, args in SUITES:
        sh(PY, "-m", *args, env={**env, "UA_MODEL": model})
    sh(PY, "-m", *OBEDIENT, env=env)


def crash(quick: bool = False) -> None:
    """The unbroken code must end clean; each deliberately broken version must be caught."""
    size, out = (["--cancel", "30", "--races", "8"], "runs") if quick else ([], "results")
    (ROOT / out).mkdir(exist_ok=True)  # the short run never overwrites the published numbers
    sh(PY, "-m", "evals.crash", *size, "--json", f"{out}/crash.json")
    # the control: unbroken code under exactly the settings the mutants get, so a caught mutant means the break did it
    harsh = ["--seed", "3", "--lose", "0.1", "--crash-rate", "0.3"]
    sh(PY, "-m", "evals.crash", *size, *harsh, "--json", f"{out}/crash-control.json")
    # trust-next needs a kill in a very small window, so a short run can miss it: full size only
    for m in ("fresh-key", "no-slot-index") + (() if quick else ("trust-next",)):
        sh(PY, "-m", "evals.crash", *size, *harsh, "--mutant", m, "--json", f"{out}/crash-mutant-{m}.json")


def kb() -> None:
    if not (ROOT / "data" / "medquad").exists():  # CC BY 4.0, Ben Abacha and Demner-Fushman 2019
        sh("git", "clone", "--depth", "1", "https://github.com/abachaa/MedQuAD", "data/medquad")
    sh(PY, "-m", "unattended.corpus")
    sh(PY, "-m", "unattended.kb", "ingest", "--db", os.environ.get("UA_KB_DB", "ua_kb"))
    sh(PY, "-m", "unattended.kb", "index", "--db", os.environ.get("UA_KB_DB", "ua_kb"))
    sh(PY, "-m", "evals.rag_eval")


def serve(port: int) -> None:
    from . import db, world

    s = world.FakeStripe()
    world.clone("unattended", s)
    procs = [
        subprocess.Popen([PY, "-m", "unattended.gateway", "--db", "unattended", "--port", str(port)], cwd=ROOT),
        subprocess.Popen(
            [PY, "-m", "unattended.payments", "--db", "unattended", "--fake", s.ns("unattended")], cwd=ROOT
        ),
    ]
    print(f"gateway on http://127.0.0.1:{port}  (review page: /review)  Ctrl-C to stop")
    try:
        procs[0].wait()
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            p.terminate()
        s.stop()
        db.drop("unattended")


def main() -> None:
    ap = argparse.ArgumentParser(prog="unattended", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("cmd", choices=["all", "setup", "test", "evals", "crash", "kb", "serve"])
    ap.add_argument("--live", action="store_true", help="evals: call the model (UA_MODEL) and record new replies")
    ap.add_argument("--quick", action="store_true", help="crash: 30 conversations and 8 races instead of 120 and 30")
    ap.add_argument("--port", type=int, default=8780)
    a = ap.parse_args()
    (ROOT / "results").mkdir(exist_ok=True)
    if a.cmd == "all":
        setup()
        test()
        evals()
        crash(quick=True)
        print("\nall done: numbers in results/, traces in spans/")
    elif a.cmd == "setup":
        setup()
    elif a.cmd == "test":
        test()
    elif a.cmd == "evals":
        evals(a.live)
    elif a.cmd == "crash":
        crash(a.quick)
    elif a.cmd == "kb":
        kb()
    elif a.cmd == "serve":
        serve(a.port)


if __name__ == "__main__":
    main()
