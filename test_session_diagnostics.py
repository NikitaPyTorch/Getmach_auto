from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from playwright.sync_api import TimeoutError as PlaywrightTimeout

from check_sessions import record_check, verify_profile
from bot_service import account_key
from main import LOCAL
from test_telegram_bot import PROFILE, Response


class SessionDiagnosticTests(unittest.TestCase):
    def test_only_same_snapshot_success_across_24h_proves_continued_validity(self):
        LOCAL.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=LOCAL) as folder:
            database = Path(folder) / 'checks.sqlite3'
            valid = {'status': 'valid', 'http_status': 200}
            first = record_check(database, 'account', 'snapshot-a', valid, 100000)
            self.assertFalse(first['valid_after_24_hours'])
            self.assertFalse(record_check(database, 'account', 'snapshot-a', valid, 100001)['valid_after_24_hours'])
            self.assertTrue(record_check(database, 'account', 'snapshot-a', valid, 186400)['valid_after_24_hours'])
            self.assertFalse(record_check(database, 'account', 'snapshot-b', valid, 186400)['valid_after_24_hours'])
            self.assertFalse(record_check(database, 'other-account', 'snapshot-a', valid, 186400)['valid_after_24_hours'])
            self.assertFalse(record_check(database, 'account', 'snapshot-a', {'status': 'http_error'}, 200000)['valid_after_24_hours'])

    def test_wrong_profile_and_expired_session_cannot_be_reported_valid(self):
        class Request:
            def __init__(self, status=200):
                self.status = status

            def get(self, *args, **kwargs):
                return Response(PROFILE, self.status)

        self.assertEqual(verify_profile(Request(), account_key(PROFILE))['status'], 'valid')
        self.assertEqual(verify_profile(Request(), 'other-account')['status'], 'wrong_account')
        self.assertEqual(verify_profile(Request(401), account_key(PROFILE))['status'], 'reauthorization_required')
        self.assertEqual(verify_profile(Request(429), account_key(PROFILE))['http_status'], 429)
        with patch('check_sessions.api_get', return_value={}):
            self.assertEqual(verify_profile(Request(), 'account')['status'], 'reauthorization_required')
        with patch('check_sessions.api_get', side_effect=PlaywrightTimeout('private_cookie_payload')):
            result = verify_profile(Request(), 'account')
            self.assertEqual(result['status'], 'connection_error')
            self.assertNotIn('private_cookie_payload', str(result))


if __name__ == '__main__':
    unittest.main()
