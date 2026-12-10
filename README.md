# Night Watch

Fraud-decision service for RUET CSE Fest 2K27 "Byte City", Mission 01. Spec: `NIGHT_WATCH_SPEC.md`; plan: `docs/night-watch-prd.md`.

## Run

```sh
python -m venv .venv && .venv/Scripts/pip install -r requirements.txt -r requirements-dev.txt   # bin/ on Linux/macOS
export OPENAI_API_KEY=...            # rule compiler (GPT-5.4 mini)
uvicorn nightwatch.app:app --port 8000 --workers 1    # exactly one worker: state is in memory
```

Docker: `docker build -t nightwatch . && docker run -e OPENAI_API_KEY -p 8000:8000 nightwatch`

## Test

```sh
python -m pytest -q                                         # unit + HTTP tests (LLM faked)
python -m pytest -q tests/test_sequencer.py -k gap          # one test
python -m scripts.check_compiler --nights 3                 # live: held-out rules + cold-cache load
python -m scripts.replay_night http://localhost:8000        # live: Night 0 replay, diffs graded fields
python -m scripts.live_bench https://nightwatch.gotiq.co --nights 5   # live: cold-cache nights vs oracle, exits 1 on any diff
```

## Layout

| Module                                 | Role                                                                    |
| -------------------------------------- | ----------------------------------------------------------------------- |
| `nightwatch/validation.py`             | 400 errors (PS §8.4)                                                    |
| `nightwatch/sequencer.py`              | Per-session seq order, gap timeout, duplicates / 409s, request deadline |
| `nightwatch/night.py`                  | Ledger, holds, freezes, verdicts, decision pipeline (PS §10)            |
| `nightwatch/rules.py`                  | Condition evaluation, combination of matched rules                      |
| `nightwatch/facts.py`                  | Event fields, built-in facts, table-driven features                     |
| `nightwatch/compiler.py` + `prompt.md` | English rule → condition tree, cached per text                          |

## Deploy

Pull-based CD on the VPS (`deploy/deploy.sh`, every minute): ships `main` only after CI's `test` job passed, rolls back if `/health` fails. `GET /version` reports the running commit. `touch /srv/nightwatch/FREEZE` stops deploys (scheduled for 21:50 Dhaka on 10 Dec, before grading); a restart would wipe nights in progress. After changing `nightwatch.env`, recreate the container (a `docker restart` keeps the old environment).
