"""Bridge the top-bar scope + period selection to GA4 data the analytics
dashboards consume.

Connection-aware behaviour:
  * NOT connected (no Google identity, or the scope has no GA4 property) -> each
    provider returns None, and the caller uses illustrative dummy data.
  * CONNECTED (Google identity + a scoped GA4 property) -> providers ALWAYS return
    real data, or **zeros** if a fetch fails/returns nothing. We never fall back
    to dummy for connected data, so any empty/zero chart is a visible, diagnosable
    gap (each is logged).
"""
from django.utils import timezone
import datetime
import logging
import math

from app.analytics_data import PRIMARY_OPTIONS, MAX_POINTS
from app.integrations import google_oauth, ga4_data, metrics as M

logger = logging.getLogger(__name__)

# Row fundamentals carried to build_metrics (new_visitors makes new/returning real).
_FUND_KEYS = ('visits', 'visitors', 'new_visitors', 'carts', 'orders', 'units', 'sales')

SPLIT_BUCKETS = {
    'device': ['desktop', 'mobile', 'tablet', 'others'],
    'channel': ['direct', 'organic', 'paid', 'social', 'referral', 'others'],
}
DEVICE_DISPLAY = {'desktop': 'Desktop', 'mobile': 'Mobile', 'tablet': 'Tablet', 'others': 'Other'}
CHANNEL_DISPLAY = {'direct': 'Direct', 'organic': 'Organic Search', 'paid': 'Paid',
                   'social': 'Social', 'referral': 'Referral', 'others': 'Other'}


# --------------------------------------------------------------------------
# Scope / connection
# --------------------------------------------------------------------------

def _scope_ids(request):
    """(company_id, vertical_sel, website_sel) preferring the live URL params over
    the session, so a just-applied scope is used on the SAME request (the session
    is only updated later, at template render, by the tenancy context processor)."""
    def pick(param, key):
        v = request.GET.get(param)
        return v if v is not None else request.session.get(key)
    company = pick('company', 'scope_company')
    if company is None:
        # Nothing selected yet (e.g. the first page after sign-in): use the
        # user's default company, as the top-bar selector does, so a company
        # with data is never shown as "No data connected yet".
        from business_unit.scope import NO_ACCESS, scoped_company_id
        cid = scoped_company_id(request)
        company = None if cid == NO_ACCESS else cid
    return (company,
            pick('vertical', 'scope_vertical'),
            pick('website', 'scope_website'))


def _resolve_scope(request):
    """(property_ids, stream_id) for the current top-bar scope, or None.

    Enforces org access + per-user business-unit visibility: the user must be
    able to see the company, and only their allowed business units' properties
    are ever returned (defense-in-depth against a forged ?vertical= param)."""
    from business_unit.models import BusinessUnit, Website, Company
    from business_unit.access import can_access_company, allowed_bu_ids
    user = getattr(request, 'user', None)
    company_id, vertical_sel, website_sel = _scope_ids(request)
    if not company_id:
        return None
    company = Company.objects.filter(pk=company_id).first()
    if not company or not can_access_company(user, company):
        return None
    allowed = allowed_bu_ids(user, company)                 # None = all
    bu_qs = BusinessUnit.objects.filter(company_id=company_id).exclude(ga4_property_id='')
    if allowed is not None:
        bu_qs = bu_qs.filter(id__in=allowed)
    # A specific BusinessUnit -> only if it belongs to the company AND is allowed.
    if vertical_sel and vertical_sel != 'all':
        vertical = bu_qs.filter(pk=vertical_sel).first()
        if vertical and vertical.ga4_property_id:
            stream_id = None
            if website_sel and website_sel != 'all':
                site = Website.objects.filter(pk=website_sel, vertical=vertical).first()
                stream_id = site.ga4_stream_id if site else None
            return [vertical.ga4_property_id], stream_id
    # All Business Units -> every allowed GA4 property in the company.
    property_ids = list(bu_qs.values_list('ga4_property_id', flat=True))
    return (property_ids, None) if property_ids else None


def _connected_scope(request):
    """(identity, property_ids, stream_id) when connected to GA4, else None.
    No network calls -- just checks config + scope."""
    if not google_oauth.is_enabled():
        return None
    identity = getattr(request.user, 'google_identity', None)
    if not identity:
        return None
    scope = _resolve_scope(request)
    if not scope:
        return None
    property_ids, stream_id = scope
    return identity, property_ids, stream_id


def _premium_connection(request):
    """(BigQueryConnection, property_ids) when the scoped company is Premium and
    the user is authorized (member/superuser), else None. Access = membership,
    NOT the user's personal Google/GA4 access."""
    from business_unit.models import BigQueryConnection, Company
    from business_unit.access import can_access_company
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated:
        return None
    company_id = _scope_ids(request)[0]
    if not company_id:
        return None
    bq = BigQueryConnection.objects.filter(company_id=company_id).first()
    if not bq or not bq.service_account_json:
        return None
    company = Company.objects.filter(pk=company_id).first()
    if not company or not can_access_company(user, company):   # superuser / org admin / member
        return None
    scope = _resolve_scope(request)
    if not scope:
        return None
    property_ids, _stream = scope
    return bq, property_ids


def is_connected(request):
    """True when the current scope is backed by real data: a Premium BigQuery
    company, a GA4 property the user can read, or seeded/uploaded DailyActual.
    Dashboards show real-or-zeros (never dummy) then."""
    return (_premium_connection(request) is not None or _connected_scope(request) is not None
            or _scope_has_actuals(request))


def signin_prompt(request):
    """True when the scoped company has real (Standard/GA4) data but the current
    login can't fetch it because it isn't signed in with Google. Dashboards then
    show a 'Sign in with Google' banner instead of misleading dummy data. Pure
    demo companies (no GA4 property) stay on dummy -> return False."""
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated:
        return False
    if not google_oauth.is_enabled():
        return False                              # can't sign in -> dummy is all we have
    if getattr(user, 'google_identity', None):
        return False                              # already linked a Google account
    if _premium_connection(request) is not None:
        return False                              # Premium fetches via the service account
    company_id = _scope_ids(request)[0]
    if not company_id:
        return False
    from business_unit.models import BusinessUnit
    return BusinessUnit.objects.filter(company_id=company_id).exclude(ga4_property_id='').exists()


def _bq_rows(bq, property_ids, primary_code, compare_code, today, custom=None):
    """Premium daily rows (rollup cache or live BigQuery, summed across the
    company's datasets), aggregated over the full period then bucketed."""
    p_start, p_end, s_start, s_end = _date_ranges(primary_code, compare_code, today, custom)
    labels = [d.strftime('%m-%d') for d in _range_dates(p_start, p_end)]
    try:
        daily_p, dates_p = _order_days(_daily_fundamentals(bq, property_ids, p_start, p_end), p_start, p_end)
        daily_s, _ = _order_days(_daily_fundamentals(bq, property_ids, s_start, s_end), s_start, s_end)
        rows_p, labels = _bucketize(daily_p, dates_p, MAX_POINTS)
        rows_s = _bucketize_to(daily_s, len(rows_p))
        return rows_p, rows_s, labels
    except Exception as e:
        logger.warning('Premium (BigQuery) daily fundamentals unavailable (%s: %s) -- showing zeros',
                       type(e).__name__, e)
        z = _zero_rows(len(labels))
        return z, list(z), labels


# --------------------------------------------------------------------------
# Premium (BigQuery) helpers for the detail providers (splits, engage, story,
# segments, item-level). Each mirrors its GA4 counterpart's shape so the
# dashboards render identically whether Standard or Premium.
# --------------------------------------------------------------------------

def _bq_ranges(request, bq, primary_code, compare_code, today):
    """Date ranges for a Premium provider, anchored to the export's data_through."""
    today = _bq_today(bq, today or timezone.localdate())
    custom = _custom_dates(request) if primary_code == 'CUSTOM' else None
    return _date_ranges(primary_code, compare_code, today, custom)


# --- Source dispatchers: rollup cache when it covers the range, else live ----
# Each returns a per-day dict MERGED across the company's properties, in the same
# shape the live bigquery fetch functions emit, so the providers are source-blind.

def _daily_fundamentals(bq, property_ids, start, end):
    from business_unit import rollup as R
    if R.covers(bq.company, property_ids, start, end):
        return R.fundamentals(bq.company, property_ids, start, end)
    from app.integrations import bigquery as bqmod
    client = bqmod.connect(bq.service_account_json)
    out = {}
    for pid in property_ids:
        ds = bqmod.dataset_for(pid)
        if not ds:
            continue
        for day, rec in bqmod.fetch_daily_fundamentals(client, ds, start, end, bq.event_map).items():
            acc = out.setdefault(day, {k: 0.0 for k in _FUND_KEYS})
            for k in _FUND_KEYS:
                acc[k] += rec.get(k, 0.0)
    return out


def _daily_totals(bq, property_ids, start, end):
    from business_unit import rollup as R
    if R.covers(bq.company, property_ids, start, end):
        return R.totals(bq.company, property_ids, start, end)
    from app.integrations import bigquery as bqmod
    client = bqmod.connect(bq.service_account_json)
    out = {}
    for pid in property_ids:
        ds = bqmod.dataset_for(pid)
        if not ds:
            continue
        for day, t in bqmod.fetch_daily_totals(client, ds, start, end, bq.event_map).items():
            acc = out.setdefault(day, {})
            for k, v in t.items():
                acc[k] = acc.get(k, 0.0) + float(v or 0)
    return out


def _daily_split(bq, property_ids, start, end, split):
    from business_unit import rollup as R
    if R.covers(bq.company, property_ids, start, end):
        return R.split_daily(bq.company, property_ids, start, end, split)
    from app.integrations import bigquery as bqmod
    client = bqmod.connect(bq.service_account_json)
    out = {}
    for pid in property_ids:
        ds = bqmod.dataset_for(pid)
        if not ds:
            continue
        for day, bmap in bqmod.fetch_split_daily(client, ds, start, end, split, bq.event_map).items():
            dd = out.setdefault(day, {})
            for bucket, rec in bmap.items():
                acc = dd.setdefault(bucket, {k: 0.0 for k in _FUND_KEYS})
                for k in _FUND_KEYS:
                    acc[k] += float(rec.get(k, 0) or 0)
    return out


def _daily_order_item(bq, property_ids, start, end):
    from business_unit import rollup as R
    if R.covers(bq.company, property_ids, start, end):
        return R.order_item(bq.company, property_ids, start, end)
    from app.integrations import bigquery as bqmod
    client = bqmod.connect(bq.service_account_json)
    out = {}
    for pid in property_ids:
        ds = bqmod.dataset_for(pid)
        if not ds:
            continue
        for day, rec in bqmod.fetch_daily_order_item(client, ds, start, end, bq.event_map).items():
            dd = out.setdefault(day, {'orders': 0.0, '_w': 0.0, 'single_sku_orders': 0.0})
            dd['orders'] += rec['orders']
            dd['_w'] += rec['unique_skus_per_order'] * rec['orders']
            dd['single_sku_orders'] += rec['single_sku_orders']
    for v in out.values():
        v['unique_skus_per_order'] = (v['_w'] / v['orders']) if v['orders'] else 0.0
        del v['_w']
    return out


def _daily_category(bq, property_ids, start, end):
    from business_unit import rollup as R
    if R.covers(bq.company, property_ids, start, end):
        return R.category(bq.company, property_ids, start, end)
    from app.integrations import bigquery as bqmod
    client = bqmod.connect(bq.service_account_json)
    out = {}
    for pid in property_ids:
        ds = bqmod.dataset_for(pid)
        if not ds:
            continue
        for day, cmap in bqmod.fetch_daily_category(client, ds, start, end, bq.event_map).items():
            dd = out.setdefault(day, {})
            for cat, rec in cmap.items():
                acc = dd.setdefault(cat, {'orders': 0.0, 'units': 0.0, 'sales': 0.0})
                for k in ('orders', 'units', 'sales'):
                    acc[k] += float(rec.get(k, 0) or 0)
    return out


def _bq_split_totals(bq, property_ids, start, end, split):
    """{bucket: {fund: total}} over the period (rollup or live)."""
    buckets = {b: {k: 0.0 for k in _FUND_KEYS} for b in SPLIT_BUCKETS[split]}
    for _day, bmap in _daily_split(bq, property_ids, start, end, split).items():
        for bucket, rec in bmap.items():
            if bucket in buckets:
                for k in _FUND_KEYS:
                    buckets[bucket][k] += float(rec.get(k, 0) or 0)
    return buckets


def _bq_split_daily_visits(bq, property_ids, start, end, split):
    """{bucket: {YYYYMMDD: visits}} (split-card sparklines)."""
    out = {b: {} for b in SPLIT_BUCKETS[split]}
    for day, bmap in _daily_split(bq, property_ids, start, end, split).items():
        for bucket, rec in bmap.items():
            if bucket in out:
                out[bucket][day] = out[bucket].get(day, 0.0) + float(rec.get('visits', 0) or 0)
    return out


def _bq_period_totals(bq, property_ids, start, end, keys):
    """Summed GA4-style totals over the period, restricted to `keys`."""
    acc = {k: 0.0 for k in keys}
    for _day, t in _daily_totals(bq, property_ids, start, end).items():
        for k in keys:
            acc[k] += float(t.get(k, 0) or 0)
    return acc


# --------------------------------------------------------------------------
# Date ranges
# --------------------------------------------------------------------------

def _quarter_start(d):
    return d.replace(month=3 * ((d.month - 1) // 3) + 1, day=1)


def _period_range(code, today):
    """(start, end) honoring each period's real semantics. GA4 daily tables lag,
    so 'to-date' periods run through yesterday (the last complete day)."""
    end = today - datetime.timedelta(days=1)
    if code == 'THISMONTH':                       # month-to-date
        start = today.replace(day=1)
    elif code == 'LASTMONTH':
        end = today.replace(day=1) - datetime.timedelta(days=1)
        start = end.replace(day=1)
    elif code == 'THISQT':                         # quarter-to-date
        start = _quarter_start(today)
    elif code == 'ROLLQTR':                        # rolling 13 weeks
        start = end - datetime.timedelta(days=90)
    elif code == 'ROLLYEAR':                       # rolling 12 months
        start = end - datetime.timedelta(days=364)
    elif code in ('THISWEEKSUN', 'THISWEEKMON'):   # week-to-date
        since = (today.weekday() + 1) % 7 if code == 'THISWEEKSUN' else today.weekday()
        start = today - datetime.timedelta(days=since)
    elif code in ('LASTWEEKSUN', 'LASTWEEKMON'):
        since = (today.weekday() + 1) % 7 if code == 'LASTWEEKSUN' else today.weekday()
        end = today - datetime.timedelta(days=since + 1)
        start = end - datetime.timedelta(days=6)
    else:                                          # CUSTOM / fallback -> last 30 days
        start = end - datetime.timedelta(days=29)
    if start > end:
        start = end
    return start, end


def _comparison_range(compare_code, p_start, p_end):
    """The comparison window: same period a year earlier (year-over-year compare
    codes) or the immediately preceding period of the same length."""
    yoy = any(tok in (compare_code or '').upper()
              for tok in ('LY', 'YEAR', 'QTRLY', 'MONLY', 'WEEKLY'))
    if yoy:
        try:
            return p_start.replace(year=p_start.year - 1), p_end.replace(year=p_end.year - 1)
        except ValueError:  # Feb 29
            return (p_start - datetime.timedelta(days=365), p_end - datetime.timedelta(days=365))
    length = (p_end - p_start).days + 1
    s_end = p_start - datetime.timedelta(days=1)
    return s_end - datetime.timedelta(days=length - 1), s_end


def _custom_dates(request):
    """(start, end) date objects for a Custom period from the session, or None."""
    cs, ce = request.session.get('analytics_custom_start'), request.session.get('analytics_custom_end')
    try:
        return datetime.date.fromisoformat(cs), datetime.date.fromisoformat(ce)
    except (TypeError, ValueError):
        return None


def _date_ranges(primary_code, compare_code, today, custom=None):
    if primary_code == 'CUSTOM' and custom:
        p_start, p_end = custom
    else:
        p_start, p_end = _period_range(primary_code, today)
    s_start, s_end = _comparison_range(compare_code, p_start, p_end)
    return p_start, p_end, s_start, s_end


def _ranges(request, primary_code, compare_code, today):
    """Date ranges honoring a Custom period's session start/end when applicable."""
    custom = _custom_dates(request) if primary_code == 'CUSTOM' else None
    return _date_ranges(primary_code, compare_code, today, custom)


def _order_days(by_day, start, end):
    """Ordered, zero-filled daily rows from a {YYYYMMDD: fundamentals} dict."""
    rows, dates, day = [], [], start
    while day <= end:
        rec = by_day.get(day.strftime('%Y%m%d'))
        rows.append({k: float((rec or {}).get(k, 0) or 0) for k in _FUND_KEYS})
        dates.append(day)
        day += datetime.timedelta(days=1)
    return rows, dates


def _daily_rows(creds, property_ids, start, end, stream_id):
    """All daily rows across [start, end] (no cap), zero-filled, + dates."""
    return _order_days(_fetch_by_day(creds, property_ids, start, end, stream_id), start, end)


def _bucketize(rows, dates, count):
    """Sum consecutive days into <= count buckets so long periods (quarter/year)
    stay readable AND totals stay correct. Returns (bucket_rows, labels)."""
    if len(rows) <= count:
        return rows, [d.strftime('%m-%d') for d in dates]
    size = math.ceil(len(rows) / count)
    brows, labels = [], []
    for i in range(0, len(rows), size):
        chunk = rows[i:i + size]
        brows.append({k: sum(r[k] for r in chunk) for k in _FUND_KEYS})
        labels.append(dates[i].strftime('%m-%d'))
    return brows, labels


def _bucketize_to(rows, count):
    """Sum consecutive days into exactly `count` buckets (comparison series)."""
    if not rows:
        return _zero_rows(count)
    size = max(1, math.ceil(len(rows) / count))
    out = [{k: sum(r[k] for r in rows[i:i + size]) for k in _FUND_KEYS}
           for i in range(0, len(rows), size)]
    out += _zero_rows(count - len(out))
    return out[:count]


def _range_dates(start, end):
    dates, day = [], start
    while day <= end:
        dates.append(day)
        day += datetime.timedelta(days=1)
    return dates[-MAX_POINTS:] if len(dates) > MAX_POINTS else dates


# --------------------------------------------------------------------------
# Fetch helpers
# --------------------------------------------------------------------------

def _fetch_by_day(creds, property_ids, start, end, stream_id):
    merged = {}
    for pid in property_ids:
        by_day = ga4_data.fetch_daily_fundamentals(
            creds, pid, start.isoformat(), end.isoformat(), stream_id=stream_id)
        for day, rec in by_day.items():
            acc = merged.setdefault(day, {k: 0.0 for k in _FUND_KEYS})
            for k in _FUND_KEYS:
                acc[k] += float(rec.get(k, 0) or 0)
    return merged


def _split_funds(creds, property_ids, start, end, split, stream_id):
    """{bucket: {fund: total}} summed across properties for one split."""
    buckets = {b: {k: 0.0 for k in _FUND_KEYS} for b in SPLIT_BUCKETS[split]}
    for pid in property_ids:
        daily = ga4_data.fetch_daily_split(
            creds, pid, start.isoformat(), end.isoformat(), split, stream_id=stream_id)
        for _day, bmap in daily.items():
            for bucket, rec in bmap.items():
                if bucket in buckets:
                    for k in _FUND_KEYS:
                        buckets[bucket][k] += float(rec.get(k, 0) or 0)
    return buckets


def _split_daily_visits(creds, property_ids, start, end, split, stream_id):
    """{bucket: {YYYYMMDD: visits}} for the split-card sparklines."""
    out = {b: {} for b in SPLIT_BUCKETS[split]}
    for pid in property_ids:
        daily = ga4_data.fetch_daily_split(
            creds, pid, start.isoformat(), end.isoformat(), split, stream_id=stream_id)
        for day, bmap in daily.items():
            for bucket, rec in bmap.items():
                if bucket in out:
                    out[bucket][day] = out[bucket].get(day, 0.0) + float(rec.get('visits', 0) or 0)
    return out


def _zero_rows(n):
    return [{k: 0.0 for k in _FUND_KEYS} for _ in range(n)]


# --------------------------------------------------------------------------
# DailyActual fallback — used when a company has neither a Premium (BigQuery)
# nor Standard (GA4) connection but DOES have DailyActual rows (seeded/uploaded).
# DailyActual carries only revenue / visits / orders, so the remaining GA4
# "fundamentals" are best-effort estimates from fixed retail ratios. Dummy data
# is reserved for a scope with no actuals at all.
# --------------------------------------------------------------------------
DA_SESSIONS_PER_VISITOR = 1.3      # sessions (visits) per visitor (user)
DA_NEW_VISITOR_SHARE = 0.40
DA_CART_COMPLETION = 0.35          # orders / carts
DA_UNITS_PER_ORDER = 1.8
# Best-effort engagement / funnel ratios for the Storyboard's softer metrics on
# the DailyActual tier (revenue/visits/orders are exact; these are approximations).
DA_ENGAGED_SESSION_SHARE = 0.58
DA_ENGAGEMENT_SECS = 62.0          # avg engagement seconds per session
DA_PAGES_PER_SESSION = 4.2
DA_PDP_PER_SESSION = 2.6
DA_PLP_PER_SESSION = 1.5
DA_CARTVIEW_PER_CART = 1.2
DA_CHECKOUT_PER_ORDER = 1.3
DA_SHIPPING_PER_ORDER = 1.1


def _sample_flags(company_id):
    """(sample data, banner shown) for a company: marked sample_data by staff, or
    named in KIBOKO_SAMPLE_DATA_COMPANY_IDS (always with the banner)."""
    from django.conf import settings
    from business_unit.models import Company
    try:
        cid = int(company_id)
    except (TypeError, ValueError):
        return False, False
    if cid in getattr(settings, 'KIBOKO_SAMPLE_DATA_COMPANY_IDS', frozenset()):
        return True, True
    row = Company.objects.filter(pk=cid).values_list('sample_data', 'show_sample_banner').first()
    if not row or not row[0]:
        return False, False
    return True, bool(row[1])


def is_sample_company(company_id):
    """True for a sample-data (demonstration) company."""
    return _sample_flags(company_id)[0]


def is_sample_data(request):
    return is_sample_company(_scope_ids(request)[0])


def shows_sample_banner(request):
    """True when the scope's company is sample data and its banner is on (the default)."""
    return _sample_flags(_scope_ids(request)[0])[1]


def _fund_from_actual(revenue, visits, orders, visitors=None, carts=None, units=None, estimate=True):
    """Fundamentals from one DailyActual row. visitors / carts / units are used
    when recorded; else, only for a sample-data company (estimate=True), estimated
    from visits / orders with the fixed DA_ ratios, and 0 otherwise."""
    visits = float(visits or 0); orders = float(orders or 0); revenue = float(revenue or 0)
    if not estimate:
        return {'visits': visits, 'visitors': float(visitors or 0), 'new_visitors': 0.0,
                'carts': float(carts or 0), 'orders': orders, 'units': float(units or 0), 'sales': revenue}
    if visitors is None:
        visitors = visits / DA_SESSIONS_PER_VISITOR if visits else 0.0
    if carts is None:
        carts = orders / DA_CART_COMPLETION if orders else 0.0
    if units is None:
        units = orders * DA_UNITS_PER_ORDER
    visitors, carts, units = float(visitors), float(carts), float(units)
    return {'visits': visits, 'visitors': visitors, 'new_visitors': visitors * DA_NEW_VISITOR_SHARE,
            'carts': carts, 'orders': orders, 'units': units, 'sales': revenue}


def _scoped_verticals(request):
    """BusinessUnits for the current top-bar scope (company + optional vertical),
    access-checked, WITHOUT requiring a GA4 property (for the DailyActual tier)."""
    from business_unit.models import BusinessUnit, Company
    from business_unit.access import can_access_company, allowed_bu_ids
    user = getattr(request, 'user', None)
    company_id, vertical_sel, _ = _scope_ids(request)
    if not company_id:
        return []
    company = Company.objects.filter(pk=company_id).first()
    if not company or not can_access_company(user, company):
        return []
    allowed = allowed_bu_ids(user, company)
    qs = BusinessUnit.objects.filter(company_id=company_id)
    if allowed is not None:
        qs = qs.filter(id__in=allowed)
    if vertical_sel and vertical_sel != 'all':
        qs = qs.filter(pk=vertical_sel)
    return list(qs)


def _actual_by_day(verticals, start, end, estimate=True):
    """{'YYYYMMDD': fundamentals} from DailyActual summed over verticals, or None
    when there are no rows in range."""
    from app.models import DailyActual
    if not verticals:
        return None
    agg = {}
    for a in DailyActual.objects.filter(vertical__in=verticals, date__range=(start, end)):
        # Per row, so a unit with recorded funnel counts and one without still sum right.
        f = _fund_from_actual(a.revenue, a.visits, a.orders, a.visitors, a.carts, a.units, estimate)
        acc = agg.setdefault(a.date.strftime('%Y%m%d'), dict.fromkeys(_FUND_KEYS, 0.0))
        for k in _FUND_KEYS:
            acc[k] += f[k]
    return agg or None


def _scope_has_actuals(request):
    from app.models import DailyActual
    verts = _scoped_verticals(request)
    return bool(verts) and DailyActual.objects.filter(vertical__in=verts).exists()


# What an upload can lack, in the words the "Not in the uploaded data" note uses.
UPLOAD_FIELD_LABELS = {'visits': 'visits', 'orders': 'orders', 'visitors': 'visitors',
                       'carts': 'carts', 'units': 'units', 'new_visitors': 'new vs returning visitors',
                       'engagement': 'engagement and page views', 'split': 'device and channel'}


def not_uploaded(request, primary_code, compare_code, today=None):
    """The fields the scope's data does not carry, for a company whose data comes
    from uploads (no GA4 or BigQuery connection) and that is not a sample-data
    company; else an empty set. A connected company's real zeros stay zeros.
    Visits or orders count as not uploaded when they are zero on every day of the
    period (a store cannot have revenue with no visits); visitors, carts and units
    when no day records them; uploads never carry new visitors, engagement or a
    device/channel split."""
    if _premium_connection(request) is not None or _connected_scope(request) is not None:
        return set()
    if is_sample_data(request):
        return set()
    from app.models import DailyActual
    verts = _scoped_verticals(request)
    if not verts:
        return set()
    today = _da_today(verts, today or timezone.localdate())
    p_start, p_end, _s, _e = _ranges(request, primary_code, compare_code, today)
    qs = DailyActual.objects.filter(vertical__in=verts, date__range=(p_start, p_end))
    if not qs.exists():
        return set()
    missing = {'new_visitors', 'engagement', 'split'}
    for f in ('visits', 'orders'):
        if not qs.exclude(**{f: 0}).exists():
            missing.add(f)
    for f in ('visitors', 'carts', 'units'):
        if not qs.exclude(**{f + '__isnull': True}).exclude(**{f: 0}).exists():
            missing.add(f)
    return missing


def _period_totals(by_day):
    """Sum a {day: fundamentals} dict into one fundamentals total."""
    t = {k: 0.0 for k in _FUND_KEYS}
    for rec in (by_day or {}).values():
        for k in _FUND_KEYS:
            t[k] += rec.get(k, 0.0)
    return t


# Typical cart creation (carts / visits) on the DailyActual tier; the engagement
# estimates below scale off a period's ratio to it.
DA_BASE_CART_CREATION = 0.04


def _actual_engage_raw(t):
    """Best-effort Engage raw counts from a DailyActual fundamentals total.

    DailyActual has no engagement data, so sessions engaged, engagement time and
    page/PDP/category views are estimates. They scale with the period's cart
    creation relative to DA_BASE_CART_CREATION -- shoppers who add to cart more
    also browse more and bounce less -- so the cards trend with the funnel
    instead of reading the same every period."""
    v, o, carts = t['visits'], t['orders'], t['carts']
    cc = (carts / v / DA_BASE_CART_CREATION) if v else 1.0
    return {'sessions': v, 'engagedSessions': v * min(0.95, 0.58 * cc),
            'userEngagementDuration': v * 95.0 * cc,
            'screenPageViews': v * 4.6 * cc, 'addToCarts': carts, 'ecommercePurchases': o,
            'view_item': v * 1.15 * cc, 'view_item_list': v * 0.85 * cc,
            'view_cart': carts * 0.85, 'begin_checkout': carts * 0.55, 'add_shipping_info': o * 1.2}


# --------------------------------------------------------------------------
# Providers  (return real-or-zeros when connected, None when not connected)
# --------------------------------------------------------------------------

def _bq_today(bq, today):
    """Anchor 'today' to the export's latest data (+1 day) so relative periods
    land on the data rather than on the real calendar today."""
    if bq.data_through:
        return min(today, bq.data_through + datetime.timedelta(days=1))
    return today


def _da_today(verticals, today):
    """Anchor 'today' to the latest DailyActual date (+1) for the scoped verticals,
    so the seeded/uploaded (DailyActual) tier always shows its most recent data
    month as the current period instead of drifting onto empty (dummy) ranges as
    the real calendar advances. Mirrors _bq_today for the BigQuery tier. Every
    DailyActual-backed provider anchors the same way, so cards and changeplots
    read the same period."""
    from app.models import DailyActual
    if not verticals:
        return today
    latest = (DailyActual.objects.filter(vertical__in=verticals)
              .order_by('-date').values_list('date', flat=True).first())
    if latest is None:
        return today
    return min(today, latest + datetime.timedelta(days=1))


def ga4_rows(request, primary_code, compare_code, today=None):
    today = today or timezone.localdate()
    custom = _custom_dates(request) if primary_code == 'CUSTOM' else None
    bqp = _premium_connection(request)
    if bqp is not None:                      # Premium company -> BigQuery
        return _bq_rows(bqp[0], bqp[1], primary_code, compare_code, _bq_today(bqp[0], today), custom)
    sc = _connected_scope(request)
    if sc is None:
        # DailyActual fallback (seeded/uploaded actuals) before dummy.
        verts = _scoped_verticals(request)
        today = _da_today(verts, today)          # anchor to the latest actual day
        p_start, p_end, s_start, s_end = _ranges(request, primary_code, compare_code, today)
        est = is_sample_data(request)
        by_p = _actual_by_day(verts, p_start, p_end, est)
        if by_p is None:
            if not _scope_has_actuals(request):
                return None
            # Actuals exist, just none in this period: zeros, never sample data.
            labels = [d.strftime('%m-%d') for d in _range_dates(p_start, p_end)]
            z = _zero_rows(len(labels))
            return z, list(z), labels
        rows_p, labels = _bucketize(*_order_days(by_p, p_start, p_end), MAX_POINTS)
        by_s = _actual_by_day(verts, s_start, s_end, est) or {}
        rows_s = _bucketize_to(_order_days(by_s, s_start, s_end)[0], len(rows_p))
        return rows_p, rows_s, labels
    identity, property_ids, stream_id = sc
    p_start, p_end, s_start, s_end = _ranges(request, primary_code, compare_code, today)
    try:
        creds = google_oauth.credentials_from_identity(identity)
        # Aggregate over the FULL period (correct KPI totals), then bucket the
        # daily series into <= MAX_POINTS points so the chart spans the period
        # with correct dates.
        daily_p, dates_p = _daily_rows(creds, property_ids, p_start, p_end, stream_id)
        daily_s, _ = _daily_rows(creds, property_ids, s_start, s_end, stream_id)
        rows_p, labels = _bucketize(daily_p, dates_p, MAX_POINTS)
        rows_s = _bucketize_to(daily_s, len(rows_p))
        return rows_p, rows_s, labels
    except Exception as e:
        logger.warning('GA4 CONNECTED but daily fundamentals unavailable (%s: %s) -- showing zeros',
                       type(e).__name__, e)
        labels = [d.strftime('%m-%d') for d in _range_dates(p_start, p_end)]
        z = _zero_rows(len(labels))
        return z, list(z), labels


def _split_metrics(prim, sec, by_day, dates_p, split):
    """Shared: assemble the per-bucket split card payload from period totals +
    comparison totals + daily visits."""
    grand = sum(prim[b]['visits'] for b in SPLIT_BUCKETS[split]) or 1.0
    out = {}
    for b in SPLIT_BUCKETS[split]:
        p_tot, s_tot = prim[b]['visits'], sec[b]['visits']
        out[b] = {
            'total': p_tot,
            'delta': round(((p_tot - s_tot) / s_tot * 100) if s_tot else 0.0, 2),
            'share': p_tot / grand,
            'daily': [round(by_day[b].get(d.strftime('%Y%m%d'), 0.0), 2) for d in dates_p],
        }
    return out


def ga4_splits(request, primary_code, compare_code, today=None):
    today = today or timezone.localdate()
    bqp = _premium_connection(request)
    if bqp is not None:                            # Premium company -> BigQuery
        return _bq_splits(request, bqp, primary_code, compare_code, today)
    sc = _connected_scope(request)
    if sc is None:
        # Uploaded actuals carry no device or channel: unavailable, never a fixed mix (B-01, B9).
        return None
    identity, property_ids, stream_id = sc
    p_start, p_end, s_start, s_end = _ranges(request, primary_code, compare_code, today)
    dates_p = _range_dates(p_start, p_end)

    def zeros():
        return {split: {b: {'total': 0.0, 'delta': 0.0, 'share': 0.0, 'daily': [0.0] * len(dates_p)}
                        for b in SPLIT_BUCKETS[split]} for split in ('device', 'channel')}
    try:
        creds = google_oauth.credentials_from_identity(identity)
        out = {}
        for split in ('device', 'channel'):
            prim = _split_funds(creds, property_ids, p_start, p_end, split, stream_id)
            sec = _split_funds(creds, property_ids, s_start, s_end, split, stream_id)
            by_day = _split_daily_visits(creds, property_ids, p_start, p_end, split, stream_id)
            out[split] = _split_metrics(prim, sec, by_day, dates_p, split)
        return out
    except Exception as e:
        logger.warning('GA4 CONNECTED but device/channel splits unavailable (%s: %s) -- showing zeros',
                       type(e).__name__, e)
        return zeros()


def _bq_splits(request, bqp, primary_code, compare_code, today):
    """Premium device/channel splits from BigQuery -- mirrors ga4_splits."""
    bq, property_ids = bqp
    p_start, p_end, s_start, s_end = _bq_ranges(request, bq, primary_code, compare_code, today)
    dates_p = _range_dates(p_start, p_end)

    def zeros():
        return {split: {b: {'total': 0.0, 'delta': 0.0, 'share': 0.0, 'daily': [0.0] * len(dates_p)}
                        for b in SPLIT_BUCKETS[split]} for split in ('device', 'channel')}
    try:
        out = {}
        for split in ('device', 'channel'):
            prim = _bq_split_totals(bq, property_ids, p_start, p_end, split)
            sec = _bq_split_totals(bq, property_ids, s_start, s_end, split)
            by_day = _bq_split_daily_visits(bq, property_ids, p_start, p_end, split)
            out[split] = _split_metrics(prim, sec, by_day, dates_p, split)
        return out
    except Exception as e:
        logger.warning('Premium (BigQuery) device/channel splits unavailable (%s: %s) -- showing zeros',
                       type(e).__name__, e)
        return zeros()


# Engage: session metrics + ecommerce events. Funnel views and PDP/category
# views come straight from GA4 events (view_item / view_item_list / view_cart /
# begin_checkout / add_shipping_info) -- no page-path config needed. Engagement
# history cards are computed from raw session counts (which sum across properties).
ENGAGE_METRICS = ['sessions', 'engagedSessions', 'userEngagementDuration',
                  'screenPageViews', 'addToCarts', 'ecommercePurchases']
ENGAGE_EVENT_NAMES = ['view_item', 'view_item_list', 'view_cart', 'begin_checkout', 'add_shipping_info']

_ENGAGE_KEYS = ['pdp_views', 'category_pv', 'carts_per_pdp', 'orders_per_pdp', 'bounce_rate',
                'visit_duration', 'shopper_activity', 'pages_per_visit', 'cat_pdp_per_visit',
                'pdp_per_visit', 'cart_views', 'checkout_views', 'billing_views']


def _engage_compute(a):
    """Derive the Engage card values from one period's raw counts."""
    def sd(x, y):
        return x / y if y else 0.0
    sess, eng, dur = a['sessions'], a['engagedSessions'], a['userEngagementDuration']
    pv, carts, orders = a['screenPageViews'], a['addToCarts'], a['ecommercePurchases']
    vi, vl = a['view_item'], a['view_item_list']
    return {
        'pdp_views': vi,                          # view_item events
        'category_pv': vl,                        # view_item_list events
        'carts_per_pdp': sd(carts, vi) * 100,
        'orders_per_pdp': sd(orders, vi) * 100,
        'bounce_rate': sd(sess - eng, sess) * 100,
        'visit_duration': sd(dur, sess),          # avg engagement seconds / session
        'shopper_activity': sd(eng, sess) * 100,  # engagement rate
        'pages_per_visit': sd(pv, sess),
        'cat_pdp_per_visit': sd(vl, sess),
        'pdp_per_visit': sd(vi, sess),
        'cart_views': a['view_cart'],
        'checkout_views': a['begin_checkout'],
        'billing_views': a['add_shipping_info'],
    }


def ga4_engage_metrics(request, primary_code, compare_code, today=None):
    """Engage card values (+ deltas) from real GA4 events/metrics, or None.
    Keys in _ENGAGE_KEYS, each also with a _delta suffix."""
    bqp = _premium_connection(request)
    if bqp is not None:                            # Premium company -> BigQuery
        return _bq_engage_metrics(request, bqp, primary_code, compare_code, today)
    sc = _connected_scope(request)
    if sc is None:
        # DailyActual fallback (best-effort funnel), for a sample-data company only:
        # uploads carry no engagement, so for anyone else it is unavailable.
        if not is_sample_data(request):
            return None
        verts = _scoped_verticals(request)
        today = _da_today(verts, today or timezone.localdate())   # anchor to the latest actual day
        p_start, p_end, s_start, s_end = _ranges(request, primary_code, compare_code, today)
        by_p = _actual_by_day(verts, p_start, p_end)
        if by_p is None:
            return None
        by_s = _actual_by_day(verts, s_start, s_end) or {}
        history = _engage_history(
            lambda a, b: _actual_engage_raw(_period_totals(_actual_by_day(verts, a, b))), today)
        return _engage_payload(_engage_compute(_actual_engage_raw(_period_totals(by_p))),
                               _engage_compute(_actual_engage_raw(_period_totals(by_s))),
                               history)
    identity, property_ids, stream_id = sc
    today = today or timezone.localdate()
    p_start, p_end, s_start, s_end = _ranges(request, primary_code, compare_code, today)

    def zeros():
        return {**{k: 0.0 for k in _ENGAGE_KEYS}, **{k + '_delta': 0.0 for k in _ENGAGE_KEYS}}
    try:
        creds = google_oauth.credentials_from_identity(identity)

        def raw(start, end):
            acc = {m: 0.0 for m in ENGAGE_METRICS}
            acc.update({e: 0.0 for e in ENGAGE_EVENT_NAMES})
            for pid in property_ids:
                t = ga4_data.fetch_totals(creds, pid, start.isoformat(), end.isoformat(),
                                          ENGAGE_METRICS, stream_id=stream_id)
                for m in ENGAGE_METRICS:
                    acc[m] += t.get(m, 0.0)
                ev = ga4_data.fetch_event_counts(creds, pid, start.isoformat(), end.isoformat(),
                                                 ENGAGE_EVENT_NAMES, stream_id=stream_id)
                for e in ENGAGE_EVENT_NAMES:
                    acc[e] += ev.get(e, 0.0)
            return acc

        return _engage_payload(_engage_compute(raw(p_start, p_end)),
                               _engage_compute(raw(s_start, s_end)),
                               _engage_history(raw, today))
    except Exception as e:
        logger.warning('GA4 CONNECTED but engage metrics unavailable (%s: %s) -- showing zeros',
                       type(e).__name__, e)
        return zeros()


def _engage_payload(p_c, s_c, history=None):
    """{key: value, key_delta: pct} for every _ENGAGE_KEYS from two computed periods,
    plus 'history' ({key: [last 4, 8, 13 wks]}) when given."""
    out = {}
    for k in _ENGAGE_KEYS:
        out[k] = p_c[k]
        out[k + '_delta'] = round(((p_c[k] - s_c[k]) / s_c[k] * 100) if s_c[k] else 0.0, 2)
    if history is not None:
        out['history'] = history
    return out


# Engage history cards: each shows its value over these trailing week windows.
HISTORY_WEEKS = (4, 8, 13)
_HISTORY_KEYS = ['bounce_rate', 'visit_duration', 'shopper_activity', 'pages_per_visit',
                 'cat_pdp_per_visit', 'pdp_per_visit']


def _engage_history(raw, today):
    """{key: [value over the last N wks for N in HISTORY_WEEKS]} for the history
    cards. `raw(start, end)` returns one window's Engage raw counts; windows end
    the day before `today` (the provider's anchor)."""
    end = today - datetime.timedelta(days=1)
    windows = [_engage_compute(raw(end - datetime.timedelta(weeks=w) + datetime.timedelta(days=1), end))
               for w in HISTORY_WEEKS]
    return {k: [c[k] for c in windows] for k in _HISTORY_KEYS}


# Period-totals keys the Engage cards need (subset of BigQuery totals).
_ENGAGE_TOTALS_KEYS = ['sessions', 'engagedSessions', 'userEngagementDuration',
                       'screenPageViews', 'addToCarts', 'ecommercePurchases',
                       'view_item', 'view_item_list', 'view_cart', 'begin_checkout',
                       'add_shipping_info']


def _bq_engage_metrics(request, bqp, primary_code, compare_code, today):
    """Premium Engage card values (+ deltas), rollup cache or live -- mirrors ga4_engage_metrics."""
    bq, property_ids = bqp
    p_start, p_end, s_start, s_end = _bq_ranges(request, bq, primary_code, compare_code, today)

    def zeros():
        return {**{k: 0.0 for k in _ENGAGE_KEYS}, **{k + '_delta': 0.0 for k in _ENGAGE_KEYS}}
    try:
        p_c = _engage_compute(_bq_period_totals(bq, property_ids, p_start, p_end, _ENGAGE_TOTALS_KEYS))
        s_c = _engage_compute(_bq_period_totals(bq, property_ids, s_start, s_end, _ENGAGE_TOTALS_KEYS))
        history = _engage_history(
            lambda a, b: _bq_period_totals(bq, property_ids, a, b, _ENGAGE_TOTALS_KEYS),
            _bq_today(bq, today or timezone.localdate()))
        return _engage_payload(p_c, s_c, history)
    except Exception as e:
        logger.warning('Premium (BigQuery) engage metrics unavailable (%s: %s) -- showing zeros',
                       type(e).__name__, e)
        return zeros()


STORY_GA4_METRICS = [
    'sessions', 'totalUsers', 'newUsers', 'engagedSessions', 'userEngagementDuration',
    'screenPageViews', 'addToCarts', 'ecommercePurchases', 'itemsPurchased', 'purchaseRevenue',
]
STORY_EVENT_NAMES = ['view_item', 'view_item_list', 'view_cart', 'begin_checkout', 'add_shipping_info']


def _story_fundamentals(t):
    """Storyboard fundamentals from GA4/BigQuery totals + event counts. Funnel/PDP/
    category views come from real events. single_sku is real on Premium (from the
    item arrays) and a 0.30 approximation on Standard (item-level needs BigQuery)."""
    checkouts = t.get('ecommercePurchases', 0.0)
    single_sku = t.get('single_sku_orders')
    if single_sku is None:
        single_sku = checkouts * 0.30   # item/order-level -> Premium tier
    return dict(
        visitors=t.get('totalUsers', 0.0), new_users=t.get('newUsers', 0.0),
        sessions=t.get('sessions', 0.0),
        engaged=t.get('engagedSessions', 0.0), total_visit_time=t.get('userEngagementDuration', 0.0),
        page_views=t.get('screenPageViews', 0.0), add_to_cart=t.get('addToCarts', 0.0),
        checkouts=checkouts, item_qty=t.get('itemsPurchased', 0.0), revenue=t.get('purchaseRevenue', 0.0),
        category_pv=t.get('view_item_list', 0.0), pdp_pv=t.get('view_item', 0.0),
        cart_views=t.get('view_cart', 0.0), checkout_views=t.get('begin_checkout', 0.0),
        billing_shipping_views=t.get('add_shipping_info', 0.0),
        single_sku=single_sku,
    )


STORY_TOTALS_KEYS = STORY_GA4_METRICS + STORY_EVENT_NAMES


def _story_totals_from_actual(t, estimate=True):
    """STORY totals dict from summed DailyActual fundamentals (_period_totals), so
    the Storyboard's Sales / Visits / Close Rate / AOV and lever rows match Grow
    Sales exactly. Engagement/funnel views are best-effort approximations
    (item/event-level data needs GA4 or BigQuery)."""
    v, o, r = t['visits'], t['orders'], t['sales']
    visitors, carts = t['visitors'], t['carts']
    if not estimate:   # uploads carry no engagement or funnel views: zeros, shown as "—"
        return {'sessions': v, 'totalUsers': visitors, 'newUsers': 0.0, 'engagedSessions': 0.0,
                'userEngagementDuration': 0.0, 'screenPageViews': 0.0, 'addToCarts': carts,
                'ecommercePurchases': o, 'itemsPurchased': t['units'], 'purchaseRevenue': r,
                'view_item': 0.0, 'view_item_list': 0.0, 'view_cart': 0.0, 'begin_checkout': 0.0,
                'add_shipping_info': 0.0}
    return {
        'sessions': v, 'totalUsers': visitors, 'newUsers': visitors * DA_NEW_VISITOR_SHARE,
        'engagedSessions': v * DA_ENGAGED_SESSION_SHARE,
        'userEngagementDuration': v * DA_ENGAGEMENT_SECS,
        'screenPageViews': v * DA_PAGES_PER_SESSION,
        'addToCarts': carts, 'ecommercePurchases': o,
        'itemsPurchased': t['units'], 'purchaseRevenue': r,
        'view_item': v * DA_PDP_PER_SESSION, 'view_item_list': v * DA_PLP_PER_SESSION,
        'view_cart': carts * DA_CARTVIEW_PER_CART, 'begin_checkout': o * DA_CHECKOUT_PER_ORDER,
        'add_shipping_info': o * DA_SHIPPING_PER_ORDER,
    }


def _bq_story_fundamentals(request, bqp, primary_code, compare_code, today):
    """Premium storyboard fundamentals from BigQuery -- mirrors ga4_story_fundamentals.
    single_sku comes from the real purchase item arrays."""
    bq, property_ids = bqp
    p_start, p_end, s_start, s_end = _bq_ranges(request, bq, primary_code, compare_code, today)

    def zeros():
        return _story_fundamentals({}), _story_fundamentals({})
    try:
        def totals(start, end):
            t = _bq_period_totals(bq, property_ids, start, end, STORY_TOTALS_KEYS)
            t['single_sku_orders'] = sum(
                v['single_sku_orders'] for v in _daily_order_item(bq, property_ids, start, end).values())
            return t

        return _story_fundamentals(totals(p_start, p_end)), _story_fundamentals(totals(s_start, s_end))
    except Exception as e:
        logger.warning('Premium (BigQuery) storyboard metrics unavailable (%s: %s) -- showing zeros',
                       type(e).__name__, e)
        return _story_fundamentals({}), _story_fundamentals({})


def ga4_story_fundamentals(request, primary_code, compare_code, today=None):
    bqp = _premium_connection(request)
    if bqp is not None:                            # Premium company -> BigQuery
        return _bq_story_fundamentals(request, bqp, primary_code, compare_code, today)
    sc = _connected_scope(request)
    today = today or timezone.localdate()
    if sc is None:
        # DailyActual fallback (seeded/uploaded actuals) before dummy, mirroring
        # ga4_rows so the Storyboard matches Grow Sales / Pipeline for the same scope.
        verts = _scoped_verticals(request)
        today = _da_today(verts, today)          # anchor to the latest actual day
        p_start, p_end, s_start, s_end = _ranges(request, primary_code, compare_code, today)
        est = is_sample_data(request)
        by_p = _actual_by_day(verts, p_start, p_end, est)
        if by_p is None:
            # Actuals exist, just none in this period: zeros, never sample data.
            return (_story_fundamentals({}), _story_fundamentals({})) if _scope_has_actuals(request) else None

        by_s = _actual_by_day(verts, s_start, s_end, est) or {}
        return (_story_fundamentals(_story_totals_from_actual(_period_totals(by_p), est)),
                _story_fundamentals(_story_totals_from_actual(_period_totals(by_s), est)))
    identity, property_ids, stream_id = sc
    p_start, p_end, s_start, s_end = _ranges(request, primary_code, compare_code, today)

    def zeros():
        return _story_fundamentals({}), _story_fundamentals({})
    try:
        creds = google_oauth.credentials_from_identity(identity)

        def totals(start, end):
            total = {m: 0.0 for m in STORY_GA4_METRICS}
            total.update({e: 0.0 for e in STORY_EVENT_NAMES})
            for pid in property_ids:
                t = ga4_data.fetch_totals(creds, pid, start.isoformat(), end.isoformat(),
                                          STORY_GA4_METRICS, stream_id=stream_id)
                for m in STORY_GA4_METRICS:
                    total[m] += t.get(m, 0.0)
                ev = ga4_data.fetch_event_counts(creds, pid, start.isoformat(), end.isoformat(),
                                                 STORY_EVENT_NAMES, stream_id=stream_id)
                for e in STORY_EVENT_NAMES:
                    total[e] += ev.get(e, 0.0)
            return total

        return _story_fundamentals(totals(p_start, p_end)), _story_fundamentals(totals(s_start, s_end))
    except Exception as e:
        logger.warning('GA4 CONNECTED but storyboard metrics unavailable (%s: %s) -- showing zeros',
                       type(e).__name__, e)
        return zeros()


def ga4_segments(request, primary_code, compare_code, today=None):
    """Per-device and per-channel fundamentals for the changeplots, or None.

    {'device': {'Desktop': {'p': {funds}, 's': {funds}}, ...}, 'channel': {...}}
    """
    bqp = _premium_connection(request)
    if bqp is not None:                            # Premium company -> BigQuery
        return _bq_segments(request, bqp, primary_code, compare_code, today)
    sc = _connected_scope(request)
    if sc is None:
        # Uploaded actuals carry no device or channel: unavailable, never a fixed mix (B-01, B9).
        return None
    identity, property_ids, stream_id = sc
    today = today or timezone.localdate()
    p_start, p_end, s_start, s_end = _ranges(request, primary_code, compare_code, today)

    def zeros():
        out = {}
        for split, disp in (('device', DEVICE_DISPLAY), ('channel', CHANNEL_DISPLAY)):
            out[split] = {disp[b]: {'p': {k: 0.0 for k in _FUND_KEYS}, 's': {k: 0.0 for k in _FUND_KEYS}}
                          for b in SPLIT_BUCKETS[split]}
        return out
    try:
        creds = google_oauth.credentials_from_identity(identity)
        out = {}
        for split, disp in (('device', DEVICE_DISPLAY), ('channel', CHANNEL_DISPLAY)):
            prim = _split_funds(creds, property_ids, p_start, p_end, split, stream_id)
            sec = _split_funds(creds, property_ids, s_start, s_end, split, stream_id)
            out[split] = {disp[b]: {'p': prim[b], 's': sec[b]} for b in SPLIT_BUCKETS[split]}
        return out
    except Exception as e:
        logger.warning('GA4 CONNECTED but changeplot segments unavailable (%s: %s) -- showing zeros',
                       type(e).__name__, e)
        return zeros()


def _accumulate_daily(out, by_day):
    """Fold a {'YYYYMMDD': fundamentals} dict into the pipeline actuals map."""
    for day, rec in by_day.items():
        iso = f'{day[:4]}-{day[4:6]}-{day[6:8]}'
        acc = out.setdefault(iso, {'revenue': 0.0, 'visits': 0, 'orders': 0})
        acc['revenue'] += float(rec.get('sales', 0) or 0)
        acc['visits'] += int(rec.get('visits', 0) or 0)
        acc['orders'] += int(rec.get('orders', 0) or 0)
    return out


def ga4_daily_actuals(request, start, end):
    """{'YYYY-MM-DD': {'revenue': float, 'visits': int, 'orders': int}} of actual
    daily performance for the scoped company over [start, end], or None when the
    scope isn't connected. Used by the Project Pipeline Value so actual revenue
    comes from live analytics instead of uploaded DailyActual rows.

    Source by tier: **Premium -> BigQuery** (faster, no API rate limits; and later
    the daily rollup cache); **Standard -> GA4 Data API** (subject to GA4 API rate
    limits/latency -- the upgrade path to Premium)."""
    bqp = _premium_connection(request)
    if bqp is not None:
        return _bq_daily_actuals(bqp, start, end)
    sc = _connected_scope(request)
    if sc is None:
        return None
    identity, property_ids, stream_id = sc
    try:
        creds = google_oauth.credentials_from_identity(identity)
        out = {}
        for pid in property_ids:
            _accumulate_daily(out, ga4_data.fetch_daily_fundamentals(
                creds, pid, start.isoformat(), end.isoformat(), stream_id=stream_id))
        return out
    except Exception as e:
        logger.warning('PPM pipeline: GA4 daily actuals unavailable (%s: %s) -- using uploaded actuals',
                       type(e).__name__, e)
        return None


def _bq_daily_actuals(bqp, start, end):
    """Premium pipeline actuals -- rollup cache when it covers the range, else a
    live BigQuery scan. Summed across the company's datasets, keyed by iso date."""
    bq, property_ids = bqp
    try:
        out = {}
        for day, rec in _daily_fundamentals(bq, property_ids, start, end).items():
            iso = f'{day[:4]}-{day[4:6]}-{day[6:8]}'
            out[iso] = {'revenue': float(rec.get('sales', 0) or 0),
                        'visits': int(rec.get('visits', 0) or 0),
                        'orders': int(rec.get('orders', 0) or 0)}
        return out
    except Exception as e:
        logger.warning('PPM pipeline: Premium actuals unavailable (%s: %s) -- using uploaded actuals',
                       type(e).__name__, e)
        return None


def baseline_status(request, business_unit):
    """Why a BU can/can't auto-fill baselines, WITHOUT any network call. Connectable:
    'premium' (BigQuery) / 'standard' (GA4) / 'dailyactual' (seeded/uploaded actuals).
    Blocked: 'no-access' / 'no-property' / 'no-oauth' / 'not-signed-in' / 'no-data'."""
    from business_unit.models import BigQueryConnection
    from business_unit.access import can_access_company, allowed_bu_ids
    from app.models import DailyActual
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated:
        return 'no-access'
    company = business_unit.company
    if not can_access_company(user, company):
        return 'no-access'
    allowed = allowed_bu_ids(user, company)            # None = all
    if allowed is not None and business_unit.id not in allowed:
        return 'no-access'
    bq = BigQueryConnection.objects.filter(company=company).first()
    if bq and bq.service_account_json:
        return 'premium'
    pid = getattr(business_unit, 'ga4_property_id', '')
    if pid and google_oauth.is_enabled() and getattr(user, 'google_identity', None):
        return 'standard'
    if DailyActual.objects.filter(vertical=business_unit).exists():
        return 'dailyactual'                           # seeded/uploaded actuals
    if not pid:
        return 'no-property'
    if not google_oauth.is_enabled():
        return 'no-oauth'
    return 'not-signed-in'


def scope_weekly_levers(request, days=365):
    """{lever: [weekly levels, oldest->newest]} over the last `days` for the top-bar
    scope (its business units' daily fundamentals summed), or None without data.
    Same weekly buckets the estimator's plausibility gauge uses; Insights measures
    each lever's move against them."""
    from project.services import impact
    daily = {}
    for bu in _scoped_verticals(request):
        for day, rec in (baseline_daily_for_bu(request, bu, days) or {}).items():
            acc = daily.setdefault(day, dict.fromkeys(rec, 0.0))
            for k, v in rec.items():
                acc[k] = acc.get(k, 0.0) + float(v or 0)
    b = impact.baselines_from_daily(daily, days) if daily else None
    return b['weekly'] if b else None


def baseline_daily_for_bu(request, business_unit, days, end=None):
    """{'YYYY-MM-DD': fundamentals} summed for ONE business unit over the last
    `days` (through `end`, default yesterday), or None when it isn't connected /
    the user can't read it / the fetch fails. Driven by the intake form's chosen
    Business Unit, not the top-bar scope. Fundamentals keys: visits, visitors,
    new_visitors, carts, orders, units, sales."""
    status = baseline_status(request, business_unit)
    if status not in ('premium', 'standard', 'dailyactual'):
        return None
    pid = getattr(business_unit, 'ga4_property_id', '')
    company = business_unit.company
    end = end or (timezone.localdate() - datetime.timedelta(days=1))
    start = end - datetime.timedelta(days=days - 1)

    if status == 'dailyactual':
        by_day = _actual_by_day([business_unit], start, end,
                                is_sample_company(business_unit.company_id))   # {'YYYYMMDD': fund}
        if not by_day:
            return None
        return {f'{k[:4]}-{k[4:6]}-{k[6:8]}': rec for k, rec in by_day.items()}

    if status == 'premium':
        from business_unit.models import BigQueryConnection
        bq = BigQueryConnection.objects.filter(company=company).first()
        try:
            out = {}
            for day, rec in _daily_fundamentals(bq, [pid], start, end).items():
                out[f'{day[:4]}-{day[4:6]}-{day[6:8]}'] = rec
            return out
        except Exception as e:
            logger.warning('estimator baseline: Premium fundamentals unavailable (%s: %s)',
                           type(e).__name__, e)
            return None

    identity = getattr(request.user, 'google_identity', None)
    try:
        creds = google_oauth.credentials_from_identity(identity)
        out = {}
        for day, rec in ga4_data.fetch_daily_fundamentals(
                creds, pid, start.isoformat(), end.isoformat()).items():
            out[f'{day[:4]}-{day[4:6]}-{day[6:8]}'] = rec
        return out
    except Exception as e:
        logger.warning('estimator baseline: GA4 fundamentals unavailable (%s: %s)',
                       type(e).__name__, e)
        return None


def verdict_sentence(verdict, share):
    """Descriptive sentence for a Realized Performance verdict. LMDI shows how much
    of the observed change came through each driver, not that the project caused
    it, so no wording claims the project worked."""
    pct = f"{max(share or 0, 0) * 100:.0f}%"
    return {
        'meaningful': (f"Sales increased, and this project's targeted driver accounted for {pct} of the "
                       "observed change. This does not establish that the project caused the improvement."),
        'short': (f"Sales increased, and this project's targeted driver accounted for {pct} of the "
                  "observed change, but the driver moved well short of plan. This does not establish "
                  "that the project caused the improvement."),
        'not_mainly': (f"Sales increased mostly through other drivers; this project's targeted driver "
                       f"accounted for {pct} of the observed change."),
        'offset': "The targeted driver improved, but other drivers offset it, so overall sales didn't grow.",
        'partial': (f"The result is mixed: this project's targeted driver accounted for {pct} of the "
                    "observed change, and other drivers the rest. This does not establish that the "
                    "project caused the improvement."),
        'no_gain': "Sales did not grow, and the targeted driver did not improve.",
    }.get(verdict, "The result is mixed — see the breakdown below.")


def realized_perf_for_project(request, project, measure_days=30):
    """Post-launch realized performance for a completed project, or a status dict.
    Compares the project's targeted lever + sales over a post-ramp measurement
    window vs the matching pre-launch window, via the project's data tier
    (BigQuery / GA4 / DailyActual). Returns None when it can't be computed."""
    from project.services import impact
    launch = getattr(project, 'target_completion', None)
    bu = getattr(project, 'vertical', None)
    lever = getattr(project, 'lever', '') or ''
    if not launch or not bu or lever not in impact.LEVER_KEYS:
        return {'ok': False, 'reason': 'no-estimate'}
    ramp = int(getattr(project, 'ramp_days', 30) or 30)
    ramp_end = launch + datetime.timedelta(days=ramp)
    post = (ramp_end, ramp_end + datetime.timedelta(days=measure_days - 1))
    base = (launch - datetime.timedelta(days=measure_days), launch - datetime.timedelta(days=1))
    today = timezone.localdate()
    if post[1] >= today:
        return {'ok': False, 'reason': 'pending', 'ready_on': post[1]}   # window not elapsed yet

    span_days = (post[1] - base[0]).days + 1
    daily = baseline_daily_for_bu(request, bu, span_days, end=post[1])   # {'YYYY-MM-DD': fund}
    if not daily:
        return {'ok': False, 'reason': 'no-data'}

    def _sum(s, e):
        tot = {k: 0.0 for k in _FUND_KEYS}
        for iso, fund in daily.items():
            d = datetime.date.fromisoformat(iso)
            if s <= d <= e:
                for k in _FUND_KEYS:
                    tot[k] += fund.get(k, 0.0)
        return tot

    before, after = _sum(*base), _sum(*post)
    planned = None
    if project.target_from and project.target_to and float(project.target_from) != 0:
        planned = (float(project.target_to) - float(project.target_from)) / float(project.target_from)
    rp = impact.realized_performance(before, after, lever, planned_pct=planned)
    rp.update({'ok': True, 'lever': lever, 'lever_label': impact.LEVERS[lever][0],
               'base_start': base[0], 'base_end': base[1], 'post_start': post[0], 'post_end': post[1],
               # display percentages (the raw values are fractions)
               'perf_pct_disp': rp['perf_pct'] * 100, 'share_disp': rp['share'] * 100,
               'actual_lever_disp': rp['actual_lever_pct'] * 100,
               'planned_disp': (planned * 100) if planned is not None else None})

    # ---- chart-ready data (mirrors the prototype's Realized Performance tab) ----
    aee_color = {'attract_traffic': '#3FC9E0', 'engage_customers': '#ECB752', 'expand_purchase': '#55C892'}
    items = sorted(daily.items())                                # (iso, fundamentals)
    dates = [iso for iso, _ in items]
    sales = [f.get('sales', 0.0) for _, f in items]
    roll = [sum(sales[max(0, i - 6):i + 1]) / len(sales[max(0, i - 6):i + 1]) for i in range(len(sales))]

    def _idx(d):
        for i, iso in enumerate(dates):
            if datetime.date.fromisoformat(iso) >= d:
                return i
        return max(0, len(dates) - 1)

    # Descending so the biggest POSITIVE contributions sit at the top of the
    # horizontal bar (Chart.js draws index 0 at the top).
    contrib = sorted(
        ({'label': impact.LEVERS[k][0], 'value': round(rp['contrib'].get(k, 0.0)),
          'color': aee_color.get(impact.LEVERS[k][1], '#9B7FE0'), 'is_target': (k == lever)}
         for k in impact.LEVER_KEYS), key=lambda c: c['value'], reverse=True)
    rp['chart'] = {
        'labels': [d[5:] for d in dates],                        # MM-DD
        'sales': [round(x) for x in roll],
        'baseline': round(before['sales'] / measure_days),       # per-day pre-launch avg
        'post_avg': round(after['sales'] / measure_days),        # per-day post-launch avg
        'base_s_i': _idx(base[0]), 'base_e_i': _idx(base[1]),    # baseline (pre-launch) period
        'launch_i': _idx(launch),                                # go-live
        'ramp_i': _idx(ramp_end),                                # full-ramp
        'post_s_i': _idx(post[0]), 'post_e_i': _idx(post[1]),   # post-ramp measurement window
        'launch_date': launch.strftime('%b %-d'),
        'contrib': contrib,
    }

    def _usd_fin(v):                                             # US finance: negatives in ()
        v = round(float(v or 0))
        return f'(${abs(v):,})' if v < 0 else f'${v:,}'
    rp.update({'delta_disp': _usd_fin(rp['delta']), 'lever_contrib_disp': _usd_fin(rp['lever_contrib']),
               'predicted_disp': _usd_fin(rp['predicted']) if rp['predicted'] is not None else None,
               'residual_disp': _usd_fin(rp['residual'])})
    # Pre- vs post-launch daily sales averages, shown under the sales chart title.
    rp['pre_avg_disp'] = _usd_fin(before['sales'] / measure_days)
    rp['post_avg_disp'] = _usd_fin(after['sales'] / measure_days)

    # Plain-English one-liner. LMDI is descriptive: it says how much of the observed
    # change came through each driver, not that the project caused it, so the
    # wording describes drivers and never claims the project worked.
    delta = rp['delta']
    verb = 'rose' if delta > 0 else ('fell' if delta < 0 else 'held flat')
    mag = f"${abs(round(delta)):,}"
    summary = (f"Sales {verb} {mag} in the {measure_days} days after launch" if delta
               else f"Sales held flat in the {measure_days} days after launch")
    annual = float(getattr(project, 'value', 0) or 0)
    if annual > 0:
        window_proj = round(impact.annual_value_over(annual, post[0], measure_days))
        summary += f", vs a projected gain of ${window_proj:,}"
    summary += '. ' + verdict_sentence(rp['verdict'], rp['share'])
    if rp.get('attainment') is not None and planned:
        summary += (f" Its lever moved {rp['actual_lever_pct'] * 100:+.1f}% against a planned "
                    f"{planned * 100:+.1f}% ({max(rp['attainment'], 0) * 100:.0f}% of plan).")
    rp['plain_summary'] = summary

    # Projection vs actual over the measurement window: gross (undiscounted),
    # plausibility-discounted ("Expected"), and the actual sales change.
    s0 = float(getattr(project, 's0_annual', 0) or 0)
    pf = float(getattr(project, 'plausibility_factor', 1) or 1)
    if s0 > 0 and planned is not None:
        frac = measure_days / 365.0
        gross_annual = s0 * planned
        base_sales = float(before['sales'])             # expected period sales without the project
        rp['proj'] = {
            'window_days': measure_days,
            'gross': _usd_fin(base_sales + gross_annual * frac),        # total = baseline + gross lift
            'discounted': _usd_fin(base_sales + gross_annual * pf * frac),  # total = baseline + risk-adj lift
            'actual': _usd_fin(after['sales']),         # actual total sales in the window
        }
    return rp


def ga4_item_metrics(request, primary_code, compare_code, today=None):
    """Premium-only item/order-level + per-category metrics for Expand Purchases.

    {'p': {orders, unique_skus_per_order, single_sku_orders}, 's': {...},
     'categories': {'p': {cat: {orders, units, sales}}, 's': {...}}}

    Returns None for Standard/dummy companies (the GA4 Data API can't produce
    item/order-level detail -> those stay Premium-gated)."""
    bqp = _premium_connection(request)
    if bqp is None:
        return None
    bq, property_ids = bqp
    p_start, p_end, s_start, s_end = _bq_ranges(request, bq, primary_code, compare_code, today)
    try:
        def order_item(start, end):
            orders = skus_weighted = single = 0.0
            for v in _daily_order_item(bq, property_ids, start, end).values():
                orders += v['orders']
                single += v['single_sku_orders']
                skus_weighted += v['unique_skus_per_order'] * v['orders']   # re-weight to aggregate
            return {'orders': orders, 'single_sku_orders': single,
                    'unique_skus_per_order': (skus_weighted / orders) if orders else 0.0}

        def categories(start, end):
            acc = {}
            for cmap in _daily_category(bq, property_ids, start, end).values():
                for cat, m in cmap.items():
                    a = acc.setdefault(cat, {'orders': 0.0, 'units': 0.0, 'sales': 0.0})
                    for k in ('orders', 'units', 'sales'):
                        a[k] += m[k]
            return acc

        return {'p': order_item(p_start, p_end), 's': order_item(s_start, s_end),
                'categories': {'p': categories(p_start, p_end), 's': categories(s_start, s_end)}}
    except Exception as e:
        logger.warning('Premium (BigQuery) item/category metrics unavailable (%s: %s) -- showing zeros',
                       type(e).__name__, e)
        return {'p': {}, 's': {}, 'categories': {'p': {}, 's': {}}}


def _bq_segments(request, bqp, primary_code, compare_code, today):
    """Premium per-device/per-channel changeplot segments (rollup cache or live)."""
    bq, property_ids = bqp
    p_start, p_end, s_start, s_end = _bq_ranges(request, bq, primary_code, compare_code, today)

    def zeros():
        out = {}
        for split, disp in (('device', DEVICE_DISPLAY), ('channel', CHANNEL_DISPLAY)):
            out[split] = {disp[b]: {'p': {k: 0.0 for k in _FUND_KEYS}, 's': {k: 0.0 for k in _FUND_KEYS}}
                          for b in SPLIT_BUCKETS[split]}
        return out
    try:
        out = {}
        for split, disp in (('device', DEVICE_DISPLAY), ('channel', CHANNEL_DISPLAY)):
            prim = _bq_split_totals(bq, property_ids, p_start, p_end, split)
            sec = _bq_split_totals(bq, property_ids, s_start, s_end, split)
            out[split] = {disp[b]: {'p': prim[b], 's': sec[b]} for b in SPLIT_BUCKETS[split]}
        return out
    except Exception as e:
        logger.warning('Premium (BigQuery) changeplot segments unavailable (%s: %s) -- showing zeros',
                       type(e).__name__, e)
        return zeros()
