"""Pins the scoring math the Kiboko Method documentation quotes (Hub:
03 - Kiboko/Project Scoring/Kiboko-Method-and-Scoring-Specification.md), so a
change to any formula shows up here before it reaches the book."""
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
        # Launch Feb 15, 2028 with a 14-day ramp: N = 321 days to year end.
        rf = impact.realized_fraction(date(2028, 2, 15), 14, today=date(2028, 1, 1))
        self.assertAlmostEqual(rf, ((14 - 1) / 2 + (321 - 14)) / 365, places=10)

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
        self.assertAlmostEqual(this_year, 1000 * 184 / (365 / 12), places=6)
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
