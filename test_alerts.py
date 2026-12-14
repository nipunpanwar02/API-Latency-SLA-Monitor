"""Tests for alerts.py.   Run:  python -m unittest -v test_alerts.py

Sections match the edge-case tables:
  A loading the CSV     B sla_breach        C pct_spike
  D error_budget_burn   E p95_volatility    F rules file, output, command line

In the tests, "day 1" is 2026-09-01, "day 2" is 2026-09-02, and so on.
Numbers are ints or Decimal (never float), exactly like the real program uses.
"""

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from decimal import Decimal as D

import alerts

HERE = os.path.dirname(os.path.abspath(__file__))
DAY1 = date(2026, 9, 1)


def day(n):
    """Day number n -> a date (day 1 = 2026-09-01)."""
    return DAY1 + timedelta(days=n - 1)


def make_days(p95s, errors=None):
    """Build {date: Day} from a list of p95 values.

    A None in the list means "no data that day" (a gap in the dates).
    `errors` is an optional list of error rates in the same positions.
    """
    result = {}
    for i, p95 in enumerate(p95s, start=1):
        if p95 is None:
            continue
        err = errors[i - 1] if errors else D("0")
        result[day(i)] = alerts.Day(day(i), D(p95), D(err))
    return result


def error_days(errs):
    """Series where only the error rate matters."""
    return make_days([100] * len(errs), errors=errs)


def fired_days(alert_list):
    """List of alerts -> list of day numbers they fired on."""
    return [(a.day - DAY1).days + 1 for a in alert_list]


def sla(max_ms=300, consecutive=2, cooldown=3, rule_id="1"):
    return alerts.validate_rule({"id": rule_id, "endpoint": "/e", "type": "sla_breach",
                                 "max_ms": max_ms, "consecutive_days": consecutive,
                                 "cooldown_days": cooldown})


def spike(window=5, pct=25, floor=200):
    return alerts.validate_rule({"id": "2", "endpoint": "/e", "type": "pct_spike",
                                 "window_days": window, "increase_pct": pct,
                                 "min_baseline_ms": floor})


def burn(window=7, limit=D("0.015")):
    return alerts.validate_rule({"id": "3", "endpoint": "/e", "type": "error_budget_burn",
                                 "window_days": window, "max_avg_error_rate": limit})


def volatility(window=4, limit=120):
    return alerts.validate_rule({"id": "4", "endpoint": "/e", "type": "p95_volatility",
                                 "window_days": window, "max_range_ms": limit})


class TempFiles(unittest.TestCase):
    """Helper base class: write temp files, capture warnings on stderr."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def write(self, name, text, binary=False):
        path = os.path.join(self.dir.name, name)
        with open(path, "wb" if binary else "w", **({} if binary else {"newline": ""})) as f:
            f.write(text)
        return path

    def load_csv(self, text):
        """Load CSV text. Returns (telemetry, stderr_text)."""
        path = self.write("t.csv", text)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            telemetry = alerts.load_telemetry(path)
        return telemetry, err.getvalue()

    def load_rules_text(self, text):
        path = self.write("r.json", text)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rules = alerts.load_rules(path)
        return rules, err.getvalue()


HEADER = "date,endpoint,p95_ms,error_rate\n"


# ---------------------------------------------------------------------------
# A. LOADING THE CSV
# ---------------------------------------------------------------------------

class TestLoadingCsv(TempFiles):

    def test_rows_in_wrong_order_give_same_result_as_sorted(self):
        shuffled = HEADER + ("2026-09-03,/e,325,0.008\n"
                             "2026-09-01,/e,180,0.004\n"
                             "2026-09-02,/e,310,0.006\n")
        in_order = HEADER + ("2026-09-01,/e,180,0.004\n"
                             "2026-09-02,/e,310,0.006\n"
                             "2026-09-03,/e,325,0.008\n")
        a, _ = self.load_csv(shuffled)
        b, _ = self.load_csv(in_order)
        self.assertEqual(a, b)
        # and the alert result is the same too
        rule = sla()
        self.assertEqual(fired_days(alerts.check_sla_breach(a["/e"], rule)), [3])

    def test_duplicate_row_keeps_last_and_warns(self):
        t, err = self.load_csv(HEADER + "2026-09-02,/e,100,0.001\n2026-09-02,/e,999,0.002\n")
        self.assertEqual(len(t["/e"]), 1)
        self.assertEqual(t["/e"][day(2)].p95_ms, 999)
        self.assertIn("duplicate", err)

    def test_blank_value_skips_row_and_warns(self):
        t, err = self.load_csv(HEADER + "2026-09-02,/e,,0.006\n2026-09-03,/e,300,0.006\n")
        self.assertEqual(list(t["/e"]), [day(3)])
        self.assertIn("line 2", err)

    def test_text_instead_of_number_skips_row(self):
        t, err = self.load_csv(HEADER + "2026-09-02,/e,abc,0.006\n")
        self.assertEqual(t, {})
        self.assertIn("bad p95_ms", err)

    def test_bad_dates_skip_row(self):
        for bad in ("2026-13-45", "01/09/2026", "20260901", "2026-02-30", ""):
            with self.subTest(date=bad):
                t, err = self.load_csv(HEADER + f"{bad},/e,300,0.006\n")
                self.assertEqual(t, {})
                self.assertIn("bad date", err)

    def test_strange_numbers_skip_row(self):
        rows = ["2026-09-01,/e,nan,0.1", "2026-09-01,/e,inf,0.1", "2026-09-01,/e,-5,0.1",
                "2026-09-01,/e,100,1.5", "2026-09-01,/e,100,-0.1", "2026-09-01,/e,100,nan"]
        for row in rows:
            with self.subTest(row=row):
                t, err = self.load_csv(HEADER + row + "\n")
                self.assertEqual(t, {})
                self.assertIn("skipped", err)

    def test_non_standard_numeric_text_is_skipped(self):
        for bad in ("1_000", "_1", "1_", "\u0661\u0662\u0663"):
            with self.subTest(value=bad):
                t, err = self.load_csv(HEADER + f"2026-09-01,/e,{bad},0.1\n")
                self.assertEqual(t, {})
                self.assertIn("bad p95_ms", err)

    def test_standard_numeric_forms_are_accepted(self):
        text = HEADER + ("2026-09-01,/e,5.,0.1\n"
                         "2026-09-02,/e,.5,0.2\n"
                         "2026-09-03,/e,+5,0.3\n"
                         "2026-09-04,/e,1e3,0.4\n")
        t, err = self.load_csv(text)
        self.assertEqual(len(t["/e"]), 4)
        self.assertEqual(err, "")

    def test_missing_endpoint_and_short_row_skip(self):
        t, err = self.load_csv(HEADER + "2026-09-01,,300,0.1\n2026-09-02,/e\n")
        self.assertEqual(t, {})

    def test_empty_file_and_header_only(self):
        self.assertEqual(self.load_csv("")[0], {})
        self.assertEqual(self.load_csv(HEADER)[0], {})
        self.assertEqual(self.load_csv("\n\n \r\n")[0], {})  # only blank lines

    def test_file_quirks_bom_crlf_spaces_blank_lines_header_case(self):
        text = ("﻿Date, Endpoint ,P95_MS,Error_Rate\r\n"
                "\r\n"
                " 2026-09-01 , /e , 180 , 0.004 \r\n")
        t, err = self.load_csv(text)
        self.assertEqual(t["/e"][day(1)].p95_ms, 180)
        self.assertEqual(err, "")

    def test_blank_lines_before_the_header_are_ignored(self):
        text = "\n\r\n   \n" + HEADER + "2026-09-01,/e,180,0.004\n"
        t, err = self.load_csv(text)
        self.assertEqual(t["/e"][day(1)].p95_ms, 180)
        self.assertEqual(err, "")

    def test_warning_line_number_counts_blank_lines_before_the_header(self):
        # header is line 3, so the bad row is line 4 (not line 2)
        text = "\n\n" + HEADER + "2026-09-01,/e,abc,0.1\n"
        t, err = self.load_csv(text)
        self.assertEqual(t, {})
        self.assertIn("line 4", err)

    def test_blank_line_inside_the_data_is_silently_skipped(self):
        text = HEADER + "2026-09-01,/e,100,0.1\n\n2026-09-02,/e,abc,0.1\n"
        t, err = self.load_csv(text)
        self.assertEqual(list(t["/e"]), [day(1)])
        self.assertIn("line 4", err)  # the bad row, not the blank line

    def test_line_of_only_commas_is_a_bad_row_not_a_blank_line(self):
        text = HEADER + "2026-09-01,/e,100,0.1\n,,,\n2026-09-02,/e,200,0.1\n"
        t, err = self.load_csv(text)
        self.assertEqual(list(t["/e"]), [day(1), day(2)])
        self.assertIn("line 3", err)
        self.assertIn("bad date", err)

    def test_error_rate_zero_and_one_are_valid(self):
        t, err = self.load_csv(HEADER + "2026-09-01,/e,100,0\n"
                                        "2026-09-02,/e,100,1\n")
        self.assertEqual(len(t["/e"]), 2)
        self.assertEqual(err, "")

    def test_missing_column_is_fatal(self):
        path = self.write("t.csv", "date,endpoint,p95_ms\n2026-09-01,/e,1\n")
        with self.assertRaises(alerts.InputError):
            alerts.load_telemetry(path)

    def test_missing_file_is_fatal(self):
        with self.assertRaises(alerts.InputError):
            alerts.load_telemetry(os.path.join(self.dir.name, "nope.csv"))

    def test_binary_file_is_fatal_not_a_crash(self):
        path = self.write("t.csv", bytes([0xff, 0xfe, 0x00, 0x80] * 10), binary=True)
        with self.assertRaises(alerts.InputError):
            alerts.load_telemetry(path)

    def test_rule_for_endpoint_with_no_data_prints_nothing(self):
        rule = alerts.validate_rule({"id": "1", "endpoint": "/v1/search", "type": "sla_breach",
                                     "max_ms": 300, "consecutive_days": 2, "cooldown_days": 3})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = alerts.run_rules({"/other": make_days([999, 999])}, [rule])
        self.assertEqual(result, [])
        self.assertIn("no telemetry", err.getvalue())


# ---------------------------------------------------------------------------
# B. RULE 1: sla_breach  (limit 300, 2 days in a row, cooldown 3)
# ---------------------------------------------------------------------------

class TestSlaBreach(unittest.TestCase):

    def fire(self, p95s, **kw):
        return fired_days(alerts.check_sla_breach(make_days(p95s), sla(**kw)))

    def test_exactly_at_limit_is_not_a_breach(self):
        self.assertEqual(self.fire([300, 300, 300]), [])

    def test_just_above_limit_fires_on_second_day(self):
        self.assertEqual(self.fire([301, 301]), [2])

    def test_streak_broken_does_not_fire(self):
        self.assertEqual(self.fire([301, 250, 301]), [])

    def test_long_streak_fires_only_once(self):
        self.assertEqual(self.fire([301] * 5), [2])

    def test_missing_day_breaks_streak(self):
        self.assertEqual(self.fire([301, None, 301]), [])

    def test_cooldown_boundary_fires_exactly_3_days_later(self):
        # fired day 2; day 5 is 3 days later; cooldown 3 means "at least 3"
        self.assertEqual(self.fire([301, 301, 250, 301, 301], cooldown=3), [2, 5])

    def test_cooldown_blocks_when_not_enough_days_passed(self):
        self.assertEqual(self.fire([301, 301, 250, 301, 301], cooldown=5), [2])

    def test_decision_blocked_streak_stays_quiet_until_it_restarts(self):
        # Day 5 is blocked by the cooldown. The streak then continues, but a
        # streak only gets ONE chance (the day it reaches 2), so no alert later.
        self.assertEqual(self.fire([301, 301, 250, 301, 301, 301, 301, 301, 301],
                                   cooldown=5), [2])

    def test_new_streak_after_a_blocked_one_fires_once_cooldown_has_passed(self):
        # Day 2 fires. The new streak on days 4-5 is blocked (only 3 days have
        # passed). A later new streak on days 7-8 is 6 days after the last
        # alert, so it fires.
        self.assertEqual(self.fire([301, 301, 250, 301, 301, 250, 301, 301],
                                   cooldown=5), [2, 8])

    def test_smallest_streak_one_day(self):
        self.assertEqual(self.fire([250, 301], consecutive=1), [2])

    def test_three_day_streak_needs_three(self):
        self.assertEqual(self.fire([301, 301, 250], consecutive=3), [])
        self.assertEqual(self.fire([301, 301, 301], consecutive=3), [3])

    def test_zero_cooldown_allows_back_to_back_restarts(self):
        self.assertEqual(self.fire([301, 301, 250, 301, 301], cooldown=0), [2, 5])


# ---------------------------------------------------------------------------
# C. RULE 2: pct_spike  (previous 5 days, 25%, min baseline 200)
# ---------------------------------------------------------------------------

class TestPctSpike(unittest.TestCase):

    def fire(self, p95s, **kw):
        return fired_days(alerts.check_pct_spike(make_days(p95s), spike(**kw)))

    def test_exactly_25_percent_fires(self):
        # baseline 200, 200 * 1.25 = 250, rule uses >=
        self.assertEqual(self.fire([200] * 5 + [250]), [6])

    def test_just_below_25_percent_does_not_fire(self):
        self.assertEqual(self.fire([200] * 5 + [249]), [])

    def test_today_is_not_part_of_the_baseline(self):
        # If today were wrongly included, baseline = 208.3 and 250 would be only
        # +20%, so the alert would vanish. It must fire.
        self.assertEqual(self.fire([200] * 5 + [250]), [6])

    def test_baseline_too_small_does_not_fire(self):
        self.assertEqual(self.fire([100] * 5 + [200]), [])  # +100% but baseline < 200

    def test_baseline_exactly_at_minimum_is_allowed(self):
        self.assertEqual(self.fire([200] * 5 + [300]), [6])

    def test_baseline_just_below_minimum_does_not_fire(self):
        self.assertEqual(self.fire([D("199.999")] * 5 + [D("500")], floor=200), [])

    def test_not_enough_history(self):
        self.assertEqual(self.fire([200] * 4 + [500]), [])

    def test_missing_day_in_window_does_not_fire(self):
        self.assertEqual(self.fire([200, 200, None, 200, 200, 200, 250]), [])

    def test_decision_lasting_spike_fires_once(self):
        # day 7 (400) is also a spike versus its own baseline, but yesterday was
        # already a spike, so it does not fire again.
        self.assertEqual(self.fire([200] * 5 + [250, 400]), [6])

    def test_fires_again_after_recovery(self):
        self.assertEqual(self.fire([200] * 5 + [250] + [200] * 5 + [250]), [6, 12])

    def test_gap_makes_yesterday_undefined_then_fires_again(self):
        # Day 3 fires. Day 4 is missing, so day 5 cannot be judged. Day 7 is
        # true again, and yesterday (day 6) was undefined, so it fires.
        self.assertEqual(self.fire([100, 100, 125, None, 100, 100, 125],
                                   window=2, pct=25, floor=0), [3, 7])

    def test_zero_minimum_baseline_and_zero_baseline_no_crash(self):
        # baseline 0: no division happens, so no ZeroDivisionError
        self.assertEqual(self.fire([0] * 5 + [10], floor=0), [6])

    def test_decimal_boundary_is_exact(self):
        # 110 is exactly +10% of 100; naive float math can say 110.00000000000001
        days = make_days([100] * 5 + [110])
        self.assertEqual(fired_days(alerts.check_pct_spike(days, spike(pct=10, floor=0))), [6])


# ---------------------------------------------------------------------------
# D. RULE 3: error_budget_burn  (7 days including today, limit 0.015)
# ---------------------------------------------------------------------------

class TestErrorBudgetBurn(unittest.TestCase):

    def fire(self, errs, **kw):
        return fired_days(alerts.check_error_budget_burn(error_days(errs), burn(**kw)))

    def test_exactly_at_limit_does_not_fire(self):
        self.assertEqual(self.fire([D("0.015")] * 7), [])

    def test_just_above_limit_fires(self):
        self.assertEqual(self.fire([D("0.015")] * 6 + [D("0.0150001")]), [7])

    def test_today_counts_in_the_average(self):
        # 6 * 0.010 + 0.060 = 0.12, mean 0.01714 > 0.015
        self.assertEqual(self.fire([D("0.010")] * 6 + [D("0.060")]), [7])

    def test_fires_once_while_it_stays_above(self):
        errs = [D("0.010")] * 7 + [D("0.100")] * 3
        self.assertEqual(self.fire(errs), [8])

    def test_fires_again_after_recovering(self):
        errs = [D("0.010")] * 7 + [D("0.100")] + [D("0.001")] * 7 + [D("0.200")]
        self.assertEqual(self.fire(errs), [8, 16])

    def test_six_days_is_not_enough(self):
        self.assertEqual(self.fire([D("0.5")] * 6), [])

    def test_missing_day_in_window_does_not_fire(self):
        days = make_days([100] * 8, errors=[D("0.5")] * 8)
        del days[day(5)]
        self.assertEqual(alerts.check_error_budget_burn(days, burn()), [])

    def test_float_trap_sum_exactly_at_limit_does_not_fire(self):
        # 0.005+0.010+0.015+0.020+0.025+0.015+0.015 = 0.105 = 0.015 * 7 exactly
        errs = [D(x) for x in ("0.005", "0.010", "0.015", "0.020", "0.025", "0.015", "0.015")]
        self.assertEqual(self.fire(errs), [])

    def test_first_judgeable_day_already_bad_fires(self):
        self.assertEqual(self.fire([D("0.5")] * 9), [7])


# ---------------------------------------------------------------------------
# E. RULE 4: p95_volatility  (4 days including today, limit 120)
# ---------------------------------------------------------------------------

class TestP95Volatility(unittest.TestCase):

    def fire(self, p95s, **kw):
        return fired_days(alerts.check_p95_volatility(make_days(p95s), volatility(**kw)))

    def test_exactly_120_apart_does_not_fire(self):
        self.assertEqual(self.fire([100, 200, 100, 220]), [])

    def test_121_apart_fires(self):
        self.assertEqual(self.fire([100, 200, 100, 221]), [4])

    def test_today_is_part_of_the_window(self):
        self.assertEqual(self.fire([100, 100, 100, 300]), [4])

    def test_only_three_days_is_not_enough(self):
        self.assertEqual(self.fire([100, 300, 100]), [])

    def test_stays_jumpy_fires_once(self):
        self.assertEqual(self.fire([100, 300, 100, 300, 100, 300]), [4])

    def test_fires_again_after_recovering(self):
        # Day 4 is jumpy; days 5-7 are still judged against the 300, so the
        # condition stays true. Day 8 is calm; day 9 is jumpy again.
        self.assertEqual(self.fire([100, 100, 100, 300, 100, 100, 100, 100, 300]),
                         [4, 9])

    def test_missing_day_in_window_does_not_fire(self):
        self.assertEqual(self.fire([100, None, 100, 300]), [])

    def test_steady_numbers_never_fire(self):
        self.assertEqual(self.fire([200, 205, 198, 202, 201, 199]), [])


# ---------------------------------------------------------------------------
# F. RULES FILE, OUTPUT, COMMAND LINE
# ---------------------------------------------------------------------------

class TestRulesFile(TempFiles):

    GOOD = ('{"id": "1", "endpoint": "/e", "type": "sla_breach", '
            '"max_ms": 300, "consecutive_days": 2, "cooldown_days": 3}')

    def test_good_rule_loads(self):
        rules, err = self.load_rules_text("[" + self.GOOD + "]")
        self.assertEqual(len(rules), 1)
        self.assertEqual(err, "")

    def test_empty_list_is_fine(self):
        self.assertEqual(self.load_rules_text("[]")[0], [])

    def test_bad_rules_are_skipped_but_good_ones_still_run(self):
        bad_missing = '{"id": "2", "endpoint": "/e", "type": "sla_breach", "max_ms": 300}'
        bad_type = '{"id": "3", "endpoint": "/e", "type": "magic"}'
        bad_text_number = ('{"id": "4", "endpoint": "/e", "type": "sla_breach", '
                           '"max_ms": "300", "consecutive_days": 2}')
        bad_window = ('{"id": "5", "endpoint": "/e", "type": "p95_volatility", '
                      '"window_days": 0, "max_range_ms": 120}')
        bad_float_days = ('{"id": "6", "endpoint": "/e", "type": "p95_volatility", '
                          '"window_days": 2.5, "max_range_ms": 120}')
        bad_negative = ('{"id": "7", "endpoint": "/e", "type": "p95_volatility", '
                        '"window_days": 4, "max_range_ms": -1}')
        not_object = '"hello"'
        text = "[" + ",".join([bad_missing, bad_type, bad_text_number, bad_window,
                               bad_float_days, bad_negative, not_object, self.GOOD]) + "]"
        rules, err = self.load_rules_text(text)
        self.assertEqual([r["id"] for r in rules], ["1"])
        self.assertEqual(err.count("skipped"), 7)

    def test_duplicate_ids_second_is_skipped(self):
        rules, err = self.load_rules_text("[" + self.GOOD + "," + self.GOOD + "]")
        self.assertEqual(len(rules), 1)
        self.assertIn("duplicate id", err)

    def test_numeric_id_is_accepted(self):
        text = "[" + self.GOOD.replace('"id": "1"', '"id": 1') + "]"
        rules, _ = self.load_rules_text(text)
        self.assertEqual(rules[0]["id"], "1")

    def test_invalid_json_is_fatal(self):
        path = self.write("r.json", "[ {oops ")
        with self.assertRaises(alerts.InputError):
            alerts.load_rules(path)

    def test_not_a_list_is_fatal(self):
        path = self.write("r.json", '{"id": "1"}')
        with self.assertRaises(alerts.InputError):
            alerts.load_rules(path)

    def test_nan_in_json_is_fatal(self):
        path = self.write("r.json", '[{"id": "1", "max_ms": NaN}]')
        with self.assertRaises(alerts.InputError):
            alerts.load_rules(path)

    def test_absurd_json_number_is_fatal_not_a_crash(self):
        path = self.write("r.json", '[{"id": "1", "max_ms": 1e999999999999999999999}]')
        with self.assertRaises(alerts.InputError):
            alerts.load_rules(path)

    def test_absurd_day_count_is_skipped(self):
        text = ('[{"id": "1", "endpoint": "/e", "type": "p95_volatility",'
                ' "window_days": 1e999999999, "max_range_ms": 120}]')
        rules, err = self.load_rules_text(text)
        self.assertEqual(rules, [])
        self.assertIn("too large", err)

    def test_huge_but_safe_window_is_accepted_and_never_fires(self):
        text = ('[{"id": "1", "endpoint": "/e", "type": "p95_volatility",'
                ' "window_days": 1000000000, "max_range_ms": 120}]')
        rules, err = self.load_rules_text(text)
        self.assertEqual(len(rules), 1)
        self.assertEqual(err, "")
        self.assertEqual(alerts.check_p95_volatility(
            make_days([100, 300, 100]), rules[0]), [])

    def test_non_finite_rule_number_is_rejected(self):
        for bad in (D("NaN"), D("Infinity"), D("-Infinity")):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError):
                    alerts.validate_rule({"id": "1", "endpoint": "/e",
                                          "type": "sla_breach", "max_ms": bad,
                                          "consecutive_days": 2})

    def test_missing_rules_file_is_fatal(self):
        with self.assertRaises(alerts.InputError):
            alerts.load_rules(os.path.join(self.dir.name, "nope.json"))


class TestOutput(unittest.TestCase):

    def test_same_day_alerts_sorted_by_rule_id_as_numbers(self):
        telemetry = {"/e": make_days([301, 301])}
        rules = [sla(rule_id="10"), sla(rule_id="2"), sla(rule_id="1")]
        for r in rules:
            r["endpoint"] = "/e"
        ids = [a.rule_id for a in alerts.run_rules(telemetry, rules)]
        self.assertEqual(ids, ["1", "2", "10"])

    def test_alerts_sorted_by_date_before_rule_id(self):
        telemetry = {"/e": make_days([301, 301, 250, 301, 301])}
        late = sla(rule_id="1", cooldown=0)   # fires days 2 and 5
        early = sla(rule_id="9", consecutive=1, cooldown=0)  # fires day 1, 4 ...
        result = alerts.run_rules(telemetry, [late, early])
        keys = [(a.day, a.rule_id) for a in result]
        self.assertEqual(keys, sorted(keys))

    def test_rules_on_same_endpoint_are_independent(self):
        telemetry = {"/e": make_days([301, 301, 250, 301, 301])}
        a, b = sla(rule_id="1", cooldown=0), sla(rule_id="2", cooldown=5)
        result = alerts.run_rules(telemetry, [a, b])
        self.assertEqual([(x.rule_id, fired_days([x])[0]) for x in result],
                         [("1", 2), ("2", 2), ("1", 5)])

    def test_number_formatting(self):
        self.assertEqual(alerts.fmt(D("300.0")), "300")
        self.assertEqual(alerts.fmt(D("300.00")), "300")
        self.assertEqual(alerts.fmt(D("0.015")), "0.015")
        self.assertEqual(alerts.fmt(D("0.0150")), "0.015")
        self.assertEqual(alerts.fmt(D("25.0")), "25")
        self.assertEqual(alerts.fmt(120), "120")
        self.assertEqual(alerts.fmt(D("1E+2")), "100")
        self.assertEqual(alerts.fmt(D("0.000")), "0")
        self.assertEqual(alerts.fmt(D("-0.000")), "0")
        self.assertEqual(alerts.fmt(D("123456789012345678901234567890.0")),
                         "123456789012345678901234567890")

    def test_line_format(self):
        alert = alerts.Alert(date(2026, 9, 3), "1", "/v1/payments", "sla_breach > 300ms (2d)")
        self.assertEqual(alerts.format_alert(alert),
                         "2026-09-03 1 /v1/payments sla_breach > 300ms (2d)")

    def test_no_alerts_gives_empty_result(self):
        self.assertEqual(alerts.run_rules({}, []), [])
        self.assertEqual(alerts.run_rules({"/e": make_days([100, 100])}, [sla()]), [])

    def test_earliest_possible_date_does_not_crash(self):
        # 0001-01-01 is a valid ISO date, but there is no day before it.
        earliest = date.min
        days = {earliest: alerts.Day(earliest, D(301), D("0.1"))}
        one_day = sla(consecutive=1, cooldown=0)
        self.assertEqual([a.day for a in alerts.check_sla_breach(days, one_day)],
                         [earliest])
        self.assertEqual(alerts.check_pct_spike(days, spike()), [])
        self.assertEqual(alerts.check_error_budget_burn(days, burn()), [])
        self.assertEqual(alerts.check_p95_volatility(days, volatility()), [])


class TestCommandLine(TempFiles):
    """Run the real command, exactly like the evaluators will."""

    def run_cli(self, *args):
        return subprocess.run([sys.executable, os.path.join(HERE, "alerts.py"), *args],
                              capture_output=True, text=True, cwd=self.dir.name)

    def test_example_files_give_expected_output(self):
        result = self.run_cli(os.path.join(HERE, "telemetry.csv"),
                              os.path.join(HERE, "rules.json"))
        with open(os.path.join(HERE, "expected_output.txt")) as f:
            self.assertEqual(result.stdout, f.read())
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "")

    def test_warnings_go_to_stderr_not_stdout(self):
        csv_path = self.write("t.csv", HEADER + "2026-09-01,/e,abc,0.1\n"
                                                "2026-09-02,/e,301,0.1\n2026-09-03,/e,301,0.1\n")
        rules_path = self.write("r.json", "[" + TestRulesFile.GOOD + "]")
        result = self.run_cli(csv_path, rules_path)
        self.assertEqual(result.stdout, "2026-09-03 1 /e sla_breach > 300ms (2d)\n")
        self.assertIn("warning", result.stderr)

    def test_nothing_fires_prints_nothing(self):
        csv_path = self.write("t.csv", HEADER + "2026-09-01,/e,100,0.1\n")
        rules_path = self.write("r.json", "[" + TestRulesFile.GOOD + "]")
        result = self.run_cli(csv_path, rules_path)
        self.assertEqual((result.stdout, result.returncode), ("", 0))

    def test_missing_file_is_one_clean_line_no_traceback(self):
        result = self.run_cli("nope.csv", "nope.json")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertTrue(result.stderr.startswith("error:"))
        self.assertNotIn("Traceback", result.stderr)

    def test_invalid_rules_file_is_one_clean_line_no_traceback(self):
        csv_path = self.write("t.csv", HEADER + "2026-09-01,/e,100,0.1\n")
        rules_path = self.write("r.json", "[ {oops ")
        result = self.run_cli(csv_path, rules_path)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertTrue(result.stderr.startswith("error:"))
        self.assertNotIn("Traceback", result.stderr)

    def test_bad_rule_warns_but_good_rule_still_prints(self):
        csv_path = self.write("t.csv", HEADER + "2026-09-01,/e,301,0.1\n"
                                                "2026-09-02,/e,301,0.1\n")
        rules_path = self.write("r.json", "["
                                '{"id": "1", "endpoint": "/e", "type": "sla_breach",'
                                ' "max_ms": 300, "consecutive_days": 2},'
                                '{"id": "2", "endpoint": "/e", "type": "nonsense"}'
                                "]")
        result = self.run_cli(csv_path, rules_path)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "2026-09-02 1 /e sla_breach > 300ms (2d)\n")
        self.assertIn("warning", result.stderr)
        self.assertIn("nonsense", result.stderr)

    def test_wrong_usage(self):
        result = self.run_cli("only_one_argument")
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage", result.stderr)


if __name__ == "__main__":
    unittest.main()
