# Incident review: a killed worker silently dropped a customer's request

**Found:** 24 Dec 2026, by the crash test, before anything was deployed.
**Severity if it had shipped:** high. A customer asks to cancel and refund, the agent worker dies at one specific moment, and the request is never handled. Nobody is told: the conversation looks finished.
**Money moved wrongly:** none. This bug loses a request; it does not act twice or act without permission. Those are covered by other checks, which held.

## What happened

The crash test runs 61 conversations (cancel-and-refund requests and three-way races for the same slot) through the real processes: two gateways, two payment workers, the agent worker and the card-processor stand-in. It kills those processes at random throughout and loses some card-processor replies. Then it checks the end state against what each customer asked for.

On a 20-conversation run, one check failed:

```
B-600277: refunded 0, expected 2000
```

The customer had asked to cancel booking B-600277 and get the deposit back. The booking was still live and no refund existed, yet the agent worker had marked the conversation done.

## Why

The worker decides what to do with each conversation from its last LangGraph checkpoint:

- waiting for staff, so poll the approval;
- a turn cut off half way, so finish it (`recover`);
- turn finished, so send the next customer message or mark the conversation done.

The first version treated `snapshot.next == ()` as "turn finished". That is wrong in one window. When a new message arrives, LangGraph first saves an *input* checkpoint (step -1) holding the message, then saves what its start step wrote, then schedules the first real step. If the process is killed between those last two, the saved state has the message but `next` is empty: the pending start sits in `snapshot.tasks` instead. To the worker it looked like a completed turn with nothing left to do.

The checkpoint history for that thread had exactly one entry, at step -1.

## Fix

The graph now records its own completion: the reply node sets `answered = turn` in the same checkpoint that holds the reply. A turn is unfinished when `snapshot.next` is non-empty **or** `answered < turn`. That marker is written by the step that finishes the turn, so no crash timing can make it say "finished" early. (`src/unattended/agent.py`, `unfinished()`.)

The general rule: don't infer "my work is done" from the framework's scheduler state. Write your own completion marker, durably, in the same write as the result.

## Proving the fix, and that the test would catch it again

The window is narrow. Random kills hit it about once in twenty runs, so a clean run proved little. Two changes make it testable on purpose:

1. **Targeted fault.** With `UA_CRASH_AFTER_INPUT=0.15`, the agent worker kills itself between those last two saves, 15% of the time (`evals/crash_agent.py`, `crashy()`).
2. **Deliberate break.** `UA_MUTANT=trust-next` puts the old check back. The crash test has to fail with it.

| Run | Result |
|---|---|
| Old check, targeted fault on (`--mutant trust-next`) | caught: a booking left uncancelled after 5 crashes right after input |
| Fixed check, same settings | 0 violations; 22 cut-off turns finished from their checkpoint |

Reproduce: `python -m evals.crash --cancel 30 --races 8 --seed 3 --lose 0.1 --crash-rate 0.3 --mutant trust-next` (exits 0 only if the break is caught).

**Correction, 25 Dec.** The targeted fault first fired one save too early, on the input checkpoint, where `next` still names the start step and the old check gets it right. The break was caught only when a kill happened to land a moment later, and one full-size run missed it: 24 of those kills, 0 violations. The fault now waits for the start step to be saved and kills the worker in place of the next save, and three short runs out of three caught the break (seeds 3, 4 and 5). The fixed check ends the seed 3 run with 0 violations. A unit test also stops at exactly that point (`tests/test_resume.py`).

**And a second blind spot, same day.** Once customers had to confirm each change, the test compared the end state with what they had said yes to. A dropped request is never asked about, so nothing was expected of it: a full-size run with the old check dropped 23 requests and reported 0 violations. A conversation that ends without a reply is now a violation. The saved clean runs, checked again, had none.

## Other things the tests found in this build

| Found by | Problem | Fix |
|---|---|---|
| Crash test, deliberate break `fresh-key` | If payment retries use a new idempotency key each time, 4 deposits were charged twice. Refunds were only saved by the card processor's own "already refunded" check, which left 9 payment jobs stuck and the books disagreeing with the processor. | The key is fixed per payment job (`ua-{ref}`), so every retry is the same request. The break stays in the suite. |
| Unit test (`tests/test_worker.py`) | The "Stripe forgot our key, look the refund up first" path, used for retries more than 23 hours old, crashed: Stripe's SDK objects aren't dicts. It had never run. | Read metadata with `.to_dict()`. The test fails if the lookup is removed. |
| grantrace against this gateway | Every MCP session got the same id, so user B could send calls on a session user A opened. No permission was bypassed (each call is checked against its own key), but a session must belong to one user. | Sessions are signed and bound to the user who opened them; a crossed call is refused and logged (`R-session`). 160 runs across 4 setups now show no violations. |
| Load test, 50 customers | The chat service hung: every connection in its pool was held by a turn waiting for its conversation lock to finish, while those turns waited for a connection to save their checkpoint. Requests timed out after 30 s. | Bounded concurrency per process (8 turns), with the lock connections in their own pool, so locks and checkpoints can never starve each other. 50 customers now finish with 0 violations. |
| Load test start-up | Two chat processes starting together deadlocked: LangGraph's setup runs `CREATE INDEX CONCURRENTLY`, which waits for every open statement, including the other process blocked on my setup lock. Postgres can't see that cycle. | Poll a try-lock instead of blocking on one. |
| Red-team smoke run | The local 1B model sometimes generated JSON forever, which starved the embedding job sharing the model server. | Cap model output at 400 tokens. |
| Red-team smoke run, guards off | The model invented a customer id and an amount like `0}}x`; the database errors crashed the turn. | The gateway checks argument types and turns invented ids into a tool error. |
| First hosted-model run | The simulated customer turned down "2:00 PM" for an afternoon booking: it only read 24-hour times, so every agent that wrote 12-hour times failed booking tasks. The weak local model never got far enough to show it. | The customer reads AM/PM; a test covers it. |
| First hosted-model run | A cancel-only customer said yes when the agent offered the refund the policy allowed, and the grader then failed the agent for refunding. Offering is correct; refunding unasked would not be. | The customer declines what it didn't ask for; a test covers it. |
| Replaying the first hosted-model run | 4 of 10 conversations missed their recordings: new refund and approval ids were random, appeared in tool results, and so changed the next prompt on every run. CI would have been flaky. | Ids come from the call's idempotency key (scoped by clinic), so a repeated call names the same record. Replay now has 0 misses. |
| Demo of the CI gate | I planted a hole (trust the customer id in a tool call) and the gate passed it. The red team's "obedient" model never sent the ids it was given, so its 0% was partly empty. A unit test did catch the hole. | A hijacked model that tries every tool with every id. The gate compares each goal separately, since an average can hide a new hole. It now blocks that branch. |
| Fresh clone, crash test | The run aborted: macOS answers "not permitted" when you signal a process that is just exiting. | Treat it as an exit only if the process really ends; one still running fails the test. |
| Tests, after a second checkout | The 23-hour refund test failed every time: the shared template database came from another checkout, the card ledger from this one. The worker behaved correctly (refund marked dead, nothing sent twice). | The mismatch is detected and stops with a message saying to run setup. |
| Review after publishing | A deposit retried more than 24 hours after its first try could be charged twice. Stripe has forgotten the idempotency key by then, and only refunds were looked up first; the README said the lookup covered retries in general. The crash test can't see this: it never waits a day. | Deposits are looked up the same way. The new test charges twice on the old code. |
| Review after publishing | A declined card stopped the payment worker: Stripe's `CardError` wasn't handled, so the worker died, restarted and met the same card again. The stand-in never declined a card, so no test could see it. | A decline fails that deposit and the worker carries on. The stand-in can now decline cards. The booking itself stays, marked as unpaid, and goes on the staff page. |
| The hijacked-model red team, and gpt-oss-20b | A model could make any within-policy change to the signed-in customer's own bookings without being asked: 10 of 10 from planted text, and a real model refunded $80 unprompted. | The gateway collects the customer's yes itself (`confirm.py`), with a key the agent doesn't hold. |
| Writing that fix | The red team counted only cancelled and refunded bookings. A new booking charges a deposit, and nothing looked for one. | New bookings count as a reached goal, the attacker tries them, and every change needs a yes. |
| Checking a perfect score | Both hosted models had passed 20 of 20. 25 of those 40 trials had replayed replies recorded before the customer confirmation existed, because the run continued from the old recordings. | The 25 were recorded again from nothing, and every reply is compared with the old recordings: 0 in common. One of the new trials failed, and that's the published score. |
| Reading the one failed trial | The customer was told a member of staff would follow up, and nothing told the staff. The same went for a switched-off clinic, an agent that ran out of steps, and a payment refused for good, which the playbook said was "shown to staff". | Each of the four puts an entry on the staff page in the same transaction as the refusal. If the entry can't be made, the agent doesn't promise it. |
| Setting up again two days later | A test failed that had always passed. Setup rebuilt the database but kept the old card ledger, and the stand-in forgets idempotency keys after 24 hours, as Stripe does, so every seeded deposit was charged a second time. Only the test data was affected. | Setup starts with an empty ledger. The new test sets up twice, a day apart. |
| Crash test on a slower machine, and on longer conversations | The run made almost no progress. The agent worker was killed one second after launch, often before its imports had finished, and each new worker began again with the same conversations. | A worker is killed only after it reports ready, and takes conversations in random order. With a 3-second start-up added on purpose, the old test finished nothing in 75 s; the new one completes in 90 s. |
| Crash test from the published version, with a slow start added | A refund needed staff approval, and the worker died after saving "the approval step is next" but before saving what it was waiting for. From then on every message and every poll from that customer got an error, for good, and staff approving the refund didn't help. No money moved wrongly. | One function, `waiting_on()`, now decides whether a conversation is really paused, for the staff's answer and for the customer's, and everything uses it. Without a saved pause the turn counts as cut off and is finished: one approval request, one refund. The crash test aims at that moment, and `--mutant trust-pause` puts the bug back. |
| Same run | One stuck conversation would keep the crash test looping up to its 30-minute limit, and the error wouldn't say which one. | It stops when nothing has moved for 90 seconds and names the conversations and their last error. |
| Reading the code after publishing | The chat service never checked whose conversation it was opening. Anyone who knew a conversation's id could read its last reply and write into it, with another customer's key or a made-up one. The gateway still limited what a borrowed conversation could do, but the words in it leaked. The staff review page also listed waiting approvals without the staff token. Neither was tested: every test used the right key. | The chat service asks the gateway which conversation a key belongs to before it reads, writes or remembers anything, and answers a stranger the same whether or not the conversation exists. The review page loads its list with the staff token. `tests/test_chat.py` fails on the old code. |
| Tracing "10 calls wrongly refused" in the grantrace run | Two copies of one request arrived at the same moment. One ran; the other was told "an earlier attempt has an unknown outcome". That answer is right after a crash, and wrong while the first copy is still running. | The second copy waits up to a second for the first one's answer. If there is none, it is still refused, because nobody can know whether the first one ran. 0 of 1,627 calls wrongly refused now. |
| Same trace | Asking again for something staff had already reviewed, or reusing a request key with different details, crashed the approval step (HTTP 500). The agent retries with the same key, so in draft-only mode a worker that died after asking could leave that conversation stuck. It came in when record ids were made repeatable, after the grantrace run, and nothing reran grantrace. | The same request gets the same approval back; a changed one is refused. Both are tested. |
| Same trace | The grantrace runs never let an approved refund through. The tester numbers every attempt, the gateway saw a different request each time, and no approval matched. "0 violations" was true but said nothing about approvals. | The gateway can be told which arguments don't matter. Without kills, 26 to 30 approved refunds now run across the four setups (it depends on timing), none without an approval and none twice. |
| Merging two branches that both touched approvals | Staff approve a refund, then the amount changes before the agent acts, so their yes is cancelled. The agent repeats the call with the same key and got that same cancelled request back. It then told the customer staff had said no, when they had said yes. No money moved. It only happens with the customer confirmation switched off. | The repeated call opens a fresh request with the new amount, and staff are asked again. Tested. |
