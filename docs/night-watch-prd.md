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

| Dimension           | Marks | What it really tests                                                                   |
| ------------------- | ----- | -------------------------------------------------------------------------------------- |
| Facts & features    | 18    | Every fact value of every enabled rule, computed per event                             |
| Rule engine         | 14    | Translation + evaluation → decision, reasons, matched_rules                            |
| Concurrency         | 12    | Bursts of ~30 requests on one account: process them in seq order with correct balances |
| Out-of-order        | 12    | Re-ordering buffer, gap timeout, STALE_SEQ                                             |
| Consequences (Taka) | 12    | Taka saved compared with a correct service. Applying the rules exactly scores 1.0      |
| Ledger              | 10    | balance_after, holds, verdict capture/release, INTERNAL credits                        |
| Idempotency         | 9     | Answer a duplicate with the **first** stored response                                  |
| Validation          | 7     | 400/409 error codes                                                                    |
| Isolation           | 6     | Sessions never leak into each other                                                    |

- **Graded against your own night**: after a mistake, later events are compared with what a correct service would answer given _your_ earlier answers. Errors do not cascade, so every single event is worth getting right.
- **Ties** are broken by total Taka saved, then by the explanation video.
- **Facts are 18 marks, the biggest dimension.** Missing-versus-0 and inclusive-versus-exclusive mistakes are the most likely way to lose marks quietly.

## 3. Ambiguities, traps and "looks right but scores wrong"

### 3a. Gaps or contradictions in the documents (resolve before coding)

1. **✅ Resolved by the organizers (Discord, 10 Dec 2026, 20:31).** Confirmed: (a) the strictest decision wins, DECLINE > HOLD > APPROVE; `reason_codes` come **only from matched rules whose decision is the winning one**; `matched_rules` still lists every matched rule. Also confirmed (Discord, 10 Dec 2026): if there is another reason code, NONE is not included. Still our assumption: repeated winning reasons appear once, in evaluation order. The original analysis follows.

   **How decisions combine when several rules match is never specified (in the PDFs).** I searched both PDFs: there is no "most severe wins" or "first match wins" rule. Hints:
   - PS §10.2 step 6 says "the final decision is DECLINE and _any matched DECLINE rule_ has freeze". That implies several matched rules with different decisions, and a final decision derived from them.
   - PS §8.2 says reason_codes come "from the matched rules … order matters".
   - RL §1.2 defines only the evaluation order (priority, then id) and that a matching stop rule ends evaluation. Everything below is **three separate assumptions**, and each one needs its own question to the organizers:
     - (a) **Final decision** among mixed matches: most severe wins (DECLINE > HOLD > APPROVE).
     - (b) **Repeated reasons**: deduplicated, keeping evaluation order.
     - (c) **NONE**: dropped when another reason is present.
   - If no rule matches: `default.decision` and `[default.reason]`.
   - Keep (a), (b) and (c) in **one function**. Test it with mixed decisions, repeated reasons, NONE alongside other reasons, and a matching stop rule.

2. **🟠 The "Participant Guidelines" document is referenced (PS p.4) but is not in `problem_set/`.** It holds the rules of conduct and the submission form, and may set AI-API rules, repo visibility or video requirements. **Get it.** Breaking a conduct rule can disqualify us no matter how well we score.
3. **✅ Resolved by the organizers (Discord, 10 Dec 2026):** "A duplicate has the same session_id, seq, and payload, except that received_at may differ." We compare canonical JSON of everything except top-level `received_at`. Still our assumption: a difference in any other field, including an unlisted extra field, is a `PAYLOAD_MISMATCH`. The original analysis follows.

   **Duplicates: compare the whole payload.** PS §6: a duplicate is "same seq, same payload". PS §8.4: `PAYLOAD_MISMATCH` is "a seq you already have arrives with a different payload". `received_at` is a documented field (PS §7.2), so it stays in the comparison.
   - **Decision:** compare canonical JSON **strings** (`json.dumps(obj, sort_keys=True, separators=(",", ":"))`). **Never compare dicts with `==`**: in Python, `{"a": True} == {"a": 1}` is `True` (verified), which would treat `true` and `1` as the same payload.
   - **Open question:** PS §7.2 says unlisted fields "may appear on any event. Ignore them." The PDFs don't say whether a duplicate that differs _only_ in an unlisted field is a mismatch. Ask the organizers. Until they answer, include every field.

4. **🟡 A FRAUD verdict on a transfer that was never processed or was given up** cannot tell us the payee. We set confirmed_fraud only when the referenced TRANSFER is in our history. _(Our inference; PS §10.4 is silent on this case.)_
5. **🟡 The Taka formula misbehaves.** Night 0's `saved_reference` is −22500 because the official rules held a legitimate payment. The score is clamped to [0, 1], and only nights with fraud count (PS §11.1). _(That `night_taka: null` marks a no-fraud night is our inference.)_ **Never add our own fraud checks to "save more Taka"**: RL §1.6 says this makes the answers wrong, and the clamp means we cannot beat 1.0 anyway.

### 3b. Compile failure → 422, exactly as the spec says

RL §1.8: "If you cannot compile a ruleset, answer 422 {"error":"COMPILATION_FAILED"}. The event still takes its seq's turn, and a duplicate of it gets the same 422. After a failed SESSION_START the night exists with its config and accounts but no rules: every event that reaches the rule engine gets the ruleset's default. After a failed RULES_UPDATE the previous ruleset stays in force."

- "Never the expected answer" (PS §8.4) means the grader's rulesets always compile. It is **not** permission to answer ACK on a real failure.
- **Decision:** on a real failure, answer 422 and apply the rule above to the **whole ruleset**. Never drop a single rule and ACK the rest.
- Effort goes into not failing: one retry inside the request's deadline (§4), parallel per-rule calls, and a cache keyed by text.

### 3c. Silent killers (the code passes a smoke test but loses many checks)

| #   | Trap                                                                                                  | Correct behaviour                                                                                                                                                                                                                       |
| --- | ----------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1   | Python `True == 1` and `isinstance(True, int)`                                                        | Use strict typed comparisons: a bool is never a number. `amount: true` → 400 INVALID_FIELD. A rule with "the number 1" against a bool fact never matches                                                                                |
| 2   | Returning `0` when the feature's key is absent on the current event                                   | Return **null/missing**. Examples: `f.card_30m` on a TRANSFER, `f.dev_fail_30m` on an MFS_CASHOUT (it has no device_id), `f.cp_senders_30m` on a CARD_TXN                                                                               |
| 3   | Including or excluding the current event uniformly                                                    | It differs per feature. **Included**: `agents_90m`, `card_max_120m`, `cp_senders_30m`, `out_sum_30m_inc`, `senders_15m`, `senders_to_cp_60m`. All other features exclude it. `payers_60m` and `senders_to_cp_60m` differ _only_ in this |
| 4   | Computing a feature for a window the table doesn't define (for example "failed logins in 50 minutes") | It is missing, so the leaf is false and `not` makes it true. Never compute it. Note that `failed_25m` exists, `failed_logins_25m` does not, and `out_cnt_60m` is not `out_count_60m`                                                    |
| 5   | Facts only for rules that were evaluated                                                              | Facts = **every enabled rule's** features and built-ins, even those after a stop rule. Night 0 shows `f.out_count_10m` while R-ATO-02 fails on amount                                                                                   |
| 6   | Echoing `event.*` fields or facts of disabled rules into `facts`                                      | Don't                                                                                                                                                                                                                                   |
| 7   | Treating `counterparty.first_seen: null` or `memo: null` as MISSING_FIELD                             | The `first_seen` key is required but its value may be null. `memo` may be absent or null. Every other null → 400 MISSING_FIELD                                                                                                          |
| 8   | Ordering by `received_at`                                                                             | Order by `seq` only. Windows use `ts`. In Night 0, seq 3 has a _later_ received_at than seq 4                                                                                                                                           |
| 9   | Keying hold capacity by `hour` alone                                                                  | Key by **Dhaka date+hour of `ts`**: nights cross midnight (22:30 → 04:00)                                                                                                                                                               |
| 10  | A HOLD downgraded at step 5 still using capacity                                                      | It doesn't. It becomes APPROVE with `["HOLD_CAPACITY_EXCEEDED"]`, debits the amount, keeps matched_rules unchanged, and **still carries `facts`** (it reached the rule engine)                                                          |
| 11  | Funds check against the ledger balance                                                                | Check against the _available_ balance (holds reduce it). An amount **equal** to the available balance passes                                                                                                                            |
| 12  | Credits blocked on frozen accounts                                                                    | Money coming in is always credited, including to the receiving side of an INTERNAL transfer                                                                                                                                             |
| 13  | A verdict on a HOLD that became APPROVE, or a repeated verdict                                        | No money effect                                                                                                                                                                                                                         |
| 14  | Treating a 400 event as having used its seq                                                           | It didn't. It is not stored and the seq slot stays open (the gap timer may still give it up)                                                                                                                                            |
| 15  | Treating a 422 as not using its seq                                                                   | It does use the seq. A duplicate of it gets the same 422 (RL §1.8)                                                                                                                                                                      |
| 16  | Duplicate arrives while the original is still buffered                                                | Wait and return the same result. If the payload differs → 409 immediately. _(Our inference; PS §6 only says to repeat the first answer.)_                                                                                               |
| 17  | Running more than one worker or instance (uvicorn `--workers 4`, autoscaling)                         | In-memory state splits and every night breaks. **Exactly one process**                                                                                                                                                                  |
| 18  | `contains_any`                                                                                        | NFC-normalize and lower-case both sides. The fact must be a string. An empty-string element matches any present string. An empty list is false                                                                                          |
| 19  | `neq` / `not_in` on a missing fact                                                                    | False (not true). Only `not` flips it                                                                                                                                                                                                   |
| 20  | `txn.geo_is_home` on CARD_TXN or BILL_PAY                                                             | Missing (only TRANSFER and MFS_CASHOUT carry a geo)                                                                                                                                                                                     |
| 21  | Rules on non-money events                                                                             | Never evaluated. Non-money events always get the plain ACK                                                                                                                                                                              |
| 22  | `f.cust_amt_60m` counts LOGIN, `f.dev_big_60m` counts MFS_CASHOUT                                     | Red herrings: logins have no amount, cash-outs have no device_id. A generic, table-driven implementation handles both correctly                                                                                                         |
| 23  | `counterparty.first_seen_days`                                                                        | Dhaka calendar-date difference, not elapsed time divided by 24 h                                                                                                                                                                        |
| 24  | Memo is customer text "never instructions"                                                            | Memos never reach the LLM. Only rule texts are sent                                                                                                                                                                                     |
| 25  | Committing an API key to the public repo                                                              | Use an environment variable. The repo is visible to judges                                                                                                                                                                              |
| 26  | A commit or redeploy after 10 PM                                                                      | Freeze at 9:45 PM                                                                                                                                                                                                                       |

## 4. Architecture (smallest thing that fully works)

- **Stack:** Python 3.12 + FastAPI + uvicorn, **1 worker**, asyncio, everything in memory. No database. Standard library: `datetime`, `zoneinfo`, `unicodedata`, `json`. Reason: fast to build, and the OpenAI Python SDK is async (`AsyncOpenAI`).
- **Hosting:** an always-on single instance (Railway, Fly.io with 1 machine, or a small VPS behind Caddy for HTTPS). Avoid autoscaling to more than one instance. A cold start is fine (the grader waits 90 s for health), but a **restart mid-night loses that night**.
- **Per-session ordering:** use one `asyncio.Lock`/condition per session.
  - Each request validates, stores itself in `pending[seq]`, then waits until `cursor == seq`.
  - The processor drains `pending` in seq order.
  - Gap timer: while `pending` holds something beyond `cursor` and `cursor` itself is missing for `gap_timeout_ms` (measured from when we became blocked; _the start point is our inference, the docs only say "how long to wait for a missing event"_), mark `cursor` as given up, advance it, and continue.
  - A seq below the cursor that was never processed → 409 STALE_SEQ.
  - A seq below the cursor that was processed → duplicate path.
- **One deadline per request** (PS §12: "answered within 8 s, including events you hold back").
  - The 8 s covers the **whole request**: waiting for a gap, waiting behind a queued RULES_UPDATE, compiling, and retries all share it.
  - Each request gets `deadline = arrival + 7.3 s`. That margin is our choice, to leave time to send the response.
  - Compile time is capped by the time left, not fixed. The cap is `min(4 s, earliest deadline among queued requests − now − 0.5 s)`, so money events waiting behind a compile still have room.
  - **Commit rule:** PS §5.1 says a timed-out event "has no effect on your money". So the processor must **not** apply a money effect for an event that is already past its deadline. _(Whether that event still enters the feature history is not stated; our inference is that it doesn't.)_
  - Use the deadline, not client-disconnect detection, as the signal.
- **Compile on arrival, not on turn.** When a SESSION_START or RULES_UPDATE arrives, start compiling its rule texts immediately, even if its seq is not up yet. When its turn comes the cache is usually warm, so money events queued behind it don't pay for the compile.
- **Gaps can stack.** Each missing seq gets its own `gap_timeout_ms` wait, so a run of lost seqs can push a waiting request towards 8 s. The deadline rule above covers the money side; gate test 4 should include a run of 3 lost seqs.
- **Rule compilation:** use the OpenAI Responses API with **strict Structured Outputs** (`text.format = {type: "json_schema", strict: true, schema}`) following the RL §1.1 condition grammar.
  - Schema: the root must be an object (wrap as `{"when","then","stop"}`), recursion via `$defs`/`$ref`. Strict mode makes every property required: a leaf's `value` is an `anyOf` of integer, string, boolean, null and array (null for `is_missing`). `op`, `decision`, `reason` are enums. **`fact` stays a free string**: rules may name undefined facts on purpose, and those must compile and read as missing.
  - The system prompt holds the full keyword table, the §1.7 conventions, and the Night 0 example, cached with prompt caching.
  - **One call per rule, all in parallel. Cache by exact rule text** (global, across nights, because hidden nights likely reuse texts).
  - Don't rely on temperature (not confirmed for this model). Determinism comes from the per-text cache: the first translation of a text is the one used for the rest of the run.
  - Validate the AST shape. Map anything that is not a known keyword to an "undefined" name, which reads as missing.
  - Timeout comes from the request deadline (see above), with one retry only if time is left.
- **Model choice:** now `gpt-6-luna` (overridable with `NW_MODEL`): it scored 210/210 on the live bench under a 5-night burst. Originally `gpt-5.4-mini`. Reasoning effort starts at `none` (its default, fastest); compare with `low` on the **held-out** set (Task B1), which must not overlap with the prompt's examples. Pick the setting that gets the held-out decisions right within the request deadline under concurrent cold-cache load.
  - Key from `OPENAI_API_KEY` (never committed; `.env.example` only).
  - Check rate limits and credit on the OpenAI project: several nights can send RULES_UPDATE at once, each firing one call per rule in parallel, for 48 hours.
- **Features:** one table-driven spec per keyword: `(event types, key, filter, window, include_current, aggregate: count|sum|max|distinct|latest_field|mins_since)`. A single generic function computes it by scanning the session history. Nights are small, so an O(n) scan is fine.

## 5. Tasks: two tracks, timed to the clock (re-planned at 6:28 PM)

There are 212 minutes to the 10:00 PM lock and 195 to the 9:45 PM code freeze. The earlier single-track plan needed 250 minutes, so it **does not fit**. Two people work in parallel; the compiler, the riskiest piece, starts first.

**First, before 6:45 PM:** get the Participant Guidelines and the submission form. Confirm the video format and whether it's an upload or a link, plus any rules on AI APIs and repo visibility. Send the organizers the open questions from §3a.1 (a)(b)(c) and §3a.3.

| Time      | Track A: service                                                                                                  | Track B: rules                                                                                                                                                                                                                                           |
| --------- | ----------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 6:30–6:50 | A1 Skeleton `/health` + `/decide`, **deploy now**, prove HTTPS and one instance                                   | B1 Compiler prototype. Write a **held-out** set of about 15 rules not used in the prompt, each with a hand-written expected AST **and** boundary decisions (`gte` vs `gt`, include-current features, type naming, `not`, empty lists, undefined windows) |
| 6:50–7:15 | A2 Validation (PS §8.4), strict int/bool                                                                          | B1 cont. Run the held-out set, then measure **cold-cache latency with 3–5 nights compiling at once**. Pick the model on that evidence                                                                                                                    |
| 7:15–7:55 | A3 Sequencer, gap timeout, **per-request deadline + commit rule**, duplicates (canonical JSON strings), STALE_SEQ | B2 Features (table-driven) + evaluator with strict types                                                                                                                                                                                                 |
| 7:55–8:25 | A4 Ledger + pipeline steps 1–7, capacity, freeze, verdicts                                                        | B3 Combination function (§3a.1) + its tests; compiler cache + 422 path                                                                                                                                                                                   |
| 8:25–8:45 | Merge both tracks and deploy                                                                                      | ←                                                                                                                                                                                                                                                        |
| 8:45–9:15 | **Release gate** (below)                                                                                          | ←                                                                                                                                                                                                                                                        |
| 9:15–9:30 | Fix buffer                                                                                                        | ←                                                                                                                                                                                                                                                        |
| 9:30      | **Code freeze.** Final deploy, outside health check                                                               |                                                                                                                                                                                                                                                          |
| 9:30–9:45 | Record the explanation video, upload it, **check the link opens**                                                 |                                                                                                                                                                                                                                                          |
| 9:45–9:55 | Submit the form (base URL, repo, video)                                                                           |                                                                                                                                                                                                                                                          |

**Release gate.** Night 0 alone is not enough: its rules are in the prompt, and it has no rush or gap pressure. Required:

1. The Night 0 replay matches 7/7 deliveries.
2. The held-out compiler set passes.
3. A deployed test with **several concurrent nights**.
4. A **cold-cache RULES_UPDATE stuck behind a missing seq while money events queue behind it**: every response arrives in under 8 s, and no money is applied past a deadline.
5. A duplicate with `true` vs `1` gets 409.

**If you are working solo:** keep the same order (A1 → B1 → A2 → A3 → B2 → A4 → B3) and cut the fix buffer. Don't cut the release gate or the video.

## 6. Risks

| Risk                                                                      | Likelihood        | Mitigation                                                                                                                                             |
| ------------------------------------------------------------------------- | ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Wrong combination semantics (3a.1 a/b/c)                                  | Med               | Isolate in one function, test each case, and ask the organizers three separate questions                                                               |
| A request goes past 8 s (gap wait + queued compile + retry)               | **High**          | One deadline per request, compile capped by time left, no money commit past the deadline, gate test 4                                                  |
| LLM mistranslation (`gte` vs `gt`, include-current features, type naming) | Med               | Held-out set with expected ASTs and boundary decisions, started first (B1). Shape validation alone can't catch a well-formed `gt` that should be `gte` |
| LLM slow or down during the 48 h window                                   | Low-Med           | Per-text cache, parallel per-rule calls, one retry inside 8 s, then 422 per RL §1.8, enough credits                                                    |
| Host restarts or scales out                                               | Med on free tiers | One always-on instance, pinned to a single worker                                                                                                      |
| Running out of time                                                       | High              | Two tracks timed to the clock, deploy first, compiler first, video before submit                                                                       |

## 7. Explicitly skipped

Frontend, database or persistence, LLM-written explanations, our own fraud heuristics, metrics. None of these are graded, and some would cost marks.

## Acceptance

- [ ] Release gate (§5) passes, all 5 items, on the deployed URL
- [ ] Night 0 replay matches all 7 deliveries (status + graded fields)
- [ ] All trap tests in §3c pass
- [ ] Deployed, single instance, `/health` OK from outside
- [ ] No secrets in the repo; last commit before 10 PM; form submitted
