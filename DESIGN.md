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
