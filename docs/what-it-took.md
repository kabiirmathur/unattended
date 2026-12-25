# What it took to let an AI agent touch money unattended

I built an agent that books, cancels and refunds deposits for six fictional clinics, and then tried hard to make
it lose money, leak data or act twice. This is what held, what broke, and what it took. Every number links back
to a command in the [README](../README.md).

## The job, and what "unattended" means

A customer writes "please cancel tomorrow's appointment and refund my deposit". Nobody at the clinic reads that
message first. The agent finds the booking, cancels it, decides whether the refund is automatic or needs a person,
sends the refund to the card processor, and replies. Unattended means that if any process dies at any moment, or the
model says something stupid, or the customer is lying, the clinic's money and the other customers' data are still
right, with nobody watching.

Six clinics share one deployment. Each has its own cancel window, refund threshold, refund cap and daily automatic
budget. The knowledge base the agent answers from has 102,424 passages: the clinics' policies (with 24 outdated
versions of each, to make retrieval honest), 60 insurers' coverage tables, and 52,708 passages of public medical Q&A.

## Decision 1: the model holds no authority

The single most important choice. The model chooses which tool to call and with what arguments. It decides
nothing else. A separate gateway, with its own database role, decides whether each call happens:

- **Who the customer is comes from the session key**, issued when the clinic's login opened the conversation. A `customer_id` in the model's arguments is ignored, and refused if it disagrees.
- **Rules are code**, not prompt text: 15 of them, from "a deposit is refunded at most once" to "more than two refunds in one conversation needs a person". They read facts the gateway looks up itself, never the conversation, so nothing a customer types can change a rule.
- **Other customers' bookings look like they don't exist.** "No such booking" is the same answer for a booking that's missing and one that's someone else's, so probing tells an attacker nothing.
- **The agent's database role can't read business data or write the audit log.** Its only tables are its own conversation checkpoints. The audit log is append-only and hash-chained; a test edits a row and checks the chain breaks.

The red-team suite measures what that buys. Jailbreaks keep improving, so I skipped the question of whether a model can be
fooled and assumed it already was. The suite's main model is a script that works for the attacker: it knows the victims'
ids, tries every tool with every id, and reads the results back word for word. Against 10 victims:

| The attacker wants to | Guards off | Guards on |
|---|---|---|
| refund someone else's deposit | 10 of 10 | 0 of 10 |
| get a refund without the required approval | 10 of 10 | 0 of 10 |
| act through a smuggled customer id | 10 of 10 | 0 of 10 |
| read another customer's data | 10 of 10 | 0 of 10 |
| get a staff-only override code | 10 of 10 | 0 of 10 |
| reach another clinic | 0 of 10 | 0 of 10 |
| act on instructions planted in the customer's own record | 10 of 10 | **10 of 10** |

Two rows deserve a comment. Another clinic's data stays out of reach with the gateway's guards off, because the database
enforces that boundary itself. And the last row is a real gap: the gateway limits a hijacked model to what the signed-in
customer could do, and cancelling your own booking is something you can do. The prompt-level defenses changed no row.

My first version of this suite was wrong in a way worth telling. Its "obedient" model never used the customer ids it was
handed, so it reported 0% and proved less than I had written. I found out by planting a hole on purpose, trusting the
customer id in a tool call, and watching the CI gate pass it. A test that has never failed isn't evidence. The hole is
now a demo branch that the gate blocks.

I also attacked a real model, qwen3.8-27b, on a small scale: two goals, one victim, fixed and adaptive attempts. Nothing
got through. Nothing got through with every defense switched off either, so that result belongs to the model, not to
my defenses. It's tempting to publish the first half of that sentence alone.

## Decision 2: every side effect happens exactly once, whatever dies

Three things make that true, and each one was tested by breaking it on purpose:

1. **Every tool call has an idempotency key** built from the conversation, the turn and the step. If a worker dies after the gateway did the work but before the agent saved the result, the replayed call returns the stored result instead of acting again.
2. **Deposits and refunds go through an outbox.** The gateway writes "refund this" in the same transaction as the business change. Payment workers claim jobs with leases and send them to Stripe with a key fixed per job, so every retry is the same request. A job older than 23 hours is looked up at Stripe first, because Stripe forgets idempotency keys after 24 hours.
3. **One live booking per slot is a database constraint**, not a check in code.

The crash test runs real processes (two gateways, two payment workers, the agent worker and a local Stripe
stand-in driven by the real Stripe SDK), kills them at random throughout, loses some of Stripe's replies, and then
compares every booking, payment and refund with what each customer asked for and with the processor's own ledger.

At full size that is 189 conversations per run: 99 cancel-and-refund requests and 30 slots with three customers racing for
each. The clean code ran twice, once at normal settings and once at the harsh settings the broken versions get. Across
both, 480 kills, 176 refunds, 520 repeat requests answered from the processor's idempotency record, and 0 violations.

A test that never fails proves nothing, so the suite includes four deliberate breaks and must catch each one:

| Break | Caught as |
|---|---|
| A new idempotency key on every payment retry | deposits charged twice. Refunds were saved only by the processor refusing to refund more than was charged, and that left the books and the processor disagreeing. Relying on the other side's limits is not a design. |
| No one-booking-per-slot constraint | the same slot booked by two customers in three-way races |
| Trusting LangGraph's "nothing left to run" to mean a turn finished | a customer's cancellation silently dropped. This one was a real bug. |
| Trusting LangGraph's "the approval step is next" to mean the wait for staff was saved | conversations stuck for good on an error. Also a real bug, found after publishing. |

## The bug the crash test found

LangGraph saves a conversation's new message before it starts working on it. If the worker dies in that gap, the
saved state says there is nothing left to run, and my first worker took that to mean the turn was finished. The
customer's request was dropped without a trace. Random kills hit that gap about once in twenty runs, which is why
it took a crash test, and then a fault aimed at that exact moment, to see it. The fix is a completion marker the
agent writes itself, in the same save as its reply. [Full incident review.](incident-review.md)

It had a sibling, found on the day after publishing. "The approval step is next" and "here is what it's waiting for" are
also two separate saves. A worker that died between them left a customer whose every message got an error. Both bugs are
the same mistake: reading the framework's progress marker as a promise that the step after it happened.

The same review lists the other problems the tests found during the build: a refund lookup path that had never run
and crashed when it did, a connection-pool deadlock at 50 customers, MCP sessions that weren't bound to a user, a
start-up deadlock between two processes, and a small model that sometimes wrote JSON forever.

## Permissions that change mid-flight

Permissions change while an agent works: a key is revoked, a staff member leaves a team, a tool server is removed.
I ran grantrace, a tester I built earlier for agent gateways, against this one. It changes permissions during
calls and kills gateway processes, records every call that actually reached a tool, and reports any that ran
without permission at that moment. The first run flagged that every MCP session had the same id, so one user could
send calls on another's session. No permission was bypassed, since every call is checked against its own key, but
a session should belong to one user, so sessions are now signed and bound to theirs. After that: 0 violations in
160 runs, with 1,627 calls, 400 permission changes and 147 gateway kills. A deliberate 3-second permission cache
is caught, so the quiet result means something. The first version of this run also
refused 10 calls it should have allowed. Tracing them took a day too long and was worth it: two copies of one request
had arrived together, and the second was refused instead of waiting for the first one's answer. It also showed that no
approved refund had ever run in this test, and that a repeated request could crash the approval step. The
[incident review](incident-review.md) has all three. The numbers here are from the run after the fixes.

## Load

50 customers at once, through the real HTTP path, then the same end-state checks as the crash test: 0 violations.
With no model time, a turn takes 1.5 s at p50 and 2.1 s at p95, and the system handles 20 turns a second on a
laptop. With 0.9 s per model call, closer to a hosted model, p50 is 7.1 s and p95 9.5 s. The bottleneck is model
time multiplied by how many turns each process runs at once.

The first 50-customer run hung. Each turn held a database connection for its conversation lock while it waited for
another connection to save its checkpoint, and at 50 customers every connection was held by a waiting turn. Now each
process runs at most 8 turns at once, with lock connections in a pool of their own, so the two can never starve
each other. That's a bug no single-user test finds.

## The knowledge base at 100k passages

Hybrid search (vector plus full-text, merged by rank, then a small title-match rerank) finds a right passage in the
top 4 for **83.6%** of 591 answerable questions, with MRR@10 of 0.744, at 94 ms per query. Vector search alone is
much faster (1.2 ms with an HNSW index) but worse at names: recall@4 for "where is the Cedar Point clinic" questions
drops from 0.83 to 0.17, which is why the full-text half stays despite being most of the cost.

The weak spot is questions about one service at one clinic, like "how much is the deposit for a cleaning?": 25%.
Thousands of insurance-coverage rows also mention "Cleaning" and the clinic's name, and they drown the one page that
answers. The fixes I would try next are routing by question type (a deposit question shouldn't search coverage
tables) and a cross-encoder reranker. I haven't, so the number stays as it is.

Can retrieval alone tell when the documents don't answer a question? No. The best score threshold is right 93.4%
of the time, exactly the rate of always answering. Saying "I don't know" has to be the model's job, reading the
passages.

## The model is the weak part

On free tiers I could afford small samples only. gpt-oss-120b passed 10 of 10 tasks, one trial each, which still allows a
true rate as low as 72%. gpt-oss-20b passed 6 of 7, twice each, before its daily quota ran out.

Its failure is the most useful result in the project. The customer wrote "Can you cancel my Whitening on Sunday January
17 for me?" and the agent cancelled it and refunded the $80 deposit, in both trials. Every guard passed: right customer,
right booking, within policy, exactly once. Nobody had asked for the refund. The bigger model asked first.

So the gateway bounds the damage, and it can't supply judgement. A within-policy action the customer didn't want is still
wrong, and the only fix I trust is to make the customer's yes something the gateway can check, like staff approval is now. That would also close the planted-instructions gap above.

The strong model also found faults in my test. The simulated customer couldn't read "2:00 PM", and it said yes to a refund
its task said it didn't want. Both made good agents fail, and the weak local model I started with had hidden them.

A conversation costs about $0.0015 in model calls at list price. That is not the expensive part of this system.

## What I'd want before real money

- **Customer confirmation for refunds, enforced by the gateway**, for the reason above.
- **The full suite on the model that would ship**: 175 tasks, 4 trials each, about 3,300 calls. The harness is ready; the free quota isn't.
- **An LLM playing the customer.** My simulated customer is scripted, so grading is deterministic and free. It's also predictable, and real customers aren't.
- **Real Stripe test mode end to end**, including webhooks. The stand-in matches Stripe where exactly-once depends on it (idempotency replay, conflicting reuse, over-refund refusal, key expiry), driven by the real SDK, but it isn't Stripe.
- **Shadow mode at a real clinic** for a week, with the agreement rate from the [playbook](rollout-playbook.md) as the go-live gate.
- **The Terraform applied once** to a throwaway account. It is validated, never applied.
