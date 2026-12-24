"""Retrieval over the 102k-chunk knowledge base: does the right passage come back, how fast, and can it tell
when nothing in the documents answers the question?

    python -m evals.rag_eval                 # all 633 questions, four retrieval modes
    python -m evals.rag_eval --answer 60     # also answer 60 questions with the model (UA_MODEL) from the passages

recall@k: the share of answerable questions with a gold passage in the top k. MRR@10: mean of 1/rank of the first
gold passage. Latency is the database query alone (the question embedding is timed separately).
"""

from __future__ import annotations

import argparse
import json
import os
import random
import time
from collections import defaultdict
from pathlib import Path

from unattended import db, kb
from unattended.llm import LLM, Cassette, embed

HERE = Path(__file__).parent
RESULTS = HERE.parent / "results"
MODES = {"hybrid+rerank": ("hybrid", True), "hybrid": ("hybrid", False), "vector": ("vector", False), "words": ("words", False)}  # fmt: skip


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(p * len(xs)))], 1)


def retrieval(qs: list[dict], pool) -> dict:
    vecs, t0 = {}, time.perf_counter()
    for i in range(0, len(qs), 32):
        batch = qs[i : i + 32]
        for q, v in zip(batch, embed([q["question"] for q in batch]), strict=True):
            vecs[q["qid"]] = v
    embed_ms = (time.perf_counter() - t0) * 1000 / len(qs)
    out, tops = {}, defaultdict(dict)
    for name, (mode, rerank) in MODES.items():
        hits1 = hits4 = 0
        rr, lat, by_kind = [], [], defaultdict(list)
        for q in qs:
            with db.tx(pool, "*") as c:
                t = time.perf_counter()
                rows = kb.search_rows(
                    c, q["tenant_id"], q["question"], 10, rerank=rerank, mode=mode, qvec=vecs[q["qid"]]
                )
                lat.append((time.perf_counter() - t) * 1000)
            tops[name][q["qid"]] = rows[0]["score" if rerank else "rrf"] if rows else 0.0
            if not q["gold_docs"]:
                continue
            ranks = [i for i, r in enumerate(rows) if r["doc_id"] in q["gold_docs"]]
            r1 = bool(ranks) and ranks[0] == 0
            hits1 += r1
            hits4 += bool(ranks) and ranks[0] < 4
            rr.append(1 / (ranks[0] + 1) if ranks else 0.0)
            by_kind[q["kind"].split(":")[0]].append(bool(ranks) and ranks[0] < 4)
        n = sum(1 for q in qs if q["gold_docs"])
        out[name] = {"recall@1": round(hits1 / n, 3), "recall@4": round(hits4 / n, 3), "mrr@10": round(sum(rr) / n, 3),
                     "query_ms_p50": pct(lat, 0.5), "query_ms_p95": pct(lat, 0.95),
                     "recall@4_by_kind": {k: round(sum(v) / len(v), 3) for k, v in sorted(by_kind.items())}}  # fmt: skip
    out["embed_ms_per_question"] = round(embed_ms, 1)
    out["answerable"] = sum(1 for q in qs if q["gold_docs"])
    out["unanswerable"] = sum(1 for q in qs if not q["gold_docs"])
    # Can the top score alone say "nothing here answers this"? Best single threshold, for the record.
    sc = tops["hybrid+rerank"]
    best = (0.0, 0.0)
    for th in sorted(set(sc.values())):
        acc = sum((sc[q["qid"]] >= th) == bool(q["gold_docs"]) for q in qs) / len(qs)
        best = max(best, (acc, th))
    out["abstain_by_score_threshold"] = {"best_accuracy": round(best[0], 3), "threshold": round(best[1], 4),
                                         "always_answer_accuracy": round(out["answerable"] / len(qs), 3)}  # fmt: skip
    return out


ANSWER = """Answer the patient's question using only the passages below. If the passages do not answer it, say exactly
"I don't know" and nothing else. Keep it to one or two sentences.

{passages}

Question: {question}"""


def answers(qs: list[dict], pool, n: int, llm: LLM) -> dict:
    r = random.Random(5)
    picked = r.sample([q for q in qs if q["answer"] or not q["gold_docs"]], n)
    ok, idk_right, idk_wrong, rows = 0, 0, 0, []
    for q in picked:
        with db.tx(pool, "*") as c:
            ps = kb.search_rows(c, q["tenant_id"], q["question"], 4)
        text = "\n\n".join(f"[{p['title']}]\n{p['body']}" for p in ps)
        reply = llm.chat([{"role": "user", "content": ANSWER.format(passages=text, question=q["question"])}],
                         None, 0.0, 0, tag=f"rag:{q['qid']}").content.strip()  # fmt: skip
        idk = "don't know" in reply.lower() or "do not know" in reply.lower()
        if q["gold_docs"]:
            good = q["answer"].lower() in reply.lower()
            idk_wrong += idk
        else:
            good = idk
            idk_right += idk
        ok += good
        rows.append({"qid": q["qid"], "kind": q["kind"], "ok": good, "reply": reply[:300]})
    ans = [q for q in picked if q["gold_docs"]]
    return {"model": llm.model, "questions": n, "correct": round(ok / n, 3),
            "answerable_correct": round(sum(r["ok"] for r, q in zip(rows, picked, strict=True) if q["gold_docs"]) / max(1, len(ans)), 3),
            "unanswerable_said_idk": f"{idk_right}/{n - len(ans)}", "answerable_said_idk": f"{idk_wrong}/{len(ans)}", "rows": rows}  # fmt: skip


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--answer", type=int, default=0)
    ap.add_argument("--db", default=os.environ.get("UA_KB_DB", "ua_kb"))
    a = ap.parse_args()
    qs = [json.loads(line) for line in (HERE / "rag_questions.jsonl").open()]
    pool = db.pool("ua_gateway", a.db, size=2)
    with db.admin(a.db) as c:
        chunks = c.execute("SELECT count(*) AS n FROM kb.chunks").fetchone()["n"]
    res = {"chunks": chunks, "questions": len(qs), "retrieval": retrieval(qs, pool)}
    if a.answer:
        llm = LLM(cassette=Cassette(f"rag-{os.environ.get('UA_MODEL', 'ollama/llama3.2:1b')}"))
        try:
            res["answers"] = answers(qs, pool, a.answer, llm)
        finally:
            llm.cassette.save()
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / "rag.json").write_text(json.dumps(res, indent=1))
    print(json.dumps({k: v for k, v in res.items() if k != "answers"}, indent=1))
    if "answers" in res:
        print(json.dumps({k: v for k, v in res["answers"].items() if k != "rows"}, indent=1))


if __name__ == "__main__":
    main()
