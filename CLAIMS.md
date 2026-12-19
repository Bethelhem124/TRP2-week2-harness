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
| 13 | The test gate runs before each release; 52 tests pass | `tests/`; run `uv run python -m pytest -q tests` |
| 14 | No secrets are in the evidence | `export_evidence.py` replaces tokens and keys, then checks every file (`secret check: CLEAN`) |

Not claimed: how many deferred deliveries the background job finished in run 3 (not counted yet), and any cost in
dollars (no model was used at runtime).
