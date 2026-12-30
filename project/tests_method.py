"""Pins the scoring math the Kiboko Method documentation quotes (Hub:
03 - Kiboko/Project Scoring/Kiboko-Method-and-Scoring-Specification.md, v0.2.5)
and the figures Beyond the Click prints (Chapter 15, C07 r30, Tables 15.2 and 15.3),
so a change to any formula shows up here before it reaches the book. The year has
its real length (366 days in 2028; Sherman, December 27, 2026, BRAIN-HIPPO-BOOK-LEAP-YEAR)."""
from datetime import date

from django.test import SimpleTestCase

from project import scoring
from project.services import impact


class VoteTests(SimpleTestCase):
    def test_effort_weight_drops_out_and_the_rest_rescale(self):
        w = scoring.voted_weights(scoring.DEFAULT_WEIGHTS)
        self.assertNotIn('level_of_effort', w)
        self.assertAlmostEqual(w['customer_value'], 27.78, places=2)
        self.assertAlmostEqual(w['business_value'], 44.44, places=2)
        self.assertAlmostEqual(w['business_risk'], 5.56, places=2)

    def test_risk_is_inverted(self):
        w = scoring.voted_weights(scoring.DEFAULT_WEIGHTS)
        votes = dict(customer_value=8, business_value=9, cost_savings=2, operational_cost=5, business_risk=2)
        self.assertAlmostEqual(scoring.weighted_score(votes, w), 7.444, places=3)
        votes['business_risk'] = 10
        self.assertAlmostEqual(scoring.weighted_score(votes, w), 7.0, places=3)


class EstimateTests(SimpleTestCase):
    def test_realized_fraction_closed_form(self):
        # Launch Feb 15, 2028 with a 14-day ramp: N = 321 days to year end; 2028 has 366 days.
        rf = impact.realized_fraction(date(2028, 2, 15), 14, today=date(2028, 1, 1))
        self.assertAlmostEqual(rf, ((14 - 1) / 2 + (321 - 14)) / 366, places=10)
        self.assertEqual(round(rf, 4), 0.8566)                      # as printed

    def test_diminishing_factor(self):
        self.assertEqual(impact.diminishing_factor(0.5), 1.0)
        self.assertEqual(impact.diminishing_factor(1.0), 1.0)
        self.assertAlmostEqual(impact.diminishing_factor(2.0), 0.8466, places=4)
        self.assertAlmostEqual(impact.diminishing_factor(4.0), 0.5966, places=4)

    def test_raw_priority(self):
        e = impact.estimate(target_from=1.0, target_to=1.02, s0_annual=87_000_000, launch=date(2028, 2, 15),
                            ramp_days=14, capability='fully', effort='S', direct_expense=15000,
                            margin_factor=0.30, plausibility_factor=impact.diminishing_factor(1.5),
                            today=date(2028, 1, 1))
        self.assertAlmostEqual(e['gross_annual'], 1_740_000, places=0)
        expected = 1_740_000 * e['realized_fraction'] * 1.0 * impact.diminishing_factor(1.5)
        self.assertAlmostEqual(e['expected_realized'], expected, places=4)
        self.assertAlmostEqual(e['kiboko_raw'], (expected * 0.30 - 15000) / 1.0, places=4)

    def test_monthly_expense_counts_months_live(self):
        this_year, per_year = impact.expense_costs(1000, 'monthly', launch=date(2028, 7, 1), today=date(2028, 1, 1))
        self.assertAlmostEqual(this_year, 1000 * 184 / (366 / 12), places=6)
        self.assertEqual(per_year, 12000)


class BlendTests(SimpleTestCase):
    def test_backlog_relative_normalization_and_blend(self):
        raws = [405092, 338125, 24629]
        self.assertEqual(impact.algo_score_0_10(405092, raws), 10.0)
        self.assertEqual(impact.algo_score_0_10(24629, raws), 0.0)
        self.assertEqual(impact.algo_score_0_10(5, [5, 5]), 5.0)
        self.assertEqual(impact.blended_score(7.4, 10.0), 8.7)

    def test_adding_a_project_rescales_everyone(self):
        raws = [405092, 338125, 24629]
        before = impact.algo_score_0_10(338125, raws)
        after = impact.algo_score_0_10(338125, raws + [1203276])
        self.assertGreater(before, after)


class DisplayRoundingTests(SimpleTestCase):
    """The worked example's project F sits on a rounding boundary: the printed
    halves 4.9 and 8.2 average 6.55, which half-up would show as 66, but the
    stored final is round(6.55, 1) on a binary float = 6.5, displayed 65."""

    def test_project_f_boundary_shows_65(self):
        from app.templatetags.user_extras import score100
        final = impact.blended_score(4.9, 8.2)
        self.assertEqual(final, 6.5)
        self.assertEqual(score100(final), 65)

    def test_display_is_tenfold_the_stored_score(self):
        from app.templatetags.user_extras import score100
        for stored, shown in ((8.7, 87), (7.8, 78), (7.7, 77), (4.9, 49), (0.0, 0)):
            self.assertEqual(score100(stored), shown)


class BookFiguresTests(SimpleTestCase):
    """The ten day-dependent figures Chapter 15 prints (C07 r30, Tables 15.2 and 15.3),
    as listed in BOOK-RESPONSE-LEAP-YEAR-WORKED-EXAMPLE-2026-12-29. Inputs: the worked
    example (Hub 03 - Kiboko/Validation/ot_worked_example.py), scored January 1, 2028."""
    TODAY, S0, MARGIN = date(2028, 1, 1), 87_000_000, 0.30
    # key: (lever move, z, launch, ramp, capability, effort, expense, expense type)
    OPPS = {
        'A': (0.020, 1.5, date(2028, 2, 15), 14, 'fully', 'S', 15000, 'one_time'),
        'B': (0.015, 1.0, date(2028, 3, 1), 45, 'mostly', 'M', 2500, 'monthly'),
        'C': (0.030, 2.5, date(2028, 4, 1), 30, 'mostly', 'M', 40000, 'one_time'),
        'D': (0.025, 2.0, date(2028, 5, 1), 30, 'stretch', 'L', 60000, 'one_time'),
        'E': (0.040, 4.0, date(2028, 6, 1), 60, 'new', 'XL', 8000, 'monthly'),
        'F': (0.010, 0.8, date(2028, 2, 1), 7, 'fully', 'XS', 0, 'one_time'),
        'G': (0.035, 3.0, date(2028, 9, 1), 30, 'mostly', 'L', 75000, 'one_time'),
        'I': (0.010, 0.9, date(2028, 1, 15), 14, 'fully', 'XXS', 0, 'one_time'),
    }
    # Printed expected sales (and realized fraction) per project.
    PRINTED = {'A': (1_396_479, 0.8566), 'I': (818_893, 0.9413), 'F': (786_803, 0.9044),
               'C': (1_205_694, 0.7090), 'B': (857_699, 0.7732), 'D': (750_480, 0.6270),
               'G': (526_848, 0.2910), 'E': (416_350, 0.5014)}
    PRINTED_MONTHLY_COST = {'B': 25_082, 'E': 56_131}

    def est(self, key):
        pct, z, launch, ramp, cap, eff, exp, et = self.OPPS[key]
        return impact.estimate(target_from=1.0, target_to=1.0 + pct, s0_annual=self.S0, launch=launch,
                               ramp_days=ramp, capability=cap, effort=eff, direct_expense=exp,
                               expense_type=et, margin_factor=self.MARGIN,
                               plausibility_factor=impact.diminishing_factor(z), today=self.TODAY)

    def test_expected_sales_and_realized_fraction_as_printed(self):
        for key, (sales, rf) in self.PRINTED.items():
            e = self.est(key)
            self.assertEqual(round(e['expected_realized']), sales, key)
            self.assertEqual(round(e['realized_fraction'], 4), rf, key)

    def test_2028_monthly_costs_as_printed(self):
        for key, cost in self.PRINTED_MONTHLY_COST.items():
            self.assertEqual(round(self.est(key)['expense_in_year']), cost, key)
