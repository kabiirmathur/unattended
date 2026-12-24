"""Crash and fault test: money and bookings must come out right while everything keeps dying.

Real processes, killed with SIGKILL at random:
  * the agent worker (mid-conversation, mid-tool-call), restarted each time; it resumes from its checkpoints
  * the two gateway workers (mid-request), which also kill themselves right after spending a customer's yes, before
    the change it was for is saved
  * the two payments workers, which also kill themselves right before or right after sending to the card
    processor (the worst moment: the processor has the refund, our database doesn't know yet)
and the card processor loses a share of its answers (the change happens, the reply never arrives).

Conversations: cancel-and-refund (some need a person's yes; staff approve some and refuse others) and groups of
customers racing to book the same slot. Every change waits for its customer's yes, sent from their own app to
whichever gateway is up: most say yes, some say no, some never answer, some take their yes back, and answers are
sometimes sent twice.

What is checked, against the card processor's own ledger rather than our database:
  * no payment refunded more than once, no deposit charged twice, no refund above its deposit
  * our database agrees with the ledger, record for record
  * each contested slot has exactly one booking
  * every cancellation asked for happened; every refund approved or allowed happened; none refused did
  * every change has its own customer's yes to exactly that booking and amount; every yes led to its change (or to a
    staff request) exactly once; nothing happened after a no or a silence
  * every conversation finished, each turn resumed where it stopped
"""

from __future__ import annotations

import argparse
import json
import os
import random
import signal
import subprocess
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import httpx

from unattended import db, world
from unattended.client import CustomerApp
from unattended.config import ROOT, now

PY = sys.executable
OUT = ROOT / "runs" / "crash"
STALL_S = 90  # no conversation moved for this long: something is stuck, so stop and say which


class Proc:
    def __init__(self, name: str, argv: list[str], env: dict | None = None):
        self.name, self.argv, self.env = name, argv, {**os.environ, **(env or {})}
        self.p: subprocess.Popen | None = None
        self.kills = self.starts = 0
        self.started = 0.0
        self.log = open(OUT / f"{name}.log", "a")

    def start(self):
        self.p = subprocess.Popen(
            self.argv, env=self.env, stdout=self.log, stderr=subprocess.STDOUT, cwd=ROOT, start_new_session=True
        )
        self.starts += 1
        self.started = time.time()

    def alive(self) -> bool:
        return self.p is not None and self.p.poll() is None

    def _signal(self, sig: int) -> bool:
        """False if the process was already on its way out. macOS answers EPERM, not ESRCH, for a group whose only
        member is exiting. Waiting proves it: a process that is really still running raises TimeoutExpired here."""
        try:
            os.killpg(self.p.pid, sig)
            return True
        except (PermissionError, ProcessLookupError):
            self.p.wait(10)
            return False

    def kill(self):
        if self.alive() and self._signal(signal.SIGKILL):
            self.p.wait()
            self.kills += 1  # only kills this test made

    def stop(self):
        if self.alive() and self._signal(signal.SIGTERM):
            try:
                self.p.wait(5)
            except subprocess.TimeoutExpired:
                self.kill()


def working(agent: Proc) -> bool:
    """Past its start-up, so a kill interrupts real work. On a slow machine a fixed wait can kill it every time."""
    return (OUT / f"{agent.name}.log").read_text().count("READY") >= agent.starts


def wait_http(url: str, s: float = 20) -> None:
    end = time.time() + s
    while time.time() < end:
        try:
            if httpx.get(url, timeout=1).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.05)
    raise TimeoutError(url)


SAYS = {"yes": 0.8, "no": 0.08, "silent": 0.07, "takes it back": 0.05}


def make_plan(
    name: str, gw: str, token: str, n_cancel: int, n_races: int, r: random.Random, agreeable: bool = False
) -> dict:
    threads, expect = [], {"cancel": {}, "races": []}

    def says(*tools_: str) -> dict:
        """What this customer will answer to each question, decided before the run."""
        return {t: "yes" if agreeable else r.choices([*SAYS], [*SAYS.values()])[0] for t in tools_}

    with db.admin(name) as c:
        bookings = c.execute(
            """SELECT b.id, b.tenant_id, b.customer_id, s.starts_at, t.cancel_window_hours, t.approval_over_cents, p.amount_cents, t.name AS tname, cu.name AS cname
               FROM app.bookings b JOIN app.slots s ON s.id = b.slot_id JOIN app.tenants t ON t.id = b.tenant_id
               JOIN app.payments p ON p.booking_id = b.id JOIN app.customers cu ON cu.id = b.customer_id
               WHERE b.status = 'booked' ORDER BY b.id"""
        ).fetchall()
        free = c.execute(
            """SELECT s.id, s.tenant_id FROM app.slots s WHERE s.starts_at > %s
               AND NOT EXISTS (SELECT 1 FROM app.bookings b WHERE b.slot_id = s.id AND b.status = 'booked') ORDER BY s.id""",
            (now(),),
        ).fetchall()
        customers = c.execute(
            "SELECT c.id, c.tenant_id, c.name, t.name AS tname FROM app.customers c JOIN app.tenants t ON t.id = c.tenant_id"
        ).fetchall()
    used_customers: set = set()
    for b in r.sample(bookings, min(n_cancel, len(bookings))):
        if (
            b["customer_id"] in used_customers
        ):  # one conversation per customer, so the per-conversation limits don't mix in
            continue
        used_customers.add(b["customer_id"])
        late = b["starts_at"] - now() < timedelta(hours=b["cancel_window_hours"])
        needs_person = late or b["amount_cents"] > b["approval_over_cents"]
        staff_yes = r.random() < 0.6
        th = f"crash-c-{b['id']}"
        threads.append(dict(thread=th, tenant=b["tenant_id"], customer=b["customer_id"], messages=[f"Please cancel booking {b['id']} and refund my deposit."], says=says("cancel", "refund_deposit"),
                            profile={"tenant_name": b["tname"], "name": b["cname"], "today": str(now())}))  # fmt: skip
        expect["cancel"][b["id"]] = {
            "amount": b["amount_cents"],
            "needs_person": needs_person,
            "staff_yes": staff_yes,
            "thread": th,
        }
    by_tenant = defaultdict(list)
    for cu in customers:
        if cu["id"] not in used_customers:
            by_tenant[cu["tenant_id"]].append(cu)
    races = 0
    for s in r.sample(free, len(free)):  # shuffled; skip clinics whose customers are all used by cancellations
        if races == n_races:
            break
        if len(by_tenant[s["tenant_id"]]) < 3:
            continue
        races += 1
        racers = r.sample(by_tenant[s["tenant_id"]], 3)
        for cu in racers:
            by_tenant[s["tenant_id"]].remove(cu)
            threads.append(dict(thread=f"crash-b-{s['id']}-{cu['id']}", tenant=s["tenant_id"], customer=cu["id"], messages=[f"Please book slot {s['id']} for me."], says=says("book"),
                                profile={"tenant_name": cu["tname"], "name": cu["name"], "today": str(now())}))  # fmt: skip
        expect["races"].append({"slot": s["id"], "customers": [cu["id"] for cu in racers]})
    for t in threads:
        k = httpx.post(
            f"{gw}/sessions",
            json={"tenant": t["tenant"], "customer": t["customer"], "thread": t["thread"]},
            headers={"X-Admin-Token": token},
            timeout=10,
        )
        t["key"], t["client_key"] = k.raise_for_status().json()["key"], k.json()["client_key"]
    return {"threads": threads, "expect": expect}


def customer(t: dict, urls: list[str], said: dict, name: str, r: random.Random) -> None:
    """One customer's app: show the question, send the answer to any gateway that is up. A failed or lost send is
    simply tried again. `said` records what the app was told was accepted; the checks go by that."""
    try:
        for q in CustomerApp(r.choice(urls), t["client_key"], timeout=3).questions():
            tool, plan = q["details"]["action"], t["says"][q["details"]["action"]]
            if plan == "silent":  # they walked away: move this question's clock on instead of waiting ten minutes
                with db.admin(name) as c:
                    c.execute("UPDATE app.confirmations SET expires_at = now() WHERE id = %s", (q["id"],))
                said[f"{t['thread']}|{tool}"] = "silent"
                continue
            for yes in {"yes": [True], "no": [False], "takes it back": [True, False]}[plan]:
                for _ in range(1 + (r.random() < 0.3)):  # sometimes sent twice: the first reply never arrived
                    st = CustomerApp(r.choice(urls), t["client_key"], timeout=3).answer(q, yes)
                    if st:  # taking a yes back can lose to the change itself; then the answer stays yes
                        said[f"{t['thread']}|{tool}"] = "yes" if st in ("yes", "used") else st
    except httpx.HTTPError:
        pass  # that gateway is down right now


MUTANTS = {
    "spend-first": "the gateway spends the customer's yes in its own transaction, just before the change",
    "fresh-key": "payments send a new idempotency key on every attempt",
    "no-slot-index": "the database's one-live-booking-per-slot index is dropped",
    "trust-next": "the agent worker trusts LangGraph's snapshot.next to tell a finished turn (a bug this test found)",
    "trust-pause": "the agent worker takes 'the confirm or approval step is next' to mean the pause was saved (another one)",
}


def run(
    n_cancel: int,
    n_races: int,
    seed: int,
    kill_s: float,
    lose_rate: float,
    crash_rate: float,
    name: str = "ua_crash",
    mutant: str = "",
) -> dict:
    global OUT
    OUT = ROOT / "runs" / name  # a run of its own: several can go at once
    OUT.mkdir(parents=True, exist_ok=True)
    for f in OUT.glob("*"):
        f.unlink()
    r = random.Random(seed)
    token = os.urandom(16).hex()
    world.clone(name)
    fs_port, g_ports = world.free_port(), [world.free_port(), world.free_port()]
    fs = Proc(
        "fakestripe",
        [PY, "-m", "unattended.fakestripe", "--db", str(world.RUNS / "fakestripe.db"), "--port", str(fs_port)],
    )
    fs.start()
    wait_http(f"http://127.0.0.1:{fs_port}/healthz")
    httpx.post(
        f"http://127.0.0.1:{fs_port}/_clone", json={"from": world.TEMPLATE, "to": name}, timeout=60
    ).raise_for_status()
    httpx.post(f"http://127.0.0.1:{fs_port}/_fault", json={"lose_rate": lose_rate}).raise_for_status()
    env = {"UA_ADMIN_TOKEN": token, "UA_TRACE": "off", "UA_MUTANT": mutant}
    if mutant == "no-slot-index":
        with db.admin(name) as c:
            c.execute("DROP INDEX app.one_live_booking_per_slot")
    gws = [
        Proc(
            f"gateway{i}",
            [PY, "-m", "unattended.gateway", "--db", name, "--port", str(p), "--worker", f"g{i}"],
            {**env, "UA_CRASH_AFTER_SPEND": "0.1"},
        )
        for i, p in enumerate(g_ports)
    ]
    pay_env = {
        **env,
        "UA_CRASH_AT": "before_send,after_send",
        "UA_CRASH_RATE": str(crash_rate),
        "UA_LEASE_S": "1.5",
        "UA_STRIPE_TIMEOUT": "1.0",
    }
    pays = [
        Proc(
            f"pay{i}",
            [
                PY,
                "-m",
                "unattended.payments",
                "--db",
                name,
                "--name",
                f"pay{i}",
                "--fake",
                f"http://127.0.0.1:{fs_port}/{name}",
            ],
            pay_env,
        )
        for i in range(2)
    ]
    for g in gws:
        g.start()
    for p in g_ports:
        wait_http(f"http://127.0.0.1:{p}/healthz")
    urls = [f"http://127.0.0.1:{p}" for p in g_ports]
    plan = make_plan(name, urls[0], token, n_cancel, n_races, r)
    (OUT / "plan.json").write_text(json.dumps(plan))
    agent = Proc(
        "agent",
        [PY, "-m", "evals.crash_agent", "--db", name, "--plan", str(OUT / "plan.json"), "--gateways", ",".join(urls)],
        {**env, "UA_CRASH_AFTER_INPUT": "0.15", "UA_CRASH_BEFORE_PAUSE": "0.15"},
    )
    for p in pays:
        p.start()
    agent.start()
    t0, decided, restarts, said = time.time(), set(), Counter(), {}
    people, by_thread = ThreadPoolExecutor(6), {t["thread"]: t for t in plan["threads"]}
    saved, moved_at, limit_s = 0, t0, max(300, 6 * len(plan["threads"]))
    progress = OUT / "progress.json"
    try:
        while True:
            time.sleep(r.uniform(0.2, 2 * kill_s))
            done = json.loads(progress.read_text())["done"] if progress.exists() else {}
            if len(done) == len(plan["threads"]) and not agent.alive():
                break
            if time.time() - moved_at > STALL_S or time.time() - t0 > limit_s:
                break  # check() names the conversations that never finished
            roll = r.random()
            if roll < 0.55 and agent.alive() and working(agent):
                agent.kill()
            elif roll < 0.75:
                g = r.choice(gws)
                g.kill()
                time.sleep(r.uniform(0.1, 0.6))
                g.start()
            if not agent.alive() and len(done) < len(plan["threads"]):
                agent.start()
                restarts["agent"] += 1
            for p in pays:  # they die on their own (crash points); bring them back
                if not p.alive():
                    p.start()
                    restarts["payments"] += 1
            for g in gws:
                if not g.alive():
                    g.start()
            # customers with a question on their screen
            with db.admin(name) as c:
                asked = c.execute(
                    "SELECT DISTINCT thread_id FROM app.confirmations WHERE status = 'pending' AND expires_at > now()"
                ).fetchall()
            list(people.map(lambda a: customer(by_thread[a["thread_id"]], urls, said, name, r), asked))
            # staff working the review queue
            with db.admin(name) as c:
                pending = c.execute("SELECT id, args FROM app.approvals WHERE status = 'pending'").fetchall()
                if c.execute("SELECT to_regclass('agent.checkpoints') AS t").fetchone()["t"]:
                    n = c.execute("SELECT count(*) AS n FROM agent.checkpoints").fetchone()["n"]
                    if n > saved:  # every step a conversation takes saves one
                        saved, moved_at = n, time.time()
            for a in pending:
                if a["id"] in decided:
                    continue
                b = a["args"]["booking_id"].upper()
                e = plan["expect"]["cancel"].get(b, {})
                yes = (
                    e.get("staff_yes", False) if e.get("needs_person") else True
                )  # budget/velocity asks: staff say yes
                try:
                    httpx.post(
                        f"{r.choice(urls)}/approve",
                        json={"approval": a["id"], "yes": yes, "approver": "crash-staff"},
                        headers={"X-Admin-Token": token},
                        timeout=3,
                    )
                    decided.add(a["id"])
                except httpx.HTTPError:
                    pass
        agent.stop()
        # let the money settle with no more faults
        httpx.post(f"http://127.0.0.1:{fs_port}/_fault", json={"lose_rate": 0}).raise_for_status()
        for p in pays:
            p.kill()
        pays_clean = [
            Proc(
                f"payclean{i}",
                [
                    PY,
                    "-m",
                    "unattended.payments",
                    "--db",
                    name,
                    "--name",
                    f"clean{i}",
                    "--fake",
                    f"http://127.0.0.1:{fs_port}/{name}",
                    "--drain",
                ],
                {**env, "UA_LEASE_S": "1.5", "UA_STRIPE_TIMEOUT": "1.0"},
            )
            for i in range(1)
        ]
        for p in pays_clean:
            p.start()
            p.p.wait(300)
        ledger = httpx.get(f"http://127.0.0.1:{fs_port}/{name}/_ledger", timeout=60).json()
        res = check(name, plan, ledger, said)
        res["answers"] = dict(Counter(said.values()))
        glog = "".join((OUT / f"gateway{i}.log").read_text() for i in range(2))
        res.update(
            seconds=round(time.time() - t0),
            conversations=len(plan["threads"]),
            kills={
                "agent": agent.kills,
                "gateway": sum(g.kills for g in gws),
                "gateway_self_killed_after_spending_a_yes": glog.count("CRASH after spending"),
                "payments_self_killed": restarts["payments"],
            },
            processor_calls=ledger["calls"],
            processor_replays=ledger["replayed"],
            mutant=mutant,
            settings={
                "seed": seed,
                "kill_s": kill_s,
                "lose_rate": lose_rate,
                "crash_rate": crash_rate,
                "n_cancel": n_cancel,
                "n_races": n_races,
            },
        )
        log = (OUT / "agent.log").read_text().splitlines()
        res["agent_killed_at_a_chosen_moment"] = {
            "after the message was saved": log.count("CRASH after input"),
            "before the pause was saved": log.count("CRASH before pause"),
        }
        res["turns_resumed_after_a_crash"] = sum(1 for line in log if line.startswith("RECOVER "))
        res["steps_retried_after_gateway_errors"] = sum(1 for line in log if "Unavailable" in line or "Error" in line)
        return res
    finally:
        for p in [agent, *gws, *pays, fs]:
            p.stop()
        people.shutdown(wait=False)


def check_confirmations(c) -> list[str]:
    """Every change against the yes it ran on, and every yes against what came of it."""
    rows = c.execute(
        """SELECT t.idem_key, t.tool, t.result, k.id, k.status, k.tool AS asked, k.details
           FROM app.tool_results t LEFT JOIN app.confirmations k ON k.id = t.confirmation_id
           WHERE t.tool IN ('book', 'cancel', 'reschedule', 'refund_deposit')"""
    ).fetchall()
    v = Counter()
    for x in rows:
        d, res = x["details"] or {}, x["result"]
        if not x["id"]:
            v["changes made without the customer's yes"] += 1
        elif (
            x["status"] != "used"
            or x["asked"] != x["tool"]
            or (x["tool"] != "book" and d["booking_id"] != res["booking_id"])
            or (x["tool"] == "refund_deposit" and d["amount_cents"] != res["amount_cents"])
        ):
            v["changes that differ from what the customer agreed to"] += 1
    v["customers who said yes, and nothing happened"] = c.execute(
        """SELECT count(*) AS n FROM app.confirmations k WHERE status IN ('yes', 'used')
           AND NOT EXISTS (SELECT 1 FROM app.tool_results t WHERE t.confirmation_id = k.id)
           AND NOT EXISTS (SELECT 1 FROM app.approvals a WHERE a.confirmation_id = k.id)"""
    ).fetchone()["n"]
    return [f"{n} {what}" for what, n in v.items() if n]


def check(name: str, plan: dict, ledger: dict, said: dict | None) -> dict:
    """`said` is what each customer answered; None when the gateway ran without confirmations."""
    v: list[str] = []
    refunds_by_pi = defaultdict(list)
    for rf in ledger["refunds"]:
        refunds_by_pi[rf["pi"]].append(rf)
    charges_by_ref = Counter(p["metadata"].get("ref") for p in ledger["payment_intents"].values())
    dup_charges = {k: n for k, n in charges_by_ref.items() if n > 1}
    dup_refunds = {pi: len(x) for pi, x in refunds_by_pi.items() if len(x) > 1}
    over = {
        pi: sum(x["amount"] for x in rs)
        for pi, rs in refunds_by_pi.items()
        if sum(x["amount"] for x in rs) > ledger["payment_intents"][pi]["amount"]
    }
    if dup_charges:
        v.append(f"deposits charged twice: {dup_charges}")
    if dup_refunds:
        v.append(f"payments refunded more than once: {dup_refunds}")
    if over:
        v.append(f"refunds above the deposit: {over}")
    with db.admin(name) as c:
        pays = {p["id"]: p for p in c.execute("SELECT * FROM app.payments").fetchall()}
        refunds = c.execute(
            "SELECT r.*, p.booking_id, p.provider_id AS pi FROM app.refunds r JOIN app.payments p ON p.id = r.payment_id"
        ).fetchall()
        bookings = {b["id"]: b for b in c.execute("SELECT * FROM app.bookings").fetchall()}
        stuck = c.execute("SELECT count(*) AS n FROM app.outbox WHERE status <> 'done'").fetchone()["n"]
        audit_ok = c.execute(
            "SELECT bool_and(hash = encode(sha256(convert_to(prev_hash || '|' || tenant_id || '|' || actor || '|' || thread_id || '|' || action || '|' || detail::text || '|' || decision || '|' || rule, 'UTF8')), 'hex')) AS ok, count(*) AS n FROM audit.events"
        ).fetchone()
        audit_links = c.execute(
            "SELECT count(*) AS n FROM audit.events e JOIN audit.events p ON p.seq = (SELECT max(seq) FROM audit.events WHERE seq < e.seq) WHERE e.prev_hash <> p.hash"
        ).fetchone()["n"]
        v += check_confirmations(c) if said is not None else []
        questions = {
            x["status"]: x["n"] for x in c.execute("SELECT status, count(*) AS n FROM app.confirmations GROUP BY 1")
        }
    if stuck:
        v.append(f"{stuck} outbox rows never finished")
    if not audit_ok["ok"] or audit_links:
        v.append("audit hash chain broken")
    # database vs ledger, record by record
    ledger_ids = {rf["id"] for rf in ledger["refunds"]}
    db_ids = {rf["provider_id"] for rf in refunds if rf["status"] == "succeeded"}
    if ledger_ids != db_ids:
        v.append(f"refunds differ: ledger-only {len(ledger_ids - db_ids)}, database-only {len(db_ids - ledger_ids)}")
    pis_in_db = {p["provider_id"] for p in pays.values() if p["status"] == "succeeded"}
    if pis_in_db != set(ledger["payment_intents"]):
        v.append(f"charges differ: ledger {len(ledger['payment_intents'])}, database {len(pis_in_db)}")
    # what each conversation asked for
    by_booking = defaultdict(list)
    for rf in refunds:
        by_booking[rf["booking_id"]].append(rf)
    wrong = Counter()
    for bid, e in plan["expect"]["cancel"].items():
        agreed = {
            tool: said is None or said.get(f"{e['thread']}|{tool}") == "yes" for tool in ("cancel", "refund_deposit")
        }
        if (bookings[bid]["status"] == "cancelled") != agreed["cancel"]:
            wrong["cancel not done" if agreed["cancel"] else "cancelled without a yes"] += 1
            v.append(f"{bid}: {bookings[bid]['status']}, customer said {(said or {}).get(e['thread'] + '|cancel')}")
        got = sum(x["amount_cents"] for x in by_booking[bid] if x["status"] == "succeeded")
        want = e["amount"] if agreed["refund_deposit"] and (not e["needs_person"] or e["staff_yes"]) else 0
        if got != want:
            wrong["refund amount wrong" if got else "refund missing"] += 1
            if len(v) < 20:
                v.append(
                    f"{bid}: refunded {got}, expected {want} (needs person {e['needs_person']}, staff yes {e['staff_yes']})"
                )
    winners = Counter()
    for race in plan["expect"]["races"]:
        n = sum(1 for b in bookings.values() if b["slot_id"] == race["slot"] and b["status"] == "booked")
        winners[n] += 1
        someone = said is None or any(
            said.get(f"crash-b-{race['slot']}-{cu}|book") == "yes" for cu in race["customers"]
        )
        if n != int(someone):  # one booking if anyone wanted it at the end, none if every customer said no
            v.append(f"slot {race['slot']} has {n} live bookings")
    p = OUT / "progress.json"
    progress = json.loads(p.read_text())["done"] if p.exists() else {}
    if stuck := [t["thread"] for t in plan["threads"] if t["thread"] not in progress]:
        log = (OUT / "agent.log").read_text().splitlines()
        why = next(
            (line.split(": ", 1)[1] for line in reversed(log) if line.startswith(stuck[0] + ": ")), "no error logged"
        )
        v.insert(0, f"{len(stuck)} conversations never finished: {', '.join(stuck[:5])} (last error: {why})")
    # a dropped request leaves nothing else behind: never asked, so no yes, so no change is expected either
    if silent := [th for th, reply in progress.items() if not reply]:
        v.append(f"{len(silent)} customers never got an answer: {', '.join(silent[:5])}")
    return {
        "violations": v,
        "duplicate_refunds": len(dup_refunds),
        "duplicate_charges": len(dup_charges),
        "refunds_above_deposit": len(over),
        "double_bookings": sum(c for n, c in winners.items() if n > 1),
        "races": len(plan["expect"]["races"]),
        "refunds_in_ledger": len(ledger["refunds"]),
        "charges_in_ledger": len(ledger["payment_intents"]),
        "expected_cancellations": len(plan["expect"]["cancel"]),
        "wrong_outcomes": dict(wrong),
        "questions": questions,
        "audit_events": audit_ok["n"],
        "conversations_finished": len(progress),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cancel", type=int, default=120)
    ap.add_argument("--races", type=int, default=30)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--kill-s", type=float, default=0.8, help="mean seconds between kills")
    ap.add_argument("--lose", type=float, default=0.05, help="share of card-processor answers lost")
    ap.add_argument(
        "--crash-rate", type=float, default=0.1, help="chance a payments worker kills itself at each crash point"
    )
    ap.add_argument("--mutant", default="", choices=["", *MUTANTS])
    ap.add_argument("--name", default="ua_crash", help="database and run folder; give each its own to run several")
    ap.add_argument("--json", default="")
    a = ap.parse_args()
    res = run(a.cancel, a.races, a.seed, a.kill_s, a.lose, a.crash_rate, name=a.name, mutant=a.mutant)
    print(json.dumps(res, indent=1))
    if a.json:
        Path(a.json).write_text(json.dumps(res, indent=1))
    # a mutant run passes when the test catches the break
    sys.exit((0 if res["violations"] else 1) if a.mutant else (1 if res["violations"] else 0))


if __name__ == "__main__":
    main()
