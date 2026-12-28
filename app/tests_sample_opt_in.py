"""B-01 follow-up (KRANG-HIP-B01-REVIEW-2026-12-28): a connected company whose chosen
period has no rows sees zeros, never generated figures, and the analytics builders
generate sample data only when a caller explicitly asks for demo data."""
import json
import re
from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from app import analytics_data as ad, performance_story as ps
from app.models import DailyActual
from business_unit.models import BusinessUnit, Company, CompanyMembership, Organization

EMPTY_PERIOD = '?period=CUSTOM&custom_start=2019-01-01&custom_end=2019-01-31'
DASHBOARDS = ('/app/analytics/grow-sales/', '/app/analytics/attract-traffic/',
              '/app/analytics/engage-customers/', '/app/analytics/expand-purchases/')
ZERO_SALES = ('$0', '$0.00', '$0.0', '0')
VAR = re.compile(r'var (ANALYTICS_CHARTS|ANALYTICS_SCATTER)\s*=\s*(.*?);\s*(?:\n|</script>)')


def _numbers(value):
    """Every number inside a chart payload (labels and text skipped)."""
    if isinstance(value, bool):
        return []
    if isinstance(value, (int, float)):
        return [value]
    if isinstance(value, dict):
        return [n for v in value.values() for n in _numbers(v)]
    if isinstance(value, list):
        return [n for v in value for n in _numbers(v)]
    return []


class EmptyPeriodOnConnectedCompanyTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user('ep-admin', 'admin@ep.test', 'pw-admin-12345')
        org = Organization.objects.create(name='ep', slug='ep', org_admin=self.admin, plan_status='active')
        co = Company.objects.create(organization=org, name='Ep', slug='ep')
        CompanyMembership.objects.create(company=co, user=self.admin, role='admin')
        bu = BusinessUnit.objects.create(name='Web', company=co)
        today = timezone.localdate()
        DailyActual.objects.bulk_create([          # 59 days, $59,000 in all, none in 2019
            DailyActual(vertical=bu, date=today - timedelta(days=i), revenue=1000, visits=500, orders=10)
            for i in range(1, 60)])
        self.client.force_login(self.admin)

    def test_dashboards_show_zeros_not_generated_figures(self):
        for url in DASHBOARDS:
            body = self.client.get(url + EMPTY_PERIOD).content.decode()
            self.assertNotIn('No data connected yet', body, url)      # connected: not the no-data state
            found = dict(VAR.findall(body))
            charts = json.loads(found['ANALYTICS_CHARTS'])
            self.assertTrue(charts, url)
            self.assertEqual([n for n in _numbers({k: {s: c.get(s) for s in ('s1', 's2')} for k, c in charts.items()}) if n],
                             [], url)
            if url.endswith('engage-customers/'):
                scatter = json.loads(found['ANALYTICS_SCATTER'])
                self.assertEqual([p for w in scatter.values() for ch in w['charts'] for p in ch['points']], [], url)

    def test_attract_split_deltas_are_zero(self):
        cards = self.client.get('/app/analytics/attract-traffic/' + EMPTY_PERIOD).context['cards']
        for cid in ('dev_desktop', 'dev_mobile', 'ch_direct', 'ch_paid'):
            self.assertEqual(cards[cid]['delta'], 0, cid)

    def test_storyboard_shows_zero_sales(self):
        resp = self.client.get('/app/analytics/performance-story/' + EMPTY_PERIOD)
        self.assertIn(resp.context['tail']['value'], ZERO_SALES)


class SampleDataIsOptInTests(TestCase):
    def test_build_metrics_generates_only_on_request(self):
        self.assertEqual(ad.build_metrics('THISMONTH', 'LSTMONTH')['primary']['sales'], 0)
        self.assertGreater(ad.build_metrics('THISMONTH', 'LSTMONTH', demo=True)['primary']['sales'], 0)

    def test_storyboard_generates_only_on_request(self):
        plain = ps.build_performance_story('THISMONTH', 'LSTMONTH')['tail']['value']
        demo = ps.build_performance_story('THISMONTH', 'LSTMONTH', demo=True)['tail']['value']
        self.assertNotEqual(plain, demo)
        self.assertIn(plain, ZERO_SALES)
