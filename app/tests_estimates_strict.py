"""Option (b) for the uploaded-actuals estimates (KRANG-DR 2026-12-28-22; Sherman: "Yes to
all"): a company whose data comes from uploads sees "—" for what was not uploaded and no
figures derived from fixed ratios; a company named in KIBOKO_SAMPLE_DATA_COMPANY_IDS keeps
its estimates under a "Sample data" banner; a connected company's real zeros stay zeros;
new and returning visitors are measured, never offset from the visitor change."""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone

from app import analytics_data as ad
from app.integrations import ga4_dashboard
from app.models import DailyActual
from business_unit.models import BusinessUnit, Company, CompanyMembership, Organization

DASH = '—'
SAMPLE = 'Sample data'
IPHONE = ('Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 '
          '(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1')
PAGES = ('/app/analytics/grow-sales/', '/app/analytics/attract-traffic/',
         '/app/analytics/engage-customers/', '/app/analytics/expand-purchases/',
         '/app/analytics/performance-story/', '/app/insights/')


def _company(name, full=False):
    admin = User.objects.create_user(f'{name}-admin', f'admin@{name}.test', 'pw-admin-12345')
    org = Organization.objects.create(name=name, slug=name, org_admin=admin, plan_status='active')
    co = Company.objects.create(organization=org, name=name.title(), slug=name)
    CompanyMembership.objects.create(company=co, user=admin, role='admin')
    bu = BusinessUnit.objects.create(name='Web', company=co)
    today = timezone.localdate()
    extra = dict(visits=500, orders=10, visitors=400, carts=30, units=15) if full else {}
    DailyActual.objects.bulk_create([
        DailyActual(vertical=bu, date=today - timedelta(days=i), revenue=Decimal('1000.00') + i, **extra)
        for i in range(1, 500)])
    return admin, co, bu


class RevenueOnlyUploadTests(TestCase):
    """What Upload Actuals stores today: date and revenue only."""

    def setUp(self):
        self.admin, self.co, self.bu = _company('rev')
        self.client.force_login(self.admin)

    def test_sales_shows_and_unuploaded_cards_show_a_dash(self):
        cards = self.client.get('/app/analytics/grow-sales/?period=LASTMONTH').context['cards']
        self.assertNotEqual(cards['grow_sales']['kpi'], DASH)
        for cid in ('attract', 'engage', 'expand', 'attract_visitors', 'engage_cart_creation',
                    'engage_cart_completion', 'expand_units_per_order', 'expand_avg_unit_price'):
            self.assertEqual(cards[cid]['kpi'], DASH, cid)

    def test_the_page_says_what_was_not_uploaded(self):
        body = self.client.get('/app/analytics/grow-sales/?period=LASTMONTH').content.decode()
        self.assertIn('<strong>Not in the uploaded data:</strong>', body)
        self.assertIn('visits', body)

    def test_engagement_cards_show_a_dash(self):
        hist = self.client.get('/app/analytics/engage-customers/?period=LASTMONTH').context['history']
        for cid, card in hist.items():
            self.assertEqual(card['kpi'], DASH, cid)

    def test_storyboard_rows_show_a_dash_but_sales_shows(self):
        ctx = self.client.get('/app/analytics/performance-story/?period=LASTMONTH').context
        self.assertNotEqual(ctx['tail']['value'], DASH)
        rows = [r for s in ctx['sections'] for r in s['rows']]
        self.assertTrue(rows)
        self.assertEqual({r['value'] for r in rows}, {DASH})

    def test_no_sample_banner(self):
        for url in PAGES:
            self.assertNotIn(SAMPLE, self.client.get(url).content.decode(), url)


class SeededFullDataNotSampleTests(TestCase):
    """Visits, orders, visitors, carts and units present, company not on the sample list:
    the core cards are real; nothing derived from fixed ratios (engagement, new share)."""

    def setUp(self):
        self.admin, self.co, self.bu = _company('full', full=True)
        self.client.force_login(self.admin)

    def test_core_cards_are_real(self):
        cards = self.client.get('/app/analytics/grow-sales/?period=LASTMONTH').context['cards']
        for cid in ('attract', 'engage', 'expand', 'engage_cart_completion', 'expand_units_per_order'):
            self.assertNotEqual(cards[cid]['kpi'], DASH, cid)

    def test_engagement_and_new_visitors_are_not_estimated(self):
        resp = self.client.get('/app/analytics/engage-customers/?period=LASTMONTH')
        self.assertEqual({c['kpi'] for c in resp.context['history'].values()}, {DASH})
        cards = self.client.get('/app/analytics/attract-traffic/?period=LASTMONTH').context['cards']
        self.assertEqual(cards['invite']['kpi'], DASH)
        self.assertEqual(cards['returning']['kpi'], DASH)

    def test_estimator_baseline_does_not_estimate(self):
        DailyActual.objects.filter(vertical=self.bu).update(carts=None, units=None)
        req = mock.Mock(user=self.admin, session={}, GET={})
        with mock.patch.object(ga4_dashboard, 'baseline_status', return_value='dailyactual'):
            base = ga4_dashboard.baseline_daily_for_bu(req, self.bu, 30)
        self.assertTrue(base)
        self.assertEqual({r['carts'] for r in base.values()}, {0.0})
        self.assertEqual({r['units'] for r in base.values()}, {0.0})


class SampleCompanyTests(TestCase):
    def setUp(self):
        self.admin, self.co, self.bu = _company('demo', full=True)
        self.client.force_login(self.admin)

    def test_banner_on_every_page_and_estimates_kept(self):
        with override_settings(KIBOKO_SAMPLE_DATA_COMPANY_IDS=frozenset({self.co.id})):
            for url in PAGES + ('/app/',):
                self.assertIn(SAMPLE, self.client.get(url).content.decode(), url)
            self.assertIn(SAMPLE, self.client.get('/m/story/', HTTP_USER_AGENT=IPHONE).content.decode())
            resp = self.client.get('/app/analytics/engage-customers/?period=LASTMONTH')
            self.assertNotEqual({c['kpi'] for c in resp.context['history'].values()}, {DASH})
            self.assertNotIn('<strong>Not in the uploaded data:</strong>', resp.content.decode())


class ConnectedZerosStayZerosTests(TestCase):
    def test_no_dash_rule_for_a_connected_company(self):
        admin, co, bu = _company('conn')
        req = mock.Mock(user=admin, session={'scope_company': str(co.id)}, GET={})
        with mock.patch.object(ga4_dashboard, '_connected_scope', return_value=(object(), ['1'], None)):
            self.assertEqual(ga4_dashboard.not_uploaded(req, 'LASTMONTH', 'LSTMONTH'), set())
        with mock.patch.object(ga4_dashboard, '_premium_connection', return_value=(object(), ['1'])):
            self.assertEqual(ga4_dashboard.not_uploaded(req, 'LASTMONTH', 'LSTMONTH'), set())


class NewReturningMeasuredTests(TestCase):
    def test_deltas_and_lines_come_from_the_rows(self):
        def row(new, total):
            return {'visits': total * 1.3, 'visitors': total, 'new_visitors': new, 'carts': 10.0,
                    'orders': 3.0, 'units': 4.0, 'sales': 300.0}
        rows_p = [row(60.0, 100.0) for _ in range(30)]
        rows_s = [row(50.0, 100.0) for _ in range(30)]
        m = ad.build_attract_traffic('LASTMONTH', 'LSTMONTH', rows=(rows_p, rows_s, ['%02d' % i for i in range(30)]))
        self.assertAlmostEqual(m['cards']['invite']['delta'], 20.0, places=4)       # 60 vs 50 new
        self.assertAlmostEqual(m['cards']['returning']['delta'], -20.0, places=4)   # 40 vs 50 returning
        self.assertEqual(set(m['charts']['invite']['s1']), {60.0})
        self.assertEqual(set(m['charts']['returning']['s1']), {40.0})


class PremiumCardsBehindTheBadgeTests(TestCase):
    """Unique SKUs and Cherry Pick need Premium (BigQuery) data: without it the cards
    show "—" under the badge, never a zero with a zero change."""

    def test_non_premium_cards_show_a_dash(self):
        for live in (True, False):
            m = ad.build_expand_purchases('LASTMONTH', 'LSTMONTH', live=live, is_premium=False)
            for cid in ('unique_skus', 'cherry_pick'):
                hc = m['history'][cid]
                self.assertEqual(hc['kpi'], DASH, (live, cid))
                self.assertIsNone(hc['delta'], (live, cid))
                self.assertEqual({v for _, v in hc['weeks']}, {DASH}, (live, cid))
                self.assertTrue(hc['premium'], (live, cid))

    def test_premium_company_keeps_its_figures(self):
        item = {'p': {'orders': 10, 'unique_skus_per_order': 2.5, 'single_sku_orders': 4},
                's': {'orders': 10, 'unique_skus_per_order': 2.0, 'single_sku_orders': 5}}
        m = ad.build_expand_purchases('LASTMONTH', 'LSTMONTH', live=True, item=item, is_premium=True)
        self.assertNotEqual(m['history']['unique_skus']['kpi'], DASH)


class ZeroLevelNotAutoFilledTests(TestCase):
    """A lever level of 0 (nothing uploaded for it) is not offered as the project's
    current level, and a current level of 0 is refused: the estimate divides by it."""

    def test_baseline_endpoint_leaves_zero_levels_empty(self):
        admin, co, bu = _company('zlv')
        self.client.force_login(admin)
        data = self.client.get(f'/project/estimator-baseline/?vertical={bu.id}').json()
        self.assertTrue(data['connected'])
        self.assertEqual(set(data['levels'].values()), {None})   # revenue only: no lever is measured
        self.assertEqual({len(v) for v in data['weekly'].values()}, {0})

    def test_form_refuses_a_zero_current_level(self):
        from project.forms import ProjectForm
        admin, co, bu = _company('zfm')
        form = ProjectForm(data={'name': 'Faster checkout', 'vertical': bu.id, 'lever': 'cart_completion',
                                 'target_from': '0', 'target_to': '0.4'}, user=admin, company_id=co.id)
        form.is_valid()
        self.assertIn('target_from', form.errors)


class CompanySampleSwitchTests(TestCase):
    """A staff-set sample-data company keeps its estimates; the banner is on by default
    and can be turned off for one whose screens go into the series (DR 2026-12-29-19)."""

    def test_banner_on_by_default_and_off_when_switched(self):
        admin, co, bu = _company('sw', full=True)
        self.client.force_login(admin)
        Company.objects.filter(pk=co.pk).update(sample_data=True)
        self.assertIn(SAMPLE, self.client.get('/app/analytics/grow-sales/').content.decode())
        Company.objects.filter(pk=co.pk).update(show_sample_banner=False)
        resp = self.client.get('/app/analytics/engage-customers/?period=LASTMONTH')
        self.assertNotIn(SAMPLE, resp.content.decode())
        # still sample data: estimates kept, no "not uploaded" dashes
        self.assertNotEqual({c['kpi'] for c in resp.context['history'].values()}, {DASH})
        self.assertNotIn(SAMPLE, self.client.get('/app/').content.decode())

    def test_not_sample_by_default(self):
        admin, co, bu = _company('ns', full=True)
        self.assertFalse(ga4_dashboard.is_sample_company(co.id))
