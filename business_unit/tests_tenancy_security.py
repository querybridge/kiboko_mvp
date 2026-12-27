"""Negative regression tests for the first-client security fixes (HIP-C06-01):
F1 the GA4 import never grants tenancy, F2 no paid tier without tenancy and no
org-less companies from the import, F3 Google sign-in links only verified,
non-staff accounts and creates none unless enabled."""
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings

from business_unit import provisioning
from business_unit.access import plan_tier
from business_unit.models import BusinessUnit, Company, CompanyMembership, GoogleIdentity, Organization


def _hierarchy(account_id, name, prop_id='p1', prop_name='Web'):
    return [{'account_id': account_id, 'account_name': name, 'properties': [
        {'property_id': prop_id, 'display_name': prop_name, 'time_zone': 'America/New_York', 'currency': 'USD',
         'data_streams': [{'stream_id': 's1', 'display_name': 'site', 'default_uri': 'https://x.test',
                           'measurement_id': 'G-1'}]}]}]


class ImportTenancyTests(TestCase):
    def setUp(self):
        self.alice = User.objects.create_user('alice', 'alice@acme.test', 'pw-unused-1')
        self.org = Organization.objects.create(name='Acme', slug='acme', org_admin=self.alice, plan_status='active')
        self.acme = Company.objects.create(name='Acme', slug='acme', ga4_account_id='123', organization=self.org)
        self.mallory = User.objects.create_user('mallory', 'm@evil.test', 'pw-unused-2')
        self.morg = Organization.objects.create(name='Evil', slug='evil', org_admin=self.mallory, plan_status='trial')

    def _members(self, company):
        return set(company.memberships.values_list('user__username', 'role'))

    def test_same_name_different_id_creates_own_company_not_access(self):
        s = provisioning.import_hierarchy(self.mallory, _hierarchy('999', 'Acme'), ['p1'])
        self.assertEqual(self._members(self.acme), set())
        new = Company.objects.get(ga4_account_id='999')
        self.assertNotEqual(new.pk, self.acme.pk)
        self.assertEqual(new.organization, self.morg)
        self.assertEqual(self._members(new), {('mallory', 'admin')})
        self.assertEqual(s['companies'], 1)

    def test_same_id_other_org_is_skipped(self):
        s = provisioning.import_hierarchy(self.mallory, _hierarchy('123', 'Anything', prop_id='p9'), ['p9'])
        self.assertEqual(s['companies'], 0)
        self.assertEqual(len(s['skipped']), 1)
        self.assertEqual(self._members(self.acme), set())
        self.assertFalse(BusinessUnit.objects.filter(ga4_property_id='p9').exists())

    def test_former_member_gets_nothing_back(self):
        bob = User.objects.create_user('bob', 'bob@acme.test', 'pw-unused-3')
        CompanyMembership.objects.create(company=self.acme, user=bob, role='admin').delete()
        s = provisioning.import_hierarchy(bob, _hierarchy('123', 'Acme'), ['p1'])
        self.assertEqual(s['skipped'][0][0], 'Acme')
        self.assertFalse(CompanyMembership.objects.filter(user=bob).exists())
        self.assertFalse(Company.objects.filter(organization__isnull=True).exists())

    def test_existing_member_is_not_raised_to_admin(self):
        carol = User.objects.create_user('carol', 'carol@acme.test', 'pw-unused-4')
        CompanyMembership.objects.create(company=self.acme, user=carol, role='member')
        provisioning.import_hierarchy(carol, _hierarchy('123', 'Acme'), ['p1'])
        self.assertEqual(self._members(self.acme), {('carol', 'member')})
        self.assertFalse(BusinessUnit.objects.filter(company=self.acme).exists())

    def test_no_org_user_cannot_create_an_orgless_company(self):
        g = User.objects.create_user('g', 'g@gmail.test')
        s = provisioning.import_hierarchy(g, _hierarchy('555', 'New Co'), ['p1'])
        self.assertEqual(s['companies'], 0)
        self.assertFalse(Company.objects.filter(ga4_account_id='555').exists())
        self.assertFalse(Company.objects.filter(organization__isnull=True).exists())

    def test_org_admin_updates_own_company_and_adds_new_account_in_own_org(self):
        s = provisioning.import_hierarchy(self.alice, _hierarchy('123', 'Acme Renamed'), ['p1'])
        self.assertEqual(s['companies'], 1)
        self.assertTrue(BusinessUnit.objects.filter(company=self.acme, ga4_property_id='p1').exists())
        self.assertEqual(Company.objects.filter(ga4_account_id='123').count(), 1)
        provisioning.import_hierarchy(self.alice, _hierarchy('456', 'Acme EU', prop_id='p2'), ['p2'])
        eu = Company.objects.get(ga4_account_id='456')
        self.assertEqual(eu.organization, self.org)

    def test_company_admin_membership_may_update(self):
        dana = User.objects.create_user('dana', 'dana@acme.test', 'pw-unused-5')
        CompanyMembership.objects.create(company=self.acme, user=dana, role='admin')
        s = provisioning.import_hierarchy(dana, _hierarchy('123', 'Acme'), ['p1'])
        self.assertEqual(s['companies'], 1)
        self.assertEqual(self._members(self.acme), {('dana', 'admin')})

    def test_reimport_is_idempotent(self):
        for _ in range(2):
            provisioning.import_hierarchy(self.alice, _hierarchy('123', 'Acme'), ['p1'])
        self.assertEqual(BusinessUnit.objects.filter(company=self.acme).count(), 1)
        self.assertEqual(self.acme.verticals.get().websites.count(), 1)

    def test_superuser_staff_provisioning_still_works(self):
        root = User.objects.create_superuser('root', 'root@k.test', 'pw-unused-6')
        s = provisioning.import_hierarchy(root, _hierarchy('777', 'Staff Co'), ['p1'])
        self.assertEqual(s['companies'], 1)
        self.assertTrue(CompanyMembership.objects.filter(company__ga4_account_id='777', user=root).exists())


class PlanTierTenancyTests(TestCase):
    def test_no_tenancy_gets_no_paid_tier(self):
        u = User.objects.create_user('new', 'new@gmail.test')
        self.assertEqual(plan_tier(u), 'standard')

    def test_grandfathered_orgless_company_member_keeps_access(self):
        u = User.objects.create_user('old', 'old@k.test')
        c = Company.objects.create(name='Internal', slug='internal')
        CompanyMembership.objects.create(company=c, user=u)
        self.assertEqual(plan_tier(u), 'enterprise')


@override_settings(GOOGLE_SIGNUP_ENABLED=False)
class GoogleCallbackTests(TestCase):
    URL = '/auth/google/callback/'

    def _callback(self, claims):
        session = self.client.session
        session['google_oauth_state'] = 'st'
        session['google_oauth_code_verifier'] = 'cv'
        session.save()
        creds = SimpleNamespace(refresh_token=None, expiry=None)
        with mock.patch('app.integrations.google_oauth.is_enabled', return_value=True), \
                mock.patch('app.integrations.google_oauth.exchange_code', return_value=(creds, claims)):
            return self.client.get(self.URL, {'state': 'st', 'code': 'c'})

    def _logged_in_as(self):
        return self.client.session.get('_auth_user_id')

    def test_unverified_email_does_not_link_existing_user(self):
        u = User.objects.create_user('victim', 'victim@acme.test', 'pw-unused-7')
        self._callback({'sub': 'g1', 'email': 'victim@acme.test', 'email_verified': False})
        self.assertIsNone(self._logged_in_as())
        self.assertFalse(GoogleIdentity.objects.filter(user=u).exists())

    def test_missing_email_verified_claim_is_unverified(self):
        User.objects.create_user('victim', 'victim@acme.test', 'pw-unused-7')
        self._callback({'sub': 'g1', 'email': 'victim@acme.test'})
        self.assertIsNone(self._logged_in_as())

    def test_superuser_and_staff_are_never_linked_by_email(self):
        User.objects.create_superuser('root', 'root@gmail.com', 'pw-unused-8')
        User.objects.create_user('ops', 'ops@gmail.com', 'pw-unused-9', is_staff=True)
        for email in ('root@gmail.com', 'ops@gmail.com'):
            self._callback({'sub': 'g-' + email, 'email': email, 'email_verified': True})
            self.assertIsNone(self._logged_in_as())
        self.assertFalse(GoogleIdentity.objects.exists())

    def test_unknown_account_is_not_created(self):
        self._callback({'sub': 'g2', 'email': 'stranger@gmail.com', 'email_verified': True})
        self.assertIsNone(self._logged_in_as())
        self.assertFalse(User.objects.filter(email='stranger@gmail.com').exists())

    @override_settings(GOOGLE_SIGNUP_ENABLED=True)
    def test_unknown_account_created_only_when_enabled(self):
        self._callback({'sub': 'g2', 'email': 'stranger@gmail.com', 'email_verified': True})
        u = User.objects.get(email='stranger@gmail.com')
        self.assertEqual(self._logged_in_as(), str(u.pk))
        self.assertEqual(plan_tier(u), 'standard')

    def test_verified_gmail_links_existing_user(self):
        u = User.objects.create_user('ann', 'Ann@Gmail.com')          # no usable password (invited Google user)
        self._callback({'sub': 'g3', 'email': 'ann@gmail.com', 'email_verified': True})
        self.assertEqual(self._logged_in_as(), str(u.pk))
        self.assertEqual(GoogleIdentity.objects.get(google_sub='g3').user, u)

    def test_verified_external_email_does_not_link(self):
        """A Google account can carry an address Google doesn't host; its
        email_verified doesn't prove current ownership (Brain IR-01 F3)."""
        u = User.objects.create_user('ann', 'ann@acme.test', 'pw-unused-10')
        self._callback({'sub': 'g3', 'email': 'ann@acme.test', 'email_verified': True})
        self.assertIsNone(self._logged_in_as())
        self.assertFalse(GoogleIdentity.objects.filter(user=u).exists())

    def test_workspace_hosted_domain_links(self):
        u = User.objects.create_user('ann', 'ann@acme.test')
        self._callback({'sub': 'g3', 'email': 'ann@acme.test', 'email_verified': True, 'hd': 'acme.test'})
        self.assertEqual(self._logged_in_as(), str(u.pk))

    def test_workspace_hosted_domain_must_match_address(self):
        u = User.objects.create_user('ann', 'ann@acme.test', 'pw-unused-10')
        self._callback({'sub': 'g3', 'email': 'ann@acme.test', 'email_verified': True, 'hd': 'evil.test'})
        self.assertIsNone(self._logged_in_as())
        self.assertFalse(GoogleIdentity.objects.filter(user=u).exists())

    def test_signed_in_user_links_explicitly_any_address(self):
        for name, kw in (('ann', {}), ('ops', {'is_staff': True})):
            u = User.objects.create_user(name, f'{name}@acme.test', 'pw-unused-12', **kw)
            self.client.force_login(u)
            self._callback({'sub': 'x-' + name, 'email': f'{name}@acme.test', 'email_verified': True})
            self.assertEqual(GoogleIdentity.objects.get(google_sub='x-' + name).user, u)
            self.assertEqual(self._logged_in_as(), str(u.pk))
            self.client.logout()

    def test_signed_in_user_cannot_take_a_google_account_linked_to_someone_else(self):
        owner = User.objects.create_user('owner', 'owner@gmail.com')
        GoogleIdentity.objects.create(user=owner, google_sub='gx', email='owner@gmail.com')
        other = User.objects.create_user('other', 'other@acme.test', 'pw-unused-13')
        self.client.force_login(other)
        self._callback({'sub': 'gx', 'email': 'owner@gmail.com', 'email_verified': True})
        self.assertEqual(GoogleIdentity.objects.get(google_sub='gx').user, owner)
        self.assertEqual(self._logged_in_as(), str(other.pk))

    def test_missing_sub_is_refused(self):
        User.objects.create_user('ann', 'ann@gmail.com')
        self._callback({'email': 'ann@gmail.com', 'email_verified': True})
        self.assertIsNone(self._logged_in_as())
        self.assertFalse(GoogleIdentity.objects.exists())

    def test_already_linked_identity_signs_in(self):
        u = User.objects.create_user('lin', 'lin@acme.test')
        GoogleIdentity.objects.create(user=u, google_sub='g4', email='lin@acme.test')
        self._callback({'sub': 'g4', 'email': 'lin@acme.test', 'email_verified': True})
        self.assertEqual(self._logged_in_as(), str(u.pk))

    def test_inactive_user_is_refused(self):
        u = User.objects.create_user('gone', 'gone@acme.test', is_active=False)
        GoogleIdentity.objects.create(user=u, google_sub='g5', email='gone@acme.test')
        self._callback({'sub': 'g5', 'email': 'gone@acme.test', 'email_verified': True})
        self.assertIsNone(self._logged_in_as())

    def test_account_linked_to_another_google_account_is_refused(self):
        u = User.objects.create_user('two', 'two@gmail.com')
        GoogleIdentity.objects.create(user=u, google_sub='first', email='two@gmail.com')
        resp = self._callback({'sub': 'second', 'email': 'two@gmail.com', 'email_verified': True})
        self.assertEqual(resp.status_code, 302)
        self.assertIsNone(self._logged_in_as())
        self.assertEqual(GoogleIdentity.objects.get(user=u).google_sub, 'first')

    def test_ambiguous_email_is_refused(self):
        User.objects.create_user('d1', 'dup@gmail.com')
        User.objects.create_user('d2', 'DUP@gmail.com')
        self._callback({'sub': 'g6', 'email': 'dup@gmail.com', 'email_verified': True})
        self.assertIsNone(self._logged_in_as())


class DataConnectionImportViewTests(TestCase):
    """The view path: a signed-in Google user who doesn't administer the matching
    company gets a warning and no membership; anonymous POSTs never reach it."""

    def test_anonymous_post_redirects_to_login(self):
        resp = self.client.post('/app/data-connection/', {'property_ids': ['p1']})
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/users/login/', resp['Location'])

    def test_non_admin_import_is_skipped_with_warning(self):
        owner = User.objects.create_user('owner', 'o@acme.test')
        org = Organization.objects.create(name='Acme', slug='acme', org_admin=owner, plan_status='active')
        acme = Company.objects.create(name='Acme', slug='acme', ga4_account_id='123', organization=org)
        eve = User.objects.create_user('eve', 'eve@gmail.test', 'pw-unused-11')
        GoogleIdentity.objects.create(user=eve, google_sub='ge', email='eve@gmail.test')
        self.client.force_login(eve)
        with mock.patch('app.integrations.google_oauth.is_enabled', return_value=True), \
                mock.patch('app.integrations.google_oauth.credentials_from_identity', return_value=object()), \
                mock.patch('app.integrations.ga4_admin.discover_hierarchy', return_value=_hierarchy('123', 'Acme')):
            resp = self.client.post('/app/data-connection/', {'property_ids': ['p1']}, follow=True)
        self.assertContains(resp, 'Not imported: Acme')
        self.assertFalse(acme.memberships.filter(user=eve).exists())


class SafeRedirectTests(TestCase):
    """F16: a posted or queried `next` may only point inside Kiboko."""

    def _req(self, nxt):
        from django.test import RequestFactory
        return RequestFactory().post('/x/', {'next': nxt})

    def test_app_back_accepts_names_and_local_paths_only(self):
        from app.views import _safe_back
        self.assertEqual(_safe_back(self._req('app:insights'), 'D'), 'app:insights')
        self.assertEqual(_safe_back(self._req('/app/insights/?p=year'), 'D'), '/app/insights/?p=year')
        for bad in ('https://evil.test/', '//evil.test/x', 'http:evil.test', 'nope:missing', 'https:\\\\evil.test'):
            self.assertEqual(_safe_back(self._req(bad), 'D'), 'D', bad)

    def test_project_next_rejects_other_hosts(self):
        from project.views import _safe_next
        self.assertEqual(_safe_next(self._req('/project/7/'), 'D'), '/project/7/')
        for bad in ('https://evil.test/', '//evil.test/', 'javascript:alert(1)'):
            self.assertEqual(_safe_next(self._req(bad), 'D'), 'D', bad)


class SignupPasswordPolicyTests(TestCase):
    """F4 (password part): self-serve signup applies Django's password validators."""

    def setUp(self):
        from business_unit.models import Plan
        Plan.objects.create(slug='standard', name='Standard', tier='standard', price=99)

    def _signup(self, password):
        from business_unit.models import TrialCode
        with mock.patch('business_unit.email.send', return_value=True):
            self.client.post('/users/get-started/', {'action': 'send_code', 'email': 'ada@acme.co'})
        code = TrialCode.objects.filter(email='ada@acme.co').latest('id').code
        self.client.post('/users/get-started/', {'action': 'verify', 'code': code})
        return self.client.post('/users/get-started/', {
            'action': 'create', 'first_name': 'Ada', 'last_name': 'Lovelace', 'company': 'Acme',
            'plan': 'standard', 'password': password, 'password_confirm': password, 'agree_terms': '1'})

    def test_weak_passwords_are_refused(self):
        for weak in ('12345678', 'password1', 'ada@acme.co', 'short1!'):
            self._signup(weak)
            self.assertFalse(User.objects.filter(email='ada@acme.co').exists(), weak)

    def test_strong_password_is_accepted(self):
        self._signup('violet-harbor-lantern-42')
        self.assertTrue(User.objects.filter(email='ada@acme.co').exists())


@override_settings(GOOGLE_SIGNUP_ENABLED=False)
class GoogleLinkFollowupTests(TestCase):
    """Krang review K-S1 to K-S4."""
    _callback = GoogleCallbackTests._callback
    _logged_in_as = GoogleCallbackTests._logged_in_as
    URL = GoogleCallbackTests.URL

    def _invited(self, email='mia@gmail.com', starter='Starter8'):
        u = User.objects.create_user('mia', email, starter)
        u.profile.must_change_password = True
        u.profile.save(update_fields=['must_change_password'])
        return u

    def test_ks1_starter_password_stops_working_after_google_link(self):
        u = self._invited()
        self._callback({'sub': 'gm', 'email': 'mia@gmail.com', 'email_verified': True})
        self.assertEqual(self._logged_in_as(), str(u.pk))
        u.refresh_from_db()
        self.assertFalse(u.check_password('Starter8'))
        self.assertFalse(u.has_usable_password())
        self.assertFalse(u.profile.must_change_password)
        self.client.logout()
        self.assertFalse(self.client.login(username='mia', password='Starter8'))

    def test_ks1_starter_password_retired_on_explicit_link_too(self):
        u = self._invited(email='mia@acme.test')
        self.client.force_login(u)
        self._callback({'sub': 'gm2', 'email': 'mia@acme.test', 'email_verified': True})
        u.refresh_from_db()
        self.assertFalse(u.check_password('Starter8'))
        self.assertFalse(u.profile.must_change_password)

    def test_ks1_owner_set_password_is_not_linked_while_signed_out(self):
        u = User.objects.create_user('ned', 'ned@gmail.com', 'my-own-passphrase-9')
        self._callback({'sub': 'gn', 'email': 'ned@gmail.com', 'email_verified': True})
        self.assertIsNone(self._logged_in_as())
        self.assertFalse(GoogleIdentity.objects.filter(user=u).exists())
        u.refresh_from_db()
        self.assertTrue(u.check_password('my-own-passphrase-9'))

    def test_ks1_bypass_starter_then_forced_change_then_google_does_not_link(self):
        # The inviter signs in with the starter password and completes the forced
        # change, so they know the new password and the flag is cleared.
        u = self._invited()
        self.assertTrue(self.client.login(username='mia', password='Starter8'))
        from django.urls import reverse
        self.client.post(reverse('users:profile'), {
            'action': 'change_password', 'old_password': 'Starter8',
            'new_password1': 'inviter-knows-this-7', 'new_password2': 'inviter-knows-this-7'})
        u.refresh_from_db()
        self.assertTrue(u.check_password('inviter-knows-this-7'))
        self.assertFalse(u.profile.must_change_password)
        self.client.logout()
        # The real person later signs in with Google while signed out: no link.
        self._callback({'sub': 'gm-real', 'email': 'mia@gmail.com', 'email_verified': True})
        self.assertIsNone(self._logged_in_as())
        self.assertFalse(GoogleIdentity.objects.filter(user=u).exists())
        u.refresh_from_db()
        self.assertTrue(u.check_password('inviter-knows-this-7'))   # unchanged; the owner resets it by email

    def test_ks1_unusable_password_account_links(self):
        u = User.objects.create_user('una', 'una@gmail.com')
        self.assertFalse(u.has_usable_password())
        self._callback({'sub': 'gu', 'email': 'una@gmail.com', 'email_verified': True})
        self.assertEqual(self._logged_in_as(), str(u.pk))
        self.assertEqual(GoogleIdentity.objects.get(google_sub='gu').user, u)

    def test_ks1_relinking_same_google_account_keeps_password_state(self):
        u = User.objects.create_user('lin', 'lin@gmail.com', 'my-own-passphrase-9')
        GoogleIdentity.objects.create(user=u, google_sub='gl', email='lin@gmail.com')
        self._callback({'sub': 'gl', 'email': 'lin@gmail.com', 'email_verified': True})
        u.refresh_from_db()
        self.assertTrue(u.check_password('my-own-passphrase-9'))

    def test_ks2_existing_link_is_never_moved(self):
        from django.db import IntegrityError
        from app.integrations import google_oauth
        a = User.objects.create_user('a1', 'a1@gmail.com')
        b = User.objects.create_user('b1', 'b1@gmail.com')
        GoogleIdentity.objects.create(user=a, google_sub='shared', email='a1@gmail.com')
        creds = SimpleNamespace(refresh_token=None, expiry=None)
        with self.assertRaises(IntegrityError):
            google_oauth.upsert_identity(b, creds, {'sub': 'shared', 'email': 'a1@gmail.com'})
        self.assertEqual(GoogleIdentity.objects.get(google_sub='shared').user, a)
        ident, created = google_oauth.upsert_identity(a, creds, {'sub': 'shared', 'email': 'a1@gmail.com'})
        self.assertEqual((ident.user, created), (a, False))

    def test_ks3_token_exchange_error_detail_not_shown(self):
        session = self.client.session
        session['google_oauth_state'] = 'st'
        session.save()
        with mock.patch('app.integrations.google_oauth.is_enabled', return_value=True), \
                mock.patch('app.integrations.google_oauth.exchange_code',
                           side_effect=RuntimeError('internal-detail-xyz')):
            resp = self.client.get(self.URL, {'state': 'st', 'code': 'c'}, follow=True)
        self.assertNotContains(resp, 'internal-detail-xyz')
        self.assertContains(resp, 'Google sign-in failed. Please try again.')

    @override_settings(GOOGLE_SIGNUP_ENABLED=True)
    def test_ks4_signup_username_collision_gets_a_unique_name(self):
        User.objects.create_user('new@gmail.com', 'someone-else@gmail.com')
        self._callback({'sub': 'gz', 'email': 'new@gmail.com', 'email_verified': True})
        u = User.objects.get(email='new@gmail.com')
        self.assertEqual(u.username, 'new@gmail.com-2')
        self.assertEqual(self._logged_in_as(), str(u.pk))
