"""Realized Performance verdict: it worked only if the project drove the gain AND
moved its lever by at least half of what it planned."""
from django.test import SimpleTestCase

from project.services import impact

BEFORE = {'visitors': 1000, 'visits': 1500, 'carts': 150, 'orders': 50, 'units': 100, 'sales': 10000}
# Only cart completion moves (+10%): more orders, same units per order and unit price.
AFTER = dict(BEFORE, orders=55, units=110, sales=11000)


class RealizedVerdictTests(SimpleTestCase):
    def verdict(self, planned):
        return impact.realized_performance(BEFORE, AFTER, 'cart_completion', planned_pct=planned)

    def test_delivered_as_planned_is_meaningful(self):
        r = self.verdict(0.10)
        self.assertEqual(r['verdict'], 'meaningful')
        self.assertAlmostEqual(r['attainment'], 1.0, places=3)

    def test_drove_the_gain_but_far_below_plan_fell_short(self):
        r = self.verdict(0.50)                      # planned +50%, got +10%
        self.assertEqual(r['verdict'], 'short')
        self.assertAlmostEqual(r['attainment'], 0.2, places=3)

    def test_without_a_plan_the_attribution_verdict_stands(self):
        r = self.verdict(None)
        self.assertEqual(r['verdict'], 'meaningful')
        self.assertIsNone(r['attainment'])


class VerdictWordingTests(SimpleTestCase):
    """The verdict text describes drivers (LMDI is descriptive) and never claims
    the project caused or 'worked' (HIP-DR-010)."""

    def test_positive_verdict_is_descriptive_with_the_share(self):
        from app.integrations.ga4_dashboard import verdict_sentence
        r = impact.realized_performance(BEFORE, AFTER, 'cart_completion', planned_pct=0.10)
        text = verdict_sentence(r['verdict'], r['share'])
        self.assertIn(f"accounted for {round(r['share'] * 100)}% of the observed change", text)
        self.assertIn('does not establish that the project caused', text)

    def test_no_verdict_claims_causation(self):
        from app.integrations.ga4_dashboard import verdict_sentence
        for verdict in ('meaningful', 'short', 'not_mainly', 'offset', 'mixed'):
            text = verdict_sentence(verdict, 0.6).lower()
            for phrase in ('it worked', 'drove the gain', 'not this project'):
                self.assertNotIn(phrase, text, verdict)

    def test_verdict_logic_is_unchanged(self):
        self.assertEqual(impact.realized_performance(BEFORE, AFTER, 'cart_completion', planned_pct=0.10)['verdict'],
                         'meaningful')
