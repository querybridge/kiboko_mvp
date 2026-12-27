"""Turn a discovered GA4 hierarchy into Kiboko tenancy records + membership.

GA4 Account  -> Company
GA4 Property -> BusinessUnit
GA4 Stream   -> Website

Idempotent: re-importing updates in place (keyed on the GA4 ids), so a user can
re-run discovery to pick up new properties/streams without creating duplicates.

Tenancy is never granted by the import (F1): a company is matched only by its
GA4 account id, never by name; an existing company is updated only by a user who
already administers it; a new company is created only inside an organization the
user administers (so it is never org-less, F2). Superusers (staff provisioning)
may import anywhere.
"""
from django.db import transaction
from django.utils.text import slugify

from business_unit.models import Company, CompanyMembership, BusinessUnit, Website


def _find_company(account):
    """The company already imported from this GA4 account id, or None. Never
    matched by name: anyone can name a GA4 account after another tenant."""
    acct_id = str(account.get('account_id') or '')
    return Company.objects.filter(ga4_account_id=acct_id).first() if acct_id else None


def _create_company(account, organization):
    acct_id = str(account.get('account_id') or '')
    name = account.get('account_name') or f'Account {acct_id}'
    base = slugify(name) or f'account-{acct_id}'
    slug, i = base, 1
    while Company.objects.filter(slug=slug).exists():
        i += 1
        slug = f'{base}-{i}'
    return Company.objects.create(name=name, slug=slug, ga4_account_id=acct_id, organization=organization)


def _get_or_create_vertical(company, prop):
    prop_id = str(prop.get('property_id') or '')
    vertical = BusinessUnit.objects.filter(company=company, ga4_property_id=prop_id).first()
    if vertical is None:
        # Adopt a same-named company-less vertical if one exists (e.g. from PPM).
        vertical = BusinessUnit.objects.filter(company=company, name=prop['display_name']).first()
    if vertical is None:
        vertical = BusinessUnit.objects.create(
            company=company, name=prop['display_name'], ga4_property_id=prop_id,
            timezone=prop.get('time_zone', ''), currency=prop.get('currency', ''))
    else:
        vertical.ga4_property_id = prop_id
        vertical.timezone = prop.get('time_zone', '') or vertical.timezone
        vertical.currency = prop.get('currency', '') or vertical.currency
        vertical.save(update_fields=['ga4_property_id', 'timezone', 'currency'])
    return vertical


def _get_or_create_website(vertical, stream):
    stream_id = str(stream.get('stream_id') or '')
    site, _ = Website.objects.update_or_create(
        vertical=vertical, ga4_stream_id=stream_id,
        defaults={
            'name': stream.get('display_name') or stream.get('default_uri') or 'Website',
            'measurement_id': stream.get('measurement_id', ''),
            'domain': stream.get('default_uri', ''),
        })
    return site


@transaction.atomic
def import_hierarchy(user, hierarchy, property_ids):
    """Import the selected GA4 property ids from ``hierarchy`` for ``user``.

    Creates/updates Company/BusinessUnit/Website. An existing company is updated
    only if the user already administers it; a new one is created in the
    organization the user administers, with the user as its admin. Accounts the
    user may not import are skipped and listed. Returns a summary dict.
    """
    from business_unit.access import manageable_companies
    wanted = {str(pid) for pid in property_ids}
    summary = {'companies': 0, 'verticals': 0, 'websites': 0, 'skipped': []}
    own_org = None if user.is_superuser else user.administered_orgs.first()

    for account in hierarchy:
        props = [p for p in account.get('properties', []) if str(p['property_id']) in wanted]
        if not props:
            continue
        label = account.get('account_name') or str(account.get('account_id') or '')
        company = _find_company(account)
        if company is not None:
            # Update in place only for someone who already administers it; never
            # add or raise a membership (a former admin with GA4 access gets nothing).
            if not manageable_companies(user).filter(pk=company.pk).exists():
                summary['skipped'].append((label, 'already in Kiboko under another administrator'))
                continue
        elif user.is_superuser:
            company = _create_company(account, None)
        elif own_org is None:
            summary['skipped'].append((label, 'you don’t administer a Kiboko organization'))
            continue
        else:
            company = _create_company(account, own_org)
            CompanyMembership.objects.create(company=company, user=user, role='admin')
        if user.is_superuser:
            CompanyMembership.objects.get_or_create(company=company, user=user, defaults={'role': 'admin'})
        summary['companies'] += 1
        for prop in props:
            vertical = _get_or_create_vertical(company, prop)
            summary['verticals'] += 1
            for stream in prop.get('data_streams', []):
                _get_or_create_website(vertical, stream)
                summary['websites'] += 1
    return summary


def imported_property_ids(user):
    """GA4 property ids already imported into companies the user belongs to."""
    return set(
        BusinessUnit.objects
        .filter(company__memberships__user=user)
        .exclude(ga4_property_id='')
        .values_list('ga4_property_id', flat=True)
    )
