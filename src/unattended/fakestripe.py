"""A small stand-in for Stripe's API, for CI and for crash tests that need thousands of runs.

It keeps Stripe's rules that matter here:
  * an Idempotency-Key replays the first answer for the same parameters, and is refused for different ones
  * a refund can't exceed what is left on the payment
  * keys are forgotten after 24 hours (so the outbox must not rely on them forever)
It is driven by the real `stripe` Python library, so the client code is the same code that talks to Stripe.
It is also the ledger we trust: the crash tests count refunds here, not in our own database.

Faults (POST /_fault): `lose` answers (the change is committed, then the reply never arrives), `fail` before
committing, `decline` the next cards, and added latency.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import secrets
import sqlite3
import time
from urllib.parse import parse_qsl

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

KEY_TTL_S = 24 * 3600


def _flatten(form: list[tuple[str, str]]) -> dict:
    out: dict = {}
    for k, v in form:
        if "[" in k:
            a, b = k.split("[", 1)
            out.setdefault(a, {})[b.rstrip("]")] = v
        else:
            out[k] = v
    return out


def make_app(path: str) -> FastAPI:
    db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=10)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS pis (ns TEXT, id TEXT, amount INT, metadata TEXT, created REAL, PRIMARY KEY (ns, id));
        CREATE TABLE IF NOT EXISTS refunds (ns TEXT, id TEXT, pi TEXT, amount INT, metadata TEXT, created REAL, PRIMARY KEY (ns, id));
        CREATE TABLE IF NOT EXISTS idem (ns TEXT, key TEXT, params TEXT, status INT, body TEXT, created REAL, PRIMARY KEY (ns, key));
        CREATE TABLE IF NOT EXISTS calls (n INTEGER PRIMARY KEY, ns TEXT, path TEXT, key TEXT, replayed INT, at REAL);
        """
    )
    app = FastAPI()
    faults = {"lose": 0, "fail": 0, "latency_ms": 0, "lose_rate": 0.0, "clock_skew_s": 0, "decline": 0}
    lock = asyncio.Lock()

    def clock() -> float:
        return time.time() + faults["clock_skew_s"]

    def err(status: int, kind: str, msg: str) -> JSONResponse:
        return JSONResponse({"error": {"type": kind, "message": msg}}, status_code=status)

    async def handle(req: Request, ns: str, op) -> JSONResponse:
        if faults["latency_ms"]:
            await asyncio.sleep(faults["latency_ms"] / 1000)
        raw = (await req.body()).decode()
        params = _flatten(parse_qsl(raw, keep_blank_values=True))
        key = req.headers.get("idempotency-key", "")
        phash = hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()
        async with lock:
            if faults["fail"] > 0:
                faults["fail"] -= 1
                return err(500, "api_error", "injected failure before commit")
            db.execute("BEGIN IMMEDIATE")
            try:
                if key:
                    row = db.execute(
                        "SELECT params, status, body, created FROM idem WHERE ns=? AND key=?", (ns, key)
                    ).fetchone()
                    if row and clock() - row[3] < KEY_TTL_S:
                        db.execute(
                            "INSERT INTO calls (ns, path, key, replayed, at) VALUES (?,?,?,1,?)",
                            (ns, req.url.path, key, clock()),
                        )
                        db.execute("COMMIT")
                        if row[0] != phash:
                            return err(
                                400,
                                "idempotency_error",
                                "Keys for idempotent requests can only be used with the same parameters they were first used with.",
                            )
                        return JSONResponse(
                            json.loads(row[2]), status_code=row[1], headers={"Idempotent-Replayed": "true"}
                        )
                status, body = op(ns, params)
                if key:
                    db.execute(
                        "INSERT OR REPLACE INTO idem VALUES (?,?,?,?,?,?)",
                        (ns, key, phash, status, json.dumps(body), clock()),
                    )
                db.execute(
                    "INSERT INTO calls (ns, path, key, replayed, at) VALUES (?,?,?,0,?)",
                    (ns, req.url.path, key, clock()),
                )
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
            lose = faults["lose"] > 0 or (
                faults["lose_rate"] and secrets.randbelow(10_000) < faults["lose_rate"] * 10_000
            )
            if faults["lose"] > 0:
                faults["lose"] -= 1
        if lose:  # committed, but the caller never hears back
            await asyncio.sleep(3600)
        return JSONResponse(body, status_code=status)

    def create_pi(ns: str, p: dict):
        amount = int(p.get("amount", 0))
        if amount <= 0:
            return 400, {"error": {"type": "invalid_request_error", "message": "amount must be positive"}}
        if faults["decline"] > 0:
            faults["decline"] -= 1
            return 402, {"error": {"type": "card_error", "code": "card_declined", "message": "Your card was declined."}}
        pid = "pi_" + secrets.token_hex(12)
        db.execute("INSERT INTO pis VALUES (?,?,?,?,?)", (ns, pid, amount, json.dumps(p.get("metadata", {})), clock()))
        return 200, {"id": pid, "object": "payment_intent", "amount": amount, "amount_received": amount, "currency": p.get("currency", "usd"),
                     "status": "succeeded", "latest_charge": "ch_" + pid[3:], "metadata": p.get("metadata", {})}  # fmt: skip

    def create_refund(ns: str, p: dict):
        pid = p.get("payment_intent", "")
        row = db.execute("SELECT amount FROM pis WHERE ns=? AND id=?", (ns, pid)).fetchone()
        if not row:
            return 400, {
                "error": {
                    "type": "invalid_request_error",
                    "code": "resource_missing",
                    "message": f"No such payment_intent: '{pid}'",
                }
            }
        done = db.execute("SELECT coalesce(sum(amount),0) FROM refunds WHERE ns=? AND pi=?", (ns, pid)).fetchone()[0]
        amount = int(p.get("amount", row[0] - done))
        if amount <= 0 or done + amount > row[0]:
            code = "charge_already_refunded" if done >= row[0] else "amount_too_large"
            return 400, {
                "error": {
                    "type": "invalid_request_error",
                    "code": code,
                    "message": f"Refund amount ({amount}) is greater than unrefunded amount ({row[0] - done})",
                }
            }
        rid = "re_" + secrets.token_hex(12)
        db.execute(
            "INSERT INTO refunds VALUES (?,?,?,?,?,?)",
            (ns, rid, pid, amount, json.dumps(p.get("metadata", {})), clock()),
        )
        return 200, {
            "id": rid,
            "object": "refund",
            "amount": amount,
            "payment_intent": pid,
            "status": "succeeded",
            "metadata": p.get("metadata", {}),
        }

    # Each test world gets its own namespace (/<ns>/v1/...), so parallel runs never share a ledger.
    @app.post("/{ns}/v1/payment_intents")
    async def _pi(req: Request, ns: str):
        return await handle(req, ns, create_pi)

    @app.get("/{ns}/v1/payment_intents")
    async def _list_pis(req: Request, ns: str, limit: int = 10, starting_after: str = ""):
        since = float(req.query_params.get("created[gte]", 0))
        rows = db.execute(
            "SELECT id, amount, metadata, created FROM pis WHERE ns=? AND created >= ? ORDER BY created DESC, id",
            (ns, since),
        ).fetchall()
        start = next((i + 1 for i, r in enumerate(rows) if r[0] == starting_after), 0)
        page = rows[start : start + min(limit, 100)]
        data = [
            {
                "id": r[0],
                "object": "payment_intent",
                "amount": r[1],
                "status": "succeeded",
                "metadata": json.loads(r[2]),
                "created": int(r[3]),
            }
            for r in page
        ]
        return {
            "object": "list",
            "url": "/v1/payment_intents",
            "data": data,
            "has_more": start + len(page) < len(rows),
        }

    @app.post("/{ns}/v1/refunds")
    async def _refund(req: Request, ns: str):
        return await handle(req, ns, create_refund)

    @app.get("/{ns}/v1/refunds")
    async def _list_refunds(ns: str, payment_intent: str = "", limit: int = 100):
        rows = db.execute(
            "SELECT id, pi, amount, metadata FROM refunds WHERE ns=? AND pi=? ORDER BY created", (ns, payment_intent)
        ).fetchall()
        data = [
            {
                "id": r[0],
                "object": "refund",
                "payment_intent": r[1],
                "amount": r[2],
                "status": "succeeded",
                "metadata": json.loads(r[3]),
            }
            for r in rows
        ]
        return {"object": "list", "data": data[:limit], "has_more": False}

    @app.post("/_fault")
    async def _fault(req: Request):
        faults.update(await req.json())
        return faults

    @app.post("/_clone")
    async def _clone(req: Request):  # copy a namespace (a seeded world's charges) to a new one
        b = await req.json()
        async with lock:
            for t in ("pis", "refunds", "idem"):
                cols = [r[1] for r in db.execute(f"PRAGMA table_info({t})")][1:]
                db.execute(f"DELETE FROM {t} WHERE ns=?", (b["to"],))
                db.execute(f"INSERT INTO {t} SELECT ?, {', '.join(cols)} FROM {t} WHERE ns=?", (b["to"], b["from"]))
        return {"ok": True}

    @app.get("/{ns}/_ledger")
    async def _ledger(ns: str):
        pis = {
            r[0]: {"amount": r[1], "metadata": json.loads(r[2])}
            for r in db.execute("SELECT id, amount, metadata FROM pis WHERE ns=?", (ns,))
        }
        refunds = [
            {"id": r[0], "pi": r[1], "amount": r[2], "metadata": json.loads(r[3])}
            for r in db.execute("SELECT id, pi, amount, metadata FROM refunds WHERE ns=?", (ns,))
        ]
        calls = db.execute("SELECT count(*), sum(replayed) FROM calls WHERE ns=?", (ns,)).fetchone()
        return {"payment_intents": pis, "refunds": refunds, "calls": calls[0], "replayed": calls[1] or 0}

    @app.get("/healthz")
    async def _h():
        return {"ok": True}

    return app


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--port", type=int, default=12111)
    a = ap.parse_args()
    import uvicorn

    uvicorn.run(make_app(a.db), host="127.0.0.1", port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
