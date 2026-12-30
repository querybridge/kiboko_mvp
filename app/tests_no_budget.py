"""A period with no budget shows "No budget set" and no gap; a partly budgeted period
says how many months are set (KRANG 2026-12-30, pilot-ready backlog)."""
from datetime import date
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase

from app.models import DailyActual, MonthlyGoal
from business_unit.models import BusinessUnit, Company, CompanyMembership, Organization

IPHONE = ('Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 '
          '(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1')
TODAY = date(2027, 2, 15)


class NoBudgetTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user('nb-admin', 'a@nb.test', 'pw-admin-12345')
        org = Organization.objects.create(name='nb', slug='nb', org_admin=self.admin, plan_status='active')
        self.co = Company.objects.create(organization=org, name='Nb', slug='nb')
        CompanyMembership.objects.create(company=self.co, user=self.admin, role='admin')
        self.bu = BusinessUnit.objects.create(name='Web', company=self.co)
        DailyActual.objects.bulk_create([DailyActual(vertical=self.bu, date=date(2027, 2, d), revenue=Decimal('1000'))
                                         for d in range(1, 15)])

    def summaries(self):
        from app.views import _build_chart_data
        with mock.patch('app.views.timezone.localdate', return_value=TODAY):
            d = _build_chart_data(2027, company_id=self.co.id)
        return {k: d[k]['summary'] for k in ('mtd', 'qtd', 'ytd', 'nmo', 'nq')}

    def goal(self, month, amount='30000'):
        MonthlyGoal.objects.create(vertical=self.bu, month=date(2027, month, 1), budget=Decimal(amount))

    def test_no_budget(self):
        s = self.summaries()
        self.assertEqual({v['budget_state'] for v in s.values()}, {'none'})

    def test_partial_and_full(self):
        self.goal(2)
        s = self.summaries()
        self.assertEqual(s['mtd']['budget_state'], 'full')
        self.assertEqual((s['qtd']['budget_state'], s['qtd']['budget_months_set'], s['qtd']['budget_months_total']),
                         ('partial', 1, 3))
        for m in (1, 3):
            self.goal(m)
        self.assertEqual(self.summaries()['qtd']['budget_state'], 'full')

    def test_dashboard_offers_the_goals_link_to_those_who_can_set_budgets(self):
        self.client.force_login(self.admin)
        with mock.patch('app.views.timezone.localdate', return_value=TODAY):
            resp = self.client.get('/app/')
        self.assertTrue(resp.context['can_set_budgets'])
        self.assertIn('No budget set', resp.content.decode())
        viewer = User.objects.create_user('nb-viewer', 'v@nb.test', 'pw-viewer-12345')
        CompanyMembership.objects.create(company=self.co, user=viewer, role='member')
        self.client.force_login(viewer)
        with mock.patch('app.views.timezone.localdate', return_value=TODAY):
            self.assertFalse(self.client.get('/app/').context['can_set_budgets'])

    def test_mobile_landing_says_so(self):
        self.client.force_login(self.admin)
        with mock.patch('django.utils.timezone.localdate', return_value=TODAY):
            body = self.client.get('/m/forecast/?p=month', HTTP_USER_AGENT=IPHONE, follow=True).content.decode()
        self.assertIn("No budget is set for this period", body)
        self.goal(2)
        with mock.patch('django.utils.timezone.localdate', return_value=TODAY):
            body = self.client.get('/m/forecast/?p=quarter', HTTP_USER_AGENT=IPHONE, follow=True).content.decode()
        self.assertIn('A budget is set for 1 of 3 months', body)
