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

- `problem_set/`: the official problem statement, rule language and sample night. These win over everything else.
- `NIGHT_WATCH_SPEC.md`: our summary of the rules.
- `docs/night-watch-prd.md`: our plan, and how we decided each unclear point.

## Credits

| What                     | Used for                                                                                       |
| ------------------------ | ---------------------------------------------------------------------------------------------- |
| OpenAI API, `gpt-6-luna` | Reading the English rules, at run time                                                         |
| Claude (Claude Code)     | Helped write code, tests and documentation during the hackathon                                |
| FastAPI, Uvicorn         | Web server                                                                                     |
| OpenAI Python SDK        | Calling the OpenAI API                                                                         |
| httpx, pytest, Ruff      | Test client, tests and code formatting                                                         |
| Docker, GitHub Actions   | Packaging, and running the tests on every push                                                 |
| Organizers' materials    | Problem statement, rule language and the sample night (`problem_set/`), used to build and test |
