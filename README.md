# API Latency SLA Monitor

Reads daily API telemetry and an alert-rules file, prints one line per alert
(ordered by date, then rule id). Prints nothing on days when no rule fires.

## Run and test

    python alerts.py telemetry.csv rules.json
    python -m unittest -v test_alerts.py

Python 3.8+, standard library only. Warnings go to stderr; stdout holds only
alerts. Exit code: 0 ok, 1 unusable input file, 2 wrong usage.
`telemetry.csv`, `rules.json`, `expected_output.txt` are an example that
reproduces the four lines of the task sheet (also the end-to-end test).

## Decisions where the task is ambiguous

- **Calendar days.** A missing date breaks a streak and makes a window "not
  full"; it is never skipped over.
- **sla_breach:** a streak fires once, on the day it reaches `consecutive_days`
  (my reading of "not already in breach the prior day"), and only if
  `days since last alert >= cooldown_days`. A streak blocked by the cooldown
  stays quiet until a new streak starts.
- **"First day"** (other three rules): fire when the condition goes from
  not-true to true. Stays true: once. Recovers and returns: fires again. First
  judgeable day already bad: fires.
- **Boundaries** follow the task: `>` everywhere, except pct_spike (`>=`, and
  baseline `>= min_baseline_ms`). Numbers are Decimal, not float, and compared
  by multiplying instead of dividing, so "exactly at the limit" is exact.
- **Bad data:** duplicate (endpoint, date) keeps the last row; a bad CSV row or
  bad rule is skipped with a warning and the rest still runs. Missing
  `cooldown_days` / `min_baseline_ms` default to 0. Ids sort as numbers. A
  missing file, invalid JSON, a rules file that is not a list, or a CSV missing
  a required header column is fatal: one `error:` line, exit 1.
- Output uses single spaces between fields; the task sheet does not make it
  clear whether columns are padded, so this is a guess.

## Test cases I checked (89, grouped by test class)

- **Loading the CSV (20):** rows out of order · duplicate row · blank value ·
  text instead of number · bad dates · nan / inf / negative / error_rate above
  1 · non-standard numeric text · standard numeric forms · missing endpoint,
  short row · empty file, header only · BOM, CRLF, spaces, header case · blank
  lines before the header · warning line numbers after blank lines · blank line
  inside data · comma-only row · error_rate 0 and 1 · missing column · missing
  file · binary file · rule whose endpoint has no data
- **sla_breach (12):** exactly at limit · just above · streak broken · long
  streak fires once · missing day · cooldown boundary · cooldown blocks ·
  blocked streak stays quiet · new streak after a blocked one · one-day streak
  · three-day streak · zero cooldown
- **pct_spike (13):** exactly 25% · just below · today not in baseline ·
  baseline too small · baseline exactly minimum · baseline just below minimum ·
  not enough history · missing day in window · lasting spike fires once · fires
  again after recovery · gap then fires again · zero baseline, no crash · exact
  decimal boundary
- **error_budget_burn (9):** exactly at limit · just above · today counts ·
  fires once · fires again after recovery · six days not enough · missing day ·
  float trap (sum exactly at limit) · first judgeable day already bad
- **p95_volatility (8):** exactly 120 apart · 121 apart · today in window ·
  only three days · stays jumpy, fires once · fires again after recovery ·
  missing day · steady numbers never fire
- **Rules file (13):** good rule · empty list · bad rules skipped, good one
  still runs · duplicate ids · numeric id · invalid JSON · not a list · NaN in
  JSON · absurd JSON exponent · absurd day count · huge but safe window ·
  non-finite rule number · missing rules file
- **Output (7):** same-day ids sorted as numbers (2 before 10) · date before id
  · rules on one endpoint independent · number formatting (300 not 300.0) ·
  line format · nothing fires, nothing returned · earliest possible date
- **Command line (7):** example gives the 4 expected lines · warnings on stderr
  only · nothing fires prints nothing · missing file: one clean error line, no
  traceback · invalid rules: one clean error line · bad rule warns but good rule
  still prints · wrong usage

## Limits

Each window is re-read per day (fine for realistic windows, not tuned for huge
ones); the whole CSV is held in memory; dates have no time of day or time zone.

## How I used the AI assistant

I used Claude (chat) for the whole project. I did not know terms like p95 or
SLA, so I first had it explain each rule in plain words with day-by-day examples.

- **What the assistant got wrong:** it checked its own tests by deliberately
  breaking the code and seeing whether tests fail. One break reported "OK"
  (tests passed), which was impossible for a real bug. Its `sed` command did not
  match across lines, so it never changed the code and the "pass" was fake. It
  noticed, redid the break properly, and 5 tests then failed as they should.
  It also could not tell from the task sheet whether output columns are padded,
  so single spaces are an unverified guess.
- **What I checked myself:** I ran both commands above and got the four
  expected lines and `OK` for all 89 tests. I checked the failure paths by hand:
  wrong usage exits 2, a missing file exits 1 with a single `error:` line, and
  warnings go to stderr while stdout stays clean. I read the four rule functions
  to confirm the `>` / `>=` boundaries, the calendar-day gaps, and the
  `sla_breach` cooldown match the decisions above.
