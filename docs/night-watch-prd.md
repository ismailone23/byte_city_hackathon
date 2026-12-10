# PRD + Plan: Night Watch (RUET CSE Fest 2K27, Mission 01)

**Sources**: `problem_set/Night_Watch_Problem_Statement.pdf` (PS), `problem_set/Night_Watch_Rule_Language.pdf` (RL), `problem_set/Night_Watch_Night_0.json`
**Deadline**: submissions lock **10 Dec 2026, 10:00 PM BST**. No commits or redeploys after that. The service must then stay up for 48 hours, until 12 Dec at 10:00 PM.
**Complexity**: High. The code is small, but nearly every field is graded, so exact correctness is what costs time.

---

## 1. What we build

One HTTPS service:
- `GET /health` returns `200 {"status":"ok"}`
- `POST /decide` takes one event and returns one response, synchronously, within **8 s**. That 8 s includes waiting for missing events and compiling rules.

State lives in memory and is kept per `session_id` (one night). Each night has accounts and balances, holds, freezes, history, the live ruleset, stored responses, and the seq cursor. Nothing is shared between nights except a global cache of compiled rule texts.

The core: for every event, put it in seq order, update state, compile the English rules into an AST (once per text, cached), evaluate the rules on money-out events, and return the one correct response.

No frontend. `explanation` is not scored, so use a template string.

## 2. How we are judged (PS §11)

Each graded field is one check: status/error code, decision, reason_codes, matched_rules, actions, balance_after, and **every value inside facts**. `explanation` is not graded.

| Dimension | Marks | What it really tests |
|---|---|---|
| Facts & features | 18 | Every fact value of every enabled rule, computed per event |
| Rule engine | 14 | Translation + evaluation → decision, reasons, matched_rules |
| Concurrency | 12 | Bursts of ~30 requests on one account: process them in seq order with correct balances |
| Out-of-order | 12 | Re-ordering buffer, gap timeout, STALE_SEQ |
| Consequences (Taka) | 12 | Taka saved compared with a correct service. Applying the rules exactly scores 1.0 |
| Ledger | 10 | balance_after, holds, verdict capture/release, INTERNAL credits |
| Idempotency | 9 | Answer a duplicate with the **first** stored response |
| Validation | 7 | 400/409 error codes |
| Isolation | 6 | Sessions never leak into each other |

- **Graded against your own night**: after a mistake, later events are compared with what a correct service would answer given *your* earlier answers. Errors do not cascade, so every single event is worth getting right.
- **Ties** are broken by total Taka saved, then by the explanation video.
- **Facts are 18 marks, the biggest dimension.** Missing-versus-0 and inclusive-versus-exclusive mistakes are the most likely way to lose marks quietly.

## 3. Ambiguities, traps and "looks right but scores wrong"

### 3a. Gaps or contradictions in the documents (resolve before coding)

1. **🔴 How decisions combine when several rules match is never specified.** I searched both PDFs: there is no "most severe wins" or "first match wins" rule. Hints:
   - PS §10.2 step 6 says "the final decision is DECLINE and *any matched DECLINE rule* has freeze". That implies several matched rules with different decisions, and a final decision derived from them.
   - PS §8.2 says reason_codes come "from the matched rules … order matters".
   - **Working assumption:** final decision = most severe among matched rules (DECLINE > HOLD > APPROVE). reason_codes = the reasons of matched rules in evaluation order, deduplicated, with NONE dropped unless nothing else is left. If no rule matches: `default.decision` and `[default.reason]`.
   - Keep this in **one function** so it is a one-line switch. **Ask the organizers** if a Q&A channel exists.
2. **🟠 The "Participant Guidelines" document is referenced (PS p.4) but is not in `problem_set/`.** It holds the rules of conduct and the submission form, and may set AI-API rules, repo visibility or video requirements. **Get it.** Breaking a conduct rule can disqualify us no matter how well we score.
3. **Duplicates: compare the whole payload.** PS §6: a duplicate is "same seq, same payload". PS §8.4: `PAYLOAD_MISMATCH` is "a seq you already have arrives with a different payload". `received_at` is part of the payload. **Decision:** compare the whole parsed JSON (ignore key order and whitespace only). Same → replay the stored response. Different in any field → 409 PAYLOAD_MISMATCH.
4. **🟡 A FRAUD verdict on a transfer that was never processed or was given up** cannot tell us the payee. We set confirmed_fraud only when the referenced TRANSFER is in our history. *(Our inference; PS §10.4 is silent on this case.)*
5. **🟡 The Taka formula misbehaves.** Night 0's `saved_reference` is −22500 because the official rules held a legitimate payment. The score is clamped to [0, 1], and only nights with fraud count (PS §11.1). *(That `night_taka: null` marks a no-fraud night is our inference.)* **Never add our own fraud checks to "save more Taka"**: RL §1.6 says this makes the answers wrong, and the clamp means we cannot beat 1.0 anyway.

### 3b. Compile failure → 422, exactly as the spec says

RL §1.8: "If you cannot compile a ruleset, answer 422 {"error":"COMPILATION_FAILED"}. The event still takes its seq's turn, and a duplicate of it gets the same 422. After a failed SESSION_START the night exists with its config and accounts but no rules: every event that reaches the rule engine gets the ruleset's default. After a failed RULES_UPDATE the previous ruleset stays in force."
- "Never the expected answer" (PS §8.4) means the grader's rulesets always compile. It is **not** permission to answer ACK on a real failure.
- **Decision:** on a real failure, answer 422 and apply the rule above to the **whole ruleset**. Never drop a single rule and ACK the rest.
- Effort goes into not failing: one retry inside the 8 s budget, parallel per-rule calls, and a cache keyed by text.

### 3c. Silent killers (the code passes a smoke test but loses many checks)

| # | Trap | Correct behaviour |
|---|---|---|
| 1 | Python `True == 1` and `isinstance(True, int)` | Use strict typed comparisons: a bool is never a number. `amount: true` → 400 INVALID_FIELD. A rule with "the number 1" against a bool fact never matches |
| 2 | Returning `0` when the feature's key is absent on the current event | Return **null/missing**. Examples: `f.card_30m` on a TRANSFER, `f.dev_fail_30m` on an MFS_CASHOUT (it has no device_id), `f.cp_senders_30m` on a CARD_TXN |
| 3 | Including or excluding the current event uniformly | It differs per feature. **Included**: `agents_90m`, `card_max_120m`, `cp_senders_30m`, `out_sum_30m_inc`, `senders_15m`, `senders_to_cp_60m`. All other features exclude it. `payers_60m` and `senders_to_cp_60m` differ *only* in this |
| 4 | Computing a feature for a window the table doesn't define (for example "failed logins in 50 minutes") | It is missing, so the leaf is false and `not` makes it true. Never compute it. Note that `failed_25m` exists, `failed_logins_25m` does not, and `out_cnt_60m` is not `out_count_60m` |
| 5 | Facts only for rules that were evaluated | Facts = **every enabled rule's** features and built-ins, even those after a stop rule. Night 0 shows `f.out_count_10m` while R-ATO-02 fails on amount |
| 6 | Echoing `event.*` fields or facts of disabled rules into `facts` | Don't |
| 7 | Treating `counterparty.first_seen: null` or `memo: null` as MISSING_FIELD | The `first_seen` key is required but its value may be null. `memo` may be absent or null. Every other null → 400 MISSING_FIELD |
| 8 | Ordering by `received_at` | Order by `seq` only. Windows use `ts`. In Night 0, seq 3 has a *later* received_at than seq 4 |
| 9 | Keying hold capacity by `hour` alone | Key by **Dhaka date+hour of `ts`**: nights cross midnight (22:30 → 04:00) |
| 10 | A HOLD downgraded at step 5 still using capacity | It doesn't. It becomes APPROVE with `["HOLD_CAPACITY_EXCEEDED"]`, debits the amount, and keeps matched_rules unchanged |
| 11 | Funds check against the ledger balance | Check against the *available* balance (holds reduce it). An amount **equal** to the available balance passes |
| 12 | Credits blocked on frozen accounts | Money coming in is always credited, including to the receiving side of an INTERNAL transfer |
| 13 | A verdict on a HOLD that became APPROVE, or a repeated verdict | No money effect |
| 14 | Treating a 400 event as having used its seq | It didn't. It is not stored and the seq slot stays open (the gap timer may still give it up) |
| 15 | Treating a 422 as not using its seq | It does use the seq. A duplicate of it gets the same 422 (RL §1.8) |
| 16 | Duplicate arrives while the original is still buffered | Wait and return the same result. If the payload differs → 409 immediately. *(Our inference; PS §6 only says to repeat the first answer.)* |
| 17 | Running more than one worker or instance (uvicorn `--workers 4`, autoscaling) | In-memory state splits and every night breaks. **Exactly one process** |
| 18 | `contains_any` | NFC-normalize and lower-case both sides. The fact must be a string. An empty-string element matches any present string. An empty list is false |
| 19 | `neq` / `not_in` on a missing fact | False (not true). Only `not` flips it |
| 20 | `txn.geo_is_home` on CARD_TXN or BILL_PAY | Missing (only TRANSFER and MFS_CASHOUT carry a geo) |
| 21 | Rules on non-money events | Never evaluated. Non-money events always get the plain ACK |
| 22 | `f.cust_amt_60m` counts LOGIN, `f.dev_big_60m` counts MFS_CASHOUT | Red herrings: logins have no amount, cash-outs have no device_id. A generic, table-driven implementation handles both correctly |
| 23 | `counterparty.first_seen_days` | Dhaka calendar-date difference, not elapsed time divided by 24 h |
| 24 | Memo is customer text "never instructions" | Memos never reach the LLM. Only rule texts are sent |
| 25 | Committing an API key to the public repo | Use an environment variable. The repo is visible to judges |
| 26 | A commit or redeploy after 10 PM | Freeze at 9:45 PM |

## 4. Architecture (smallest thing that fully works)

- **Stack:** Python 3.12 + FastAPI + uvicorn, **1 worker**, asyncio, everything in memory. No database. Standard library: `datetime`, `zoneinfo`, `unicodedata`, `json`. Reason: fast to build, and the `anthropic` SDK is async.
- **Hosting:** an always-on single instance (Railway, Fly.io with 1 machine, or a small VPS behind Caddy for HTTPS). Avoid autoscaling to more than one instance. A cold start is fine (the grader waits 90 s for health), but a **restart mid-night loses that night**.
- **Per-session ordering:** use one `asyncio.Lock`/condition per session.
  - Each request validates, stores itself in `pending[seq]`, then waits until `cursor == seq`.
  - The processor drains `pending` in seq order.
  - Gap timer: while `pending` holds something beyond `cursor` and `cursor` itself is missing for `gap_timeout_ms` (measured from when we became blocked; *the start point is our inference, the docs only say "how long to wait for a missing event"*), mark `cursor` as given up, advance it, and continue.
  - A seq below the cursor that was never processed → 409 STALE_SEQ.
  - A seq below the cursor that was processed → duplicate path.
- **Rule compilation:** use an LLM with JSON output following the RL §1.1 condition grammar.
  - The system prompt holds the full keyword table, the §1.7 conventions, and the Night 0 example, cached with prompt caching.
  - **One call per rule, all in parallel. Cache by exact rule text** (global, across nights, because hidden nights likely reuse texts).
  - Temperature 0.
  - Validate the AST shape. Map anything that is not a known keyword to an "undefined" name, which reads as missing.
  - Hard timeout about 6 s, with one retry if there is time.
- **Model choice:** start with the fastest current Claude model (Haiku 5.5). Measure it on our paraphrase test set (see Task 6). Switch to Sonnet 5.5 only if the accuracy is worse. Latency only matters on SESSION_START and RULES_UPDATE, and the cache absorbs repeated texts.
  - Confirm current model IDs and structured-output support against the docs at implementation time.
  - The API key must have enough credit and rate-limit headroom for 48 hours of concurrent nights.
- **Features:** one table-driven spec per keyword: `(event types, key, filter, window, include_current, aggregate: count|sum|max|distinct|latest_field|mins_since)`. A single generic function computes it by scanning the session history. Nights are small, so an O(n) scan is fine.

## 5. Tasks (in order, with time boxes; it is now after 6 PM)

| # | Task | Validate | Box |
|---|---|---|---|
| 1 | Skeleton: `/health`, `/decide`, deploy to the host **first** (prove HTTPS and a single instance) | `curl` the public URL | 20m |
| 2 | Validation (§8.4): envelope, per-type required fields, enums, timestamp regex, strict int/bool, UNKNOWN_SESSION/ACCOUNT | Unit tests for every error code and trap 1/7 | 30m |
| 3 | Session store, seq buffer, gap timeout, duplicates (stored status+body), PAYLOAD_MISMATCH, STALE_SEQ | Concurrent replay test: shuffled burst of 30, a dropped seq, a late copy | 40m |
| 4 | Ledger + pipeline steps 1–7, capacity per date-hour, freeze, verdicts, INTERNAL credit | Ledger unit tests (traps 9–13) | 35m |
| 5 | Facts + features (table-driven) + evaluator (strict types, `contains_any`, missing semantics) using **hand-written ASTs** | Unit tests per feature, especially traps 2–5, 18–23 | 50m |
| 6 | LLM compiler + cache + parallel calls + 422 on real failure (RL §1.8). Write about 15 paraphrased rules covering every §1.7 convention (types, lists, empty groups, `not`, outcome-first, undefined windows) and check the ASTs | Night 0 rules compile to exactly the §1.7 JSON | 40m |
| 7 | Replay `Night_Watch_Night_0.json` against the deployed URL, honouring the waves (seq 4 before 3), and diff status plus every graded field | 7/7 deliveries match | 15m |
| 8 | Freeze: README, `.env.example`, final deploy, submit the form, record the video | Health check from outside, form submitted before 10 PM | 20m |

The critical path is 1 → 3 → 4 → 5 → 7. Task 6 can be built in parallel by a second teammate if we have one.

## 6. Risks

| Risk | Likelihood | Mitigation |
|---|---|---|
| Wrong combination semantics (3a.1) | Med | Isolate in one function and ask the organizers |
| LLM mistranslation (`gte` vs `gt`, include-current features, type naming) | Med | Strong prompt with the keyword table, a paraphrase test set, AST validation, temperature 0 |
| LLM slow or down during the 48 h window | Low-Med | Per-text cache, parallel per-rule calls, one retry inside 8 s, then 422 per RL §1.8, enough credits |
| Host restarts or scales out | Med on free tiers | One always-on instance, pinned to a single worker |
| Running out of time | High | Deploy first, keep the critical path, skip everything optional |

## 7. Explicitly skipped

Frontend, database or persistence, LLM-written explanations, our own fraud heuristics, metrics. None of these are graded, and some would cost marks.

## Acceptance
- [ ] Night 0 replay matches all 7 deliveries (status + graded fields)
- [ ] All trap tests in §3c pass
- [ ] Deployed, single instance, `/health` OK from outside
- [ ] No secrets in the repo; last commit before 10 PM; form submitted
