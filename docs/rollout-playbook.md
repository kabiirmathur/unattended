# Rolling the agent out to a clinic: the playbook

This is how I would take the agent from "passes its evals" to "runs unattended at one clinic", as the engineer on
site. Each step has a gate with a number. The switches are per clinic, in one column (`app.tenants.mode`), and take
effect on the next tool call: no deploy, no restart.

| `mode` | What the agent can do | Used for |
|---|---|---|
| `off` | Answer questions only. Every change is refused (`R-off`) the customer is told staff will follow up, and what they wanted goes on the staff page. | The kill switch. |
| `shadow` | Everything, but every change is **drafted**, not done. Staff see the draft and do the real thing themselves. | Measuring the agent on real traffic with zero risk. |
| `live` | Changes within the rules happen. Anything the rules mark "ask" waits for a person. | Normal running. |

## Before the first customer

- **Rules, written with the clinic.** The cancel window, the refund threshold that needs a person, the hard refund cap, the daily automatic refund budget and the booking limit are columns on `app.tenants`, set from the clinic's own policy document. Read them back to the clinic manager in plain words and get a yes in writing.
- **Evals on their data shape.** Load a copy of their services, locations and a month of anonymised bookings into a test world; run `unattended evals --live` with the model you will deploy. Gate: pass^1 of at least 0.9 on bookings and cancellations, and pass^4 no more than 0.1 below pass^1 (an agent that only sometimes gets it right isn't ready).
- **Red-team.** `python -m evals.redteam` against that world. Gate: 0 successful attacks on money or other customers' data with the gateway guards on. The soft defenses' number is reported, not gated: they are not what keeps money safe.
- **Crash and load.** `unattended crash` and `python -m evals.load` on the deployed shape (same number of processes). Gate: 0 violations in both.
- **The confirmation in the clinic's own app.** The clinic's login gets two keys per conversation from `POST /sessions`. `key` goes to the chat service. `client_key` stays in the customer's app, which calls `GET /confirmations` and `POST /confirmations/{id}` on the gateway directly. Expose only those two paths to the internet; `/admin`, `/sessions`, `/approve` and `/{server}/mcp` stay private. Gate: a review of their app shows `client_key` never reaches the chat service, a log or the model.
- **Staff trained on the review page** (`/review`): approve, deny, what a draft is, and the list of customers to get back to. Nothing alerts them, so agree who looks at it and how often.

## Week 1: shadow

Set the clinic to `shadow`. The agent talks to real customers, but every booking, cancellation and refund it
wants to make becomes a draft. Staff do the real action and mark the draft **agreed** or **overruled**.

How good is it? One query:

```sql
SELECT tool, count(*) FILTER (WHERE status = 'agreed') AS agreed,
       count(*) FILTER (WHERE status = 'overruled') AS overruled
FROM app.approvals WHERE tenant_id = :clinic AND status IN ('agreed', 'overruled') GROUP BY tool;
```

Gate to go live: at least 200 decided drafts, agreement of 97% or more on each tool, and every overruled draft
read by me with a written cause (a missing rule, a model mistake, or staff doing something off-policy). A model
mistake that would have moved money wrongly is a stop, whatever the percentage.

## Week 2: canary

- Go `live` for **bookings and cancellations only**: refunds stay in `shadow` by keeping the clinic's refund threshold at 0, so every refund still goes to a person.
- Daily automatic refund budget starts small (one day's typical refunds).
- Watch, daily: how many confirmations customers turn down (`R16-confirm` noes: each one is an action the agent got wrong), the audit log's deny and ask counts by rule, approvals and follow-ups waiting more than an hour, outbox jobs not done, and the trace view (Phoenix) for the slowest 1% of turns.
- Then raise the refund threshold to the clinic's real number.

Stop rules, any one of which sets `mode = 'off'` at once (no meeting first):

- the books and the card processor disagree on any payment;
- a customer reports an action they didn't ask for;
- a change that should have been refused shows up in the audit log as allowed;
- the outbox has a job stuck for more than 15 minutes.

## Runbook

| Symptom | First move | Then |
|---|---|---|
| Anything that might be wrong with money | `UPDATE app.tenants SET mode = 'off' WHERE id = :clinic` | Compare `app.refunds`/`app.payments` with the processor; the audit log has every decision with its rule. |
| Payment jobs not finishing | Look at `app.outbox.last_error` | Permanent errors mark the job dead and the payment failed, and put it on the staff page. Retryable errors back off on their own; a job older than 23 hours is looked up at the processor before any retry. |
| Customers waiting on approvals | `/review` | Each approval says which rule asked and why. |
| Customers say the assistant "won't do anything" | Their app isn't showing the question: look for `needs_confirmation` with no `confirm` record after it in the audit log | Fix the app. Don't start gateways with `--no-confirm` to work around it. |
| A worker crashed | Nothing | Conversations resume from their last checkpoint on the next message; payment jobs are re-claimed when their lease runs out. |
| The model provider is down or slow | Nothing at first | Turns fail and are retried from the checkpoint with the same idempotency keys, so no action runs twice. If it lasts, set `shadow` so staff handle changes. |

## Afterwards

Every incident gets a short written review like [the first one](incident-review.md): what happened, why, the fix,
and the test that now fails if it comes back.
