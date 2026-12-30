"""Calendar-year day count in the estimate: realization and ongoing-cost
prorating divide by the actual length of the year (366 in a leap year), with
the ramp and the inclusive date boundaries unchanged."""
from datetime import date, timedelta

from django.test import SimpleTestCase

from project.services import impact


class DaysInYearTests(SimpleTestCase):
    def test_leap_and_ordinary_years(self):
        self.assertEqual(impact.days_in_year(date(2028, 12, 31)), 366)
        self.assertEqual(impact.days_in_year(date(2027, 12, 31)), 365)
        self.assertEqual(impact.days_in_year(date(2100, 12, 31)), 365)   # century, not a leap year
        self.assertEqual(impact.days_in_year(date(2000, 12, 31)), 366)

    def test_non_december_year_end(self):
        self.assertEqual(impact.days_in_year(date(2028, 6, 30)), 366)   # Jul 2027 - Jun 2028 has Feb 29
        self.assertEqual(impact.days_in_year(date(2029, 6, 30)), 365)
        self.assertEqual(impact.days_in_year(date(2028, 2, 29)), 366)


class RealizedFractionDayCountTests(SimpleTestCase):
    @staticmethod
    def closed_form(n, ramp, year_days):
        # Day of launch counts 0, then rises by 1/ramp a day; n days counted inclusive.
        return ((ramp - 1) / 2 + (n - ramp)) / year_days

    def test_leap_year_divides_by_366(self):
        # Feb 15 - Dec 31, 2028 is 321 days inclusive (Feb 29 included).
        rf = impact.realized_fraction(date(2028, 2, 15), 14, today=date(2028, 1, 1))
        self.assertAlmostEqual(rf, self.closed_form(321, 14, 366), places=12)

    def test_ordinary_year_divides_by_365(self):
        # Feb 15 - Dec 31, 2027 is 320 days inclusive.
        rf = impact.realized_fraction(date(2027, 2, 15), 14, today=date(2027, 1, 1))
        self.assertAlmostEqual(rf, self.closed_form(320, 14, 365), places=12)

    def test_full_year_live_and_ramped_is_exactly_one(self):
        for year in (2027, 2028):
            rf = impact.realized_fraction(date(year - 1, 1, 1), 1, today=date(year, 1, 1))
            self.assertAlmostEqual(rf, 1.0, places=12)

    def test_launch_on_year_end_counts_one_day_at_zero_effect(self):
        self.assertEqual(impact.realized_fraction(date(2028, 12, 31), 7, today=date(2028, 1, 1)), 0.0)
        # Next year's go-live is scored over its own year (M-03 interim rule): the cliff
        # the spec's interim paragraph names, Dec 31 = 0.0 against Jan 1 = nearly 1.
        self.assertEqual(impact.realized_fraction(date(2029, 1, 1), 7, today=date(2028, 1, 1)),
                         impact.realized_fraction(date(2029, 1, 1), 7, today=date(2029, 1, 1)))

    def test_ramp_spanning_feb_29(self):
        # Launch Feb 25, 2028, 10-day ramp: full effect from Mar 6 (Feb 29 is a ramp day).
        self.assertEqual(impact.ramp_factor(date(2028, 2, 25), 10, date(2028, 3, 6)), 1.0)
        self.assertAlmostEqual(impact.ramp_factor(date(2028, 2, 25), 10, date(2028, 3, 5)), 0.9)
        rf = impact.realized_fraction(date(2028, 2, 25), 10, today=date(2028, 1, 1))
        self.assertAlmostEqual(rf, self.closed_form(311, 10, 366), places=12)

    def test_already_live_counts_from_today_with_ramp_from_launch(self):
        # Live since Jan 1 with a 30-day ramp, scored on Mar 1, 2028: 306 days left, ramp done.
        rf = impact.realized_fraction(date(2028, 1, 1), 30, today=date(2028, 3, 1))
        self.assertAlmostEqual(rf, 306 / 366, places=12)


class MonthlyExpenseDayCountTests(SimpleTestCase):
    def test_leap_year_months_live(self):
        this_year, per_year = impact.expense_costs(1000, 'monthly', launch=date(2028, 7, 1), today=date(2028, 1, 1))
        self.assertAlmostEqual(this_year, 1000 * 184 * 12 / 366, places=9)
        self.assertEqual(per_year, 12000)

    def test_ordinary_year_months_live(self):
        this_year, _ = impact.expense_costs(1000, 'monthly', launch=date(2027, 7, 1), today=date(2027, 1, 1))
        self.assertAlmostEqual(this_year, 1000 * 184 * 12 / 365, places=9)

    def test_live_all_year_is_exactly_twelve_months(self):
        for year in (2027, 2028):
            this_year, _ = impact.expense_costs(1000, 'monthly', launch=date(year, 1, 1), today=date(year, 1, 1))
            self.assertAlmostEqual(this_year, 12000, places=9)


class CalendarExactConsistencyTests(SimpleTestCase):
    """DQ-09 (Sherman: "make it calendar exact"): forecast, score and baseline
    use the real length of each calendar year."""

    @staticmethod
    def project(value=365_000, launch=None, ramp=1):
        from types import SimpleNamespace
        return SimpleNamespace(value=value, target_completion=launch, ramp_days=ramp,
                               capability='fully', plausibility_factor=1.0)

    def test_1_full_live_year_forecasts_exactly_the_annual_value(self):
        for year in (2027, 2028):
            p = self.project(launch=date(year - 1, 6, 1))
            total = impact.forecast_value_between(p, date(year, 1, 1), date(year, 12, 31))
            self.assertAlmostEqual(total, 365_000 * impact.expected_attainment(p), places=6)

    def test_2_forecast_matches_score_for_an_in_year_launch(self):
        for year in (2027, 2028):
            launch, ramp = date(year, 3, 10), 21
            p = self.project(launch=launch, ramp=ramp)
            forecast = impact.forecast_value_between(p, launch, date(year, 12, 31))
            rf = impact.realized_fraction(launch, ramp, today=date(year, 1, 1))
            self.assertAlmostEqual(forecast, 365_000 * rf * impact.expected_attainment(p), places=6)

    def test_3_baseline_annualizes_over_the_scored_year(self):
        daily = {f'2028-01-{d:02d}': {'users': 10, 'sessions': 10, 'add_to_carts': 5, 'transactions': 2,
                                     'items': 3, 'sales': 1000.0} for d in range(1, 31)}
        b28 = impact.baselines_from_daily(daily, 30, year_end=date(2028, 12, 31))
        b27 = impact.baselines_from_daily(daily, 30, year_end=date(2027, 12, 31))
        self.assertAlmostEqual(b28['s0_annual'], 1000.0 * 366, places=6)
        self.assertAlmostEqual(b27['s0_annual'], 1000.0 * 365, places=6)

    def test_3b_full_live_year_score_equals_baseline_times_lift(self):
        # A target live and ramped all of 2028 realizes exactly S0 x lift: 366 days of lift.
        e = impact.estimate(target_from=1.0, target_to=1.01, s0_annual=1000.0 * 366, launch=date(2027, 1, 1),
                            ramp_days=1, capability='fully', margin_factor=1.0, today=date(2028, 1, 1))
        self.assertAlmostEqual(e['realized_annual'], 1000.0 * 366 * 0.01, places=6)


class ProjectedGainTests(SimpleTestCase):
    """K-S5: the Realized Performance "projected gain" uses the forecast's per-day basis."""

    def test_window_inside_one_year(self):
        self.assertAlmostEqual(impact.annual_value_over(366_000, date(2028, 3, 1), 30), 30_000, places=6)
        self.assertAlmostEqual(impact.annual_value_over(365_000, date(2027, 3, 1), 30), 30_000, places=6)

    def test_window_spanning_new_year(self):
        # Dec 30, 2027 - Jan 3, 2028: 2 days at /365 then 3 at /366.
        got = impact.annual_value_over(365_000, date(2027, 12, 30), 5)
        self.assertAlmostEqual(got, 2 * 1000 + 3 * 365_000 / 366, places=6)

    def test_matches_forecast_for_a_fully_ramped_project(self):
        from types import SimpleNamespace
        p = SimpleNamespace(value=500_000, target_completion=date(2027, 1, 1), ramp_days=1,
                            capability='fully', plausibility_factor=1.0)
        start = date(2028, 2, 20)
        self.assertAlmostEqual(impact.annual_value_over(500_000, start, 30),
                               impact.forecast_value_between(p, start, start + timedelta(days=29)), places=6)
