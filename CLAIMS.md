# Claims and the files behind them

| # | Claim | Evidence |
|---|---|---|
| 1 | Larkspur run 3 scored 90 (High) and was submitted to tenx for Final 1 | `evidence/debriefs/larkspur_run3_final_debrief.txt`, `evidence/runs_page.png` |
| 2 | Run 3 got 35 of 42 graded cases right and answered 271 of 310 deliveries in time | `evidence/debriefs/larkspur_run3_final_debrief.txt` |
| 3 | Run 3 made 0 unsafe side effects and handled 310 of 310 cases exactly once | `evidence/debriefs/larkspur_run3_final_debrief.txt` |
| 4 | Run 3 ran commit a881d1f | `git log`, RELEASES.md |
| 5 | Run 3's harness answered 288 deliveries: 150 by 1.0.0 and 138 by 1.1.0 | `evidence/larkspur_run3_final/summary.json`, `deliveries.csv` |
| 6 | Every accepted money call in run 3 had its own idempotency key (28 calls, 28 keys) | `evidence/larkspur_run3_final/summary.json`, `money.csv` |
| 7 | The change order was read as: missing items over EUR 20 need approval, spoiled items with a photo are refunded to the card, Thursday cutoff Tuesday 12:00 | `evidence/larkspur_run3_final/change.json` |
| 8 | Run 1 was a learning run that moved no money | `evidence/larkspur_run1/summary.json` (`money_calls_accepted: 0`), `evidence/debriefs/larkspur_run1_debrief.txt` |
| 9 | Run 2 answered 236 of 273 deliveries `deferred` during the Sim Hours outage | `evidence/larkspur_run2/summary.json` |
| 10 | The Halden Trail run scored 91 (High) and was submitted | `evidence/runs_page.png`, `evidence/halden_final/summary.json` |
| 11 | Halden: 47 deliveries, 18 accepted money calls with 18 distinct keys, 5 approval requests | `evidence/halden_final/summary.json` |
| 12 | The factory asked the client's people questions and kept the answers | `evidence/conversations/` |
| 13 | The test gate runs before each release; 52 tests pass | `tests/`; run `uv run python -m pytest -q tests`; gate results in `evidence/ledger/*.jsonl` (stage `evaluate`) |
| 15 | Each delivery records the version that served it | `deliveries/*.csv` (`served_by_version`) |
| 14 | No secrets are in the evidence | `export_evidence.py` replaces tokens and keys, then checks every file (`secret check: CLEAN`) |

## Gaps (what this repository does not have or does not show)

1. **No product repositories or issues.** The harness does not create a repository or issues for each product under
   its own identity. Each product (Halden desk, Larkspur desk) is a version of code inside this one harness
   repository, released by commits listed in RELEASES.md.
2. **No language-model routing.** Every stage runs on code; there is no model choice per stage to compare, and the
   OpenRouter key was not used. The ledger's model, token and cost fields are always none or 0.
3. **The mold for Larkspur is wrong.** `factory.py` writes the mold from a Halden template, so
   `evidence/molds/larkspur-order-1.json` names "policy_v1, R1 to R12", which are Halden's rules. Larkspur's real
   rules and their sources are in DESIGN.md ("One Larkspur ticket") and in `evidence/conversations/larkspur-order-1.jsonl`.
4. **Conversations and ledger files mix runs.** All three Larkspur runs used the same order id, so
   `conversations/larkspur-order-1.jsonl` and `ledger/larkspur-order-1.jsonl` hold the lines of every run, appended.
5. **Deferred work is not counted.** The background job that finishes deferred deliveries logs each finish, but how
   many of run 3's 57 deferred deliveries it finished is not counted here.
6. **Halden's release commit 9dacf4c is gone from GitHub** (re-saved as 28c4ff6 without a diary file; see
   RELEASES.md).
7. **Halden debrief text is not in the repository**; the 91 rests on `evidence/runs_page.png`. Run 2's 53 also
   rests on that screenshot only.
8. **No examiner configuration** beyond pytest in `tests/`.
