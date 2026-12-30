"""The month forecast counts the day in progress: uploaded actuals that stop at
yesterday get today at its typical value; on GA4, today lands at the larger of what
is booked so far and a typical day. So on a month's last day the forecast is not
just the actual to date (KRANG 2026-12-30, pilot-ready backlog)."""
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase

from app.models import DailyActual
from business_unit.models import BusinessUnit, Company, Organization

MARCH = [date(2027, 3, d) for d in range(1, 32)]        # no retail events in March


def forecast(co, today, actuals=None):
    from app.views import calculate_forecast
    with mock.patch('app.views.timezone.localdate', return_value=today):
        return calculate_forecast(2027, 3, return_components=True, company_id=co.id, actuals=actuals)[0]


class ForecastTodayTests(TestCase):
    def setUp(self):
        owner = User.objects.create_user('o', 'o@x.test', 'pw')
        org = Organization.objects.create(name='o', slug='o', org_admin=owner, plan_status='active')
        self.co = Company.objects.create(organization=org, name='Co', slug='co')
        self.bu = BusinessUnit.objects.create(name='A', company=self.co)

    def upload_through(self, last):
        DailyActual.objects.bulk_create([DailyActual(vertical=self.bu, date=d, revenue=Decimal('1000'))
                                         for d in MARCH if d <= last])

    def test_last_day_of_month_upload_through_yesterday(self):
        self.upload_through(date(2027, 3, 30))
        f = forecast(self.co, date(2027, 3, 31))
        self.assertEqual(f, Decimal('31000'))                  # 30 days booked + today at $1,000
        self.assertNotEqual(f, Decimal('30000'))               # not the actual to date

    def test_upload_that_includes_today_uses_it(self):
        self.upload_through(date(2027, 3, 31))
        self.assertEqual(forecast(self.co, date(2027, 3, 31)), Decimal('31000'))

    def test_mid_month_upload_through_yesterday(self):
        self.upload_through(date(2027, 3, 14))
        self.assertEqual(forecast(self.co, date(2027, 3, 15)), Decimal('31000'))

    def test_ga4_today_at_three_times_of_day(self):
        def ga4(today_so_far):
            data = {d.isoformat(): {'revenue': 1000} for d in MARCH if d < date(2027, 3, 31)}
            data['2027-03-31'] = {'revenue': today_so_far}
            return forecast(self.co, date(2027, 3, 31), actuals=data)
        self.assertEqual(ga4(100), Decimal('31000'))     # morning: 10% booked, today counts as a typical day
        self.assertEqual(ga4(600), Decimal('31000'))     # afternoon: 60% booked
        self.assertEqual(ga4(1300), Decimal('31300'))    # a big day: what is booked, never less


class DashboardMonthTests(ForecastTodayTests):
    """The dashboard's This Month summary (and the mobile landing built from it)."""

    def mtd(self, today, actuals=None):
        from app.views import _build_chart_data
        with mock.patch('app.views.timezone.localdate', return_value=today):
            return _build_chart_data(2027, company_id=self.co.id, actuals=actuals)['mtd']['summary']

    def test_last_day_trending_forecast_is_not_the_actual_to_date(self):
        self.upload_through(date(2027, 3, 30))
        s = self.mtd(date(2027, 3, 31))
        self.assertEqual(s['actual'], 30000)
        self.assertEqual(s['forecast'], 31000)

    def test_ga4_day_in_progress_on_the_dashboard(self):
        data = {d.isoformat(): {'revenue': 1000} for d in MARCH if d < date(2027, 3, 31)}
        data['2027-03-31'] = {'revenue': 250}
        self.assertEqual(self.mtd(date(2027, 3, 31), actuals=data)['forecast'], 31000)
