"""Release marker: every response carries the token the running process started with,
so a release script can tell new processes from old ones (KRANG review of v9)."""
from django.test import TestCase, override_settings


class ReleaseMarkerTests(TestCase):
    @override_settings(KIBOKO_RELEASE='tok-7f3a')
    def test_responses_carry_the_process_release_token(self):
        self.assertEqual(self.client.get('/users/login/')['X-Kiboko-Release'], 'tok-7f3a')

    @override_settings(KIBOKO_RELEASE='')
    def test_no_header_without_a_token(self):
        self.assertNotIn('X-Kiboko-Release', self.client.get('/users/login/'))
