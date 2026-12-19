# TRP2 Week 2 harness: a software factory for Sim Hours

This harness takes an order from a client in Sim Hours, talks to the client's people, builds a small app, tests it,
deploys it, answers the live tickets, and ships a change order mid-shift. It built two apps:

- **Halden Trail returns desk**: reads return requests, applies the returns policy (R1 to R12) and refunds, credits
  or asks for approval. Run score 91 (High), submitted.
- **Larkspur Pantry box desk**: skips, pauses, swaps, address changes, and missing or spoiled items for a meal-kit
  company, with packing cutoffs, allergens, approvals and a weekly packing report. Final run score 90 (High),
  submitted for Final 1.

Results and the files behind every number: [RESULTS.md](RESULTS.md) and [CLAIMS.md](CLAIMS.md).
How it works: [DESIGN.md](DESIGN.md). Versions: [RELEASES.md](RELEASES.md).

## How to start

Needs Linux or WSL with [uv](https://docs.astral.sh/uv/).

```bash
uv sync                                   # install the dependencies
uv run python -m pytest -q tests          # the test gate: all tests must pass
# the relay key lives outside the repo, one line: SIMHOURS_RELAY_KEY=...
set -a && source ~/.secrets/w2.env && set +a
uv run python relay.py                    # connects to the Sim Hours relay and waits for orders
```

Then start a run in Sim Hours (My agents → Endpoints). Each run's diary is written to `data/log.jsonl` (kept out
of git, because it holds run tokens). To publish a run's evidence safely:

```bash
uv run python export_evidence.py my_run=data    # writes evidence/my_run/, removes every secret
```

## Models

The running app uses **no language model**. Every decision, and every money movement, is made by code
from the client's rules, so a customer's text can never move money. The Sim Hours debriefs show cost as
"not measured: the run used no model gateway". The OpenRouter key from the tutors was not used.

## Where the files are

| Path | What it is |
|---|---|
| `relay.py` | Polls the Sim Hours relay, answers within the deadline, retries with growing waits |
| `contract.py` | The factory contract; orders, deliveries and webhooks stored in SQLite (exactly once) |
| `factory.py` | Discovery, test gate, deploy, change orders (blue-green switch) |
| `refund_desk/` | Halden Trail desk and its policy files |
| `larkspur/desk.py` | Larkspur Pantry box desk |
| `tests/` | Tests built from real tickets seen in the runs |
| `evidence/` | Debriefs, runs page, per-run counts, deliveries, money calls, change orders, interviews |
| `conversations/`, `ledger/`, `molds/` | The factory's own records: answers from the people, stage log, build notes |

## Credit: who did what

I want to be clear about this, because the rules ask for it.

**Written with an AI assistant (Claude):** most of the Python code in this repository, the tests, the evidence
script and the first drafts of these documents. I asked for every part, ran it, and checked it against what
happened in the runs.

**My part:**
- I set up the environment (WSL, VS Code, uv, the relay endpoint and its key) and kept the secrets out of git.
- I operated every Sim Hours run myself, watched the relay, and reported errors with the run id and time.
- I decided to use Larkspur run 1 as a learning run, and gave the run reports and debriefs that each fix was built
  from (run 1's tickets, run 2's real change order).
- I ran the tests before every release, committed and pushed each version, and chose which run to submit.
- I applied the tutors' advice (fast acknowledgement, growing waits, stop on run end, finish deferred work).


