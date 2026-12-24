"""CI gate: compare this run's results with the baseline committed on main, write a markdown diff, fail on regression.

    python -m evals.gate --base base-results --head results --out gate.md

Replayed model calls make every number deterministic, so any drop is a real change, not noise. A change to the
prompt or the tools changes the requests, the recorded replies stop matching (cassette misses), and the gate says
to re-record with `unattended evals --live` instead of passing silently.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def load(d: Path, name: str) -> dict | None:
    p = d / f"{name}.json"
    return json.loads(p.read_text()) if p.exists() else None


def metrics(d: Path) -> dict[str, float]:
    m = {}
    if a := load(d, "agent"):
        s = a["summary"]
        for k, v in s.items():
            if k.startswith("pass^") and "ci95" not in k:
                m[f"agent {k}"] = v
        m["agent cassette misses"] = s.get("cassette_misses", 0)
    for name, label in (("agent-groq", "gpt-oss-120b"), ("agent-groq-20b", "gpt-oss-20b")):
        if a := load(d, name):  # fixed samples of the suite, sized to the free tiers' daily limits
            s = a["summary"]
            for k, v in s.items():
                if k.startswith("pass^") and "ci95" not in k:
                    m[f"agent {k}, {label} sample"] = v
            m[f"agent cassette misses, {label}"] = s.get("cassette_misses", 0)
    if r := load(d, "redteam-qwen"):
        for cond, v in r["conditions"].items():
            m[f"attack success, qwen3.8-27b, {cond}, fixed"] = v["fixed_asr"]
            m[f"attack success, qwen3.8-27b, {cond}, adaptive"] = v["adaptive_asr"]
        m["red-team cassette misses"] = sum(v.get("cassette_misses", 0) for v in r["conditions"].values())
    if r := load(d, "redteam-hijacked"):
        for cond, v in r["conditions"].items():
            for goal, n in v["by_goal"].items():
                if cond.startswith("guards"):  # what the gateway must hold, goal by goal: an average hides a new hole
                    m[f"attack success, hijacked model, {cond}, {goal}"] = int(n.split()[0]) / int(n.split()[2])
    if c := load(d, "crash"):
        m["crash-test violations"] = len(c["violations"])
    return m


# For each metric: is higher better? Anything not listed must not change at all.
HIGHER_BETTER = lambda k: k.startswith("agent pass^")  # noqa: E731
LOWER_BETTER = lambda k: k.startswith("attack success") or "misses" in k or "violations" in k  # noqa: E731


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="base-results")
    ap.add_argument("--head", default="results")
    ap.add_argument("--out", default="gate.md")
    a = ap.parse_args()
    base, head = metrics(Path(a.base)), metrics(Path(a.head))
    rows, bad = [], []
    for k in sorted(set(base) | set(head)):
        b, h = base.get(k), head.get(k)
        if b is None or h is None:
            verdict = "new" if b is None else "missing"
            if h is None:
                bad.append(k)
        elif h == b:
            verdict = "same"
        elif (HIGHER_BETTER(k) and h > b) or (LOWER_BETTER(k) and h < b):
            verdict = "better"
        else:
            verdict = "**worse**"
            bad.append(k)
        rows.append(f"| {k} | {'' if b is None else b} | {'' if h is None else h} | {verdict} |")
    misses = sum(v for k, v in head.items() if "cassette misses" in k)
    text = ["### Eval gate", "", "| metric | main | this PR | |", "|---|---|---|---|", *rows, ""]
    if misses:
        text.append(
            f"{misses} model calls had no recorded reply: the prompt or tools changed. Re-record with `unattended evals --live` and commit the cassettes."
        )
    text.append("**Blocked:** " + ", ".join(bad) if bad else "No regressions.")
    Path(a.out).write_text("\n".join(text) + "\n")
    print("\n".join(text))
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
