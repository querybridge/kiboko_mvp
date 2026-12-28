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


class NoNoiseOnRealDataTests(TestCase):
    """B1 to B4: with steady daily actuals every line, comparison line and trailing-week
    readout is steady too (real or a dash, never noise), and the category changeplot
    has no points without Premium data."""

    def setUp(self):
        self.admin = User.objects.create_user('st-admin', 'admin@st.test', 'pw-admin-12345')
        org = Organization.objects.create(name='st', slug='st', org_admin=self.admin, plan_status='active')
        co = Company.objects.create(organization=org, name='St', slug='st')
        CompanyMembership.objects.create(company=co, user=self.admin, role='admin')
        bu = BusinessUnit.objects.create(name='Web', company=co)
        today = timezone.localdate()
        DailyActual.objects.bulk_create([
            DailyActual(vertical=bu, date=today - timedelta(days=i), revenue=1000, visits=500, orders=10)
            for i in range(1, 800)])
        self.client.force_login(self.admin)

    def _payload(self, url):
        body = self.client.get(url + '?period=LASTMONTH').content.decode()
        found = dict(VAR.findall(body))
        return json.loads(found['ANALYTICS_CHARTS']), json.loads(found.get('ANALYTICS_SCATTER', '{}'))

    def test_lines_and_comparison_lines_are_steady(self):
        for url in ('/app/analytics/attract-traffic/', '/app/analytics/engage-customers/',
                    '/app/analytics/expand-purchases/'):
            charts, _ = self._payload(url)
            for cid, c in charts.items():
                for key in ('s1', 's2'):
                    values = c.get(key) or []
                    self.assertLessEqual(len(set(values)), 1, f'{url} {cid} {key}: {values[:6]}')

    def test_history_cards_are_real_or_a_dash(self):
        resp = self.client.get('/app/analytics/engage-customers/?period=LASTMONTH')
        for cid, card in resp.context['history'].items():
            values = [v for _, v in card['weeks']]
            self.assertTrue(len(set(values)) == 1, f'{cid}: {values}')

    def test_history_cards_without_engagement_data_show_a_dash(self):
        m = ad.build_engage_customer('LASTMONTH', 'LSTMONTH', live=True)
        for cid, card in m['history'].items():
            self.assertEqual({v for _, v in card['weeks']}, {'\u2014'}, cid)
            self.assertEqual(card['delta'], 0, cid)

    def test_category_changeplot_has_no_points_without_premium(self):
        _, scatter = self._payload('/app/analytics/expand-purchases/')
        points = [p for ch in scatter['category_changeplot']['charts'] for p in ch['points']]
        self.assertEqual(points, [])

    def test_demo_keeps_sample_data(self):
        m = ad.build_engage_customer('THISMONTH', 'LSTMONTH', demo=True)
        self.assertTrue(any(w['charts'][0]['points'] for w in m['scatter'].values()))


class FunnelViewsNotFromMultipliersTests(TestCase):
    """B8: with real orders but no engagement data, cart, checkout and billing views
    are not orders x a fixed multiplier; they read zero unless demo data is asked for."""

    def test_views_are_zero_without_engagement_data(self):
        row = {'visits': 500.0, 'visitors': 400.0, 'carts': 25.0, 'orders': 10.0, 'units': 15.0, 'sales': 1000.0}
        rows = ([dict(row) for _ in range(30)], [dict(row) for _ in range(30)], ['%02d' % i for i in range(30)])
        m = ad.build_engage_customer('LASTMONTH', 'LSTMONTH', rows=rows, live=True)
        for cid in ('cart_views', 'checkout_views', 'billing_shipping_views'):
            self.assertEqual(set(m['charts'][cid]['s1']), {0.0}, cid)


class NoFixedDeviceChannelMixTests(TestCase):
    """B9: uploaded actuals carry no device or channel, so the split cards and the
    changeplots read as unavailable, never a fixed percentage of the company's total."""

    def setUp(self):
        self.admin = User.objects.create_user('mx-admin', 'admin@mx.test', 'pw-admin-12345')
        org = Organization.objects.create(name='mx', slug='mx', org_admin=self.admin, plan_status='active')
        co = Company.objects.create(organization=org, name='Mx', slug='mx')
        CompanyMembership.objects.create(company=co, user=self.admin, role='admin')
        bu = BusinessUnit.objects.create(name='Web', company=co)
        today = timezone.localdate()
        DailyActual.objects.bulk_create([
            DailyActual(vertical=bu, date=today - timedelta(days=i), revenue=1000, visits=500, orders=10)
            for i in range(1, 800)])
        self.client.force_login(self.admin)

    def test_attract_split_cards_are_zero(self):
        cards = self.client.get('/app/analytics/attract-traffic/?period=LASTMONTH').context['cards']
        for cid in ('dev_desktop', 'dev_mobile', 'ch_direct', 'ch_organic'):
            self.assertIn(cards[cid]['kpi'], ('0', '0.00', '\u2014'), cid)   # zero, or "not uploaded" (option b)

    def test_engage_changeplots_have_no_points(self):
        scatter = self.client.get('/app/analytics/engage-customers/?period=LASTMONTH').context['scatter']
        self.assertEqual([p for w in scatter.values() for ch in w['charts'] for p in ch['points']], [])
