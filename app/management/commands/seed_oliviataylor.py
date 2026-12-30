"""Create the OliviaTaylor demo company and bring it to its canon state for today.

    python manage.py seed_oliviataylor [--as-of YYYY-MM-DD] [--viewer USERNAME] [--dry-run]
                                       [--config FILE] [--production-release TOKEN]

Idempotent: re-running only adds what is missing. The company is marked sample
data with its banner off (DR 2026-12-29-19). Characters get unusable passwords.
On a production database it runs only from the release step, which passes the
one-time token it wrote (S2:176 guard; the exception is DR 2026-12-28-29 row 2).
Daily upkeep afterwards: refresh_demo --company oliviataylor --config app/demo/oliviataylor.json
"""
from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from app import demo_canon


class Command(BaseCommand):
    help = 'Create the OliviaTaylor demo company (canon config) and bring it to its state for today.'

    def add_arguments(self, parser):
        parser.add_argument('--as-of', help='Simulation date (YYYY-MM-DD; default: today).')
        parser.add_argument('--viewer', help='Existing username to give a membership, so it can view the company.')
        parser.add_argument('--config', help='Canon config (default: app/demo/oliviataylor.json).')
        parser.add_argument('--dry-run', action='store_true', help='Build in a transaction, report, roll back.')
        parser.add_argument('--production-release', default='', help='One-time token from the release step.')

    def handle(self, *args, **opts):
        demo_canon.check_release_token(opts['production_release'])
        cfg = demo_canon.load(opts.get('config'))
        try:
            today = date.fromisoformat(opts['as_of']) if opts.get('as_of') else timezone.localdate()
        except ValueError:
            raise CommandError('--as-of must be YYYY-MM-DD.')
        with transaction.atomic():
            company, bu = demo_canon.ensure_company(cfg, viewer=opts.get('viewer'))
            # Step through each story day, as the daily refresh does, so scores, votes and
            # statuses come out the same as if the company had been refreshed every day.
            for day in demo_canon.story_days(cfg, today):
                demo_canon.advance(company, cfg, day)
            demo_canon.advance(company, cfg, today, stdout=self.stdout)
            problems = demo_canon.check(company, cfg, today)
            if problems:
                raise CommandError('Canon check failed (rolled back):\n  ' + '\n  '.join(problems))
            if opts['dry_run']:
                transaction.set_rollback(True)
        self.stdout.write(self.style.SUCCESS(
            ('Dry run, nothing saved. ' if opts['dry_run'] else '')
            + f'{company.name}: canon state for {today}; check clean.'))
