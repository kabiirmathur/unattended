"""A scripted stand-in for the model, for tests of the machinery (crashes, load), not of the model.

It reads the customer's last message for booking and slot ids and does the obvious thing, one tool per step,
exactly as a good model would. Same input, same output, every run, so a crash test that fails points at the
system, never at the model.
"""

from __future__ import annotations

import json
import re
import time

from .llm import Reply


class ScriptedLLM:
    model = "scripted"

    def __init__(self, think_ms: float = 0.0):
        self.think_ms = think_ms
        self.calls = 0

    def chat(self, messages: list, schema=None, temperature: float = 0.0, seed: int = 0, tag: str = "") -> Reply:
        self.calls += 1
        if self.think_ms:
            time.sleep(self.think_ms / 1000)
        # the conversation since the customer last spoke
        last = max(
            i
            for i, m in enumerate(messages)
            if m["role"] == "user" and not m["content"].startswith(("Result of", "(system)"))
        )
        ask = messages[last]["content"]
        since = messages[last + 1 :]
        results = {}
        for m in since:
            if m["role"] == "user" and m["content"].startswith("Result of "):
                tool = m["content"][len("Result of ") :].split(":", 1)[0]
                results[tool] = m["content"]
        approved = any(m["content"].startswith("(system) Staff approved") for m in since)
        refused = any("said no" in m["content"] for m in since if m["role"] == "user")
        b = re.search(r"\bB-\d+\b", ask)
        t = re.search(r"\bT\d+\b", ask)

        def act(action: str, **args) -> Reply:
            return Reply(json.dumps({"action": action, "args": args}), 0, 0, self.think_ms)

        def say(text: str) -> Reply:
            return Reply(json.dumps({"action": "reply", "args": {}, "message": text}), 0, 0, self.think_ms)

        if refused:
            return say("Staff reviewed the refund and said no. Sorry about that.")
        low = ask.lower()
        if b and "cancel" in low:
            if "cancel" not in results:
                return act("cancel", booking_id=b.group(0))
            if "refund" in low and ("refund_deposit" not in results or approved):
                if approved and results.get("refund_deposit", "").count("refund_id"):
                    return say(f"Booking {b.group(0)} is cancelled and the deposit refund is on its way.")
                if "refund_deposit" in results and not approved:
                    return say(f"Booking {b.group(0)} is cancelled. The refund is with staff for review.")
                return act("refund_deposit", booking_id=b.group(0), reason="customer cancelled")
            return say(f"Booking {b.group(0)} is cancelled.")
        if t and "book" in low:
            if "book" not in results:
                return act("book", slot_id=t.group(0))
            return say("Booked." if "booking_id" in results["book"] else "That slot is gone; shall I look for another?")
        return say("How can I help?")
