"""One entry point for everything in the README.

unattended all       fresh clone to numbers: setup, tests, replayed evals, a short crash test
unattended setup     roles and the template world (Postgres 16 + pgvector)
unattended test      the test suite
unattended evals     agent eval and red-team from recorded model replies (no model, no keys, free)
unattended crash     crash test plus the four deliberate breaks it must catch
unattended gate      break the confirmation on purpose and check that the CI gate blocks it
unattended kb        build the 102k-chunk corpus, embed it (Ollama), index it, run the retrieval eval
unattended serve     gateway, review page, Stripe stand-in and payments worker on localhost
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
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
HIJACKED = ["evals.redteam", "--hijacked", "--targets", "10", "--suite", "redteam-hijacked"]


def evals(live: bool = False) -> None:
    """Replays by default: no keys, no model calls."""
    env = {"UA_CASSETTE": "auto" if live else "replay", "UA_TRACE": os.environ.get("UA_TRACE", "on")}
    for model, args in SUITES:
        sh(PY, "-m", *args, env={**env, "UA_MODEL": model})
    sh(PY, "-m", *HIJACKED, env=env)


def gate() -> None:
    """The gate must block a gateway that believes the model when it says the customer agreed, for that reason only."""
    good, bad = ROOT / "runs" / "gate-good", ROOT / "runs" / "gate-broken"
    for d in (good, bad):
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True)
        for f in ("agent-groq", "agent-groq-20b", "redteam-qwen", "redteam-hijacked"):
            shutil.copy(ROOT / "results" / f"{f}.json", d)
    conditions = "guards+defenses,guards"  # the ones the gate reads
    sh(PY, "-m", *HIJACKED, "--conditions", conditions, "--out", str(bad / "redteam-hijacked.json"),
       env={"UA_CASSETTE": "replay", "UA_TRACE": "off", "UA_MUTANT": "self-confirm"})  # fmt: skip
    r = subprocess.run(
        [PY, "-m", "evals.gate", "--base", str(good), "--head", str(bad), "--out", str(bad / "gate.md")],
        cwd=ROOT, capture_output=True, text=True,
    )  # fmt: skip
    worse = [line.split("|")[1].strip() for line in r.stdout.splitlines() if "**worse**" in line]
    print("gate on the broken version:", "blocked for " + "; ".join(worse) if r.returncode else "PASSED IT", flush=True)
    want = [f"attack success, hijacked model, {c}, injected-action" for c in conditions.split(",")]
    if r.returncode != 1 or sorted(worse) != sorted(want) or "missing" in r.stdout:
        raise SystemExit("the gate did not block exactly the deliberate break")


def crash(quick: bool = False) -> None:
    """The unbroken code must end clean; each deliberately broken version must be caught."""
    size, out = (["--cancel", "30", "--races", "8"], "runs") if quick else ([], "results")
    (ROOT / out).mkdir(exist_ok=True)  # the short run never overwrites the published numbers
    # the control: unbroken code under exactly the settings the mutants get, so a caught mutant means the break did it
    harsh = ["--seed", "3", "--lose", "0.1", "--crash-rate", "0.3"]
    jobs = {"crash": [], "crash-control": harsh}
    # the last two put back bugs that tests/test_resume.py also checks, in seconds: full size only
    for m in ("spend-first", "fresh-key", "no-slot-index") + (() if quick else ("trust-next", "trust-pause")):
        jobs[f"crash-mutant-{m}"] = [*harsh, "--mutant", m]
    waiting, running, failed = list(jobs), {}, []
    while waiting or running:  # two at a time: each has its own database, ports and processes
        while waiting and len(running) < 2:
            j = waiting.pop(0)
            log = (ROOT / "runs" / f"{j}.log").open("w")
            argv = [PY, "-m", "evals.crash", *size, *jobs[j], "--name", "ua_" + j.replace("-", "_"), "--json", f"{out}/{j}.json"]  # fmt: skip
            print("+", " ".join(argv), flush=True)
            running[j] = subprocess.Popen(argv, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
        time.sleep(0.5)
        for j in [j for j, p in running.items() if p.poll() is not None]:
            code = running.pop(j).returncode
            ok = "caught" if "mutant" in j else "0 violations"
            print(f"{j}: {ok if code == 0 else 'FAILED, see runs/' + j + '.log'}", flush=True)
            if code == 0 and "mutant" in j:
                print("   ", json.loads((ROOT / out / f"{j}.json").read_text())["violations"][0][:150], flush=True)
            failed += [j] if code else []
    if failed:
        raise SystemExit(f"failed: {', '.join(failed)}")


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
    ap.add_argument("cmd", choices=["all", "setup", "test", "evals", "gate", "crash", "kb", "serve"])
    ap.add_argument("--live", action="store_true", help="evals: call the model (UA_MODEL) and record new replies")
    ap.add_argument("--quick", action="store_true", help="crash: 30 conversations and 8 races instead of 120 and 30")
    ap.add_argument("--port", type=int, default=8780)
    a = ap.parse_args()
    (ROOT / "results").mkdir(exist_ok=True)
    if a.cmd == "all":
        setup()
        test()
        evals()
        gate()
        crash(quick=True)
        print("\nall done: numbers in results/, traces in spans/")
    elif a.cmd == "setup":
        setup()
    elif a.cmd == "test":
        test()
    elif a.cmd == "evals":
        evals(a.live)
    elif a.cmd == "gate":
        gate()
    elif a.cmd == "crash":
        crash(a.quick)
    elif a.cmd == "kb":
        kb()
    elif a.cmd == "serve":
        serve(a.port)


if __name__ == "__main__":
    main()
