"""M-03 (Krang red team, Dec 27): in planning season a next-year project realized
nothing this year, so raw priority was (0 - cost) / effort and the bigger effort
scored higher. Interim rule (option B, KRANG 2026-12-29): a next-year go-live is
scored over its go-live year, and a negative result is multiplied by effort."""
from datetime import date

from django.test import SimpleTestCase

from project.services import impact

TODAY = date(2026, 12, 1)
LAUNCH = date(2027, 1, 15)


def raw(pct, effort, cost, launch=LAUNCH, today=TODAY):
    return impact.estimate(target_from=1.0, target_to=1.0 + pct, s0_annual=20_000_000, launch=launch,
                           ramp_days=30, effort=effort, direct_expense=cost, today=today)


class PlanningSeasonTests(SimpleTestCase):
    def test_next_year_go_live_is_scored_over_its_own_year(self):
        e = raw(0.10, 'XXS', 60_000)
        self.assertGreater(e['realized_fraction'], 0.85)
        self.assertEqual(e['realized_fraction'],
                         impact.realized_fraction(LAUNCH, 30, today=date(2027, 1, 1)))

    def test_red_team_cases_rank_the_big_win_first(self):
        big_win = raw(0.10, 'XXS', 60_000)['kiboko_raw']        # +10%, XXS, $60K
        tiny_win = raw(0.001, 'XXL', 60_000)['kiboko_raw']      # +0.1%, XXL, $60K
        free_tiny = raw(0.001, 'XXL', 0)['kiboko_raw']          # +0.1%, XXL, $0
        self.assertGreater(big_win, 0)
        backlog = [big_win, tiny_win, free_tiny]
        self.assertEqual(impact.algo_score_0_10(big_win, backlog), 10.0)
        self.assertLess(impact.algo_score_0_10(tiny_win, backlog), impact.algo_score_0_10(free_tiny, backlog))

    def test_a_negative_result_ranks_lower_with_more_effort(self):
        small = raw(0.0001, 'XXS', 60_000)['kiboko_raw']
        large = raw(0.0001, 'XXL', 60_000)['kiboko_raw']
        self.assertLess(small, 0)
        self.assertLess(large, small)

    def test_this_year_go_live_is_unchanged(self):
        launch = date(2026, 12, 10)
        e = raw(0.10, 'M', 0, launch=launch)
        self.assertEqual(e['realized_fraction'],
                         impact.realized_fraction(launch, 30, today=TODAY, year_end=date(2026, 12, 31)))
