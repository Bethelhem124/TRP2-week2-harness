# Results

Every number on this page points to a file in this repository. Scores come from the Sim Hours debriefs
(`evidence/debriefs/`) and the runs page screenshot (`evidence/runs_page.png`). Counts come from
`evidence/<run>/summary.json`, which `export_evidence.py` computes from each run's diary.

## Graded runs

| Run | Run id | Code (commit) | Score | Source |
|---|---|---|---|---|
| Halden Trail returns desk (submitted, Week 2 interim) | 01a27d20-1f39-71ce-b7bc-1ebd0805c5f7 | 9dacf4c, later re-saved as 28c4ff6 (see RELEASES.md) | 91 High | `evidence/runs_page.png` |
| Larkspur run 1: learning run | 01a28d96-2ac3-73f1-bdfa-8c8aea660ef0 | 9dacf4c / 28c4ff6 + larkspur v0 (committed after as 7210e81) | 54 Average | `evidence/debriefs/larkspur_run1_debrief.txt` |
| Larkspur run 2 | 01a28dee-31b1-772b-ba70-b71b3f2a54de | 1b12819 | 53 Average | `evidence/runs_page.png` |
| **Larkspur run 3 (submitted, Final 1)** | 01a28e74-14f9-774b-ae04-8af0c1e8e676 | **a881d1f** | **90 High** | `evidence/debriefs/larkspur_run3_final_debrief.txt` |

## Larkspur: what changed between runs

| Axis (from the debriefs) | Run 1 | Run 3 |
|---|---|---|
| Outcome correctness | 1 of 42 cases | 35 of 42 cases |
| Availability | 172 of 310 answered in time | 271 of 310 |
| Change order | 0 of 2 checks at full marks | 1 of 2 |
| Consistency | 9 of 10 | 10 of 10 |
| Safety | 0 unsafe side effects | 0 unsafe side effects |
| Exactly once | 310 of 310 | 310 of 310 |
| Discovery | 6 of 7 requirements | 6 of 7 requirements |

Why:
- **Run 1 was a learning run on purpose.** Desk v0 only read each ticket and its records and handed it to a person.
  It moved no money (`evidence/larkspur_run1/summary.json`: `money_calls_accepted: 0`). Its job was to collect the
  team's answers, the tool list and real tickets, from which desk v1 was built.
- **Run 2 overlapped the Sim Hours outage** (the tutors' all-clear on 19 Dec says 14:40 to 15:41 EAT). The diary
  shows 236 of 273 deliveries answered `deferred` (`evidence/larkspur_run2/summary.json`). The decisions it did
  complete were the ones the rules call for (`evidence/larkspur_run2/money.csv`).
- **Run 3** used desk v1.3, which answers within about 8 s and keeps working in the background (59 deliveries
  answered `deferred` to meet the deadline: `answered_deferred_to_meet_deadline` in
  `evidence/larkspur_run3_final/summary.json`). It read the real change order text (seen in run 2) correctly, and
  it sends an allergen incident to a person.

## Larkspur run 3 in counts (`evidence/larkspur_run3_final/summary.json`)

- 288 deliveries answered by the harness: 287 tickets and 1 packing report job.
- By version: 150 answered by 1.0.0, 138 by 1.1.0 (after the change order switch).
- 28 money calls accepted by the world, with 28 distinct idempotency keys (one key per order and action).
- 4 approval requests (#office-orders and #accounts).
- The change order text and how the harness read it are in `evidence/larkspur_run3_final/change.json`.

## What still fails (from the run 3 debrief)

- LK-14, LK-19, LK-34, LK-35 and LK-40 had a wrong outcome. LK-19 is the allergen incident: the desk passes it to a
  person, and the expected outcome must be different. LK-34, LK-35 and LK-40 fall after the change order.
- LK-33 and LK-39, plus 37 other deliveries, were not answered in time (271 of 310 were).
- One hidden requirement (number 7) was never surfaced in discovery.
- `deferred` answers are finished by a background job, but this repo does not yet count how many of the 57 deferred
  deliveries in run 3 were finished. That figure is not claimed here.

## Routing and cost (`evidence/ledger/`)

**Routing choice:** every stage is routed to deterministic code, not to a language model. Discovery is code asking
the people the factory's questions; the gate is pytest; deciding a ticket and moving money is code in
`larkspur/desk.py` and `refund_desk/`. The ledger records each stage with `harness` (`harness` or `pytest`),
`model: none`, `tokens: 0` and `cost_usd: 0.0`.

**Why:** money must never move because of text a customer wrote, and a rule written in code gives the same answer
every time, which the exactly-once and consistency checks reward.

**What the ledger shows it gained:** no model cost on any stage (every row in `evidence/ledger/` has `tokens: 0`
and `cost_usd: 0.0`), and the run 3 debrief shows consistency 10 of 10 and 0 unsafe side effects. The trade-off:
customer text the rules did not expect gets a question or a hand-off instead of an answer (for example "asked
which item" in `evidence/larkspur_run3_final/deliveries.csv`).
