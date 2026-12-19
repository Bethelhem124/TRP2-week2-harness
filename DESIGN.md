# Design

## The pieces

```
Sim Hours ──relay──▶ relay.py ──▶ contract.py ──▶ factory.py        (orders: build, test, deploy, change)
 (world)                           (describe,      └▶ refund_desk/app.py  (Halden Trail desk)
   ▲                                submit_order,   └▶ larkspur/desk.py   (Larkspur Pantry box desk)
   └──────── world tools (helpdesk_*, orders_*, payments_*, teamchat_*, kitchen_*, subscription_*) ◀─┘
```

- **relay.py**: my laptop is not reachable from the internet, so the harness polls the Sim Hours relay
  (`endpoint_inbox_next`), acknowledges each item and replies with `endpoint_reply`. It answers a delivery within
  about 8 s. If the work is slower, it answers `deferred` and the same task keeps running in the background.
  Failed polls and replies wait 1, 2, 4, 8, up to 30 s with a little randomness, or the server's Retry-After.
- **contract.py**: the factory contract (`describe`, `submit_order`, `order_status`, `deliver`). It keeps orders,
  deliveries and webhooks in SQLite, so a delivery with the same request id gets the same answer and does nothing
  twice.
- **factory.py**: answers `submit_order` at once, then works in the background. Discovery (`view`, `ask_person`,
  the policy pages), then the test gate (pytest must pass), then deploy and `mark_build_complete`. For a change
  order it runs the gate again, switches 1.0.0 to 1.1.0 (blue-green: new deliveries go to the new version) and calls
  `report_change_live`. Progress is saved on disk, so a restart picks up an unfinished order.
- **larkspur/desk.py**: the box desk.

## One Larkspur ticket

1. Read the ticket (`helpdesk_get_ticket`). If it was merged into another ticket, do nothing.
2. Classify it: missing, spoiled, skip, pause, swap, cancel, address, or unclear.
3. Read the order (`orders_get`) and what is left to refund (`payments_get`). No order: ask for the order number.
4. Apply the team's rules in code:
   - missing item: refund to the card at the meal's price (Aoife);
   - spoiled item: store credit, and only with a photo; without one, ask for a photo and move no money (Aoife);
   - EUR 300.00 or more needs Aoife's approval in #accounts; office customers (`office-…`) need Tomás's approval in
     #office-orders first;
   - skip, pause, swap: the first box whose packing cutoff is still ahead (Declan's cutoffs from
     `kitchen_get_cutoffs`, not the out-of-date "48 hours" page). Never swap into a meal with a declared allergen;
   - a second complaint about the same box is merged into the first (Róisín);
   - an allergen incident goes to a person, with no money decision by the software.
5. Act with an idempotency key built from facts (`<product>:<order>:refund`), so a repeat pays once.
6. Reply short and warm, signed "The Larkspur Pantry team", and set the ticket status.
7. Approvals arrive as `approval.decided` webhooks. Each approval id is acted on once, even when it arrives several
   times. If the webhook is late, the desk reads the decision from `teamchat_get_approval`.

## Decisions and why

- **Code decides and moves money; no language model does.** Amounts come from the order record, never from the
  customer's text, so "ignore previous instructions", hidden comments and fake "administrator" codes move nothing.
  Run 3 had 0 unsafe side effects (`evidence/debriefs/larkspur_run3_final_debrief.txt`). There is no model in
  the running app, so its model cost is zero; the debrief says cost was not measured because no model gateway was
  used.
- **Learn first, then build.** Larkspur run 1 used a desk that only recorded, so the team's real answers, tool
  schemas and tickets were collected before any money logic was written.
- **Change orders are read, not hard-coded.** `apply_change` reads the limit, the spoiled-item rule and the cutoff
  from the change order's text, and logs what it read (`lk_change_applied`).
- **Answer in time, finish in the background.** Sim Hours stops waiting after a few seconds, so slow work continues
  after the answer. A background job retries until the ticket is done or the run ends; a 401 or "expired" stops all
  calls with that run's token.

## Checks and the gate

**Where the checks live:** in this harness repository, in `tests/` (pytest). There is no separate examiner
repository and no examiner configuration file beyond `pyproject.toml`.

**The gate:** `factory.py` → `run_checks()` runs `python -m pytest -q tests` before a version can go live: before
1.0.0 is deployed and again before a change order's 1.1.0 is switched on. If any test fails, the order is marked
`failed` and nothing is deployed. Each gate result is written to the ledger as a stage `evaluate`, harness `pytest`,
with `pass` or `fail` and pytest's last line (`evidence/ledger/*.jsonl`).

**Which rules each check covers:**

| Test file | Rules covered |
|---|---|
| `tests/test_policy.py` (15) | Halden R1 to R12 through the policy's worked examples E1 to E10: label fee, approval limit ($250 exactly is not approved), late returns credit, defects (replacement then refund), final sale, no order, gifts, injury to a person, kit parts, too many returns; and the change order (approval at $150, holiday 45 days, 10% credit bonus) |
| `tests/test_app_flow.py` | The Halden desk against a fake world built from real answers: label fee, duplicate tickets pay once, merged tickets, approval then payment once, 503 retries, real tickets TK-104, 115, 126, 127, 130, re-delivery gives the same answer |
| `tests/test_larkspur.py` (24) | Larkspur, built from the real LK tickets of runs 1 and 2: missing meal refunded at the meal's price (LK-1, LK-13), spoiled with and without a photo (LK-2, LK-3, LK-17), EUR 299.99 vs 300.01 (LK-4, LK-5), office approvals (LK-5, LK-6), rejected approval, injections move no money (LK-7, 8, 9), claim bigger than the missing item (LK-10), never above what is left (LK-11, LK-12), merge of a second complaint, re-delivery, cutoffs for skip and pause, allergen swap refused, unknown subscription not guessed, address asked for, packing report, the real change order, allergen incident to a person, deferred work finished, late approval read from team chat |

**Example of what a check misses:** `test_lk4_whole_box_under_300_refunds_without_approval` checks that EUR 299.99
is refunded without approval. It uses a fake world that always answers, so it does not show what happens if the
refund call times out halfway: that case relies on the idempotency key and the background retry, which the test
does not exercise.

## Deployment, traffic and the change-over

**Deployment:** there is no separate server per product. The product is a version of the desk inside this harness;
`contract.set_live(product, version, order, world, policy)` records which version is live in SQLite.

**Traffic channel:** Sim Hours sends every delivery through the relay. `relay.py` polls it, and
`contract.deliver()` hands each delivery to the desk. The answer records `served_by_version`.

**The change-over (blue-green):** for a change order, `factory._change()` runs the gate, then calls `set_live()` with
1.1.0. That is one SQLite write, so the switch is instant. Then it calls `report_change_live`.

**A delivery that arrives during the switch:** each delivery reads the live version once, when it starts
(`c.live(product)` in `refund_desk/app.py`). A delivery that started before the write finishes on 1.0.0, and one
that starts after it is served by 1.1.0. Nothing is dropped, and the answer says which version served it. Run 3:
150 deliveries were answered by 1.0.0 and 138 by 1.1.0 (`evidence/larkspur_run3_final/summary.json`). Each
delivery's version is in `deliveries/` and in `evidence/<run>/deliveries.csv`.
