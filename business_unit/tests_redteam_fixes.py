"""Regression tests for the red-team fixes (KRANG-KIBOKO-REDTEAM-01; KRANG-DR-15):
T-01 Manage Users never attaches, or shows/resets the login of, another
organization's account; T-03 invites match on email only and email-like
usernames are refused; T-02 action owners come from the project's company;
T-05 data embedded in <script> is escaped; B-19 tiles keep in-flight work across
January 1 and the new year's default objectives are created."""
import json
import re
from datetime import date, timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase

from business_unit.models import BusinessUnit, Company, CompanyMembership, Department, Organization


def _org_with_admin(name):
    admin = User.objects.create_user(f'{name}-admin', f'admin@{name}.test', 'pw-admin-12345')
    org = Organization.objects.create(name=name, slug=name, org_admin=admin, plan_status='active')
    co = Company.objects.create(organization=org, name=name, slug=name)
    CompanyMembership.objects.create(company=co, user=admin, role='admin')
    admin.profile.roles = ['executive']
    admin.profile.save()
    return admin, co


class ManageUsersBase(TestCase):
    def add(self, company, email):
        with mock.patch('business_unit.email.send', return_value=True):
            return self.client.post('/app/manage-users/', {'action': 'add_member', 'company': company.pk,
                                                            'email': email, 'roles': ['analyst']}, follow=True)


class T01CrossOrgTests(ManageUsersBase):
    def setUp(self):
        self.a_admin, self.co_a = _org_with_admin('alpha')
        self.b_admin, self.co_b = _org_with_admin('beta')

    def test_other_orgs_unactivated_member_is_not_attached_or_reset(self):
        self.client.force_login(self.a_admin)
        self.add(self.co_a, 'victim@alpha.test')
        victim = User.objects.get(email='victim@alpha.test')
        hash_before = victim.password
        self.client.force_login(self.b_admin)
        resp = self.add(self.co_b, 'victim@alpha.test')
        self.assertContains(resp, 'already has a Kiboko account with another organization')
        self.assertFalse(CompanyMembership.objects.filter(company=self.co_b, user=victim).exists())
        self.client.post('/app/manage-users/', {'action': 'show_login', 'company': self.co_b.pk, 'user_id': victim.pk})
        self.assertNotIn('new_user_creds', self.client.session)
        victim.refresh_from_db()
        self.assertEqual(victim.password, hash_before)

    def test_other_orgs_activated_member_is_not_attached(self):
        u = User.objects.create_user('real', 'real@alpha.test', 'own-passphrase-77')
        CompanyMembership.objects.create(company=self.co_a, user=u)
        self.client.force_login(self.b_admin)
        self.add(self.co_b, 'real@alpha.test')
        self.assertFalse(CompanyMembership.objects.filter(company=self.co_b, user=u).exists())

    def test_show_login_refused_for_a_shared_account(self):
        # An account that already belongs to both organizations (an earlier attach).
        u = User.objects.create_user('shared', 'shared@alpha.test', 'Starter8')
        u.profile.must_change_password = True
        u.profile.save(update_fields=['must_change_password'])
        CompanyMembership.objects.create(company=self.co_a, user=u)
        CompanyMembership.objects.create(company=self.co_b, user=u)
        self.client.force_login(self.b_admin)
        self.client.post('/app/manage-users/', {'action': 'show_login', 'company': self.co_b.pk, 'user_id': u.pk})
        self.assertNotIn('new_user_creds', self.client.session)
        u.refresh_from_db()
        self.assertTrue(u.check_password('Starter8'))

    def test_staff_account_is_never_attached(self):
        staff = User.objects.create_user('ops', 'ops@kiboko.test', 'pw-ops-12345', is_staff=True)
        self.client.force_login(self.b_admin)
        self.add(self.co_b, 'ops@kiboko.test')
        self.assertFalse(CompanyMembership.objects.filter(user=staff).exists())

    def test_new_person_is_still_added_with_a_starter_login(self):
        self.client.force_login(self.b_admin)
        self.add(self.co_b, 'new@beta.test')
        u = User.objects.get(email='new@beta.test')
        self.assertTrue(CompanyMembership.objects.filter(company=self.co_b, user=u).exists())
        self.assertTrue(u.profile.must_change_password)
        self.client.post('/app/manage-users/', {'action': 'show_login', 'company': self.co_b.pk, 'user_id': u.pk})
        self.assertTrue(u.__class__.objects.get(pk=u.pk).check_password(self.client.session['new_user_creds']['password']))

    def test_account_with_no_organization_can_be_added(self):
        loose = User.objects.create_user('loose', 'loose@gmail.test')
        self.client.force_login(self.b_admin)
        self.add(self.co_b, 'loose@gmail.test')
        self.assertTrue(CompanyMembership.objects.filter(company=self.co_b, user=loose).exists())

    def test_admin_can_add_someone_from_their_own_other_company(self):
        co_b2 = Company.objects.create(organization=self.co_b.organization, name='beta2', slug='beta2')
        u = User.objects.create_user('b2', 'b2@beta.test')
        CompanyMembership.objects.create(company=co_b2, user=u)
        self.client.force_login(self.b_admin)
        self.add(self.co_b, 'b2@beta.test')
        self.assertTrue(CompanyMembership.objects.filter(company=self.co_b, user=u).exists())

    def test_superuser_can_attach_any_account(self):
        root = User.objects.create_superuser('root', 'root@kiboko.test', 'pw-root-12345')
        u = User.objects.create_user('real', 'real@alpha.test', 'own-passphrase-77')
        CompanyMembership.objects.create(company=self.co_a, user=u)
        self.client.force_login(root)
        self.add(self.co_b, 'real@alpha.test')
        self.assertTrue(CompanyMembership.objects.filter(company=self.co_b, user=u).exists())


class T03UsernameTests(ManageUsersBase):
    def test_username_cannot_be_someone_elses_email(self):
        squatter = User.objects.create_user('squat', 'squat@else.test', 'pw-squat-12345')
        self.client.force_login(squatter)
        self.client.post('/users/profile/', {'action': 'change_username', 'username': 'newhire@gamma.test'})
        squatter.refresh_from_db()
        self.assertEqual(squatter.username, 'squat')

    def test_username_can_be_ones_own_email(self):
        u = User.objects.create_user('me', 'me@x.test', 'pw-me-1234567')
        self.client.force_login(u)
        self.client.post('/users/profile/', {'action': 'change_username', 'username': 'Me@X.test'})
        u.refresh_from_db()
        self.assertEqual(u.username, 'Me@X.test')

    def test_invite_matches_email_only_never_a_username(self):
        admin, co = _org_with_admin('gamma')
        squatter = User.objects.create_user('newhire@gamma.test', 'squat@else.test')   # pre-existing squat
        self.client.force_login(admin)
        self.add(co, 'newhire@gamma.test')
        self.assertFalse(CompanyMembership.objects.filter(company=co, user=squatter).exists())
        hire = User.objects.get(email='newhire@gamma.test')
        self.assertNotEqual(hire.pk, squatter.pk)
        self.assertTrue(CompanyMembership.objects.filter(company=co, user=hire).exists())


class T02ActionOwnerTests(TestCase):
    def setUp(self):
        from strategy.models import Project
        self.admin, self.co = _org_with_admin('delta')
        self.bu = BusinessUnit.objects.create(name='Web', company=self.co)
        self.member = User.objects.create_user('mem', 'mem@delta.test')
        CompanyMembership.objects.create(company=self.co, user=self.member)
        self.outsider = User.objects.create_user('outsider', 'o@epsilon.test')
        self.project = Project.objects.create(name='P', vertical=self.bu, owner=self.admin, why='-',
                                              definition_of_done='-', approved=True)

    def test_owner_choices_are_the_projects_company(self):
        from project.forms import ActionTaskForm
        owners = set(ActionTaskForm(project=self.project).fields['owner'].queryset)
        self.assertIn(self.member, owners)
        self.assertIn(self.admin, owners)
        self.assertNotIn(self.outsider, owners)

    def test_org_admin_without_membership_is_offered(self):
        from project.forms import ActionTaskForm
        org_only = User.objects.create_user('orgonly', 'oo@delta.test')
        self.co.organization.org_admin = org_only
        self.co.organization.save()
        self.assertIn(org_only, set(ActionTaskForm(project=self.project).fields['owner'].queryset))

    def test_outsider_owner_is_rejected_on_post(self):
        from project.forms import ActionTaskForm
        form = ActionTaskForm({'name': 'Do it', 'owner': self.outsider.pk}, project=self.project)
        self.assertFalse(form.is_valid())
        self.assertIn('owner', form.errors)
        ok = ActionTaskForm({'name': 'Do it', 'owner': self.member.pk}, project=self.project)
        self.assertTrue(ok.is_valid(), ok.errors)


class T05ScriptJsonTests(TestCase):
    PAYLOAD = '</script><script>window.krangXSS=1</script>'

    def test_filter_escapes_and_stays_valid_json(self):
        from app.templatetags.user_extras import script_json
        out = script_json(json.dumps({'name': self.PAYLOAD + '& '}))
        self.assertNotIn('<', out)
        self.assertNotIn('>', out)
        self.assertNotIn('&', out)
        self.assertEqual(json.loads(out)['name'], self.PAYLOAD + '& ')

    def test_work_in_progress_does_not_emit_the_raw_name(self):
        from project.models import Action
        from strategy.models import Project
        admin, co = _org_with_admin('zeta')
        bu = BusinessUnit.objects.create(name='Web', company=co)
        p = Project.objects.create(name='P', vertical=bu, owner=admin, why='-', definition_of_done='-',
                                   approved=True, target_completion=date.today() + timedelta(days=30))
        Project.objects.filter(pk=p.pk).update(status='WIP')
        Action.objects.create(project=p, owner=admin, vertical=bu, status='WIP',
                              business_unit=Department.objects.create(name='General'),
                              name=self.PAYLOAD, launch=date.today() + timedelta(days=10))
        self.client.force_login(admin)
        resp = self.client.get('/app/work-in-progress/')
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertNotIn(self.PAYLOAD, body)
        m = re.search(r'var ganttData = (.*?);\n', body)
        self.assertIsNotNone(m)
        self.assertIn(self.PAYLOAD, json.dumps(json.loads(m.group(1))))   # data intact once parsed

    def test_no_raw_safe_json_left_in_templates(self):
        import pathlib
        root = pathlib.Path(__file__).resolve().parent.parent
        hits = [str(p) for p in root.glob('**/templates/**/*.html')
                if re.search(r'\{\{\s*\w*(json|data)\w*\|safe\s*\}\}', p.read_text(errors='ignore'))]
        self.assertEqual(hits, [])


class B19NewYearTests(TestCase):
    def setUp(self):
        from strategy.models import Objective, Project
        self.admin, self.co = _org_with_admin('eta')
        bu = BusinessUnit.objects.create(name='Web', company=self.co)
        self.year = date.today().year
        obj = Objective.objects.filter(company=self.co, year=self.year).first()
        p = Project.objects.create(name='Live work', vertical=bu, owner=self.admin, objective=obj, why='-',
                                   definition_of_done='-', approved=True, value=500000,
                                   target_completion=date.today() + timedelta(days=60))
        Project.objects.filter(pk=p.pk).update(status='WIP', value=500000)
        self.client.force_login(self.admin)

    def counts(self):
        tiles = self.client.get('/app/').context['annual_rocks_data']
        return sum(t['count'] for t in tiles), [t['rock'].name for t in tiles]

    def test_in_flight_work_stays_on_the_tiles_on_january_1(self):
        self.assertEqual(self.counts()[0], 1)
        with mock.patch('django.utils.timezone.localdate', return_value=date(self.year + 1, 1, 1)):
            count, names = self.counts()
        self.assertEqual(count, 1)
        self.assertEqual(names[:3], ['Increase Shopper Volume', 'Increase Close Rate', 'Increase Average Order Value'])

    def test_new_years_default_objectives_are_created(self):
        from strategy.models import Objective
        with mock.patch('django.utils.timezone.localdate', return_value=date(self.year + 1, 1, 1)):
            self.counts()
            self.counts()                                   # idempotent
        new = Objective.objects.filter(company=self.co, year=self.year + 1)
        self.assertEqual(sorted(new.values_list('aee_alignment', flat=True)),
                         ['attract_traffic', 'engage_customers', 'expand_purchase'])

    def test_a_year_already_set_up_is_left_alone(self):
        from strategy.models import Objective
        Objective.objects.create(company=self.co, year=self.year + 1, name='Our own goal', aee_alignment='attract_traffic')
        with mock.patch('django.utils.timezone.localdate', return_value=date(self.year + 1, 1, 1)):
            self.counts()
        self.assertEqual(list(Objective.objects.filter(company=self.co, year=self.year + 1)
                              .values_list('name', flat=True)), ['Our own goal'])


class T05PagesStillRenderTests(TestCase):
    """Every page whose script data now goes through script_json still renders,
    and each embedded value parses as JSON."""

    def test_dashboard_and_analytics_pages(self):
        admin, co = _org_with_admin('theta')
        BusinessUnit.objects.create(name='Web', company=co)
        self.client.force_login(admin)
        pattern = re.compile(r'var (dataMTD|dataQTD|dataYTD|dataNMO|dataNQ|dataNY|perfData|ANALYTICS_CHARTS|ANALYTICS_SCATTER)\s*=\s*(.*?);\s*(?:\n|</script>)')
        for url in ('/app/', '/app/analytics/grow-sales/', '/app/analytics/attract-traffic/',
                    '/app/analytics/engage-customers/', '/app/analytics/expand-purchases/'):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, url)
            found = pattern.findall(resp.content.decode())
            self.assertTrue(found, url)
            for name, value in found:
                json.loads(value)                       # still valid JSON after escaping
