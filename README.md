# Night Watch

Our entry for the RUET CSE Fest 2K27 "Byte City" AI Hackathon, Mission 01 "Night Watch".

Night Watch is a bank fraud-checking service. It receives the events of a simulated banking night (logins,
transfers, card payments, analyst verdicts and so on), keeps every account's balance, and decides for each payment
whether to approve it, hold it for an analyst, or decline it. The bank's fraud rules arrive as plain English and can
change during the night.

**Live service:** https://nightwatch.gotiq.co

## What the AI does

- **One job only: reading the rules.** Each English rule is sent to an OpenAI model, which turns it into an exact,
  structured rule. The model must answer in a fixed format, and each rule is translated once and then reused.
- **Everything else is ordinary code with no AI:** putting events in order, handling repeats and missing events,
  balances, holds, freezes, checking rules against each event, and computing the numbers rules ask for. Given the
  same night, the service always gives the same answers.

## What works live

Everything the problem asks for runs on the live service:

- the two required endpoints, `GET /health` and `POST /decide`
- rules in English, including rule changes during a night
- events that arrive late, twice, out of order or not at all
- balances, holds, hold limits per hour, account freezes and analyst verdicts
- many nights at the same time, each kept separate
- every answer within 8 seconds

## Routes

Base URL: `https://nightwatch.gotiq.co`

| Method | Route     | What it does                                                |
| ------ | --------- | ----------------------------------------------------------- |
| GET    | `/health` | Says the service is up: `{"status":"ok"}`                   |
| POST   | `/decide` | Takes one event of a night as JSON and returns its decision |

Every event type (night start, rule update, login, transfer, card payment, analyst verdict and so on) goes to
`/decide`; the event's `type` field says which one it is. The first event of a night is always its start, which
carries the accounts and the rules.

### Example: a transfer (from the organizers' sample night)

Request, `POST /decide`:

```json
{
  "session_id": "S-014",
  "seq": 6,
  "type": "TRANSFER",
  "ts": "2026-12-10T23:20:00+06:00",
  "received_at": "2026-12-10T23:20:03+06:00",
  "customer": {
    "id": "C-113",
    "segment": "SALARIED",
    "age_band": "26-35",
    "account_age_days": 1460,
    "last_active_days": 1,
    "avg_monthly_out": 30000,
    "home_geo": "Rajshahi"
  },
  "account_id": "A-113",
  "amount": 15000,
  "rail": "NPSB",
  "device_id": "D-ff02",
  "geo": "Dhaka",
  "counterparty": {
    "account_id": "X-771",
    "bank": "Eastern Bank",
    "name": "Rakib Traders",
    "first_seen": null
  },
  "memo": "invest bonus"
}
```

Response, `200`:

```json
{
  "decision": "HOLD",
  "reason_codes": ["ACCOUNT_TAKEOVER"],
  "matched_rules": ["R-ATO-03"],
  "actions": [],
  "balance_after": 65000,
  "facts": {
    "f.mins_since_sim_swap": 15,
    "counterparty.is_new": true,
    "f.out_count_10m": 0,
    "f.failed_logins_45m": 2
  },
  "explanation": "HOLD by R-ATO-03 (ACCOUNT_TAKEOVER); facts: f.mins_since_sim_swap=15, counterparty.is_new=true, f.out_count_10m=0, f.failed_logins_45m=2."
}
```

- `decision`: `APPROVE`, `HOLD` or `DECLINE` for payments, and `ACK` for events that move no money.
- `reason_codes` and `matched_rules`: why, and which rules matched.
- `actions`: `[{"type": "FREEZE", ...}]` when the account gets frozen, otherwise empty.
- `balance_after`: the account's spendable balance after this event.
- `facts`: the values the rules looked at.

### Answers other than 200

| Status | Body                              | When                                                                 |
| ------ | --------------------------------- | -------------------------------------------------------------------- |
| 400    | `{"error": "MALFORMED_JSON"}`     | The body isn't a JSON object                                         |
| 400    | `{"error": "MISSING_FIELD"}`      | A required field is missing or null                                  |
| 400    | `{"error": "INVALID_FIELD"}`      | A field has the wrong type or an impossible value                    |
| 400    | `{"error": "UNKNOWN_TYPE"}`       | `type` isn't a known event type                                      |
| 400    | `{"error": "UNKNOWN_SESSION"}`    | The night hasn't been started                                        |
| 400    | `{"error": "UNKNOWN_ACCOUNT"}`    | The account isn't one of the night's accounts                        |
| 409    | `{"error": "PAYLOAD_MISMATCH"}`   | An event number already used arrives with different contents         |
| 409    | `{"error": "STALE_SEQ"}`          | The event arrives after the night already moved past it              |
| 422    | `{"error": "COMPILATION_FAILED"}` | The English rules couldn't be read (night start or rule update only) |

A rejected event (400) changes nothing, so the same event number can still be sent correctly later.

## How it works

```
event ─► check it ─► put it in order ─► update the night ─► apply the rules ─► answer
                                                                  ▲
                       English rules ─► AI translation ───────────┘
```

1. **Check it.** A bad event (for example a missing field or an unknown account) gets a clear error and changes
   nothing.
2. **Put it in order.** Each night is processed strictly in its own order. A repeated event gets exactly the same
   answer as the first time. A missing event is waited for briefly, then skipped.
3. **Update the night.** Money coming in is credited. For a payment, the service checks for a frozen account and
   enough money before looking at the rules.
4. **Apply the rules.** All matching rules are collected and the strictest decision wins: decline, then hold, then
   approve.
5. **Answer.** Each answer is sent within 8 seconds, even while new rules are still being translated.

### Code layout

| File                       | What it does                                                      |
| -------------------------- | ----------------------------------------------------------------- |
| `nightwatch/app.py`        | The two web endpoints                                             |
| `nightwatch/validation.py` | Checks each incoming event                                        |
| `nightwatch/sequencer.py`  | Keeps each night in order, handles repeats and missing events     |
| `nightwatch/night.py`      | Balances, holds, freezes, analyst verdicts and the decision steps |
| `nightwatch/rules.py`      | Checks rules against an event and combines the results            |
| `nightwatch/facts.py`      | Computes the facts and counts rules can ask about                 |
| `nightwatch/compiler.py`   | Sends each English rule to the AI and checks its answer           |
| `nightwatch/prompt.md`     | The instructions given to the AI                                  |

## Run it yourself

```sh
python -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt   # Windows: .venv/Scripts/pip
cp .env.example .env                                               # then add your OPENAI_API_KEY
set -a && . ./.env && set +a
.venv/bin/uvicorn nightwatch.app:app --port 8000 --workers 1       # keep it to one worker
```

With Docker: `docker build -t nightwatch . && docker run --env-file .env -p 8000:8000 nightwatch`

### Settings

| Setting               | Default      | What it controls                                         |
| --------------------- | ------------ | -------------------------------------------------------- |
| `OPENAI_API_KEY`      | (required)   | Access to the AI that reads the rules                    |
| `NW_MODEL`            | `gpt-6-luna` | Which AI model reads the rules                           |
| `NW_REASONING_EFFORT` | `none`       | How long the model thinks before answering               |
| `NW_HEDGE_S`          | `2.5`        | Seconds before a slow translation is retried in parallel |
| `NW_COMPILE_BUDGET_S` | `25`         | Seconds before a translation is given up                 |
| `NW_MAX_INFLIGHT`     | `200`        | Most translations sent to the AI at the same time        |
| `NW_DEADLINE_S`       | `7.3`        | Our own answer deadline, kept under the 8-second limit   |

## Testing

```sh
python -m pytest -q    # the full test suite; the AI is replaced by a stand-in, so it costs nothing
```

Tests against a running service (these call the AI, so they use API credit):

```sh
python -m scripts.replay_night http://localhost:8000                  # replays the organizers' sample night
python -m scripts.live_bench https://nightwatch.gotiq.co --nights 5   # 5 busy nights at once, every answer checked
python -m scripts.check_compiler --nights 3                           # how well and how fast rules are read
```

## Running the live service

- **Updates:** the server checks GitHub every minute and installs the newest `main` once its tests pass. An update
  restarts the service, which clears nights in progress. `touch /srv/nightwatch/FREEZE` on the server stops all
  updates.
- **Health watch:** a job checks the service every minute and restarts it if it stops answering.
- **Changing settings:** edit `/srv/nightwatch/nightwatch.env`, then recreate the container (remove it and run it
  again). A plain `docker restart` keeps the old settings.
- **AI budget:** keep credit on the OpenAI account and its spending limits high enough. Without credit, new rules
  can't be read.

## Documents

- `problem_set/Night_Watch_Night_0.json`: the organizers' sample night, used by the tests.
- The official problem statement and rule language come from the organizers. Comments in the code cite them as
  `PS §n` (Problem Statement) and `RL §n` (Rule Language).

## Credits

| What                     | Used for                                                                                                               |
| ------------------------ | ---------------------------------------------------------------------------------------------------------------------- |
| OpenAI API, `gpt-6-luna` | Reading the English rules, at run time                                                                                 |
| Claude (Claude Code)     | Helped write code, tests and documentation during the hackathon                                                        |
| FastAPI, Uvicorn         | Web server                                                                                                             |
| OpenAI Python SDK        | Calling the OpenAI API                                                                                                 |
| httpx, pytest, Ruff      | Test client, tests and code formatting                                                                                 |
| Docker, GitHub Actions   | Packaging, and running the tests on every push                                                                         |
| Organizers' materials    | Problem statement, rule language and the sample night (`problem_set/Night_Watch_Night_0.json`), used to build and test |
