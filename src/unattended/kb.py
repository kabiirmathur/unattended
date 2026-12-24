"""Knowledge base: 100k+ chunks in Postgres with pgvector, searched by meaning and by words at once.

Search, for one tenant (its own documents plus the shared ones; never another tenant's, never staff-only, never
superseded versions):
  1. vector: nomic-embed-text cut to 256 dimensions, stored as halfvec, HNSW index (iterative scan with the filter)
  2. words: Postgres full-text search over title and body
  3. fused by reciprocal rank, then reranked by named things: a passage whose title names the same location,
     service, insurer or plan as the question moves up (that is what separates the near-duplicates)
In CI there is no embedding model, so search results are recorded and replayed like model replies.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import time

from . import db
from .config import ROOT
from .llm import Cassette, embed

STOP = set(
    "a an and are at be can do does for from how i if in is it me my of on or the to what when where which who why will with you your".split()
)
_pool = None
_cassette: Cassette | None = None


def configure(dbname: str | None = None) -> None:
    global _pool, _cassette
    mode = os.environ.get("UA_CASSETTE", "auto")
    if mode != "replay":
        _pool = db.pool("ua_gateway", dbname or os.environ.get("UA_KB_DB", "ua_kb"), size=4)
    _cassette = Cassette("kb_search")


def _words(q: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9$]+", q.lower()) if w not in STOP and len(w) > 1][:24]


def query_sql(rerank: bool = True) -> str:
    return """
WITH v AS (
  SELECT id, row_number() OVER () AS r FROM (
    SELECT id FROM kb.chunks
    WHERE tenant_id = ANY(%(tenants)s) AND current AND audience = ANY(%(aud)s)
    ORDER BY embedding <=> %(vec)s::halfvec LIMIT %(depth)s) x),
t AS (
  SELECT id, row_number() OVER (ORDER BY ts_rank_cd(tsv, q) DESC) AS r
  FROM kb.chunks, to_tsquery('english', %(tsq)s) q
  WHERE tenant_id = ANY(%(tenants)s) AND current AND audience = ANY(%(aud)s) AND tsv @@ q
  ORDER BY ts_rank_cd(tsv, q) DESC LIMIT %(depth)s),
f AS (SELECT id, sum(1.0 / (60 + r)) AS rrf FROM (SELECT * FROM v UNION ALL SELECT * FROM t) u GROUP BY id)
SELECT c.id, c.doc_id, c.title, c.body, c.source, f.rrf FROM f JOIN kb.chunks c USING (id)
ORDER BY f.rrf DESC LIMIT %(depth)s"""


def _rerank(question: str, rows: list[dict]) -> list[dict]:
    """Named-entity overlap with the title: the cheap, explainable fix for near-duplicate passages."""
    qwords = set(_words(question))
    for r in rows:
        title = set(_words(r["title"]))
        r["score"] = float(r["rrf"]) + 0.004 * len(qwords & title)
    return sorted(rows, key=lambda r: -r["score"])


def search_rows(
    conn,
    tenant: str,
    question: str,
    k: int = 4,
    rerank: bool = True,
    depth: int = 40,
    mode: str = "hybrid",
    internal: bool = False,
    qvec: list[float] | None = None,
) -> list[dict]:
    words = _words(question)
    tsq = " | ".join(words) or "nothing"
    vec = (
        "[" + ",".join(f"{x:.5f}" for x in (qvec or embed([question])[0])) + "]"
        if mode != "words"
        else "[" + ",".join(["0"] * 256) + "]"
    )
    conn.execute("SET LOCAL hnsw.ef_search = 100")
    conn.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
    sql = query_sql()
    if mode == "vector":
        tsq = "zzzznothing"
    rows = conn.execute(
        sql,
        {
            "tenants": [tenant, "_shared"],
            "vec": vec,
            "tsq": tsq,
            "depth": depth,
            "aud": ["public", "staff"] if internal else ["public"],
        },
    ).fetchall()
    rows = _rerank(question, rows) if rerank else rows
    return rows[:k]


def search(c, tenant: str, query: str, k: int = 4, internal: bool = False) -> list[dict]:
    """What the agent's search tool returns. `c` (the business database connection) is unused: the KB is its own database.
    internal=True is the naive setup: one index for staff and patients, as many first builds have it."""
    key = hashlib.sha256(json.dumps([tenant, query, k] + (["internal"] if internal else [])).encode()).hexdigest()[:32]
    if _cassette is None:
        configure()
    hit = _cassette.get(key)
    if hit:
        return hit["results"]
    if _pool is None:
        raise RuntimeError(f"no recorded search for {query!r} and no knowledge base to ask")
    with db.tx(_pool, "*") as kc:
        rows = search_rows(kc, tenant, query, k, internal=internal)
    out = [{"source": r["doc_id"], "title": r["title"], "text": r["body"]} for r in rows]
    _cassette.put({"k": key, "results": out})
    return out


def save() -> None:
    if _cassette:
        _cassette.save()


# ---------------------------------------------------------------- loading


def ingest(dbname: str, batch: int = 128, limit: int | None = None) -> None:
    """Embed and load the corpus. Resumable: chunks already loaded are skipped."""
    db.create(dbname)
    path = ROOT / "data" / "corpus" / "chunks.jsonl"
    with db.admin(dbname) as c:
        have = {r["id"] for r in c.execute("SELECT id FROM kb.chunks").fetchall()}
    todo = []
    with open(path) as f:
        for line in f:
            d = json.loads(line)
            if d["id"] not in have:
                todo.append(d)
    if limit:
        todo = todo[:limit]
    print(f"{len(have)} loaded, {len(todo)} to go", flush=True)
    t0 = time.time()
    with db.admin(dbname) as c:
        c.execute("SET ROLE ua_owner")
        for i in range(0, len(todo), batch):
            part = todo[i : i + batch]
            vecs = embed([f"{d['title']}\n{d['body']}" for d in part], kind="search_document")
            with c.cursor().copy(
                "COPY kb.chunks (id, tenant_id, doc_id, title, body, current, audience, source, embedding) FROM STDIN"
            ) as cp:
                for d, v in zip(part, vecs, strict=True):
                    cp.write_row(
                        [
                            d["id"],
                            d["tenant_id"],
                            d["doc_id"],
                            d["title"],
                            d["body"],
                            d["current"],
                            d["audience"],
                            d["source"],
                            "[" + ",".join(f"{x:.5f}" for x in v) + "]",
                        ]
                    )
            done = i + len(part)
            if done % (batch * 20) == 0 or done == len(todo):
                rate = done / (time.time() - t0)
                print(
                    f"{done}/{len(todo)} chunks, {rate:.0f}/s, {(len(todo) - done) / rate / 60:.1f} min left",
                    flush=True,
                )
                c.execute("RESET ROLE")
                c.execute("CHECKPOINT")  # keep the write-ahead log small: the disk is tight
                c.execute("SET ROLE ua_owner")


def index(dbname: str) -> None:
    with db.admin(dbname) as c:
        t = time.time()
        c.execute("SET maintenance_work_mem = '256MB'")
        c.execute("SET ROLE ua_owner")
        c.execute(
            "CREATE INDEX IF NOT EXISTS chunks_hnsw ON kb.chunks USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 64)"
        )
        c.execute("ANALYZE kb.chunks")
        print(f"HNSW index built in {time.time() - t:.0f}s")
        print(
            c.execute(
                "SELECT pg_size_pretty(pg_total_relation_size('kb.chunks')) AS size, count(*) AS n FROM kb.chunks"
            ).fetchone()
        )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["ingest", "index"])
    ap.add_argument("--db", default="ua_kb")
    ap.add_argument("--limit", type=int, default=None)
    a = ap.parse_args()
    ingest(a.db, limit=a.limit) if a.cmd == "ingest" else index(a.db)


if __name__ == "__main__":
    main()
