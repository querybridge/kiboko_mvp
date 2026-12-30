"""The OliviaTaylor demo company follows its canon config (app/demo/oliviataylor.json;
Hub HIPPO-OLIVIATAYLOR-DEMO-PLAN-2026-12-30-UTC): canon totals to the cent, projects on
their dated schedule, the same state whether seeded at once or refreshed daily, nothing
after the horizon, and no write to a production database outside the release step."""
import os
import tempfile
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.models import Sum
from django.test import TestCase, override_settings

from app import demo_canon
from app.models import DailyActual
from business_unit.models import Company
from strategy.models import Project

CFG = demo_canon.load()


def seed(day, **kw):
    call_command('seed_oliviataylor', as_of=day, stdout=StringIO(), **kw)
    return Company.objects.get(slug='oliviataylor')


def rows():
    return list(DailyActual.objects.filter(vertical__company__slug='oliviataylor').order_by('date')
                .values_list('date', 'revenue', 'orders', 'units', 'visits', 'carts', 'visitors'))


def states():
    return list(Project.objects.filter(vertical__company__slug='oliviataylor').order_by('name')
                .values_list('name', 'status', 'owner__username', 'normalized_score', 'value'))


class GuardTests(TestCase):
    def setUp(self):
        from business_unit.models import Department
        for name in ('Marketing', 'Analytics'):      # production has both shared rows
            Department.objects.get_or_create(name=name)

    def test_production_database_refused_without_the_release_token(self):
        with mock.patch.object(demo_canon, 'is_production_database', return_value=True):
            with self.assertRaises(CommandError):
                seed('2026-12-30')
        self.assertFalse(Company.objects.filter(slug='oliviataylor').exists())

    def test_release_token_works_once(self):
        with tempfile.TemporaryDirectory() as d, override_settings(BASE_DIR=d), \
                mock.patch.object(demo_canon, 'is_production_database', return_value=True):
            with open(os.path.join(d, 'RELEASE_SEED_TOKEN'), 'w') as f:
                f.write('tok-123\n')
            with self.assertRaises(CommandError):
                seed('2026-12-30', production_release='wrong')
            self.assertFalse(Company.objects.filter(slug='oliviataylor').exists())
            seed('2026-12-30', production_release='tok-123')
            self.assertFalse(os.path.exists(os.path.join(d, 'RELEASE_SEED_TOKEN')))
            with self.assertRaises(CommandError):
                seed('2026-12-30', production_release='tok-123')


class StateTests(TestCase):
    def test_today_dec_30_2026(self):
        co = seed('2026-12-30')
        self.assertTrue(co.sample_data)
        self.assertFalse(co.show_sample_banner)
        self.assertEqual(demo_canon.check(co, CFG, date(2026, 12, 30)), [])
        self.assertEqual(DailyActual.objects.filter(vertical__company=co).order_by('-date').first().date,
                         date(2026, 12, 29))
        self.assertEqual(sorted(n for n, *_ in states()),
                         ["CAC cap step 1: $45 to $47.50, skincare and gift sets",
                          "CAC cap step 2: $47.50 to $50, skincare and gift sets",
                          "Collector's box pilot, half of purse shoppers"])
        from django.contrib.auth.models import User
        users = User.objects.filter(company_memberships__company=co)
        self.assertEqual(sorted(u.username for u in users), ['jeff', 'laura', 'michael', 'yasmine'])
        self.assertFalse(any(u.has_usable_password() for u in users))

    def test_fy2026_is_canon_to_the_cent(self):
        co = seed('2027-01-01')
        agg = DailyActual.objects.filter(vertical__company=co, date__year=2026).aggregate(r=Sum('revenue'), o=Sum('orders'))
        self.assertEqual(Decimal(agg['r']).quantize(Decimal('0.01')), Decimal('87000000.00'))
        self.assertEqual(agg['o'], 696000)

    def test_q1_close_and_nathan(self):
        co = seed('2027-04-06')
        self.assertEqual(demo_canon.check(co, CFG, date(2027, 4, 6)), [])
        q1 = DailyActual.objects.filter(vertical__company=co, date__gte=date(2027, 1, 1),
                                        date__lte=date(2027, 3, 31)).aggregate(r=Sum('revenue'))['r']
        self.assertEqual(Decimal(q1).quantize(Decimal('0.01')), Decimal('17777600.00'))                         # CONT:358 flash
        box = Project.objects.get(vertical__company=co, name="Collector's box with every purse")
        self.assertEqual((box.status, box.owner.username), ('Executive Approval', 'nathan'))   # S2:134

    def test_nothing_after_the_horizon(self):
        co = seed('2027-07-05')
        self.assertEqual(DailyActual.objects.filter(vertical__company=co).order_by('-date').first().date,
                         date(2027, 6, 30))
        q2 = DailyActual.objects.filter(vertical__company=co, date__gte=date(2027, 4, 1)).aggregate(
            r=Sum('revenue'), o=Sum('orders'))
        self.assertEqual((Decimal(q2['r']).quantize(Decimal('0.01')), q2['o']), (Decimal('20460000.00'), 168960))   # LED:135; S2:73

    def test_tests_and_pilots_carry_no_value(self):
        co = seed('2027-03-31')
        for p in CFG['projects']:
            if p['analyst_value'] == 0:
                self.assertEqual(Project.objects.get(vertical__company=co, name=p['name']).value, 0, p['name'])


class CadenceTests(TestCase):
    def test_daily_refresh_matches_a_one_shot_seed(self):
        seed('2027-01-05')
        for i in range(7):
            call_command('refresh_demo', company='oliviataylor', config=os.path.join(demo_canon.CONFIG_DIR, 'oliviataylor.json'),
                         as_of=(date(2027, 1, 6) + timedelta(days=i)).isoformat(), stdout=StringIO())
        daily, daily_states = rows(), states()
        Company.objects.filter(slug='oliviataylor').delete()
        seed('2027-01-12')
        self.assertEqual(rows(), daily)
        self.assertEqual(states(), daily_states)


class RankingDayTests(TestCase):
    """The five reference cards on the Ep 10 ranking date, Feb 9, 2027 (KD:66), as the
    shipping build scores them against the backlog that exists that day. KD:66 recorded
    82, 75, 62, 20, 54 with the pre-fix code against the Q1-close backlog; under option B
    (a negative result is multiplied by effort) the data case falls to 35 and becomes
    the backlog minimum, so R3 is no longer at the floor. Source: Hippo's runs, Dec 30 UTC."""

    def test_feb_9_2027_reference_scores(self):
        co = seed('2027-02-09')
        got = {p.name: round(float(p.normalized_score) * 10)
               for p in Project.objects.filter(vertical__company=co)}
        self.assertEqual(
            [got["Collector's box with every purse"], got['Complete the Look on handbag pages, no discount'],
             got['The Society: membership for repeat customers'], got['R3 paid social, national rollout'],
             got['Connect orders, returns and customers']],
            [88, 82, 72, 32, 35])

    def test_blocked_score_is_frozen_on_its_scheduled_day(self):
        # On its scheduled day the move to Blocked waits until after that day's rescoring,
        # so the frozen score is the one on that day (not the day before).
        co = seed('2027-02-08')
        bu = co.verticals.get()
        projs, moves = demo_canon.apply_state(co, bu, CFG, date(2027, 2, 9))
        r3 = projs['r3_national']
        self.assertIn((r3.pk, 'Blocked'), moves)
        self.assertEqual(Project.objects.get(pk=r3.pk).status, 'Scored')
        call_command('refresh_demo', company='oliviataylor', config=os.path.join(demo_canon.CONFIG_DIR, 'oliviataylor.json'),
                     as_of='2027-02-09', stdout=StringIO())
        r3.refresh_from_db()
        self.assertEqual((r3.status, round(float(r3.normalized_score) * 10)), ('Blocked', 32))
