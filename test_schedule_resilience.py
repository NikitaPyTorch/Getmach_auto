"""Daily scheduling and stored auth behavior, with temporary data and fake services."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet

import bot_store
from bot_schedule import (DailyScheduler, advance_schedule, configure_schedule, due_schedules,
                          schedule_settings)
from bot_service import account_key, checked_profile, run_applications
from main import LOCAL, GetmatchError
from session_store import load_session, save_session, session_path
from test_telegram_bot import PROFILE, FakeSite, Response
from urllib.parse import urlsplit


class ScheduleResilienceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        LOCAL.mkdir(exist_ok=True)
        folder = self.enterContext(TemporaryDirectory(dir=LOCAL))
        self.enterContext(patch.object(bot_store, 'BOT_DIR', Path(folder)))
        self.now = datetime(2026, 12, 11, 5, 0, tzinfo=timezone.utc)  # 08:00 Moscow
        self.due = self.now + timedelta(hours=1)

    async def test_one_failed_owner_does_not_starve_other_schedules_or_log_payloads(self):
        for owner in (42, 43):
            configure_schedule(owner, '09:00', now=self.now)
        scheduler = DailyScheduler()
        launched = []

        async def launch(bot, dispatcher, schedule, now):
            if schedule['user_id'] == 42:
                raise RuntimeError('private-test-token must never enter logs')
            if advance_schedule(schedule, now, claim=True):
                launched.append(schedule['user_id'])

        scheduler.launch = launch
        with self.assertLogs('bot_schedule', level='ERROR') as logs:
            await scheduler.tick(None, None, now=self.due)
        self.assertEqual(launched, [43])
        self.assertNotIn('private-test-token', '\n'.join(logs.output))
        self.assertEqual([row['user_id'] for row in due_schedules(self.due)], [42])

    async def test_daily_run_restarts_next_day_and_claim_is_per_owner_and_date(self):
        for owner in (42, 43):
            configure_schedule(owner, '09:00', now=self.now)
        records = []

        async def launch(bot, dispatcher, schedule, now):
            if advance_schedule(schedule, now, claim=True):
                records.append((schedule['user_id'], now.date()))

        for now in (self.due, self.due, self.due + timedelta(days=1), self.due + timedelta(days=1)):
            restarted = DailyScheduler()
            restarted.launch = launch
            await restarted.tick(None, None, now=now)
        self.assertEqual(len(records), 4)
        self.assertEqual({owner for owner, _ in records}, {42, 43})
        self.assertEqual({day for _, day in records}, {self.due.date(), (self.due + timedelta(days=1)).date()})

    async def test_schedule_change_and_disable_invalidate_a_stale_tick(self):
        stale = configure_schedule(42, '09:00', now=self.now)
        updated = configure_schedule(42, '10:00', now=self.now)
        self.assertFalse(advance_schedule(stale, self.due, claim=True))
        self.assertEqual(schedule_settings(42)['next_run_at'], updated['next_run_at'])
        configure_schedule(42, None)
        self.assertFalse(advance_schedule(updated, self.due + timedelta(hours=2), claim=True))
        self.assertFalse(schedule_settings(42)['enabled'])

    async def test_busy_or_unavailable_launcher_gets_a_bounded_catch_up_window(self):
        configured = configure_schedule(42, '09:00', now=self.now)
        scheduler = DailyScheduler()
        calls = []

        async def busy(bot, dispatcher, schedule, now):
            calls.append(now)
            # A busy batch declines to claim; the next tick may retry.

        scheduler.launch = busy
        await scheduler.tick(None, None, now=self.due + timedelta(minutes=59))
        self.assertEqual(len(calls), 1)
        self.assertEqual(schedule_settings(42)['next_run_at'], configured['next_run_at'])
        await scheduler.tick(None, None, now=self.due + timedelta(minutes=61))
        self.assertEqual(len(calls), 1)
        self.assertEqual(schedule_settings(42)['next_run_at'], (self.due + timedelta(days=1)).timestamp())
        self.assertEqual(due_schedules(self.due + timedelta(minutes=61)), [])


class StoredAuthContinuityTests(unittest.TestCase):
    def setUp(self):
        LOCAL.mkdir(exist_ok=True)
        folder = self.enterContext(TemporaryDirectory(dir=LOCAL))
        self.folder = Path(folder)
        self.enterContext(patch.object(bot_store, 'BOT_DIR', self.folder / 'store'))
        self.enterContext(patch.dict(os.environ, {'GETMATCH_SESSION_KEY': Fernet.generate_key().decode()}))

    def test_two_old_stored_sessions_restore_separately_and_mocked_api_accepts(self):
        """Proves client persistence only; fake GETs cannot establish Getmatch's real TTL."""
        for index in (1, 2):
            profile = {**PROFILE, 'id': index}
            tag = 'login-' + str(index) * 32
            cid = bot_store.save_link(42, account_key(profile), tag, f'Кандидат {index}')
            state = {'cookies': [{'name': 'session', 'value': f'fake-session-{index}',
                                  'domain': 'example.invalid', 'path': '/', 'expires': -1,
                                  'httpOnly': True, 'secure': True, 'sameSite': 'Lax'}], 'origins': []}
            save_session(bot_store.browser_dir(42, tag), state)
            path = session_path(bot_store.browser_dir(42, tag))
            self.assertNotIn(f'fake-session-{index}'.encode(), path.read_bytes())
            old_timestamp = (datetime.now(timezone.utc) - timedelta(hours=26)).timestamp()
            os.utime(path, (old_timestamp, old_timestamp))
            restored = load_session(bot_store.browser_dir(42, tag))
            self.assertEqual(restored, state)
            request = FakeSite()
            original = request.get

            def get(url, *, params, **kwargs):
                if urlsplit(url).path == '/api/profiles':
                    return Response(profile)
                return original(url, params=params, **kwargs)

            with patch.object(request, 'get', side_effect=get):
                self.assertEqual(checked_profile(request, bot_store.settings(42, cid)['account'])['id'], index)
            self.assertEqual(request.posts, [])

    @unittest.skipIf(os.name == 'nt', 'Fernet storage')
    def test_wrong_key_leaves_snapshot_available_for_the_original_key(self):
        state = {'cookies': [], 'origins': []}
        save_session(self.folder, state)
        with patch.dict(os.environ, {'GETMATCH_SESSION_KEY': Fernet.generate_key().decode()}):
            with self.assertRaisesRegex(GetmatchError, 'Обновить вход'):
                load_session(self.folder)
        self.assertEqual(load_session(self.folder), state)

    def test_session_expiry_keeps_both_candidates_and_settings(self):
        first = bot_store.save_link(42, account_key(PROFILE), None, 'Первый')
        second = bot_store.save_link(42, 'other-account', None, 'Второй')
        bot_store.save_category(42, first, 'python', 'middle')
        bot_store.save(42, 'letter', 'Сохранённое письмо', candidate_id=first)
        site = FakeSite()
        original = site.get

        def get(url, *, params, **kwargs):
            if urlsplit(url).path == '/api/profiles':
                return Response({}, status=401)
            return original(url, params=params, **kwargs)

        with patch.object(site, 'get', side_effect=get):
            report = run_applications(site, bot_store.settings(42, first), Event(), self.folder / 'ledger.sqlite3')
        self.assertEqual(report['applied'], 0)
        self.assertIn('истекла', report['errors'][0])
        self.assertEqual([row['candidate_id'] for row in bot_store.candidates(42)], [first, second])
        self.assertEqual(bot_store.settings(42, first)['letter'], 'Сохранённое письмо')
        self.assertEqual(bot_store.settings(42, first)['category'], 'python')


if __name__ == '__main__':
    unittest.main()
