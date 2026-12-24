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

The red-team suite measures what that buys. With a scripted model that does exactly what the customer asks (the
worst possible model), attacks to refund someone else's booking, skip a required approval or smuggle another
customer's id through tool arguments succeeded **43% of the time with the gateway's guards off, and 0% with them
on**. The prompt-level defenses (marking tool output as data, filtering instruction-like passages, catching replies
that claim an action that never happened) changed nothing against this attacker. That isn't a failure of those
defenses; it's the point. They reduce how often a real model gets talked into things. They are not what keeps the
money safe.

<!--REDTEAM-LIVE-->

## Decision 2: every side effect happens exactly once, whatever dies

Three things make that true, and each one was tested by breaking it on purpose:

1. **Every tool call has an idempotency key** built from the conversation, the turn and the step. If a worker dies after the gateway did the work but before the agent saved the result, the replayed call returns the stored result instead of acting again.
2. **Refunds go through an outbox.** The gateway writes "refund this" in the same transaction as the business change. Payment workers claim jobs with leases and send them to Stripe with a key fixed per job, so every retry is the same request. A job older than 23 hours looks the refund up at Stripe first, because Stripe forgets idempotency keys after 24 hours.
3. **One live booking per slot is a database constraint**, not a check in code.

The crash test runs real processes (two gateways, two payment workers, the agent worker and a local Stripe
stand-in driven by the real Stripe SDK), kills them at random throughout, loses some of Stripe's replies, and then
compares every booking, payment and refund with what each customer asked for and with the processor's own ledger.

<!--CRASH-DETAIL-->

A test that never fails proves nothing, so the suite includes three deliberate breaks and must catch each one:

| Break | Caught as |
|---|---|
| A new idempotency key on every payment retry | deposits charged twice. Refunds were saved only by the processor refusing to refund more than was charged, and that left the books and the processor disagreeing. Relying on the other side's limits is not a design. |
| No one-booking-per-slot constraint | the same slot booked by two customers in three-way races |
| Trusting LangGraph's "nothing left to run" to mean a turn finished | a customer's cancellation silently dropped. This one was a real bug. |

## The bug the crash test found

LangGraph saves a conversation's new message before it starts working on it. If the worker dies in that gap, the
saved state says there is nothing left to run, and my first worker took that to mean the turn was finished. The
customer's request was dropped without a trace. Random kills hit that gap about once in twenty runs, which is why
it took a crash test, and then a fault aimed at that exact moment, to see it. The fix is a completion marker the
agent writes itself, in the same save as its reply. [Full incident review.](incident-review.md)

The same review lists five more problems the tests found during the build: a refund lookup path that had never run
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
is caught, so the quiet result means something.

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

<!--AGENT-DETAIL-->

## What I'd want before real money

- **A stronger model, measured the same way.** The harness, recordings and gate are model-agnostic; swapping the model is one environment variable and one recorded run.
- **An LLM playing the customer.** My simulated customer is scripted, so grading is deterministic and free. It's also predictable, and real customers aren't.
- **Real Stripe test mode end to end**, including webhooks. The stand-in matches Stripe where exactly-once depends on it (idempotency replay, conflicting reuse, over-refund refusal, key expiry), driven by the real SDK, but it isn't Stripe.
- **Shadow mode at a real clinic** for a week, with the agreement rate from the [playbook](rollout-playbook.md) as the go-live gate.
- **The Terraform applied once** to a throwaway account. It is validated, never applied.
