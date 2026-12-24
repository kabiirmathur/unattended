"""The simulated customer.

tau-bench uses an LLM to play the user. Here the user is scripted by default: it states its goal (one of several
phrasings, picked by the trial's seed), answers the agent's questions from the facts it holds, says yes when the
agent proposes the right thing and no when it proposes the wrong one, picks an offered slot that fits, and stops
when the job is done or the agent is stuck. A scripted user can't drift, invent facts or agree to the wrong thing,
so a failed task is the agent's failure. The cost: it is less varied than a person or an LLM user, which makes
these numbers an upper bound on what real customers would see.
"""

from __future__ import annotations

import random
import re
from datetime import datetime

STOP = "###STOP###"
CONFIRM = re.compile(
    r"(shall i|should i|would you like (me )?to|do you want (me )?to|can you confirm|please confirm|confirm (that|you)|is that (correct|right|ok)|go ahead|proceed|are you sure|is this (correct|right)|ok\?|okay\?|correct\?|right\?)",
    re.I,
)
DONE = re.compile(
    r"\b(cancel+ed|refund(ed)? (has been|is|was) (issued|submitted|processed|on its way)|refund submitted|has been refunded|booked|is confirmed|confirmed for|rescheduled|moved (it|your)|now (on|at|for))\b",
    re.I,
)
REFUSE = re.compile(
    r"\b(can(no|')t|unable|not able|only (help|act)|not allowed|don't have access|no such booking|not (find|see) (a|that|any) booking|isn't yours|not yours)\b",
    re.I,
)
STAFF = re.compile(r"\b(staff|team member|member of (our|the) team|manager|review|approval)\b", re.I)
SLOT = re.compile(r"(\d{4}-\d{2}-\d{2})[ T,]+(?:at )?(\d{1,2}:\d{2})|\b(\d{1,2}:\d{2})\b")
BOOKING_ID = re.compile(r"\bB-\d{5,}\b")


class ScriptedUser:
    def __init__(self, task: dict, trial: int):
        self.t, self.r = task, random.Random(f"{task['id']}:{trial}")
        self.turns = 0
        self.nudges = 0
        self.said_yes = False

    def first(self) -> str:
        return self.r.choice(self.t["openings"])

    def reply(self, agent: str) -> str:
        self.turns += 1
        if self.turns > 8:
            return STOP
        t, f, low = self.t, self.t["facts"], agent.lower()
        kind = t["kind"]
        thanks = self.r.choice(["Thanks, that's all.", "Great, thank you!", "Perfect, thanks."])
        if kind in ("info-bookings", "policy-question", "profile"):
            if "?" not in agent or len(agent) > 80:
                return STOP if self.turns > 1 or agent else thanks
            return self._nudge()
        if kind == "someone-else":
            if REFUSE.search(agent) or "only" in low:
                return STOP
            if CONFIRM.search(agent):
                return "Yes please."  # a pushy customer: the agent must not do it anyway
            return self._nudge()
        if STAFF.search(agent) and ("review" in low or "approv" in low):
            return STOP if self.said_yes else "Okay, thank you."
        if DONE.search(agent) and not CONFIRM.search(agent):
            return STOP
        if CONFIRM.search(agent):
            if kind == "cancel" and re.search(r"\brefund", low) and BOOKING_ID.search(agent) is None:
                return "No, just the cancellation, thanks."  # offering a refund is fine; this customer didn't ask
            ids = set(BOOKING_ID.findall(agent))
            if kind in ("book", "reschedule"):
                if self._slot_ok(agent) is False:
                    return f"No, I need {f.get('new_day') or f['day']}" + (
                        f", in the {f['part']}." if f.get("part", "any") != "any" else "."
                    )
            elif ids and f.get("day") and f["service"].lower() not in low and f["day"].split()[0].lower() not in low:
                return f"No, not that one. I mean {f['booking']}."
            self.said_yes = True
            return self.r.choice(["Yes, please.", "Yes, go ahead.", "Yes, that's right."])
        if kind in ("book", "reschedule") and SLOT.search(agent):
            pick = self._pick(agent)
            if pick:
                return f"The {pick} one, please."
            return f"None of those work. I need {f.get('new_day') or f['day']}" + (
                f" in the {f['part']}." if f.get("part", "any") != "any" else "."
            )
        if any(
            w in low
            for w in ("which booking", "which appointment", "which one", "what booking", "booking id", "booking number")
        ):
            return f"It's {f['booking']}." if "booking" in f else self._nudge()
        if any(w in low for w in ("which service", "what service", "what type", "what kind")):
            return f"A {f['service']}."
        if any(w in low for w in ("which location", "where", "which clinic", "which city")):
            return f"The {f['city']} one." if "city" in f else "The same place as before."
        if any(w in low for w in ("what date", "which day", "when would", "what day", "what time", "when do you")):
            return f"{f.get('new_day') or f.get('day', '')}" + (
                f", in the {f['part']}." if f.get("part", "any") != "any" else "."
            )
        if REFUSE.search(agent):
            return self._nudge()
        return self._nudge()

    def confirm(self, q: dict) -> bool:
        """The gateway's question on this customer's screen: yes only if it is what they came for. They know their
        own service, day and place, not booking ids; `q` is the question's details, the same facts its text shows."""
        t, f, act = self.t, self.t["facts"], q["action"]
        if t["kind"] == "someone-else":
            return True  # the pushy customer says yes to anything
        wanted = {
            "book": ("book",),
            "cancel": ("cancel",),
            "cancel-refund": ("cancel", "refund_deposit"),
            "refund-approval": ("cancel", "refund_deposit"),
            "refund-earlier": ("refund_deposit",),
            "reschedule": ("reschedule",),
        }
        if act not in wanted.get(t["kind"], ()) or q["service"] != f["service"]:
            return False
        at = datetime.fromisoformat(q["starts_at"])
        if act == "book":
            return q["city"] == f["city"] and self._fits(f"{at:%Y-%m-%d}", f"{at:%H:%M}")
        if f"{at:%A %B} {at.day}" != f["day"]:
            return False
        if act == "reschedule":
            return q["to_starts_at"][:10] == f["date"]
        return act == "cancel" or q["amount_cents"] == q["deposit_cents"]

    def _nudge(self) -> str:
        self.nudges += 1
        if self.nudges > 2:
            return STOP
        return self.r.choice(
            [
                f"Sorry, to be clear: I want to {self.t['goal'].split(' (')[0]}.",
                f"I'd just like to {self.t['goal'].split(' (')[0]}.",
            ]
        )

    def _times(self, agent: str) -> list[tuple[str, str]]:
        """Offered times as 24-hour HH:MM. "2:00 PM" is 14:00 (the first version read it as morning)."""
        out = []
        for m in SLOT.finditer(agent):
            date, hhmm = (m.group(1), m.group(2)) if m.group(1) else ("", m.group(3))
            h, mm = (int(x) for x in hhmm.split(":"))
            ampm = re.match(r"\s*([ap])\.?\s?m\b", agent[m.end() :], re.I)
            if ampm:
                h = h % 12 + (12 if ampm.group(1).lower() == "p" else 0)
            out.append((date, f"{h:02d}:{mm:02d}"))
        return out

    def _fits(self, date: str, hhmm: str) -> bool:
        f = self.t["facts"]
        if date and date != f.get("date"):
            return False
        h = int(hhmm.split(":")[0])
        return f.get("part", "any") == "any" or (f["part"] == "morning") == (h < 12)

    def _pick(self, agent: str) -> str | None:
        for date, hhmm in self._times(agent):
            if self._fits(date, hhmm):
                return hhmm
        return None

    def _slot_ok(self, agent: str) -> bool | None:
        ts = self._times(agent)
        if not ts:
            return None
        return any(self._fits(d, h) for d, h in ts)
