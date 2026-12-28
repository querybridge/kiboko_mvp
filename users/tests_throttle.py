"""F4 (KRANG-DR 2026-12-28-17, N33): limits on password guessing and on emailed
codes and links, counted in the shared database cache so every web process sees
the same counts."""
from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import caches
from django.test import TestCase, override_settings

LOCKED = 'Too many attempts'


class ThrottleBase(TestCase):
    def setUp(self):
        caches['throttle'].clear()
        self.user = User.objects.create_user('ana', 'ana@co.test', 'right-pass-12345')

    def login(self, username, password, ip='203.0.113.5', proxy='10.0.0.1'):
        # As behind PythonAnywhere's front end: REMOTE_ADDR is the proxy, the client is in X-Real-IP.
        return self.client.post('/users/login/', {'username': username, 'password': password},
                                REMOTE_ADDR=proxy, HTTP_X_REAL_IP=ip)


class LoginThrottleTests(ThrottleBase):
    def test_account_locks_after_five_failures_even_with_the_right_password(self):
        for _ in range(5):
            self.assertNotContains(self.login('ana', 'wrong'), LOCKED)
        resp = self.login('ana', 'right-pass-12345')
        self.assertContains(resp, LOCKED, status_code=429)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_account_count_ignores_case_and_spaces(self):
        for name in ('ana', 'ANA', ' Ana ', 'ana', 'aNa'):
            self.login(name, 'wrong')
        self.assertContains(self.login('ana', 'right-pass-12345'), LOCKED, status_code=429)

    def test_account_count_ignores_unicode_lookalikes(self):
        # The form normalizes the username (NFKC) before the lookup, so a full-width
        # variant signs in as the same account and must count against it too.
        fullwidth = '\uff41na'                    # full-width "a" + "na"
        for _ in range(5):
            self.login('ana', 'wrong')
        self.assertContains(self.login(fullwidth, 'right-pass-12345'), LOCKED, status_code=429)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_spellings_the_database_treats_as_one_account_share_one_count(self):
        # Production MySQL compares usernames case- and accent-insensitively
        # (utf8mb3_general_ci), so "\u00e1na" signs in as "ana". Emulate that lookup:
        # the counter must follow the account the sign-in resolves to.
        real = User._default_manager.get_by_natural_key

        def ci_lookup(username):
            import unicodedata
            folded = ''.join(c for c in unicodedata.normalize('NFKD', username)
                             if not unicodedata.combining(c)).lower()
            return real('ana') if folded == 'ana' else real(username)

        with mock.patch.object(type(User._default_manager), 'get_by_natural_key', side_effect=ci_lookup):
            for name in ('\u00e1na', 'an\u00e0', '\u00c1NA', '\u00e2na', 'ana'):
                self.login(name, 'wrong')
            self.assertContains(self.login('\u00e4na', 'right-pass-12345'), LOCKED, status_code=429)

    def test_a_locked_attempt_never_checks_the_password(self):
        for _ in range(5):
            self.login('ana', 'wrong')
        with mock.patch('django.contrib.auth.forms.authenticate') as auth:
            self.assertContains(self.login('ana', 'right-pass-12345'), LOCKED, status_code=429)
        auth.assert_not_called()

    def test_success_clears_the_account_count(self):
        for _ in range(4):
            self.login('ana', 'wrong')
        self.assertEqual(self.login('ana', 'right-pass-12345').status_code, 302)
        self.client.logout()
        for _ in range(4):
            self.login('ana', 'wrong')
        self.assertEqual(self.login('ana', 'right-pass-12345').status_code, 302)

    def test_one_ip_is_limited_across_accounts(self):
        for i in range(20):
            self.login(f'nobody{i}', 'wrong', ip='198.51.100.9')
        self.assertContains(self.login('ana', 'right-pass-12345', ip='198.51.100.9'), LOCKED, status_code=429)
        self.assertEqual(self.login('ana', 'right-pass-12345', ip='192.0.2.1').status_code, 302)

    def test_locked_message_is_the_same_for_unknown_accounts(self):
        for _ in range(5):
            self.login('ghost', 'wrong')
        self.assertContains(self.login('ghost', 'wrong'), LOCKED, status_code=429)


class ClientAddressTests(ThrottleBase):
    def test_ip_limit_keys_on_the_client_not_the_shared_proxy(self):
        for i in range(20):                       # 20 clients behind the same proxy address
            self.login(f'nobody{i}', 'wrong', ip=f'198.51.100.{i + 1}')
        self.assertEqual(self.login('ana', 'right-pass-12345', ip='192.0.2.7').status_code, 302)

    def test_without_the_proxy_header_the_connection_address_is_used(self):
        from django.test import RequestFactory
        from users import throttle
        req = RequestFactory().get('/', REMOTE_ADDR='192.0.2.8')
        self.assertEqual(throttle.client_ip(req), '192.0.2.8')


class CacheSizeTests(TestCase):
    def test_throttle_cache_does_not_cull_live_counts_early(self):
        from django.conf import settings
        self.assertGreaterEqual(int(settings.CACHES['throttle'].get('OPTIONS', {}).get('MAX_ENTRIES', 300)), 100000)


class PasswordResetThrottleTests(ThrottleBase):
    def test_reset_emails_stop_after_three_an_hour_per_address(self):
        with mock.patch('business_unit.email.send', return_value=True) as send:
            for _ in range(5):
                resp = self.client.post('/users/password-reset/', {'email': 'ana@co.test'})
                self.assertEqual(resp.status_code, 302)       # same answer either way
        self.assertEqual(send.call_count, 3)


@override_settings(DEBUG=False)
class TrialCodeThrottleTests(ThrottleBase):
    def test_codes_stop_after_three_an_hour_per_address(self):
        with mock.patch('business_unit.email.send', return_value=True) as send:
            for _ in range(5):
                self.client.post('/users/get-started/', {'action': 'send_code', 'email': 'new@co.test'})
        self.assertEqual(send.call_count, 3)
