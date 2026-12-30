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
        for verdict in ('meaningful', 'short', 'not_mainly', 'offset', 'partial', 'no_gain', 'mixed'):
            text = verdict_sentence(verdict, 0.6).lower()
            for phrase in ('it worked', 'drove the gain', 'not this project'):
                self.assertNotIn(phrase, text, verdict)

    def test_verdict_logic_is_unchanged(self):
        self.assertEqual(impact.realized_performance(BEFORE, AFTER, 'cart_completion', planned_pct=0.10)['verdict'],
                         'meaningful')


class MixedSplitTests(SimpleTestCase):
    """The cases that fell through to 'mixed' are named (Sherman: a result should read
    as a statement). Thresholds (15%, 40%) and the four named verdicts are unchanged."""
    c = staticmethod(impact.classify_realized)

    def test_gain_with_driver_between_15_and_40_percent_is_partial(self):
        self.assertEqual(self.c(128777, 0.353, 0.034, 0.69), 'partial')      # project 37's shape

    def test_share_boundaries(self):
        self.assertEqual(self.c(1000, 0.15, 0.05), 'partial')                 # exactly 15%
        self.assertEqual(self.c(1000, 0.40, 0.05), 'partial')                 # exactly 40%
        self.assertEqual(self.c(1000, 0.1499, 0.05), 'not_mainly')
        self.assertEqual(self.c(1000, 0.4001, 0.05), 'meaningful')
        self.assertEqual(self.c(1000, 0.4001, 0.05, 0.2), 'short')

    def test_no_gain_and_no_lever_improvement(self):
        self.assertEqual(self.c(-500, 0.2, -0.03), 'no_gain')
        self.assertEqual(self.c(0, 0.0, 0.0), 'no_gain')                      # flat sales, flat lever
        self.assertEqual(self.c(-500, -0.1, 0.0), 'no_gain')                  # lever exactly flat

    def test_lever_exactly_flat_on_a_gain_is_not_mainly(self):
        self.assertEqual(self.c(1000, 0.0, 0.0), 'not_mainly')

    def test_every_sign_combination_gets_a_named_verdict(self):
        # LMDI: a lever's contribution, so its share of a gain, has the sign of its move.
        for delta in (-1000, 0, 1000):
            for lever in (-0.05, 0.0, 0.05):
                for size in (0.0, 0.10, 0.15, 0.30, 0.40, 0.60):
                    share = size if lever > 0 else (0.0 if lever == 0 else -size)
                    self.assertNotEqual(self.c(delta, share, lever), 'mixed', (delta, lever, share))

    def test_new_sentences(self):
        from app.integrations.ga4_dashboard import verdict_sentence
        self.assertIn('The result is mixed: this project\'s targeted driver accounted for 35% of the '
                      'observed change, and other drivers the rest.', verdict_sentence('partial', 0.353))
        self.assertEqual(verdict_sentence('no_gain', 0.0),
                         'Sales did not grow, and the targeted driver did not improve.')

    def test_no_verdict_renders_the_question_icon(self):
        from pathlib import Path
        from django.conf import settings
        src = (Path(settings.BASE_DIR) / 'project/templates/project/detail.html').read_text()
        block = src[src.index('{% if realized.ok %}'):src.index('{% if r.proj %}')]
        self.assertNotIn('fa-question', block)
        for verdict in ('partial', 'no_gain'):
            self.assertIn(f"r.verdict == '{verdict}'", block)
