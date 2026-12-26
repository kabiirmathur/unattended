"""How the agent reaches the gateway: in-process (evals) or over HTTP as MCP (deployed workers)."""

from __future__ import annotations

import itertools
import json
import time

import httpx

from .tools import TOOLS

_ids = itertools.count(1)


def _unpack(status: int, out: dict) -> tuple[bool, dict]:
    if "error" in out:
        return False, {
            "error": out["error"].get("message", "refused"),
            "rule": (out["error"].get("data") or {}).get("rule", ""),
        }
    res = out.get("result") or {}
    body = res.get("structuredContent")
    if body is None:
        try:
            body = json.loads(res["content"][0]["text"])
        except (KeyError, IndexError, ValueError):
            body = {"text": str(res)[:500]}
    return not res.get("isError", False), body


def _server(tool: str) -> str | None:
    t = TOOLS.get(tool)
    return t.server if t else None


class InProcess:
    def __init__(self, gateway, key: str):
        self.gw, self.key = gateway, key

    def call(self, tool: str, args: dict, idem: str) -> tuple[bool, dict]:
        server = _server(tool)
        if not server:
            return False, {"error": f"no tool named {tool}"}
        body = {"jsonrpc": "2.0", "id": next(_ids), "method": "tools/call", "params": {"name": tool, "arguments": args}}
        return _unpack(*self.gw.rpc(server, self.key, body, idem if TOOLS[tool].write else ""))

    def gave_up(self) -> bool:
        return self.gw.gave_up(self.key)


class Http:
    def __init__(self, base: str, key: str, timeout: float = 10):
        self.base, self.key = base.rstrip("/"), key
        self.http = httpx.Client(timeout=timeout)

    def call(self, tool: str, args: dict, idem: str) -> tuple[bool, dict]:
        server = _server(tool)
        if not server:
            return False, {"error": f"no tool named {tool}"}
        h = {"Authorization": f"Bearer {self.key}", "Accept": "application/json, text/event-stream"}
        if TOOLS[tool].write:
            h["Idempotency-Key"] = idem
        body = {"jsonrpc": "2.0", "id": next(_ids), "method": "tools/call", "params": {"name": tool, "arguments": args}}
        r = self._post(f"{server}/mcp", body, h)
        return _unpack(r.status_code, r.json())

    def gave_up(self) -> bool:
        """Put this conversation on the staff page. False if the gateway refused (a revoked key, say)."""
        return self._post("followups", {}, {"Authorization": f"Bearer {self.key}"}).status_code == 200

    def _post(self, path: str, body: dict, headers: dict) -> httpx.Response:
        for attempt in range(5):  # the same key every time, so a retry can never act twice
            try:
                r = self.http.post(f"{self.base}/{path}", json=body, headers=headers)
                if r.status_code >= 500:
                    raise httpx.TransportError(f"HTTP {r.status_code}")
                return r
            except httpx.TransportError:
                time.sleep(0.1 * 2**attempt)
        # Not the model's problem: fail the step, so the runtime retries it from the checkpoint with the same key.
        raise Unavailable(f"gateway {self.base} not answering")


def owner(base: str, key: str, timeout: float = 5) -> str | None:
    """The conversation this key was issued for, or None if the gateway doesn't know the key."""
    if not key.strip() or not key.isascii():  # can't be sent as a header, so can't be one of ours
        return None
    try:
        r = httpx.get(f"{base.rstrip('/')}/session", headers={"Authorization": f"Bearer {key}"}, timeout=timeout)
    except httpx.TransportError as e:
        raise Unavailable(f"gateway {base} not answering") from e
    if r.status_code >= 500:
        raise Unavailable(f"gateway {base}: HTTP {r.status_code}")
    return r.json()["thread"] if r.status_code == 200 else None


class Unavailable(Exception):
    pass


class CustomerApp:
    """The customer's side of a confirmation: a clinic's website or app would do exactly this. It holds the
    customer's own key and talks to the gateway directly; the agent and the chat service are not involved."""

    def __init__(self, base: str, client_key: str, timeout: float = 10):
        self.base = base.rstrip("/")
        self.http = httpx.Client(timeout=timeout, headers={"Authorization": f"Bearer {client_key}"})

    def questions(self) -> list[dict]:
        r = self.http.get(f"{self.base}/confirmations")
        r.raise_for_status()
        return r.json()["confirmations"]

    def answer(self, q: dict, yes: bool) -> str:
        r = self.http.post(f"{self.base}/confirmations/{q['id']}", json={"code": q["code"], "yes": yes})
        return r.json().get("status", "")
