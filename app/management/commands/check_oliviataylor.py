"""Read-only canon check of the OliviaTaylor demo: segments to the cent and in
orders, budgets, and each project's scheduled status and owner. Exit 1 on a problem.

    python manage.py check_oliviataylor [--as-of YYYY-MM-DD] [--config FILE]
"""
import sys
from datetime import date

from django.core.management.base import BaseCommand
from django.utils import timezone

from app import demo_canon


class Command(BaseCommand):
    help = 'Read-only canon check of the OliviaTaylor demo company.'

    def add_arguments(self, parser):
        parser.add_argument('--as-of')
        parser.add_argument('--config')

    def handle(self, *args, **opts):
        from business_unit.models import Company
        cfg = demo_canon.load(opts.get('config'))
        today = date.fromisoformat(opts['as_of']) if opts.get('as_of') else timezone.localdate()
        company = Company.objects.filter(slug=cfg['company']['slug']).first()
        problems = ['company not found'] if company is None else demo_canon.check(company, cfg, today)
        for p in problems:
            self.stdout.write(f'FAIL {p}')
        if problems:
            sys.exit(1)
        self.stdout.write(f'OK {company.name} matches canon for {today}')
