"""B-01 (KRANG-KIBOKO-REDTEAM-01; KRANG-DR 2026-12-28-15): a company with no data
connected sees a plain "No data connected yet" state on the analytics pages,
Insights and the mobile Storyboard, never generated figures under its name.
Companies with real data (seeded/uploaded DailyActual here) are unchanged."""
import json
import re
from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from app.models import DailyActual
from business_unit.models import BusinessUnit, Company, CompanyMembership, Organization

NO_DATA = 'No data connected yet'
DASHBOARDS = ('/app/analytics/grow-sales/', '/app/analytics/attract-traffic/',
              '/app/analytics/engage-customers/', '/app/analytics/expand-purchases/')
IPHONE = ('Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 '
          '(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1')
TOOLBAR = '<div class="ps-toolbar">'
CHARTS = re.compile(r'var ANALYTICS_CHARTS\s*=\s*(.*?);\s*(?:\n|</script>)')


def _company(name):
    admin = User.objects.create_user(f'{name}-admin', f'admin@{name}.test', 'pw-admin-12345')
    org = Organization.objects.create(name=name, slug=name, org_admin=admin, plan_status='active')
    co = Company.objects.create(organization=org, name=name.title(), slug=name)
    CompanyMembership.objects.create(company=co, user=admin, role='admin')
    admin.profile.roles = ['executive']
    admin.profile.save()
    bu = BusinessUnit.objects.create(name='Web', company=co)
    return admin, co, bu


class NoDataConnectedTests(TestCase):
    def setUp(self):
        self.admin, self.co, self.bu = _company('nodata')
        self.client.force_login(self.admin)

    def test_dashboards_show_no_data_state_and_no_figures(self):
        for url in DASHBOARDS:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, url)
            body = resp.content.decode()
            self.assertIn(NO_DATA, body, url)
            charts = CHARTS.search(body)
            self.assertIsNotNone(charts, url)
            self.assertEqual(json.loads(charts.group(1)), {}, url)   # nothing generated reaches the page
            self.assertNotIn('<div class="lever-panel">', body, url)

    def test_storyboard_shows_no_data_state(self):
        resp = self.client.get('/app/analytics/performance-story/')
        body = resp.content.decode()
        self.assertIn(NO_DATA, body)
        self.assertNotIn(TOOLBAR, body)

    def test_insights_shows_no_data_state_and_no_wins_or_losses(self):
        resp = self.client.get('/app/insights/')
        self.assertIn(NO_DATA, resp.content.decode())
        self.assertEqual(resp.context['wins'], [])
        self.assertEqual(resp.context['losses'], [])

    def test_mobile_storyboard_shows_no_data_state(self):
        resp = self.client.get('/m/story/', HTTP_USER_AGENT=IPHONE)
        body = resp.content.decode()
        self.assertIn(NO_DATA, body)
        self.assertNotIn('m-story-hero', body)


class RealDataUnchangedTests(TestCase):
    """A company with seeded/uploaded actuals (as the demo company has) keeps its dashboards."""

    def setUp(self):
        self.admin, self.co, self.bu = _company('withdata')
        today = timezone.localdate()
        DailyActual.objects.bulk_create([
            DailyActual(vertical=self.bu, date=today - timedelta(days=i),
                        revenue=1000 + i, visits=500, orders=10)
            for i in range(1, 800)])
        self.client.force_login(self.admin)

    def test_dashboards_render_figures(self):
        for url in DASHBOARDS:
            body = self.client.get(url).content.decode()
            self.assertNotIn(NO_DATA, body, url)
            self.assertNotEqual(json.loads(CHARTS.search(body).group(1)), {}, url)

    def test_storyboards_render(self):
        self.assertIn(TOOLBAR, self.client.get('/app/analytics/performance-story/').content.decode())
        self.assertIn('m-story-hero', self.client.get('/m/story/', HTTP_USER_AGENT=IPHONE).content.decode())
