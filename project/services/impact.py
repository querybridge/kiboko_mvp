"""Impact estimation — the auto-derived "Kiboko estimated impact" + algorithmic
priority, folded in from prototypes/impact_estimation (backtest excluded).

A project targets ONE lever, moving it From -> To. Because Sales is the product
of the six levers, that raises Sales by the same %. We discount for speed (ramp +
in-year timing), certainty (capability), plausibility (how far the target sits
outside the lever's own history), and effort, into a rank-able raw priority.

The final project score = average of the anonymous VOTE (5 value/risk criteria)
and the ALGORITHMIC score (this raw, normalized 0-10 relative to the backlog).
The two are never shown separately (blended so a HiPPO can't pressure the vote up
to rescue a low-impact vanity project). See docs/impact_estimation_spec.md.
"""
from __future__ import annotations

import math
from datetime import date, timedelta

from django.utils import timezone

# lever key -> (label, AEE element, GA4-metric description)
LEVERS = {
    'visitors':           ('Visitors',             'attract_traffic'),
    'visits_per_visitor': ('Visits per Visitor',   'attract_traffic'),
    'cart_creation':      ('Cart Creation Rate',   'engage_customers'),
    'cart_completion':    ('Cart Completion Rate', 'engage_customers'),
    'units_per_order':    ('Units per Order',      'expand_purchase'),
    'avg_unit_price':     ('Avg Unit Price',       'expand_purchase'),
}
LEVER_KEYS = list(LEVERS)
LEVERS_BY_AEE = {}
for _k, (_lbl, _aee) in LEVERS.items():
    LEVERS_BY_AEE.setdefault(_aee, []).append(_k)

# Capability to Complete (developer) -> confidence multiplier.
CAPABILITY = {
    'fully':   ('Fully capable in-house', 1.00),
    'mostly':  ('Mostly capable',         0.85),
    'stretch': ('Partially / stretch',    0.65),
    'new':     ('Needs new capability',   0.40),
    'unable':  ('Not currently capable',  0.20),
}
CAPABILITY_KEYS = list(CAPABILITY)
# Effort t-shirt size -> cost proxy (score divisor).
LOE_COST = {'XXS': 0.5, 'XS': 0.7, 'S': 1.0, 'M': 1.4, 'L': 2.0, 'XL': 2.8, 'XXL': 3.6}

DEFAULT_MARGIN = 0.35


def days_in_year(year_end):
    """Days in the 12 months ending `year_end`: 366 when they include a Feb 29
    (Dec 31, 2028 -> 366), else 365. Realization and ongoing-cost prorating
    divide by this, so a leap year is not counted as 365 days."""
    try:
        prev = year_end.replace(year=year_end.year - 1)
    except ValueError:                       # year_end is Feb 29
        prev = year_end.replace(year=year_end.year - 1, day=28)
    return (year_end - prev).days

# Minimum weekly history needed before the plausibility gauge is meaningful.
PLAUSIBILITY_MIN_WEEKS = 3


def levers_from_metrics(m):
    """Derive the six lever levels + sales from raw GA4 aggregates."""
    users = float(m.get('users') or 0) or 1e-9
    sessions = float(m.get('sessions') or 0) or 1e-9
    carts = float(m.get('add_to_carts') or 0) or 1e-9
    orders = float(m.get('transactions') or 0) or 1e-9
    items = float(m.get('items') or 0) or 1e-9
    revenue = float(m.get('revenue') or 0)
    return {
        'visitors': users, 'visits_per_visitor': sessions / users,
        'cart_creation': carts / sessions, 'cart_completion': orders / carts,
        'units_per_order': items / orders, 'avg_unit_price': revenue / items,
        'sales': revenue,
    }


_FUND_KEYS = ('visits', 'visitors', 'new_visitors', 'carts', 'orders', 'units', 'sales')


def _metrics_from_fund(f):
    """Adapt a GA4 'fundamentals' dict to levers_from_metrics' expected keys."""
    return {'users': f.get('visitors', 0), 'sessions': f.get('visits', 0),
            'add_to_carts': f.get('carts', 0), 'transactions': f.get('orders', 0),
            'items': f.get('units', 0), 'revenue': f.get('sales', 0)}


def _sum_fund(recs):
    tot = {k: 0.0 for k in _FUND_KEYS}
    for r in recs:
        for k in _FUND_KEYS:
            tot[k] += float(r.get(k, 0) or 0)
    return tot


def _perday_levers(recs):
    """Per-day lever levels for a set of daily fundamentals. Counts/flows are
    averaged per day so flow levers (visitors, visits) are window-invariant and
    comparable across a 90-day baseline vs 7-day weekly buckets; ratio levers are
    unchanged (per-day cancels in the ratio)."""
    n = len(recs) or 1
    agg = _sum_fund(recs)
    perday = {k: v / n for k, v in agg.items()}
    return levers_from_metrics(_metrics_from_fund(perday))


# The counts each lever is computed from. A lever whose counts are all zero in the
# window is not measured by the data (e.g. a revenue-only upload): the 1e-9 guards
# in levers_from_metrics would otherwise report it as 0, 1.0 or sales / 1e-9.
LEVER_INPUTS = {'visitors': ('visitors',), 'visits_per_visitor': ('visits', 'visitors'),
                'cart_creation': ('carts', 'visits'), 'cart_completion': ('orders', 'carts'),
                'units_per_order': ('units', 'orders'), 'avg_unit_price': ('units', 'sales')}


def baselines_from_daily(daily, window_days, year_end=None):
    """Turn {'YYYY-MM-DD': fundamentals} into estimator baselines:
      levels     -- {lever: current level} over the last `window_days`
      s0_annual  -- annualized sales from that window: average daily sales x the
                    days in the fiscal year being scored (366 in a leap year)
      weekly     -- {lever: [weekly levels, oldest->newest]} for plausibility
      window_days-- actual days used
      measured   -- {lever: True if the window's data carries the counts it needs}
    Returns None if there's no data."""
    items = sorted(daily.items())                 # (iso, fund) oldest -> newest
    if not items:
        return None
    recs = [r for _iso, r in items]
    win = recs[-window_days:] if window_days else recs
    ndays = len(win) or 1
    levers = _perday_levers(win)                          # per-day baseline levels
    year_end = year_end or date(timezone.localdate().year, 12, 31)
    s0_annual = (_sum_fund(win)['sales'] / ndays) * days_in_year(year_end)

    # 7-day buckets aligned to the most recent day, up to 52 weeks, oldest->newest.
    weeks, i = [], len(recs)
    while i > 0 and len(weeks) < 52:
        weeks.append(recs[max(0, i - 7):i])
        i -= 7
    weeks.reverse()
    weekly = {k: [] for k in LEVER_KEYS}
    for chunk in weeks:
        lv = _perday_levers(chunk)                        # per-day -> same scale as baseline
        for k in LEVER_KEYS:
            weekly[k].append(lv[k])

    tot = _sum_fund(win)
    measured = {k: all(float(tot.get(f) or 0) > 0 for f in LEVER_INPUTS[k]) for k in LEVER_KEYS}
    return {'levels': {k: levers[k] for k in LEVER_KEYS},
            's0_annual': s0_annual, 'weekly': weekly, 'window_days': ndays, 'measured': measured}


def value_from_adjustments(s0_annual, current_levels, expected_levels):
    """Adjusted gross annual revenue impact from the six-lever composition:
    revenue = s0 x product(expected_k / current_k), so the delta is
    s0 x (product of ratios) - s0. Lets an analyst move one or more levers
    (e.g. cart completion up AND avg unit price down) and get the net value.
    Unchanged levers default to their current level (ratio 1)."""
    s0 = float(s0_annual or 0)
    mult = 1.0
    for k in LEVER_KEYS:
        cur = float((current_levels or {}).get(k) or 0)
        if cur <= 0:
            continue
        exp = expected_levels.get(k) if expected_levels else None
        exp = float(exp) if exp not in (None, '') else cur
        mult *= exp / cur
    return s0 * mult - s0


def _log_mean(a, b):
    """Logarithmic mean; L(a,a)=a. Makes LMDI contributions sum exactly."""
    a, b = float(a), float(b)
    if a <= 0 or b <= 0:
        return 0.0
    return a if a == b else (b - a) / (math.log(b) - math.log(a))


def lmdi_decompose(before, after):
    """Split the ACTUAL sales change (after - before) into exact per-lever dollar
    contributions (LMDI-I): sum(contrib) == delta. Inputs are GA4 'fundamentals'
    dicts. Returns {'delta', 'contrib': {lever: $}, 'residual'}."""
    lb = levers_from_metrics(_metrics_from_fund(before))
    la = levers_from_metrics(_metrics_from_fund(after))
    lm = _log_mean(lb['sales'], la['sales'])
    contrib = {}
    for k in LEVER_KEYS:
        a, b = lb[k], la[k]
        contrib[k] = lm * math.log(b / a) if (a > 0 and b > 0) else 0.0
    delta = la['sales'] - lb['sales']
    return {'delta': delta, 'contrib': contrib, 'residual': delta - sum(contrib.values())}


# A project that drove the gain but moved its lever by less than this share of
# the planned move is judged "fell short", not "it worked".
ATTAINMENT_FLOOR = 0.5


def classify_realized(delta, share, actual_lever_pct, attainment=None):
    """Verdict for a realized result. The 15% and 40% share thresholds and the four
    named verdicts are the method's; 'partial' (a gain with the driver behind 15-40%
    of it) and 'no_gain' (no gain and no lever improvement) name the two cases that
    used to fall through to 'mixed'. With the LMDI signs (a lever's contribution has
    the sign of its move), every input lands in a named verdict; 'mixed' is kept as
    a defensive fallback."""
    if delta > 0 and share > 0.40 and actual_lever_pct > 0:
        # It drove the gain; but a fraction of what was promised isn't a success.
        return 'short' if attainment is not None and attainment < ATTAINMENT_FLOOR else 'meaningful'
    if delta > 0 and share < 0.15:
        return 'not_mainly'
    if delta <= 0 and actual_lever_pct > 0:
        return 'offset'
    if delta > 0 and actual_lever_pct > 0:
        return 'partial'
    if delta <= 0:
        return 'no_gain'
    return 'mixed'


def realized_performance(before, after, lever, planned_pct=None):
    """Post-launch back-half: did performance move, and was it this project's lever?
    `before`/`after` are fundamentals for the pre-launch baseline vs the post-ramp
    measurement window. Returns the sales delta, the lever's LMDI contribution +
    share, its actual % move, estimate-vs-actual (attainment = actual / planned
    lever move), and a verdict."""
    dec = lmdi_decompose(before, after)
    lb = levers_from_metrics(_metrics_from_fund(before))
    la = levers_from_metrics(_metrics_from_fund(after))
    base_sales = lb['sales']
    perf_pct = dec['delta'] / base_sales if base_sales else 0.0
    lever_contrib = dec['contrib'].get(lever, 0.0)
    share = lever_contrib / dec['delta'] if abs(dec['delta']) > 1e-9 else 0.0
    actual_lever_pct = (la[lever] / lb[lever] - 1) if lb.get(lever) else 0.0
    predicted = base_sales * planned_pct if planned_pct is not None else None
    # How much of the promised lever move actually happened (1.0 = exactly as planned).
    attainment = (actual_lever_pct / planned_pct) if planned_pct else None
    verdict = classify_realized(dec['delta'], share, actual_lever_pct, attainment)
    return {
        'delta': dec['delta'], 'perf_pct': perf_pct, 'lever_contrib': lever_contrib,
        'share': share, 'actual_lever_pct': actual_lever_pct, 'planned_pct': planned_pct,
        'predicted': predicted, 'residual': dec['residual'], 'verdict': verdict, 'attainment': attainment,
        'contrib': dec['contrib'], 'base_sales': base_sales,
    }


def scoring_year_end(launch, today):
    """The fiscal year a project is scored over: this year, or, when go-live falls
    after this year's end, the go-live year (M-03 interim rule). Without it a
    next-year project realizes nothing this year and its score inverts."""
    year_end = date(today.year, 12, 31)
    if launch is not None and launch > year_end:
        year_end = date(launch.year, 12, 31)
    return year_end


def realized_fraction(launch, ramp_days, today=None, year_end=None):
    """Average effectiveness across the fiscal year with a linear ramp."""
    today = today or timezone.localdate()
    year_end = year_end or scoring_year_end(launch, today)
    if launch is None:
        launch = today
    start = max(launch, today)
    if start > year_end:
        return 0.0
    ramp = max(1, int(ramp_days or 1))
    total = 0.0
    d = start
    while d <= year_end:
        total += min(1.0, max(0, (d - launch).days) / ramp)
        d += timedelta(days=1)
    return total / days_in_year(year_end)


def ramp_factor(launch, ramp_days, day):
    """Share of full effect on `day`: 0 on go-live, rising evenly to 1 after
    `ramp_days` (the same ramp realized_fraction averages). A project without a
    go-live date counts as fully ramped."""
    if launch is None:
        return 1.0
    if day < launch:
        return 0.0
    return min(1.0, (day - launch).days / max(1, int(ramp_days or 1)))


def expected_attainment(project):
    """Share of a project's value the forecast expects it to deliver once fully
    ramped: capability to complete x target plausibility, the same discounts as
    the estimator's expected value."""
    cap = CAPABILITY.get(project.capability or 'mostly', CAPABILITY['mostly'])[1]
    return cap * float(project.plausibility_factor or 1.0)


def forecast_daily_value(project, day):
    """A project's expected sales lift on `day`, for the forecast: its annual
    value spread over the days of that calendar year (366 in a leap year), ramped
    from go-live and discounted by expected attainment, so a launch never counts
    in full on day one or at face value, and a fully ramped year adds exactly the
    annual value x attainment, matching the score."""
    if not project.value:
        return 0.0
    return (float(project.value) / days_in_year(date(day.year, 12, 31))
            * ramp_factor(project.target_completion, project.ramp_days, day)
            * expected_attainment(project))


def annual_value_over(annual, start, days):
    """An annual amount accrued over `days` days from `start`, each day counting
    1/(days in its calendar year): the per-day basis the forecast uses."""
    return sum(float(annual) / days_in_year(date(d.year, 12, 31))
               for d in (start + timedelta(days=i) for i in range(int(days))))


def forecast_value_between(project, start, end):
    """Sum of forecast_daily_value over [start, end]."""
    total, d = 0.0, start
    while d <= end:
        total += forecast_daily_value(project, d)
        d += timedelta(days=1)
    return total


# Diminishing returns on a stretch target. Within one normal weekly swing (z <= 1)
# the gain counts in full; beyond it each further step of stretch earns less,
# following a logarithm: credited stretch = 1 + K * ln(1 + (z - 1) / K). Its rate
# of change, K / (K + z - 1), is 1 at z = 1 (no kink) and falls toward 0 but never
# below it, so a bigger target always adds value, just more slowly. K sets how
# quickly returns diminish (larger = more generous).
DIMINISHING_K = 1.0


def diminishing_factor(z, k=DIMINISHING_K):
    """Share of the gross gain credited for a target `z` weekly swings above the
    current level: credited stretch / z. 1.0 when z <= 1."""
    import math
    if z <= 1.0:
        return 1.0
    return (1.0 + k * math.log1p((z - 1.0) / k)) / z


def plausibility(target, levels, center=None):
    """How plausible is `target` given the lever's recent weekly `levels`?
    Distance is measured from `center` (the current level / baseline, a volume-
    weighted rate) in units of weekly volatility, so the gauge references the same
    number the baseline shows; `center` falls back to the weekly mean when None.
    Returns z-score, weeks reached, band, gauge position, and a risk factor P
    (diminishing_factor: risk-adjusted value never falls as the target rises,
    it just grows more slowly). Empty history -> neutral P=1."""
    vals = [float(x) for x in (levels or []) if x == x]
    if len(vals) < PLAUSIBILITY_MIN_WEEKS:
        return {'ok': False, 'factor': 1.0}
    import statistics as _s
    mean = _s.fmean(vals)
    ref = float(center) if center is not None else mean       # reference = current level
    std = (_s.stdev(vals) if len(vals) > 1 else 0.0) or 1e-9   # weekly volatility
    z = (target - ref) / std
    reached = sum(1 for v in vals if v >= target)
    if z <= 1.0:
        band, color = 'Plausible', '#2b83ba'
    elif z <= 2.0:
        band, color = 'A stretch', '#7fbf7b'
    elif z <= 3.0:
        band, color = 'Aggressive', '#fdae61'
    else:
        band, color = 'Implausible', '#d7191c'
    P = diminishing_factor(z)
    return {'ok': True, 'z': z, 'ref': ref, 'mean': mean, 'std': std, 'n': len(vals),
            'reached': reached, 'hist_max': max(vals), 'hist_min': min(vals),
            'band': band, 'color': color, 'position': min(1.0, max(0.0, (z + 1) / 5)),
            'factor': P}


def months_live_this_year(launch, today=None, year_end=None):
    """Months from go-live (or today, if already live) to fiscal year end -- how
    many months an ongoing cost runs in the same window the realized value covers."""
    today = today or timezone.localdate()
    year_end = year_end or scoring_year_end(launch, today)
    start = max(launch or today, today)
    if start > year_end:
        return 0.0
    return ((year_end - start).days + 1) / (days_in_year(year_end) / 12.0)


def expense_costs(direct_expense, expense_type='one_time', launch=None, today=None):
    """(cost this fiscal year, cost per full year) for a direct expense.
    One-time: the amount, once (it is not repeated in later years).
    Monthly: the amount per month for each month live this year, and x12 a year."""
    amount = float(direct_expense or 0)
    if expense_type == 'monthly':
        return amount * months_live_this_year(launch, today=today), amount * 12.0
    return amount, amount


def estimate(*, target_from, target_to, s0_annual, launch, ramp_days,
             capability='mostly', effort='M', direct_expense=0.0, expense_type='one_time',
             margin_factor=DEFAULT_MARGIN, plausibility_factor=1.0, fit=1.0, today=None):
    """Return the impact components + raw algorithmic priority for one project."""
    target_from = float(target_from or 0) or 1e-9
    pct = (float(target_to or 0) - target_from) / target_from
    gross_annual = float(s0_annual or 0) * pct
    rf = realized_fraction(launch, ramp_days, today=today)
    realized_annual = gross_annual * rf
    C = CAPABILITY.get(capability, ('', 0.85))[1]
    expected_realized = realized_annual * C * float(plausibility_factor)
    cost_in_year, cost_annual = expense_costs(direct_expense, expense_type, launch, today=today)
    net_annual = gross_annual * margin_factor - cost_annual
    effort_cost = LOE_COST.get(effort, 1.4)
    # Priority compares this year's expected margin with this year's cost, so an
    # ongoing cost counts for the months it runs alongside the realized value.
    # A negative result is multiplied by effort, not divided: dividing would make a
    # bigger effort less negative and rank it higher (M-03).
    numerator = (expected_realized * margin_factor - cost_in_year) * fit
    kiboko_raw = numerator / effort_cost if numerator >= 0 else numerator * effort_cost
    return {
        'pct_delta': pct, 'gross_annual': gross_annual, 'realized_fraction': rf,
        'realized_annual': realized_annual, 'expected_realized': expected_realized,
        'expense_in_year': cost_in_year, 'expense_annual': cost_annual,
        'net_annual': net_annual, 'kiboko_raw': kiboko_raw,
    }


def algo_score_0_10(raw, backlog_raws):
    """Normalize a raw algorithmic priority to 0-10 relative to the backlog."""
    vals = [float(v) for v in backlog_raws if v is not None]
    if raw is not None:
        vals = vals + [float(raw)]
    if not vals or raw is None:
        return 0.0
    lo, hi = min(vals), max(vals)
    if hi - lo < 1e-9:
        return 5.0
    return round(10 * (float(raw) - lo) / (hi - lo), 1)


def blended_score(voted_0_10, algo_0_10):
    """Final score = simple average of the vote and the algorithmic score.
    (Shown as a single number so neither side can be gamed in isolation.)"""
    return round((float(voted_0_10 or 0) + float(algo_0_10 or 0)) / 2.0, 1)


# Statuses whose projects carry a final (scored) blended score.
SCORED_STATUSES = {'Scored', 'Executive Approval', 'On Deck', 'WIP'}


_PRE_SCORING = ('Incomplete Entry', 'In Intake', 'Pending Revenue', 'Pending LOE', 'Ready to Score')


def recompute_scores(company=None, vertical=None):
    """Recompute each project's estimate (value + algo_raw, applying current
    settings) and the blended normalized_score across the scope's backlog, since
    the algorithmic component is relative to the backlog. Call after a vote
    finalizes or an estimate input/settings change. Scored projects get the
    blend; pre-scoring ones get 0; Blocked/terminal are left untouched."""
    from strategy.models import Project
    qs = Project.objects.filter(archived=False)
    if vertical is not None:
        qs = qs.filter(vertical=vertical)
    elif company is not None:
        qs = qs.filter(vertical__company=company)
    projs = list(qs)
    ests = {p.pk: p._estimate() for p in projs}

    def _effective(p, est):
        """(value, raw) applying an analyst value override: the analyst's value
        replaces the auto value and the raw priority is scaled by the same ratio
        so scoring reflects the correction."""
        override = p.analyst_reviewed and p.analyst_value is not None
        if est is None:
            return (int(round(p.analyst_value)) if override else None), None
        value = int(round(est['gross_annual']))
        raw = est['kiboko_raw']
        if override:
            auto = float(est['gross_annual']) or 0
            value = int(round(p.analyst_value))
            if auto:
                raw = est['kiboko_raw'] * (float(p.analyst_value) / auto)
        return value, raw

    eff = {p.pk: _effective(p, ests[p.pk]) for p in projs}
    raws = [r for (_v, r) in eff.values() if r is not None]
    for p in projs:
        value, raw = eff[p.pk]
        upd = {}
        if raw is not None:
            upd['algo_raw'] = raw
        if value is not None:
            upd['value'] = value
        if p.status in SCORED_STATUSES:
            if raw is not None:                          # blend vote + algorithmic
                a10 = algo_score_0_10(raw, raws)
                upd['normalized_score'] = blended_score(float(p.voted_score or 0), a10)
            else:                                        # no estimate -> vote only
                upd['normalized_score'] = float(p.voted_score or 0)
        elif p.status in _PRE_SCORING:
            upd['normalized_score'] = 0.0
        if upd:
            Project.objects.filter(pk=p.pk).update(**upd)

