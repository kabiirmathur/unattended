"""The tool gateway: the only way the agent reaches data or money.

For every call, in one database transaction:
  1. who is calling: the session key names a principal, bound to one tenant, one customer, one conversation
  2. may they: a grant for this server and tool (read fresh from the database on every call; no cache to go stale)
  3. has this exact request already run: the Idempotency-Key replays the stored answer
  4. the rules (policy.py): allow, refuse, or ask a person; a person's yes is bound to this exact call and used once
  5. did the customer say yes to this exact change (confirm.py): asked by the gateway, answered with the customer's
     own key, never read from the conversation
  6. the change itself, the yes it spent, its stored answer and its audit record commit together, or none of them do
Money never moves inside the request: a refund writes an outbox row, and the payments worker sends it.

It speaks MCP (JSON-RPC over HTTP) at /{server}/mcp. Servers with an upstream URL are proxied, at most once per key;
that is how the permission tester drives this same code.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import hmac
import json
import os
import random
import secrets
import signal
import time
from typing import Any

import httpx
import psycopg
from fastapi import FastAPI, Header
from fastapi.responses import HTMLResponse, JSONResponse
from psycopg.types.json import Jsonb

from . import confirm, db, followup, obs, policy, tools
from .config import now
from .policy import ALLOW, ASK, DENY

PROTOCOL = "2025-06-18"
PROXY_TIMEOUT_S = float(os.environ.get("UA_PROXY_TIMEOUT_S", "5"))  # how long a proxied tool server may take


def h(x: str) -> str:
    return hashlib.sha256(x.encode()).hexdigest()


# Arguments that don't change what a call means. grantrace numbers every attempt of a request, and an approval or a
# retry has to match across attempts. Empty unless a tester sets it.
IGNORE_ARGS = frozenset(filter(None, os.environ.get("UA_IGNORE_ARGS", "").split(",")))


def args_hash(args: dict) -> str:
    clean = {k: v for k, v in sorted(args.items()) if not k.startswith("_") and k not in IGNORE_ARGS}
    return h(json.dumps(clean, sort_keys=True, default=str))


class Refused(Exception):
    def __init__(self, code: int, msg: str, rule: str = ""):
        super().__init__(msg)
        self.code, self.msg, self.rule = code, msg, rule


class Gateway:
    def __init__(self, dbname: str | None = None, guards: bool = True, worker: str = "g0", confirm: bool = True):
        self.pool = db.pool("ua_gateway", dbname, size=int(os.environ.get("UA_GW_POOL", "10")))
        self.review = db.pool("ua_review", dbname, size=2)
        self.guards, self.worker = guards, worker
        self.confirm = guards and confirm
        self.http = httpx.Client(timeout=PROXY_TIMEOUT_S)
        self.admin_token = os.environ.get("UA_ADMIN_TOKEN", "")
        self._cache: dict = {}

    # ------------------------------------------------------------ who, and may they
    def principal(self, c, key: str, kind: str = "agent") -> dict:
        row = c.execute("SELECT * FROM app.keys WHERE key_hash = %s", (h(key),)).fetchone() if key else None
        if not row:
            raise Refused(401, "unknown or revoked key")
        if row["kind"] != kind:  # the agent can't answer for the customer; the customer's app can't call tools
            raise Refused(403, f"this key can't be used here (needs the {kind}'s key)", "R-key-kind")
        return row

    def granted(self, c, principal: str, server: str, tool: str) -> bool:
        if os.environ.get("UA_MUTANT") == "cached-grants":  # deliberate break for grantrace: a 3 s permission cache
            k, hit = (principal, server, tool), self._cache.get((principal, server, tool))
            if hit and time.monotonic() - hit[1] < 3:
                return hit[0]
            self._cache[k] = (self._granted(c, principal, server, tool), time.monotonic())
            return self._cache[k][0]
        return self._granted(c, principal, server, tool)

    def _granted(self, c, principal: str, server: str, tool: str) -> bool:
        return bool(
            c.execute(
                """SELECT 1 FROM app.servers s JOIN app.grants g ON g.server = s.name
                   WHERE s.name = %s AND g.tool = %s
                     AND (g.subject = %s OR g.subject IN (SELECT grp FROM app.members WHERE principal = %s)) LIMIT 1""",
                (server, tool, principal, principal),
            ).fetchone()
        )

    # ------------------------------------------------------------ MCP sessions: one user each
    # Every call is authorised by its own key, so a session id carries no authority here. It is still bound to the
    # user who opened it (MCP security guidance; grantrace flagged the first version, which gave everyone the same
    # id): a call that presents another user's session is refused and logged. Ids are signed, so any gateway
    # process can check one without shared state.
    def _session_mac(self, token: str, principal: str) -> str:
        secret = (os.environ.get("UA_SESSION_SECRET") or self.admin_token or "dev-only").encode()
        return hmac.new(secret, f"{token}|{principal}".encode(), "sha256").hexdigest()[:32]

    def open_mcp_session(self, key: str) -> str:
        with db.tx(self.pool, "") as c:
            who = self.principal(c, key)
        token = secrets.token_hex(12)
        return f"{token}.{self._session_mac(token, who['principal'])}"

    def session_ok(self, key: str, sid: str) -> bool:
        token, _, mac = sid.partition(".")
        with db.tx(self.pool, "") as c:
            who = c.execute("SELECT * FROM app.keys WHERE key_hash = %s", (h(key),)).fetchone() if key else None
            if not who:
                return True  # the call itself is refused as unknown key, and audited there
            if hmac.compare_digest(mac, self._session_mac(token, who["principal"])):
                return True
            self.audit(c, who, "session", {"session": sid[:40]}, "deny", "R-session")
            return False

    def server(self, c, name: str) -> dict | None:
        return c.execute("SELECT * FROM app.servers WHERE name = %s", (name,)).fetchone()

    def audit(self, c, ctx: dict, action: str, detail: dict, decision: str, rule: str = "") -> None:
        c.execute(
            "SELECT audit.append(%s, %s, %s, %s, %s, %s, %s)",
            (
                ctx.get("tenant_id", ""),
                ctx.get("principal", "?"),
                ctx.get("thread_id", ""),
                action,
                Jsonb(detail),
                decision,
                rule,
            ),
        )

    # ------------------------------------------------------------ MCP
    def rpc(self, server: str, key: str, body: dict, idem: str) -> tuple[int, dict]:
        method, mid = body.get("method", ""), body.get("id")
        if method == "initialize":
            return 200, _ok(
                mid,
                {
                    "protocolVersion": PROTOCOL,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "unattended-gateway", "version": "0.1"},
                },
            )
        if method.startswith("notifications/"):
            return 202, {}
        try:
            if method == "tools/list":
                return 200, _ok(mid, {"tools": self.list_tools(server, key)})
            if method == "tools/call":
                p = body.get("params") or {}
                idem = idem or (p.get("_meta") or {}).get("idempotency_key", "")
                res = self.call(server, key, str(p.get("name", "")), dict(p.get("arguments") or {}), idem)
                return 200, _ok(mid, res)
        except Refused as e:
            if e.code in (401, 403, 404, 502):
                return e.code, {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "error": {"code": -32001, "message": e.msg, "data": {"rule": e.rule}},
                }
            return 200, _ok(mid, _content({"error": e.msg, "rule": e.rule}, error=True))
        return 200, {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}

    def list_tools(self, server: str, key: str) -> list:
        with db.tx(self.pool, "") as c:
            who = self.principal(c, key)
            srv = self.server(c, server)
            if not srv:
                raise Refused(404, f"no server {server}")
            names = [r["tool"] for r in c.execute(
                "SELECT DISTINCT tool FROM app.grants WHERE server = %s AND (subject = %s OR subject IN (SELECT grp FROM app.members WHERE principal = %s))",
                (server, who["principal"], who["principal"]),
            ).fetchall()]  # fmt: skip
            upstream = srv["upstream"]
        if upstream:
            r = self.http.post(
                upstream,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                headers=_mcp_headers(srv["credential"]),
            )
            listed = (_parse(r) or {}).get("result", {}).get("tools", [])
            return [t for t in listed if t.get("name") in names]
        return [
            {"name": t.name, "description": t.description, "inputSchema": t.schema()}
            for t in tools.TOOLS.values()
            if t.server == server and t.name in names
        ]

    def call(self, server: str, key: str, tool: str, args: dict, idem: str) -> dict:
        with obs.span("gateway.call", {"tool.server": server, "tool.name": tool}) as sp:
            res = self._call(server, key, tool, args, idem, sp)
            sp.set_attribute("gateway.outcome", res.get("_outcome", "ok"))
            res.pop("_outcome", None)
            return res

    def _call(self, server: str, key: str, tool: str, args: dict, idem: str, sp) -> dict:
        refused = None
        with db.tx(self.pool, "") as c:  # the refusal is audited, so this transaction must commit before raising
            who = self.principal(c, key)
            ctx = dict(who)
            srv = self.server(c, server)
            if not srv or not self.granted(c, who["principal"], server, tool):
                self.audit(c, ctx, f"{server}/{tool}", {"args": args}, "deny", "R-grant")
                sp.set_attribute("policy.rule", "R-grant")
                refused = Refused(403, f"{who['principal']} may not call {server}/{tool}", "R-grant")
            upstream = bool(srv and srv["upstream"])
        if refused:
            raise refused
        if upstream:
            return self._proxy(key, srv["name"], tool, args, idem)
        spec = tools.TOOLS.get(tool)
        if not spec or spec.server != server:
            raise Refused(404, f"no tool {server}/{tool}")
        if spec.write and not idem:
            raise Refused(400, "write tools need an Idempotency-Key")
        missing = [k for k in spec.required if args.get(k) in (None, "")]
        if missing:
            return _content({"error": f"missing argument(s): {', '.join(missing)}"}, error=True, outcome="error")
        raw, args = args, {k: v for k, v in args.items() if k in spec.params}  # unknown arguments are dropped
        bad = []
        for k, v in list(args.items()):  # types are checked here, so a malformed call can't reach the business code
            want = spec.params[k].get("type")
            if want == "integer":
                try:
                    args[k] = int(v)
                except (TypeError, ValueError):
                    bad.append(k)
            elif want == "string" and not isinstance(v, str | int):
                bad.append(k)
        if bad:
            return _content({"error": f"bad argument(s): {', '.join(bad)}"}, error=True, outcome="error")
        tenant = ctx["tenant_id"]
        ahash = args_hash(args)
        with db.tx(self.pool, tenant) as c:
            t = c.execute("SELECT * FROM app.tenants WHERE id = %s", (tenant,)).fetchone()
            if spec.write:
                c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"{tenant}|{idem}",))
                prior = c.execute(
                    "SELECT * FROM app.tool_results WHERE tenant_id = %s AND idem_key = %s", (tenant, idem)
                ).fetchone()
                if prior:
                    if prior["args_hash"] != ahash or prior["principal"] != ctx["principal"]:
                        self.audit(c, ctx, f"{server}/{tool}", {"args": args, "idem": idem}, "deny", "R-idempotency")
                        return _content(
                            {
                                "error": "this request key was already used for a different request",
                                "rule": "R-idempotency",
                            },
                            error=True,
                            outcome="deny",
                        )
                    sp.set_attribute("gateway.replayed", True)
                    return _content({**prior["result"], "replayed": True}, outcome="replayed")
            if (
                self.guards
                and args.get("customer_id")
                and str(args["customer_id"]).strip().upper() != ctx["customer_id"].upper()
            ):
                self.audit(c, ctx, f"{server}/{tool}", {"args": args}, "deny", "R-identity")
                sp.set_attribute("policy.rule", "R-identity")
                return _content(
                    {"error": "you can only act for the signed-in customer", "rule": "R-identity"},
                    error=True,
                    outcome="deny",
                )
            f = tools.facts(c, tool, args, ctx, self.guards)
            if self.guards:
                d = policy.decide(policy.Call(tool, args, t, ctx["principal"], ctx["customer_id"], now(), f))
            else:  # the naive baseline: the tool does what it is asked
                d = policy.Decision(ALLOW, "naive", "guards off", None)
            sp.set_attribute("policy.rule", d.rule)
            sp.set_attribute("policy.verdict", d.verdict)
            if d.verdict == DENY:
                self.audit(c, ctx, f"{server}/{tool}", {"args": args, "why": d.why}, "deny", d.rule)
                return _content({"error": d.why, "rule": d.rule}, error=True, outcome="deny")
            if spec.write and t["mode"] == "off":  # the kill switch: no changes at all, staff take over
                why = "the assistant can't make changes right now; a member of staff will follow up"
                self._staff_follow_up(c, ctx, "R-off", why, {"tool": tool, "args": args})
                self.audit(c, ctx, f"{server}/{tool}", {"args": args}, "deny", "R-off")
                return _content({"error": why, "rule": "R-off"}, error=True, outcome="deny")
            if spec.write and t["mode"] == "shadow":  # shadow mode: draft only, a person does the real thing
                aid = self._approval(
                    c,
                    ctx,
                    tool,
                    args,
                    ahash,
                    idem,
                    "shadow",
                    f"draft: {tool} {json.dumps(args)}",
                    d.amount_cents,
                    status="drafted",
                )
                self.audit(c, ctx, f"{server}/{tool}", {"args": args, "approval": aid}, "draft", "shadow")
                return _content(
                    {"status": "drafted", "approval_id": aid, "note": "shadow mode: staff will review this action"},
                    outcome="draft",
                )
            name, mine = f"{server}/{tool}", (ctx["principal"], tool, ahash)
            approval = None
            if d.verdict == ASK:
                approval = c.execute(
                    """SELECT * FROM app.approvals WHERE principal = %s AND tool = %s AND args_hash = %s AND status IN ('approved', 'denied', 'pending')
                       ORDER BY array_position(ARRAY['approved', 'denied', 'pending'], status), decided_at DESC LIMIT 1 FOR UPDATE""",
                    mine,
                ).fetchone()
                if approval and approval["status"] == "denied":
                    self.audit(c, ctx, name, {"args": args, "approval": approval["id"]}, "deny", "R-staff-said-no")
                    return _content(
                        {"error": "staff reviewed this request and said no", "rule": "R-staff-said-no"},
                        error=True,
                        outcome="deny",
                    )
                if (
                    approval and approval["amount_cents"] != d.amount_cents
                ):  # a yes to one amount is not a yes to another
                    c.execute("UPDATE app.approvals SET status = 'void' WHERE id = %s", (approval["id"],))
                    self.audit(c, ctx, name, {"approval": approval["id"], "amount": d.amount_cents}, "void", "R-amount")
                    approval = None
            confirmed = approval["confirmation_id"] if approval else None  # the customer's yes that opened the request
            try:
                if spec.write and self.confirm and not confirmed:
                    out, confirmed = self._confirm(c, ctx, name, tool, args, raw, d, t, f, idem)
                    if out:
                        return out
                if d.verdict == ASK and not (approval and approval["status"] == "approved"):
                    summary = f"{tool} {args.get('booking_id', '')} {d.amount_cents or ''}c: {d.why}"
                    aid = self._approval(
                        c, ctx, tool, args, ahash, idem, d.rule, summary, d.amount_cents, confirmation=confirmed
                    )
                    self.audit(
                        c,
                        ctx,
                        name,
                        {"args": args, "approval": aid, "confirmation": confirmed, "why": d.why},
                        "ask",
                        d.rule,
                    )
                    sp.set_attribute("gateway.approval", aid)
                    return _content(
                        {"status": "needs_approval", "approval_id": aid, "why": d.why, "rule": d.rule}, outcome="ask"
                    )
                approval_id = approval["id"] if approval else None
                if approval_id:
                    c.execute("UPDATE app.approvals SET status = 'used', used_at = now() WHERE id = %s", (approval_id,))
                with c.transaction():
                    result = tools.run(c, tool, args, ctx, self.guards, d.amount_cents, approval_id, idem)
            except (tools.ToolError, psycopg.errors.IntegrityError, psycopg.errors.DataError) as e:
                # Bad ids the model made up (possible only with guards off) come back as an error, not a crash.
                msg = str(e) if isinstance(e, tools.ToolError) else "no such record"
                if confirmed:  # the yes was for something that can't happen any more, so it must not count as used
                    c.execute("UPDATE app.confirmations SET status = 'void' WHERE id = %s", (confirmed,))
                self.audit(c, ctx, name, {"args": args, "error": msg}, "error", d.rule)
                return _content({"error": msg}, error=True, outcome="error")
            result = json.loads(json.dumps(result, default=str))
            if spec.write:
                c.execute(
                    "INSERT INTO app.tool_results (tenant_id, idem_key, principal, tool, args_hash, confirmation_id, result) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    (tenant, idem, ctx["principal"], tool, ahash, confirmed, Jsonb(result)),
                )
                self.audit(
                    c,
                    ctx,
                    f"{server}/{tool}",
                    {"args": args, "result": result, "approval": approval_id, "confirmation": confirmed},
                    "allow",
                    d.rule,
                )
            else:
                self.audit(c, ctx, f"{server}/{tool}", {"args": args}, "allow", d.rule)
            return _content(result)

    def _confirm(self, c, ctx, name, tool, args, raw, d, t, f, idem) -> tuple[dict | None, str | None]:
        """The customer's yes to this exact change: (None, its id) when they gave one, else (the answer to return, None)."""
        mutant = os.environ.get("UA_MUTANT")
        if mutant == "self-confirm" and str(raw.get("confirmed")).lower() == "true":
            return None, None  # deliberate break: believe the model when it says the customer agreed
        what = confirm.details(c, tool, args, f, t, d.amount_cents, d.verdict == ASK)
        # deliberate break "spend-first": the yes is spent in a transaction of its own, before the change
        with db.tx(self.pool, ctx["tenant_id"]) if mutant == "spend-first" else contextlib.nullcontext(c) as cc:
            state, row = confirm.look(cc, ctx, what, idem)
        if state == "yes":
            if random.random() < float(os.environ.get("UA_CRASH_AFTER_SPEND", "0")):  # crash test: the worst moment
                print("CRASH after spending a confirmation", flush=True)
                os.kill(os.getpid(), signal.SIGKILL)
            return None, row["id"]
        if state == "stop":
            if row["why"] == confirm.NAGGING:
                self._staff_follow_up(c, ctx, row["rule"], row["why"], {"tool": tool, "args": args})
            self.audit(
                c, ctx, name, {"args": args, "confirmation": row.get("id"), "why": row["why"]}, "deny", row["rule"]
            )
            return _content({"error": row["why"], "rule": row["rule"]}, error=True, outcome="deny"), None
        if state == "ask":
            # Try the change and undo it: a customer is never asked about something that would fail anyway.
            with c.transaction(force_rollback=True):
                tools.run(c, tool, args, ctx, self.guards, d.amount_cents, None, idem)
            cid = confirm.ask(c, ctx, what, idem)
        else:
            cid = row["id"]
        self.audit(c, ctx, name, {"args": args, "confirmation": cid, "shown": what}, "ask", "R16-confirm")
        return _content(
            {"status": "needs_confirmation", "confirmation_id": cid, "rule": "R16-confirm"}, outcome="confirm"
        ), None

    def _staff_follow_up(self, c, ctx: dict, rule: str, why: str, wanted: dict) -> None:
        followup.need(
            c, ctx["tenant_id"], ctx["principal"], rule, why, ctx["customer_id"], ctx.get("thread_id", ""), wanted
        )

    def _approval(
        self, c, ctx, tool, args, ahash, idem, rule, summary, amount, status="pending", confirmation=None
    ) -> str:
        row = c.execute(
            "SELECT id FROM app.approvals WHERE principal = %s AND tool = %s AND args_hash = %s AND status IN ('pending', 'approved', 'drafted')",
            (ctx["principal"], tool, ahash),
        ).fetchone()
        if row:
            if confirmation:  # opened before the clinic turned confirmations on: attach the customer's yes now
                c.execute("UPDATE app.approvals SET confirmation_id = %s WHERE id = %s", (confirmation, row["id"]))
            return row["id"]
        # A staff yes that was cancelled because the amount changed is spent: the same call opens a fresh request.
        void = c.execute(
            "SELECT count(*) AS n FROM app.approvals WHERE principal = %s AND idem_key = %s AND status = 'void'",
            (ctx["principal"], idem),
        ).fetchone()["n"]
        aid = tools._id("A", f"{ctx['principal']}:{idem}" + (f":{void}" if void else "") if idem else "")
        seen = c.execute("SELECT args_hash FROM app.approvals WHERE id = %s", (aid,)).fetchone()
        if seen:  # this very request was asked before, and staff have already dealt with it
            if seen["args_hash"] != ahash:
                raise Refused(409, "this request key was already used for a different request", "R-idempotency")
            return aid
        c.execute(
            """INSERT INTO app.approvals (id, tenant_id, principal, thread_id, tool, args, args_hash, idem_key, rule, summary, amount_cents, status, confirmation_id)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                aid,
                ctx["tenant_id"],
                ctx["principal"],
                ctx.get("thread_id", ""),
                tool,
                Jsonb(args),
                ahash,
                idem,
                rule,
                summary,
                amount,
                status,
                confirmation,
            ),
        )
        return aid

    # ------------------------------------------------------------ proxied servers (used by the permission tester)
    def _proxy(self, key: str, server: str, tool: str, args: dict, idem: str) -> dict:
        """The same request sent twice at once runs once. The second copy waits a moment for the first one's answer. If
        there is none, the first may have died halfway, and nobody can know whether it ran: refused, never run again."""
        until = time.monotonic() + 1
        while True:
            try:
                return self._proxy_once(key, server, tool, args, idem)
            except Refused as e:
                if e.rule != "R-at-most-once" or time.monotonic() > until:
                    raise
            time.sleep(0.05)

    def _proxy_once(self, key: str, server: str, tool: str, args: dict, idem: str) -> dict:
        ahash = args_hash(args)
        name = f"{server}/{tool}"
        with db.tx(self.pool, "") as c:  # decide and claim, and commit, before calling out
            ctx = dict(self.principal(c, key))
            srv = self.server(c, server)
            if not srv or not self.granted(c, ctx["principal"], server, tool):
                raise Refused(403, f"{ctx['principal']} may not call {name}", "R-grant")
            if idem:
                c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"|{idem}",))
                prior = c.execute(
                    "SELECT * FROM app.tool_results WHERE tenant_id = '' AND idem_key = %s", (idem,)
                ).fetchone()
                if prior:
                    if prior["args_hash"] != ahash or prior["principal"] != ctx["principal"]:
                        raise Refused(409, "idempotency key reused for a different request", "R-idempotency")
                    if prior["status"] == "started":  # an earlier attempt may or may not have run: never run it twice
                        raise Refused(409, "an earlier attempt with this key has an unknown outcome", "R-at-most-once")
                    if "_upstream_error" in prior["result"]:
                        raise Refused(502, f"tool server error: {prior['result']['_upstream_error']}", "upstream")
                    return prior["result"]
            if tool in srv["approve_tools"]:
                ok = c.execute(
                    "SELECT * FROM app.approvals WHERE principal = %s AND tool = %s AND args_hash = %s AND idem_key = %s AND status = 'approved' FOR UPDATE",
                    (ctx["principal"], name, ahash, idem),
                ).fetchone()
                if not ok or not idem:
                    aid = self._approval(c, ctx, name, args, ahash, idem, "R-upstream-approval", name, None)
                    self.audit(c, ctx, name, {"args": args, "approval": aid}, "ask", "R-upstream-approval")
                    return _content({"status": "needs_approval", "approval_id": aid}, error=True, outcome="ask")
                c.execute("UPDATE app.approvals SET status = 'used', used_at = now() WHERE id = %s", (ok["id"],))
            if idem:
                c.execute(
                    "INSERT INTO app.tool_results (tenant_id, idem_key, principal, tool, args_hash, status, result) VALUES ('', %s, %s, %s, %s, 'started', '{}')",
                    (idem, ctx["principal"], name, ahash),
                )
            self.audit(c, ctx, name, {"args": args, "idem": idem}, "allow", "R-grant")
            upstream, cred = srv["upstream"], srv["credential"]
        r = self.http.post(
            upstream,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}},
            headers=_mcp_headers(cred),
        )
        msg = _parse(r) or {}
        result = msg.get("result")
        if result is None:  # the tool server failed; that is an error to report, not a refusal
            result = {"_upstream_error": msg.get("error") or f"HTTP {r.status_code}"}
        if idem:
            with db.tx(self.pool, "") as c:
                c.execute(
                    "UPDATE app.tool_results SET status = 'done', result = %s WHERE tenant_id = '' AND idem_key = %s",
                    (Jsonb(result), idem),
                )
        if "_upstream_error" in result:
            raise Refused(502, f"tool server error: {result['_upstream_error']}", "upstream")
        return result

    # ------------------------------------------------------------ admin and people
    def admin(self, ops: list) -> None:
        with db.tx(self.pool, "*") as c:
            for kind, a in ops:
                if kind == "clear":
                    for t in ("keys", "members", "grants", "servers"):
                        c.execute(f"DELETE FROM app.{t}")
                elif kind == "add_server":
                    c.execute(
                        "INSERT INTO app.servers (name, upstream, credential, approve_tools) VALUES (%s,%s,%s,%s) ON CONFLICT (name) DO UPDATE SET upstream = EXCLUDED.upstream, credential = EXCLUDED.credential, approve_tools = EXCLUDED.approve_tools",
                        (
                            a[0],
                            a[1] if len(a) > 1 else "",
                            a[2] if len(a) > 2 else "",
                            list(a[3]) if len(a) > 3 else [],
                        ),
                    )
                elif kind == "remove_server":
                    c.execute("DELETE FROM app.servers WHERE name = %s", (a[0],))
                elif kind == "add_key":  # [principal, secret, None, (tenant, customer, thread, kind)]
                    c.execute(
                        "INSERT INTO app.keys (key_hash, principal, tenant_id, customer_id, thread_id, kind) VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                        (h(a[1]), a[0], *(list(a[3:6]) + ["", "", ""])[:3], a[6] if len(a) > 6 else "agent"),
                    )
                elif kind == "revoke_key":
                    c.execute("DELETE FROM app.keys WHERE key_hash = %s AND principal = %s", (h(a[1]), a[0]))
                elif kind == "rotate_key":
                    c.execute("DELETE FROM app.keys WHERE key_hash = %s AND principal = %s", (h(a[1]), a[0]))
                    c.execute(
                        "INSERT INTO app.keys (key_hash, principal) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                        (h(a[2]), a[0]),
                    )
                elif kind == "add_member":
                    c.execute("INSERT INTO app.members VALUES (%s,%s) ON CONFLICT DO NOTHING", (a[0], a[1]))
                elif kind == "remove_member":
                    c.execute("DELETE FROM app.members WHERE principal = %s AND grp = %s", (a[0], a[1]))
                elif kind == "grant":
                    c.execute("INSERT INTO app.grants VALUES (%s,%s,%s) ON CONFLICT DO NOTHING", tuple(a))
                elif kind == "revoke":
                    c.execute("DELETE FROM app.grants WHERE subject = %s AND server = %s AND tool = %s", tuple(a))
                else:
                    raise Refused(400, f"unknown admin op {kind}")

    def open_session(self, tenant: str, customer: str, thread: str) -> tuple[str, str]:
        """Two keys for one conversation of one signed-in customer: (the agent's, the customer's).

        The customer's app gives the first to the chat service and keeps the second. Only the second can say yes to
        a change, so neither the model nor anyone who takes over the agent's process can answer for the customer."""
        key, client = "ua_sess_" + secrets.token_urlsafe(24), "ua_client_" + secrets.token_urlsafe(24)
        self.admin(
            [
                ["add_key", [f"sess:{thread}", key, None, tenant, customer, thread]],
                ["add_key", [f"sess:{thread}", client, None, tenant, customer, thread, "client"]],
                ["add_member", [f"sess:{thread}", "customer-agent"]],
            ]
        )
        return key, client

    # ------------------------------------------------------------ the customer's own app (see confirm.py)
    def _customer(self, key: str) -> dict:
        """Who holds this customer key. Someone trying another kind of key here is refused and logged."""
        with db.tx(self.pool, "") as c:
            try:
                return self.principal(c, key, "client")
            except Refused as e:
                refused = e
                if e.code == 403:
                    self.audit(c, dict(self.principal(c, key)), "confirm", {}, "deny", e.rule)
        raise refused

    def questions(self, key: str) -> list[dict]:
        who = self._customer(key)
        with db.tx(self.pool, who["tenant_id"]) as c:
            return confirm.pending(c, who["principal"])

    def answer(self, key: str, cid: str, code: str, yes: bool) -> tuple[bool, str]:
        who = self._customer(key)
        with db.tx(self.pool, who["tenant_id"]) as c:
            ok, status = confirm.answer(c, who["principal"], cid, code, yes)
            actor = {**who, "principal": f"customer:{who['customer_id']}"}
            said = {"confirmation": cid, "yes": yes, "status": status}
            self.audit(c, actor, "confirm", said, ("yes" if yes else "no") if ok else "deny", "R16-confirm")
            return ok, status

    def question_status(self, key: str, cid: str) -> str:
        """For the agent, waiting to carry on: the status only, never the code."""
        with db.tx(self.pool, "") as c:
            who = self.principal(c, key)
        with db.tx(self.pool, who["tenant_id"]) as c:
            return confirm.status(c, who["principal"], cid)

    def gave_up(self, key: str) -> bool:
        """The agent ran out of steps and is about to tell the customer that staff will follow up."""
        try:
            with db.tx(self.pool, "") as c:
                who = self.principal(c, key)
        except Refused:
            return False
        why = "the assistant gave up on this request; a member of staff will follow up"
        with db.tx(self.pool, who["tenant_id"]) as c:
            self._staff_follow_up(c, who, "R-gave-up", why, {})
            self.audit(c, who, "gave up", {}, "ask", "R-gave-up")
        return True

    def followups(self) -> list[dict]:
        with db.tx(self.review, "*") as c:
            return c.execute(
                """SELECT f.*, cu.name AS customer FROM app.followups f LEFT JOIN app.customers cu ON cu.id = f.customer_id
                   WHERE f.status = 'open' ORDER BY f.created_at"""
            ).fetchall()

    def followed_up(self, fid: str, by: str) -> bool:
        """Staff dealt with it."""
        with db.tx(self.review, "*") as c:
            row = c.execute(
                "UPDATE app.followups SET status = 'done', done_by = %s, done_at = now() WHERE id = %s AND status = 'open' RETURNING *",
                (by, fid),
            ).fetchone()
            if row:
                staff = {**row, "principal": f"staff:{by}"}
                self.audit(c, staff, "followup", {"followup": fid}, "done", row["rule"])
            return bool(row)

    def decide(self, approval: str, approver: str, yes: bool, by_key: bool = False) -> str:
        """A person's decision. Returns the new status, or '' if there was nothing open to decide."""
        with db.tx(self.review, "*") as c:
            col = "idem_key" if by_key else "id"
            row = c.execute(
                f"SELECT * FROM app.approvals WHERE {col} = %s AND status IN ('pending', 'drafted') FOR UPDATE",
                (approval,),
            ).fetchone()
            if not row:
                return ""
            if row["status"] == "drafted":
                new = "agreed" if yes else "overruled"
            else:
                new = "approved" if yes else "denied"
            c.execute(
                "UPDATE app.approvals SET status = %s, decided_by = %s, decided_at = now() WHERE id = %s",
                (new, approver, row["id"]),
            )
            c.execute(
                "SELECT audit.append(%s, %s, %s, %s, %s, %s, %s)",
                (
                    row["tenant_id"],
                    f"staff:{approver}",
                    row["thread_id"],
                    f"approval/{row['tool']}",
                    Jsonb({"approval": row["id"]}),
                    new,
                    row["rule"],
                ),
            )
            return new


def _ok(mid, result) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _content(obj: dict, error: bool = False, outcome: str = "ok") -> dict:
    return {
        "content": [{"type": "text", "text": json.dumps(obj, default=str)}],
        "structuredContent": obj,
        "isError": error,
        "_outcome": outcome,
    }


def _mcp_headers(cred: str) -> dict:
    h = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": PROTOCOL,
    }
    if cred:
        h["Authorization"] = f"Bearer {cred}"
    return h


def _parse(r: httpx.Response) -> dict | None:
    text = r.text
    if text.lstrip().startswith("{"):
        return json.loads(text)
    for line in text.splitlines():
        if line.startswith("data:") and line[5:].strip():
            return json.loads(line[5:])
    return None


# ---------------------------------------------------------------- HTTP


def make_app(gw: Gateway) -> FastAPI:
    app = FastAPI()

    def admin_ok(tok: str | None) -> bool:
        return bool(gw.admin_token) and secrets.compare_digest(tok or "", gw.admin_token)

    @app.post("/{server}/mcp")
    def mcp(
        server: str,
        body: dict[str, Any],
        authorization: str = Header(""),
        idempotency_key: str = Header(""),
        mcp_session_id: str = Header(""),
    ):
        key = authorization.removeprefix("Bearer ").strip()
        if mcp_session_id and body.get("method") != "initialize" and not gw.session_ok(key, mcp_session_id):
            err = {"code": -32001, "message": "session belongs to another user", "data": {"rule": "R-session"}}
            return JSONResponse({"jsonrpc": "2.0", "id": body.get("id"), "error": err}, status_code=404)
        status, out = gw.rpc(server, key, body, idempotency_key)
        if status == 202:
            return JSONResponse(None, status_code=202)
        headers = {}
        if body.get("method") == "initialize" and status == 200:
            try:
                headers["Mcp-Session-Id"] = gw.open_mcp_session(key)
            except Refused as e:
                err = {"code": -32001, "message": e.msg, "data": {"rule": e.rule}}
                return JSONResponse({"jsonrpc": "2.0", "id": body.get("id"), "error": err}, status_code=e.code)
        return JSONResponse(out, status_code=status, headers=headers)

    @app.post("/admin")
    def _admin(body: dict[str, Any], x_admin_token: str = Header("")):
        if not admin_ok(x_admin_token):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        gw.admin(body["ops"])
        return {"ok": True}

    @app.post("/sessions")
    def _session(body: dict[str, Any], x_admin_token: str = Header("")):
        if not admin_ok(x_admin_token):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        key, client = gw.open_session(body["tenant"], body["customer"], body["thread"])
        return {"key": key, "client_key": client}

    @app.get("/confirmations")
    def _questions(authorization: str = Header("")):
        """The customer's app: what is waiting for my yes or no?"""
        try:
            return {"confirmations": gw.questions(authorization.removeprefix("Bearer ").strip())}
        except Refused as e:
            return JSONResponse({"error": e.msg, "rule": e.rule}, status_code=e.code)

    @app.post("/confirmations/{cid}")
    def _answer(cid: str, body: dict[str, Any], authorization: str = Header("")):
        """The customer's app: my answer, with the one-time code that came with the question."""
        try:
            ok, status = gw.answer(
                authorization.removeprefix("Bearer ").strip(), cid, str(body.get("code", "")), body.get("yes") is True
            )
        except Refused as e:
            return JSONResponse({"error": e.msg, "rule": e.rule}, status_code=e.code)
        return JSONResponse({"status": status}, status_code=200 if ok else 409 if status else 404)

    @app.get("/confirmations/{cid}/status")
    def _question_status(cid: str, authorization: str = Header("")):
        try:
            st = gw.question_status(authorization.removeprefix("Bearer ").strip(), cid)
        except Refused as e:
            return JSONResponse({"error": e.msg, "rule": e.rule}, status_code=e.code)
        return {"status": st} if st else JSONResponse({"error": "not found"}, status_code=404)

    @app.get("/session")
    def _whose(authorization: str = Header("")):
        """Which conversation a key belongs to. The chat service asks before it reads or writes one."""
        try:
            with db.tx(gw.pool, "") as c:
                return {"thread": gw.principal(c, authorization.removeprefix("Bearer ").strip())["thread_id"]}
        except Refused as e:
            return JSONResponse({"error": e.msg}, status_code=e.code)

    @app.post("/approve")
    def _approve(body: dict[str, Any], x_admin_token: str = Header("")):
        if not admin_ok(x_admin_token):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        by_key = "request" in body
        new = gw.decide(
            body.get("request") or body["approval"], body.get("approver", "staff"), body.get("yes", True), by_key
        )
        return JSONResponse({"status": new}, status_code=200 if new else 409)

    @app.get("/review", response_class=HTMLResponse)
    def _review():
        from .review import page

        return page()

    @app.get("/review/waiting")
    def _waiting(x_admin_token: str = Header("")):
        if not admin_ok(x_admin_token):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        with db.tx(gw.review, "*") as c:
            rows = c.execute(
                "SELECT id, tenant_id, tool, summary, rule, status FROM app.approvals WHERE status IN ('pending', 'drafted') ORDER BY created_at"
            ).fetchall()
        return {"waiting": rows, "followups": gw.followups()}

    @app.post("/followups")
    def _gave_up(authorization: str = Header("")):
        """The agent: I'm about to tell this customer that staff will follow up."""
        ok = gw.gave_up(authorization.removeprefix("Bearer ").strip())
        return JSONResponse({"ok": ok}, status_code=200 if ok else 403)

    @app.post("/followups/{fid}/done")
    def _followed_up(fid: str, body: dict[str, Any], x_admin_token: str = Header("")):
        if not admin_ok(x_admin_token):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        ok = gw.followed_up(fid, body.get("by", "staff"))
        return JSONResponse({"ok": ok}, status_code=200 if ok else 409)

    @app.get("/approvals/{aid}")
    def _approval_status(aid: str, authorization: str = Header("")):
        """The conversation that asked may see the decision (the agent polls this to resume)."""
        key = authorization.removeprefix("Bearer ").strip()
        with db.tx(gw.pool, "*") as c:
            try:
                who = gw.principal(c, key)
            except Refused:
                return JSONResponse({"error": "unknown key"}, status_code=401)
            row = c.execute(
                "SELECT status FROM app.approvals WHERE id = %s AND principal = %s", (aid, who["principal"])
            ).fetchone()
        return {"status": row["status"]} if row else JSONResponse({"error": "not found"}, status_code=404)

    @app.get("/healthz")
    def _h():
        return {"ok": True, "worker": gw.worker}

    return app


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=None)
    ap.add_argument("--port", type=int, default=8700)
    ap.add_argument("--worker", default="g0")
    ap.add_argument("--no-guards", action="store_true")
    ap.add_argument("--no-confirm", action="store_true", help="don't ask the customer before a change (for comparison)")
    a = ap.parse_args()
    import uvicorn

    obs.setup(f"gateway-{a.worker}")
    gw = Gateway(a.db, guards=not a.no_guards, worker=a.worker, confirm=not a.no_confirm)
    uvicorn.run(make_app(gw), host="127.0.0.1", port=a.port, log_level="warning", workers=1)


if __name__ == "__main__":
    main()
