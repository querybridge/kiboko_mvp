"""Upload Actuals accepts optional Visits, Orders, Visitors, Carts and Units columns
(KRANG-DR 2026-12-28-29 row 4; Sherman: "Yes"), so an uploading client can fill the
cards those counts drive."""
import io
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone

from app.models import DailyActual
from business_unit.models import BusinessUnit, Company, CompanyMembership, Organization


class UploadCountsTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user('up-admin', 'admin@up.test', 'pw-admin-12345')
        org = Organization.objects.create(name='up', slug='up', org_admin=self.admin, plan_status='active')
        self.co = Company.objects.create(organization=org, name='Up', slug='up')
        CompanyMembership.objects.create(company=self.co, user=self.admin, role='admin')
        self.bu = BusinessUnit.objects.create(name='Web', company=self.co)
        self.client.force_login(self.admin)

    def upload(self, text):
        f = SimpleUploadedFile('a.csv', text.encode(), content_type='text/csv')
        return self.client.post('/app/actuals/', {'vertical': self.bu.id, 'csv_file': f}, follow=True)

    def row(self, day='2026-11-02'):
        return DailyActual.objects.get(vertical=self.bu, date=day)

    def test_all_columns_are_stored(self):
        self.upload('Date,Actual Revenue,Visits,Orders,Visitors,Carts,Units\n2026-11-02,"1,500.00","2,000",40,1600,120,55\n')
        r = self.row()
        self.assertEqual((r.revenue, r.visits, r.orders, r.visitors, r.carts, r.units),
                         (Decimal('1500.00'), 2000, 40, 1600, 120, 55))

    def test_headers_ignore_case_and_spaces(self):
        self.upload(' date , ACTUAL REVENUE ,visits , Orders\n2026-11-02,100,300,7\n')
        self.assertEqual((self.row().visits, self.row().orders), (300, 7))

    def test_revenue_only_reupload_keeps_the_counts(self):
        self.upload('Date,Actual Revenue,Visits,Orders,Visitors,Carts,Units\n2026-11-02,100,300,7,250,20,9\n')
        self.upload('Date,Actual Revenue\n2026-11-02,120\n')
        r = self.row()
        self.assertEqual((r.revenue, r.visits, r.orders, r.visitors, r.carts, r.units),
                         (Decimal('120.00'), 300, 7, 250, 20, 9))

    def test_blank_cell_keeps_the_stored_value(self):
        self.upload('Date,Actual Revenue,Visits,Carts\n2026-11-02,100,300,20\n')
        self.upload('Date,Actual Revenue,Visits,Carts\n2026-11-02,100,,25\n')
        self.assertEqual((self.row().visits, self.row().carts), (300, 25))

    def test_bad_counts_reject_the_row_and_say_why(self):
        body = self.upload('Date,Actual Revenue,Visits,Units\n2026-11-02,100,-5,1\n2026-11-03,100,12.5,1\n'
                           '2026-11-04,100,9999999999,1\n2026-11-05,100,30,2\n').content.decode()
        self.assertEqual(list(DailyActual.objects.values_list('date', flat=True)),
                         [timezone.datetime(2026, 11, 5).date()])
        self.assertIn('Visits must be a whole number of 0 or more', body)
        self.assertIn('Processed 1 rows with 3 errors', body)

    def test_uploaded_counts_fill_the_cards(self):
        today = timezone.localdate()
        lines = ['Date,Actual Revenue,Visits,Orders,Visitors,Carts,Units']
        for i in range(1, 70):
            d = today - timezone.timedelta(days=i)
            lines.append(f'{d.isoformat()},{1000 + i},500,10,400,30,15')
        self.upload('\n'.join(lines) + '\n')
        resp = self.client.get('/app/analytics/grow-sales/?period=LASTMONTH')
        cards = resp.context['cards']
        for cid in ('attract', 'engage', 'expand', 'attract_visitors', 'engage_cart_creation',
                    'engage_cart_completion', 'expand_units_per_order', 'expand_avg_unit_price'):
            self.assertNotEqual(cards[cid]['kpi'], '—', cid)
        # What an upload never carries is still listed.
        self.assertIn('new vs returning visitors', resp.content.decode())
