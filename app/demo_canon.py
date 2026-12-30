"""A demo company kept in step with a written canon (the OliviaTaylor company of
The Meeting Room and Beyond the Click), from a JSON config in app/demo/.

The config fixes what canon fixes: each revenue segment's total (and orders) to
the cent, the 2027 budgets, the people, and every project with a dated status
schedule. Each day the company is brought to the state canon gives for that
date: missing days up to yesterday are written so every segment lands on its
total, projects appear and move on their dates, and scores are recomputed as of
that date. Nothing is generated after the config's horizon.

Used by `seed_oliviataylor` (first build) and `refresh_demo --config` (daily).
Values the config marks DERIVED are not canon (see the plan in the Hub).
"""
import contextlib
import json
import os
import random
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.core.management.base import CommandError
from django.utils import timezone

CONFIG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'demo')
SCORED_OR_LATER = ('Scored', 'Executive Approval', 'On Deck', 'WIP', 'Blocked', 'Complete')
FREEZING = ('Blocked', 'Complete')      # statuses recompute_scores leaves untouched
DOW = {0: 1.00, 1: 0.97, 2: 0.96, 3: 0.98, 4: 0.95, 5: 0.93, 6: 1.08}    # Mon..Sun (KD:78)


def load(path=None):
    with open(path or os.path.join(CONFIG_DIR, 'oliviataylor.json')) as f:
        return json.load(f)


# ------------------------------------------------------------------ guard
def is_production_database():
    """Anything but a local SQLite file counts as production for the demo seed."""
    return 'sqlite' not in settings.DATABASES['default']['ENGINE']


def check_release_token(token, app_dir=None):
    """The seed may write to a production database only from the release step: the
    release script writes a one-time token to RELEASE_SEED_TOKEN and passes it. A
    matching token is consumed (the file is deleted) so it works once."""
    if not is_production_database():
        return
    path = os.path.join(app_dir or settings.BASE_DIR, 'RELEASE_SEED_TOKEN')
    try:
        with open(path) as f:
            expected = f.read().strip()
    except OSError:
        expected = ''
    if not token or not expected or token != expected:
        raise CommandError('Refusing to write the demo seed to a production database outside the release step '
                           '(--production-release TOKEN must match the release token). Nothing was written.')
    os.remove(path)


# ------------------------------------------------------------- "today"
@contextlib.contextmanager
def pinned_today(today):
    """Scores depend on the date; pin timezone.localdate() while recomputing for a
    simulated date, so a canon date reproduces exactly. A no-op on the real date."""
    if today == timezone.localdate():
        yield
        return
    real = timezone.localdate
    timezone.localdate = lambda *a, **k: today
    try:
        yield
    finally:
        timezone.localdate = real


# ------------------------------------------------------------- actuals
def _d(s):
    return date.fromisoformat(s)


def _days(a, b):
    while a <= b:
        yield a
        a += timedelta(days=1)


def _shape(d, day_factor):
    """Relative daily revenue weight (KD:78; generated, not canon)."""
    w = DOW[d.weekday()] * day_factor(d)
    if d.month == 2 and d.day <= 13:
        w *= 1.0 + 0.045 * d.day
    if d.month == 2 and d.day == 14:
        w *= 0.85
    if d.month == 11 and d.day >= 20:
        w *= 1.15
    if d.month == 12:
        w *= (1.0 + 0.02 * d.day) if d.day <= 18 else 0.95 if d.day <= 24 else 0.45 if d.day == 25 else 0.80
    return w


def _noise(cfg, d):
    rng = random.Random(f"{cfg['rng_seed']}:{cfg['slug']}:{d.isoformat()}")
    return [rng.uniform(lo, hi) for lo, hi in ((0.95, 1.05), (0.97, 1.03), (0.98, 1.02),
                                               (0.96, 1.04), (0.97, 1.03), (0.98, 1.02))]


def _conversion(cfg, d):
    for a, b, rate in cfg['funnel']['conversion']:
        if _d(a) <= d <= _d(b):
            return rate
    return cfg['funnel']['conversion_default']


def _alloc(total, weights):
    """Split integer `total` over float weights exactly (largest remainder, ties by position)."""
    s = sum(weights)
    raw = [total * w / s for w in weights]
    out = [int(x) for x in raw]
    for i in sorted(range(len(raw)), key=lambda i: (out[i] - raw[i], i))[:total - sum(out)]:
        out[i] += 1
    return out


def write_actuals(bu, cfg, through):
    """Write the missing days from the config's history start to `through` (inclusive,
    capped at the horizon). Each segment's remaining revenue and orders are spread over
    its remaining days by the same deterministic weights, so a segment lands on its
    canon total whether it is written in one run or a day at a time."""
    from app.models import DailyActual
    from app.seasonality import day_factor
    through = min(through, _d(cfg['horizon']))
    start = _d(cfg['history_start'])
    f = cfg['funnel']
    written = 0
    existing = {r.date: r for r in DailyActual.objects.filter(vertical=bu, date__gte=start, date__lte=through)}
    for seg in cfg['segments']:
        a, b = max(_d(seg['start']), start), _d(seg['end'])
        if a > through:
            break
        missing = [d for d in _days(a, b) if d not in existing]
        if not missing or missing[0] > through:
            continue
        have = [existing[d] for d in _days(a, b) if d in existing]
        cents = int(Decimal(seg['revenue']) * 100) - sum(int(r.revenue * 100) for r in have)
        orders_left = int(seg['orders']) - sum(r.orders for r in have)
        noise = {d: _noise(cfg, d) for d in missing}
        weights = [_shape(d, day_factor) * noise[d][0] for d in missing]
        day_cents = _alloc(cents, weights)
        day_orders = _alloc(orders_left, [c / noise[d][1] for c, d in zip(day_cents, missing)])
        extra = {}
        for x in cfg.get('extra_units', []):
            window = list(_days(_d(x['start']), _d(x['end'])))
            shares = _alloc(int(x['units']), [_shape(d, day_factor) * _noise(cfg, d)[0] for d in window])
            for d, e in zip(window, shares):
                extra[d] = extra.get(d, 0) + e
        rows = []
        for d, c, o in zip(missing, day_cents, day_orders):
            if d > through:
                break
            n = noise[d]
            visits = max(o, int(round(o / (_conversion(cfg, d) * n[3]))))
            rows.append(DailyActual(
                vertical=bu, date=d, revenue=Decimal(c) / 100, orders=o,
                units=int(round(o * f['units_per_order'] * n[2])) + extra.get(d, 0), visits=visits,
                carts=max(int(round(visits * f['cart_rate'] * n[4])), int(o * 1.5)),
                visitors=max(1, int(round(visits / (f['visits_per_visitor'] * n[5]))))))
        DailyActual.objects.bulk_create(rows)
        written += len(rows)
    return written


# ------------------------------------------------------------- identity
def ensure_company(cfg, viewer=None):
    """Organization, company (sample data, banner off), unit, estimator settings,
    objectives and budgets. Idempotent; returns (company, business unit)."""
    from django.contrib.auth.models import User
    from app.models import MonthlyGoal
    from business_unit.models import BusinessUnit, Company, CompanyMembership, Organization
    from project.models import EstimatorSettings
    from strategy.models import Objective

    org = Organization.objects.filter(slug=cfg['organization']['slug']).first()
    if org is None:
        org = Organization.objects.create(**cfg['organization'])
    company = Company.objects.filter(slug=cfg['company']['slug']).first()
    if company is None:
        company = Company.objects.create(organization=org, sample_data=True, show_sample_banner=False,
                                         **cfg['company'])
    bu_cfg = dict(cfg['business_unit'])
    bu_cfg.pop('general_manager', None)
    bu = BusinessUnit.objects.filter(company=company, name=bu_cfg['name']).first()
    if bu is None:
        bu = BusinessUnit.objects.create(company=company, **bu_cfg)
    est = cfg['estimator']
    EstimatorSettings.objects.update_or_create(company=company, defaults=dict(
        margin_factor=Decimal(est['margin_factor']), default_ramp_days=est['default_ramp_days'],
        baseline_window_days=est['baseline_window_days']))
    year = cfg['objectives']['year']
    for aee, name in cfg['objectives']['names'].items():
        o = Objective.objects.filter(company=company, aee_alignment=aee, year=year).first()
        if o is None:
            Objective.objects.create(company=company, aee_alignment=aee, year=year, name=name)
        elif o.name != name:
            o.name = name
            o.save()
    for month, b in cfg['budgets'].items():
        MonthlyGoal.objects.update_or_create(vertical=bu, month=_d(month + '-01'),
                                             defaults={'budget': Decimal(b['amount'])})
    if viewer:
        user = User.objects.filter(username=viewer).first()
        if user is None:
            raise CommandError(f'Viewer "{viewer}" not found.')
        CompanyMembership.objects.get_or_create(company=company, user=user, defaults={'role': 'member'})
    return company, bu


def ensure_users(company, bu, cfg, today):
    """Characters whose canon start date has come: unusable passwords, so nobody signs in as one."""
    from django.contrib.auth.models import User
    from business_unit.models import CompanyMembership, Department
    from users.models import LEGAL_VERSION
    users = {}
    for u in cfg['users']:
        user = User.objects.filter(username=u['username']).first()
        if user is None:
            if _d(u['joined']) > today:
                continue
            user = User(username=u['username'], first_name=u['first'], last_name=u['last'], email=u['email'],
                        is_active=True)
            user.set_unusable_password()
            user.save()
            User.objects.filter(pk=user.pk).update(
                date_joined=timezone.make_aware(datetime.combine(_d(u['joined']), time(9, 0))))
            prof = user.profile
            prof.roles = u['roles']
            prof.role = 'admin' if 'executive' in u['roles'] else 'staff'
            prof.department = _departments().get(u['department']) if u['department'] else None
            prof.must_change_password = False
            prof.terms_accepted_at = timezone.now()
            prof.terms_version = LEGAL_VERSION
            prof.default_lander = u['lander']
            prof.save()
            CompanyMembership.objects.get_or_create(company=company, user=user, defaults={'role': u['membership']})
        users[u['username']] = user
    org = company.organization
    admin = users.get(cfg.get('org_admin'))
    if org and admin and org.org_admin_id != admin.pk:
        org.org_admin = admin
        org.save()
    gm = users.get(cfg['business_unit'].get('general_manager'))
    if gm and getattr(bu, 'general_manager_id', None) != gm.pk:
        bu.general_manager = gm
        bu.save()
    return users


# ------------------------------------------------------------- projects
def _departments():
    """The generic Marketing and Analytics departments (global rows every tenant shares;
    production has both). Created only on a local database."""
    from business_unit.models import Department
    out = {d.name: d for d in Department.objects.filter(name__in=['Marketing', 'Analytics'])}
    for name in ('Marketing', 'Analytics'):
        if name not in out:
            if is_production_database():
                raise CommandError(f'Department "{name}" is missing; the demo does not create shared rows on production.')
            out[name] = Department.objects.create(name=name)
    return out


def _as_of(entries, today):
    """The last [date, value, ...] entry on or before today, else None."""
    out = None
    for e in entries:
        if _d(e[0]) <= today:
            out = e
    return out


def apply_state(company, bu, cfg, today):
    """Bring projects, votes, actions and comments to the state canon gives on `today`."""
    from business_unit.models import Department
    from project.models import Action, ScoreVote
    from project.scoring import VOTED_CRITERIA
    from strategy.models import Objective, Project, ProjectComment

    users = ensure_users(company, bu, cfg, today)
    year = cfg['objectives']['year']
    objs = {o.aee_alignment: o for o in Objective.objects.filter(company=company, year=year)}
    depts = _departments()
    projs = {}
    frozen_moves = []
    for p in cfg['projects']:
        step = _as_of(p['schedule'], today)
        if step is None:
            continue                                   # not created yet in the story
        owner_name = p['owner']
        change = _as_of(p.get('owner_changes', []), today)
        if change and change[1] in users:
            owner_name = change[1]
        owner = users.get(owner_name) or users.get(p['owner'])
        pr = Project.objects.filter(vertical=bu, name=p['name']).first()
        if pr is None:
            pr = Project(
                name=p['name'], impact=p['impact'], goal=p['goal'], objective=objs.get(p['aee']),
                department=depts.get('Analytics' if p['owner'] == 'michael' else 'Marketing'),
                year=p['year'], quarter=p['quarter'], why=p['why'], definition_of_done=p['definition_of_done'],
                target_completion=_d(p['go_live']), owner=owner, vertical=bu, effort_size=p['effort'],
                lever=p['lever'], target_from=Decimal(p['target_from']), target_to=Decimal(p['target_to']),
                s0_annual=Decimal(p['s0_annual']), ramp_days=p['ramp_days'], capability=p['capability'],
                direct_expense=p['direct_expense'], expense_type=p['expense_type'], plausibility_factor=1.0,
                approved=True, status=step[1])
            if p['analyst_value'] is not None:
                pr.analyst_reviewed = True
                pr.analyst_value = p['analyst_value']
                pr.analyst_note = p['analyst_note']
                pr.analyst_reviewed_by = users.get('michael')
                pr.analyst_reviewed_at = timezone.make_aware(datetime.combine(_d(p['created']), time(16, 0)))
            pr.save()
            Project.objects.filter(pk=pr.pk).update(date_created=_d(p['created']))
        changed = False
        if step[1] in SCORED_OR_LATER and not ScoreVote.objects.filter(project=pr).exists():
            scored_on = next(_d(e[0]) for e in p['schedule'] if e[1] in SCORED_OR_LATER)
            voters = {u: v for u, v in p['votes'].items() if u in users}
            for u, vals in voters.items():
                ScoreVote.objects.create(project=pr, user=users[u], **dict(zip(VOTED_CRITERIA, vals)))
            if voters:
                for i, c in enumerate(VOTED_CRITERIA):
                    setattr(pr, c, int(round(sum(v[i] for v in voters.values()) / len(voters))))
                at = timezone.make_aware(datetime.combine(scored_on, time(10, 0)))
                ScoreVote.objects.filter(project=pr).update(created=at, updated=at)
                changed = True
        if pr.status != step[1]:
            if step[1] in FREEZING and _d(step[0]) == today and pr.status in SCORED_OR_LATER:
                # Kiboko stops rescoring a Blocked or Complete project, so it keeps the score it
                # had when it moved. Move it after today's rescoring (advance), so the frozen
                # score is the one on its scheduled day, against that day's backlog.
                frozen_moves.append((pr.pk, step[1]))
            else:
                pr.status = step[1]
                changed = True
        if owner and pr.owner_id != owner.pk:
            pr.owner = owner
            changed = True
        if changed:
            pr.save()
        projs[p['key']] = pr

    for a in cfg['actions']:
        pr = projs.get(a['project'])
        if pr is None or pr.status not in ('WIP', 'Blocked', 'On Deck', 'Complete') or a['owner'] not in users:
            continue
        due = _d(a['launch']) <= today
        progress = a['final_progress'] if due else 0
        status = a['final_status'] if (due or a['final_status'] != 'Complete') else 'WIP'
        act = Action.objects.filter(project=pr, name=a['name']).first()
        if act is None:
            Action.objects.create(project=pr, owner=users[a['owner']], business_unit=depts[a['department']],
                                  name=a['name'], progress=progress, launch=_d(a['launch']), status=status,
                                  approved=True, objective=pr.objective, vertical=bu,
                                  aee_alignment=pr.objective.aee_alignment if pr.objective else '',
                                  why=pr.why[:500], impact=pr.definition_of_done[:350])
        elif progress > (act.progress or 0) or act.status != status:
            Action.objects.filter(pk=act.pk).update(progress=max(progress, act.progress or 0), status=status)

    for c in cfg['comments']:
        pr = projs.get(c['project'])
        at = datetime.fromisoformat(c['at'])
        if pr is None or at.date() > today or c['author'] not in users:
            continue
        if not ProjectComment.objects.filter(project=pr, text=c['text']).exists():
            row = ProjectComment.objects.create(project=pr, author=users[c['author']], text=c['text'],
                                                approved_comment=True)
            ProjectComment.objects.filter(pk=row.pk).update(created_date=timezone.make_aware(at))
    return projs, frozen_moves


def story_days(cfg, today):
    """Days before `today` from the first scheduled project event: the days a fresh
    seed steps through so its state matches a company refreshed every day."""
    first = min(_d(e[0]) for p in cfg['projects'] for e in p['schedule'])
    return list(_days(first, today - timedelta(days=1)))


def advance(company, cfg, today, stdout=None):
    """The daily step: actuals through yesterday, projects as of today, scores as of today."""
    from business_unit import email as mail
    from project.services import impact
    bu = company.verticals.get(name=cfg['business_unit']['name'])
    with mail.suppressed():
        n = write_actuals(bu, cfg, today - timedelta(days=1))
        projs, frozen_moves = apply_state(company, bu, cfg, today)
        with pinned_today(today):
            impact.recompute_scores(company=company)
            if frozen_moves:
                from strategy.models import Project
                for pk, status in frozen_moves:
                    pr = Project.objects.get(pk=pk)
                    pr.status = status
                    pr.save()
                impact.recompute_scores(company=company)
    if stdout:
        stdout.write(f'  {bu.name}: {n} days written; {len(projs)} projects in their state for {today}')
    return n, projs


def check(company, cfg, today):
    """Problems (empty when clean): every completed segment equals canon to the cent and
    in orders, budgets equal the config, each project has its scheduled status and owner.
    Sales are written through yesterday, so a segment counts as completed, and must equal
    canon, from the day after it ends (a month on the 1st of the next month)."""
    from django.db.models import Sum
    from app.models import DailyActual, MonthlyGoal
    from strategy.models import Project
    bu = company.verticals.get(name=cfg['business_unit']['name'])
    problems = []
    last = min(today - timedelta(days=1), _d(cfg['horizon']))
    for seg in cfg['segments']:
        a, b = _d(seg['start']), _d(seg['end'])
        if b > last:
            continue
        agg = DailyActual.objects.filter(vertical=bu, date__gte=a, date__lte=b).aggregate(r=Sum('revenue'), o=Sum('orders'))
        got = Decimal(agg['r'] or 0).quantize(Decimal('0.01'))      # SQLite sums decimals as floats
        if got != Decimal(seg['revenue']):
            problems.append(f'{a}..{b} revenue {got} != {seg["revenue"]}')
        if (agg['o'] or 0) != int(seg['orders']):
            problems.append(f'{a}..{b} orders {agg["o"]} != {seg["orders"]}')
    if DailyActual.objects.filter(vertical=bu, date__gt=last).exists():
        problems.append(f'actuals exist after {last}')
    for month, b in cfg['budgets'].items():
        g = MonthlyGoal.objects.filter(vertical=bu, month=_d(month + '-01')).first()
        if g is None or g.budget != Decimal(b['amount']):
            problems.append(f'budget {month} != {b["amount"]}')
    for p in cfg['projects']:
        step = _as_of(p['schedule'], today)
        pr = Project.objects.filter(vertical=bu, name=p['name']).first()
        if step is None:
            if pr is not None:
                problems.append(f'{p["name"]}: exists before its creation date')
            continue
        if pr is None or pr.status != step[1]:
            problems.append(f'{p["name"]}: status {pr and pr.status} != {step[1]}')
            continue
        change = _as_of(p.get('owner_changes', []), today)
        want = change[1] if change else p['owner']
        if pr.owner is None or pr.owner.username not in (want, p['owner']):
            problems.append(f'{p["name"]}: owner {pr.owner} != {want}')
        if p['analyst_value'] == 0 and pr.value:
            problems.append(f'{p["name"]}: valued {pr.value} where canon gives $0')
    return problems
