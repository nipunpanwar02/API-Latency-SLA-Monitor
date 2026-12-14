"""API Latency SLA Monitor.

Usage:
    python alerts.py telemetry.csv rules.json

Reads daily telemetry (one row per endpoint per day), applies the alert rules,
and prints one line per alert that fired, ordered by date and then rule id.
Nothing is printed for days on which no rule fires.

Warnings (bad rows, bad rules) go to stderr, so stdout holds only alerts.
Exit code: 0 = ran fine, 1 = a file could not be used, 2 = wrong usage.

Python 3.8+, standard library only.

HOW THE FILE IS ORGANISED
    1. Small helpers          (warn, number parsing, number printing)
    2. Loading the CSV        (load_telemetry)
    3. Loading the rules      (validate_rule, load_rules)
    4. The four rules         (check_*)
    5. Running and printing   (run_rules, format_alert, main)

KEY DESIGN CHOICES (also listed in the README)
    * Days are CALENDAR days. A missing date breaks a streak and makes a
      window "not full", it is never silently skipped over.
    * Numbers are Decimal, not float, so "exactly at the limit" is exact.
    * "First day" rules fire when the condition turns from not-true to true.
"""

import csv
import json
import re
import sys
from collections import namedtuple
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, getcontext

# Decimal arithmetic is rounded to a context precision (28 digits by default).
# 100 digits is far more than telemetry needs, and keeps long values exact too.
getcontext().prec = 100

# One day of data for one endpoint.
Day = namedtuple("Day", ["day", "p95_ms", "error_rate"])

# One alert that fired. `message` is the text at the end of the output line.
Alert = namedtuple("Alert", ["day", "rule_id", "endpoint", "message"])

ONE_DAY = timedelta(days=1)
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# Plain decimal or scientific notation: 12, -1.5, .5, 5., 1e3, 1E-3.
NUMBER_RE = re.compile(
    r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$"
)
REQUIRED_COLUMNS = ("date", "endpoint", "p95_ms", "error_rate")
# Only a guard against absurd JSON numbers; far beyond any real day count.
MAX_RULE_DAYS = 10 ** 18


class InputError(Exception):
    """A whole input file is unusable (missing, not JSON, wrong shape)."""


# ---------------------------------------------------------------------------
# 1. SMALL HELPERS
# ---------------------------------------------------------------------------

def warn(message):
    print(f"warning: {message}", file=sys.stderr)


def parse_date(text):
    """'2026-09-01' -> date, anything else -> None."""
    text = (text or "").strip()
    if not DATE_RE.match(text):  # rejects '20260901', '1/9/2026', ...
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:  # e.g. 2026-13-45, 2026-02-30
        return None


def parse_number(text):
    """'0.015' -> Decimal('0.015'). Blank, text, nan, inf -> None.

    Decimal (not float) so that 0.1 + 0.2 is exactly 0.3 and a value that is
    exactly at a limit really compares equal to it. The regex keeps Decimal's
    extra spellings (underscores, Unicode digits) out, so they count as text.
    """
    text = (text or "").strip()
    if not NUMBER_RE.match(text):
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def fmt(value):
    """Print a number the way a person writes it: 300 not 300.0, 0.015 as is.

    We do not use Decimal.normalize() here: it can round numbers longer than
    Decimal's context precision. Plain formatting plus trimming zeros keeps
    every digit the input had.
    """
    if not isinstance(value, Decimal):
        return str(value)
    text = format(value, "f")  # plain notation, never 1E+2
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


# ---------------------------------------------------------------------------
# 2. LOADING THE TELEMETRY CSV
# ---------------------------------------------------------------------------

def load_telemetry(path):
    """Read the CSV. Returns {endpoint: {date: Day}}.

    Rows may come in any order (we look days up by date, so order is
    irrelevant). Bad rows are skipped with a warning, they never crash us:
      - bad / missing date, endpoint, p95_ms or error_rate
      - p95_ms below 0, error_rate outside 0..1, nan / inf
    A repeated (endpoint, date) keeps the LAST row in the file, with a warning.
    Blank lines are ignored, including blank lines before the header.
    """
    try:
        handle = open(path, newline="", encoding="utf-8-sig")  # -sig drops a BOM
    except OSError as err:
        raise InputError(f"cannot read telemetry file '{path}': {err.strerror}")

    telemetry = {}
    with handle:
        try:
            reader = csv.reader(handle)

            # Find the header on the first non-blank line. Doing this by hand
            # (instead of csv.DictReader) lets a blank line come before it.
            header = None
            for row in reader:
                if any(cell.strip() for cell in row):
                    header = [cell.strip().lower() for cell in row]
                    break
            if header is None:  # empty file, or only blank lines
                return telemetry

            missing = [c for c in REQUIRED_COLUMNS if c not in header]
            if missing:
                raise InputError(f"'{path}' is missing column(s): {', '.join(missing)}")

            # Where each column lives. If a name is repeated, the last one wins.
            position = {}
            for index, name in enumerate(header):
                position[name] = index

            for row in reader:
                line = reader.line_num
                # Ignore an empty/whitespace line. A line of only commas is
                # not blank: it is a data row with empty fields, so it warns.
                if not row or (len(row) == 1 and not row[0].strip()):
                    continue

                values = {}
                for name in REQUIRED_COLUMNS:
                    index = position[name]
                    values[name] = row[index].strip() if index < len(row) else None

                day = parse_date(values["date"])
                endpoint = values["endpoint"] or ""
                p95 = parse_number(values["p95_ms"])
                err = parse_number(values["error_rate"])

                problem = None
                if day is None:
                    problem = "bad date"
                elif not endpoint:
                    problem = "missing endpoint"
                elif p95 is None or p95 < 0:
                    problem = "bad p95_ms"
                elif err is None or not (0 <= err <= 1):
                    problem = "bad error_rate (must be a number from 0 to 1)"
                if problem:
                    warn(f"{path} line {line}: {problem}, row skipped")
                    continue

                by_date = telemetry.setdefault(endpoint, {})
                if day in by_date:
                    warn(f"{path} line {line}: duplicate row for {endpoint} on "
                         f"{day.isoformat()}, keeping the last one")
                by_date[day] = Day(day, p95, err)
        except (UnicodeDecodeError, csv.Error) as err:
            raise InputError(f"'{path}' is not a readable CSV file: {err}")
    return telemetry


# ---------------------------------------------------------------------------
# 3. LOADING AND CHECKING THE RULES
# ---------------------------------------------------------------------------

def _number(rule, name, default=None):
    """A non-negative number field. No default means the field is required."""
    if name not in rule:
        if default is None:
            raise ValueError(f"missing '{name}'")
        return default
    value = rule[name]
    # bool is a kind of int in Python, and "300" (text) is not a number
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ValueError(f"'{name}' must be a number")
    if isinstance(value, Decimal) and not value.is_finite():
        raise ValueError(f"'{name}' must be a finite number")
    if value < 0:
        raise ValueError(f"'{name}' must not be negative")
    return value


def _days(rule, name, default=None, minimum=1):
    """A whole-number field such as window_days."""
    value = _number(rule, name, default)
    if value > MAX_RULE_DAYS:   # also avoids int() on an absurdly large Decimal
        raise ValueError(f"'{name}' is too large")
    if value != int(value):
        raise ValueError(f"'{name}' must be a whole number")
    if int(value) < minimum:
        raise ValueError(f"'{name}' must be at least {minimum}")
    return int(value)


def validate_rule(raw):
    """Check one rule from the JSON file. Returns a clean dict or raises ValueError."""
    if not isinstance(raw, dict):
        raise ValueError("a rule must be a JSON object")

    rule_id = raw.get("id")
    if isinstance(rule_id, bool) or not isinstance(rule_id, (str, int)) \
            or not str(rule_id).strip():
        raise ValueError("missing or invalid 'id'")
    endpoint = raw.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise ValueError("missing or invalid 'endpoint'")

    rule_type = raw.get("type")
    clean = {"id": str(rule_id).strip(), "endpoint": endpoint.strip(), "type": rule_type}

    if rule_type == "sla_breach":
        clean["max_ms"] = _number(raw, "max_ms")
        clean["consecutive_days"] = _days(raw, "consecutive_days")
        clean["cooldown_days"] = _days(raw, "cooldown_days", default=0, minimum=0)
    elif rule_type == "pct_spike":
        clean["window_days"] = _days(raw, "window_days")
        clean["increase_pct"] = _number(raw, "increase_pct")
        clean["min_baseline_ms"] = _number(raw, "min_baseline_ms", default=0)
    elif rule_type == "error_budget_burn":
        clean["window_days"] = _days(raw, "window_days")
        clean["max_avg_error_rate"] = _number(raw, "max_avg_error_rate")
    elif rule_type == "p95_volatility":
        clean["window_days"] = _days(raw, "window_days")
        clean["max_range_ms"] = _number(raw, "max_range_ms")
    else:
        raise ValueError(f"unknown rule type {rule_type!r}")
    return clean


def _reject_constant(name):
    raise ValueError(f"{name} is not allowed")


def load_rules(path):
    """Read the JSON rules file. Returns a list of clean rule dicts.

    A bad individual rule (missing field, unknown type, duplicate id, ...) is
    skipped with a warning and the other rules still run. A file that is not
    JSON, or not a list, is a fatal InputError.
    """
    try:
        with open(path, encoding="utf-8-sig") as handle:
            # parse_float=Decimal keeps 0.015 exact instead of a float
            data = json.load(handle, parse_float=Decimal, parse_constant=_reject_constant)
    except OSError as err:
        raise InputError(f"cannot read rules file '{path}': {err.strerror}")
    except (ValueError, ArithmeticError) as err:
        # ValueError covers JSONDecodeError and bad encoding; ArithmeticError
        # covers a Decimal with an absurd exponent (e.g. 1e999999999999999999999).
        raise InputError(f"rules file '{path}' is not valid JSON: {err}")
    if not isinstance(data, list):
        raise InputError(f"rules file '{path}' must contain a JSON list of rules")

    rules, seen_ids = [], set()
    for position, raw in enumerate(data, start=1):
        try:
            rule = validate_rule(raw)
        except ValueError as err:
            label = raw.get("id") if isinstance(raw, dict) else None
            warn(f"rule #{position} (id {label!r}) skipped: {err}")
            continue
        if rule["id"] in seen_ids:
            warn(f"rule #{position}: duplicate id {rule['id']!r}, skipped")
            continue
        seen_ids.add(rule["id"])
        rules.append(rule)
    return rules


# ---------------------------------------------------------------------------
# 4. THE FOUR RULES
# Each checker gets:  days -> {date: Day} for ONE endpoint, rule -> a clean rule
# and returns a list of Alert (empty if nothing fired).
# ---------------------------------------------------------------------------

def previous_day(day):
    """The day before `day`, or None at the earliest date Python knows."""
    return day - ONE_DAY if day > date.min else None


def window(days, end, length):
    """The `length` calendar days ending on `end` (end included), oldest last.

    Returns None if ANY of those days has no data: a window must be full.
    Also returns None if the window would start before year 1.
    """
    if length > (end - date.min).days + 1:   # would start before year 1
        return None
    found = []
    for back in range(length):
        entry = days.get(end - timedelta(days=back))
        if entry is None:
            return None
        found.append(entry)
    return found


def first_day_alerts(days, rule, message, condition):
    """Fire on a day when `condition(day)` is True and was NOT True yesterday.

    condition returns True, False, or None (= cannot be judged: window not
    full). Yesterday being False, None or missing all count as "not true", so:
      - a problem that lasts 10 days fires once, on day 1
      - a problem that goes away and comes back fires again
      - the first day we can judge at all fires if it is already bad
    """
    results, alerts = {}, []
    for day in sorted(days):
        outcome = condition(day)
        results[day] = outcome
        if outcome is True and results.get(previous_day(day)) is not True:
            alerts.append(Alert(day, rule["id"], rule["endpoint"], message))
    return alerts


def check_sla_breach(days, rule):
    """p95 > max_ms for consecutive_days calendar days in a row.

    Fires on the day the streak REACHES the required length (so a streak fires
    at most once, never again while it continues), and only if at least
    cooldown_days have passed since this rule last fired. A streak that is
    blocked by the cooldown stays quiet for its whole length.
    """
    need, cooldown = rule["consecutive_days"], rule["cooldown_days"]
    message = f"sla_breach > {fmt(rule['max_ms'])}ms ({need}d)"
    streak, alerts, last_fired = {}, [], None
    for day in sorted(days):
        if days[day].p95_ms > rule["max_ms"]:          # strictly above
            streak[day] = streak.get(previous_day(day), 0) + 1  # missing day -> 0
        else:
            streak[day] = 0
        if streak[day] == need:
            if last_fired is None or (day - last_fired).days >= cooldown:
                alerts.append(Alert(day, rule["id"], rule["endpoint"], message))
                last_fired = day
    return alerts


def check_pct_spike(days, rule):
    """Today's p95 is >= increase_pct % above the mean of the previous
    window_days days (today NOT included), and that mean is >= min_baseline_ms.
    """
    n, pct, floor = rule["window_days"], rule["increase_pct"], rule["min_baseline_ms"]
    message = f"pct_spike >= {fmt(pct)}% ({n}d)"

    def condition(day):
        yesterday = previous_day(day)
        if yesterday is None:
            return None
        previous = window(days, yesterday, n)          # excludes today
        if previous is None:
            return None
        total = sum(entry.p95_ms for entry in previous)
        if total < floor * n:                          # mean < min_baseline_ms
            return False
        # today >= mean * (1 + pct/100), multiplied out so there is no
        # division (no divide-by-zero, no rounding)
        return days[day].p95_ms * n * 100 >= total * (100 + pct)

    return first_day_alerts(days, rule, message, condition)


def check_error_budget_burn(days, rule):
    """Mean error_rate over the last window_days days (today INCLUDED) is
    above max_avg_error_rate."""
    n = rule["window_days"]
    message = f"error_budget_burn > {fmt(rule['max_avg_error_rate'])} ({n}d)"

    def condition(day):
        last = window(days, day, n)
        if last is None:
            return None
        # sum > limit * n   is the same as   mean > limit, without dividing
        return sum(entry.error_rate for entry in last) > rule["max_avg_error_rate"] * n

    return first_day_alerts(days, rule, message, condition)


def check_p95_volatility(days, rule):
    """(max p95 - min p95) over the last window_days days (today INCLUDED)
    is above max_range_ms."""
    n = rule["window_days"]
    message = f"p95_volatility > {fmt(rule['max_range_ms'])}ms ({n}d)"

    def condition(day):
        last = window(days, day, n)
        if last is None:
            return None
        values = [entry.p95_ms for entry in last]
        return max(values) - min(values) > rule["max_range_ms"]

    return first_day_alerts(days, rule, message, condition)


# Maps the "type" in the rules file to the function that handles it.
RULE_CHECKERS = {
    "sla_breach": check_sla_breach,
    "pct_spike": check_pct_spike,
    "error_budget_burn": check_error_budget_burn,
    "p95_volatility": check_p95_volatility,
}


# ---------------------------------------------------------------------------
# 5. RUNNING EVERYTHING AND PRINTING
# ---------------------------------------------------------------------------

def _id_sort_key(rule_id):
    """Sort ids as numbers when they are numbers ("2" before "10").

    The id itself is the last part of the key, so ids that are numerically
    equal ("1" and "01") still sort the same way every run.
    """
    try:
        return (0, int(rule_id), rule_id)
    except ValueError:
        return (1, 0, rule_id)


def run_rules(telemetry, rules):
    """Apply every rule to its own endpoint. Returns alerts sorted by date,
    then rule id. Every rule is independent: no state is shared between them."""
    alerts = []
    for rule in rules:
        days = telemetry.get(rule["endpoint"])
        if not days:
            warn(f"rule {rule['id']}: no telemetry for endpoint {rule['endpoint']}")
            continue
        alerts.extend(RULE_CHECKERS[rule["type"]](days, rule))
    alerts.sort(key=lambda a: (a.day, _id_sort_key(a.rule_id)))
    return alerts


def format_alert(alert):
    """2026-09-03 1 /v1/payments sla_breach > 300ms (2d)"""
    return f"{alert.day.isoformat()} {alert.rule_id} {alert.endpoint} {alert.message}"


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2:
        print("usage: python alerts.py telemetry.csv rules.json", file=sys.stderr)
        return 2
    try:
        telemetry = load_telemetry(argv[0])
        rules = load_rules(argv[1])
    except InputError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    for alert in run_rules(telemetry, rules):
        print(format_alert(alert))
    return 0


if __name__ == "__main__":
    sys.exit(main())
