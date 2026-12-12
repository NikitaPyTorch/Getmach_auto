"""Offline tests: Telegram/Getmatch are mocked; all databases are temporary."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import Update

from bot import CATEGORY, CANDIDATES, RUN_ALL, SCHEDULE, make_router
from bot_auth import Logins
from bot_schedule import (DailyScheduler, advance_schedule, configure_schedule, due_schedules,
                          next_run_at, schedule_settings)
from bot_service import account_key, run_applications
import bot_store
from main import GetmatchError, LOCAL
from search_config import category_matches, level_matches, load_config
from test_telegram_bot import FakeSite, PROFILE, Response


class CategoryRulesTests(unittest.TestCase):
    def setUp(self):
        LOCAL.mkdir(exist_ok=True)

    def test_all_categories_and_false_positives(self):
        config = load_config()
        samples = [
            ('python', 'Python-разработчик', 'Python', True),
            ('python', 'Fullstack Engineer', 'React, Django', True),
            ('python', 'Senior Backend Engineer — Machine Learning Infrastructure', 'Python', False),
            ('python', 'Data Engineer', 'Python', False),
            ('python', 'QA Automation Engineer', 'Python', False),
            ('python', 'Go Backend Developer', 'Python', False),
            ('go', 'Backend Developer', 'Go, PostgreSQL', True),
            ('go', 'Golang Developer', '', True),
            ('go', 'Go-to-market Engineer', '', False),
            ('devops', 'Site Reliability Engineer', 'Linux', True),
            ('devops', 'Platform Engineer', 'Kubernetes', True),
            ('devops', 'Backend Developer', 'Docker, CI/CD', False),
            ('dotnet', 'C# Developer', '', True),
            ('dotnet', 'Backend Engineer', 'ASP.NET, Entity Framework', True),
            ('dotnet', 'QA Automation Engineer', 'C#', False),
            ('aqa_java', 'QA Automation Engineer', 'Java, Selenium', True),
            ('aqa_java', 'SDET', 'Selenide', True),
            ('aqa_java', 'Java Developer', '', False),
            ('aqa_java', 'QA Automation Engineer', 'JavaScript, Playwright', False),
            ('aqa_java', 'Manual QA Engineer', 'Java', False),
        ]
        for category, title, description, expected in samples:
            with self.subTest(category=category, title=title):
                self.assertEqual(category_matches({'position': title, 'offer_description': description},
                                                  category, config), expected)

    def test_levels_and_ungraded_policy(self):
        config = load_config()
        for level, title in [('junior', 'Junior Python Developer'), ('middle', 'Middle Go Developer'),
                             ('senior', 'Ведущий .NET-разработчик')]:
            self.assertEqual(level_matches({'position': title}, level, config), (True, False))
        self.assertEqual(level_matches({'position': 'Senior Python Developer'}, 'junior', config), (False, False))
        self.assertEqual(level_matches({'position': 'Python Developer'}, 'junior', config), (True, True))
        config['include_ungraded'] = False
        self.assertEqual(level_matches({'position': 'Python Developer'}, 'middle', config), (False, True))

    def test_config_errors_and_custom_search_rules(self):
        with TemporaryDirectory(dir=LOCAL) as folder:
            path = Path(folder) / 'config.json'
            config = load_config()
            config['categories']['python']['technology'] = [r'\bpyramid\b']
            path.write_text(json.dumps(config), encoding='utf-8')
            changed = load_config(path)
            self.assertTrue(category_matches({'position': 'Pyramid Developer'}, 'python', changed))
            self.assertFalse(category_matches({'position': 'Django Developer'}, 'python', changed))
            config['levels']['junior'] = ['[']
            path.write_text(json.dumps(config), encoding='utf-8')
            with self.assertRaises(GetmatchError):
                load_config(path)

    def test_category_search_scans_all_specializations_and_checks_level(self):
        site = FakeSite()
        offer = site.offers[0]
        site.offers = [{**offer, 'id': index, 'url': f'/vacancies/{index}-test', 'position': title}
                       for index, title in [(101, 'Middle Python Developer'), (102, 'Fullstack Engineer'),
                                            (103, 'Senior Python Developer'), (104, 'ML Engineer')]]
        original = site.get

        def get(url, *, params, **kwargs):
            if urlsplit(url).path == '/api/auth/me' and params is None:
                return Response({'id': 'site-account', 'specializations': ['java'], 'locations': ['remote']})
            if urlsplit(url).path == '/api/offers':
                query = parse_qs(params)
                self.assertNotIn('sp', query)
                self.assertEqual(query['l'], ['remote'])
            return original(url, params=params, **kwargs)

        prefs = {'account': account_key(PROFILE), 'letter': 'Тест', 'query': None, 'stack': [],
                 'category': 'python', 'level': 'middle', 'filters': bot_store.default_filters()}
        with TemporaryDirectory(dir=LOCAL) as folder, patch.object(site, 'get', side_effect=get):
            result = run_applications(site, prefs, Event(), Path(folder) / 'ledger.sqlite3', preview=True)
        self.assertEqual(result['found'], 2)
        self.assertEqual(result['category_rejected'], 1)
        self.assertEqual(result['level_rejected'], 1)
        self.assertEqual(result['ungraded'], 1)
        self.assertEqual(len(result['ready']), 2)
        self.assertFalse(site.posts)

    def test_same_vacancy_can_receive_applications_from_different_accounts(self):
        with TemporaryDirectory(dir=LOCAL) as folder:
            ledger = Path(folder) / 'ledger.sqlite3'
            for profile_id in (7, 8):
                profile = {**PROFILE, 'id': profile_id}
                site = FakeSite()
                site.offers = site.offers[:1]
                original = site.get

                def get(url, *, params, **kwargs):
                    if urlsplit(url).path == '/api/profiles':
                        return Response(profile)
                    if urlsplit(url).path == '/api/auth/me':
                        return Response({**profile, 'id': f'site-account-{profile_id}', 'already_applied': False})
                    return original(url, params=params, **kwargs)

                prefs = {'account': account_key(profile), 'query': None, 'stack': [], 'letter': 'Тест',
                         'category': 'python', 'level': 'middle', 'filters': bot_store.default_filters()}
                with patch.object(site, 'get', side_effect=get), patch.object(Event, 'wait', return_value=False):
                    first = run_applications(site, prefs, Event(), ledger)
                    again = run_applications(site, prefs, Event(), ledger)
                self.assertEqual(first['applied'], 1)
                self.assertEqual(again['applied'], 0)
                self.assertEqual(len(site.posts), 1)


class ScheduleStorageTests(unittest.TestCase):
    def setUp(self):
        LOCAL.mkdir(exist_ok=True)
        folder = self.enterContext(TemporaryDirectory(dir=LOCAL))
        self.enterContext(patch.object(bot_store, 'BOT_DIR', Path(folder)))
        self.now = datetime(2026, 11, 20, 5, 0, tzinfo=timezone.utc)  # 08:00 Moscow

    def test_persistent_schedule_claim_once_per_local_day_and_disable(self):
        self.assertIsNone(schedule_settings(42))
        configured = configure_schedule(42, '09:30', now=self.now)
        due = self.now + timedelta(hours=1, minutes=30)
        self.assertEqual(configured['next_run_at'], due.timestamp())
        self.assertEqual(due_schedules(self.now), [])
        row, = due_schedules(due)
        self.assertTrue(advance_schedule(row, due, claim=True))
        self.assertFalse(advance_schedule(row, due, claim=True))
        # Reconfigure the time and recreate scheduler on the same day.
        row = configure_schedule(42, '10:00', now=due)
        later = due + timedelta(minutes=30)
        self.assertEqual(row['next_run_at'], (later + timedelta(days=1)).timestamp())
        self.assertFalse(advance_schedule(row, later, claim=True))
        self.assertEqual(due_schedules(later), [])
        configure_schedule(42, None, now=later)
        self.assertFalse(schedule_settings(42)['enabled'])
        self.assertEqual(due_schedules(later + timedelta(days=10)), [])

    def test_next_day_timezone_and_time_validation(self):
        for value in ('24:00', '9:30', '10:60', 'no'):
            with self.assertRaises(ValueError):
                configure_schedule(42, value, now=self.now)
        end = datetime(2026, 11, 20, 21, 0, tzinfo=timezone.utc)  # 00:00 Nov 21 Moscow
        due = datetime.fromtimestamp(next_run_at('00:00', 180, end), timezone.utc)
        self.assertEqual(due, end + timedelta(days=1))

    def test_categories_persist_per_candidate_and_survive_relogin(self):
        first = bot_store.save_link(42, 'one', None, 'Первый')
        second = bot_store.save_link(42, 'two', None, 'Второй')
        bot_store.save_category(42, first, 'python', 'senior')
        bot_store.save_category(42, second, 'go', 'junior')
        bot_store.save_link(42, 'one', None)
        self.assertEqual(bot_store.settings(42, first)['category'], 'python')
        self.assertEqual(bot_store.settings(42, second)['level'], 'junior')
        with self.assertRaises(ValueError):
            bot_store.save_category(43, first, 'devops', 'middle')
        bot_store.delete_candidate(42, first)
        with bot_store.connection() as db:
            self.assertEqual(db.execute('SELECT candidate_id FROM candidate_categories').fetchall(), [(second,)])


class ScheduleTelegramTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        LOCAL.mkdir(exist_ok=True)
        folder = self.enterContext(TemporaryDirectory(dir=LOCAL))
        self.enterContext(patch.object(bot_store, 'BOT_DIR', Path(folder)))
        self.send = self.enterContext(patch.object(Bot, '__call__', new_callable=AsyncMock))
        self.bot = await self.enterAsyncContext(Bot('123456:fake_test_token'))
        self.scheduler = DailyScheduler()
        self.jobs, self.batches = {}, {}
        self.dispatcher = Dispatcher(events_isolation=SimpleEventIsolation())
        self.dispatcher.include_router(make_router(self.jobs, Logins(), self.batches, self.scheduler))
        self.now = datetime(2026, 11, 20, 5, 0, tzinfo=timezone.utc)
        self.due = self.now + timedelta(hours=1)
        self.ids = []
        for index, category in enumerate(('python', 'go', 'python')):
            cid = bot_store.save_link(42, f'account-{index}', None, f'Кандидат {index}')
            self.ids.append(cid)
            bot_store.save_category(42, cid, category, 'middle')
            bot_store.save(42, 'letter', f'Письмо {index}')
        configure_schedule(42, '09:00', now=self.now)

    async def feed(self, text):
        await self.dispatcher.feed_update(self.bot, Update.model_validate({'update_id': 1, 'message': {
            'message_id': 1, 'date': 0, 'chat': {'id': 42, 'type': 'private'},
            'from': {'id': 42, 'is_bot': False, 'first_name': 'Тест'}, 'text': text}}))

    async def click(self, data):
        await self.dispatcher.feed_update(self.bot, Update.model_validate({'update_id': 2, 'callback_query': {
            'id': 'test', 'chat_instance': 'test', 'data': data,
            'from': {'id': 42, 'is_bot': False, 'first_name': 'Тест'},
            'message': {'message_id': 2, 'date': 1, 'chat': {'id': 42, 'type': 'private'},
                        'from': {'id': 123456, 'is_bot': True, 'first_name': 'Бот'}}}}))

    async def test_scheduled_batch_uses_each_category_and_never_repeats_after_restart(self):
        seen = []

        def worker(owner, prefs, stop, **kwargs):
            seen.append((owner, prefs['candidate_id'], prefs['category'], prefs['level'], prefs['letter']))
            self.assertEqual(prefs['filters'], bot_store.default_filters())
            return {'found': 2, 'applied': 1, 'skipped': 1, 'failed': 0,
                    'applications': [], 'errors': [], 'stopped': False}

        with patch('bot.run_for_user', side_effect=worker):
            await self.scheduler.tick(self.bot, self.dispatcher, now=self.due)
            task = self.batches[42][1]
            await self.scheduler.tick(self.bot, self.dispatcher, now=self.due)
            await asyncio.wait_for(task, 5)
            restarted = DailyScheduler()
            restarted.launch = self.scheduler.launch
            await restarted.tick(self.bot, self.dispatcher, now=self.due + timedelta(minutes=1))
        self.assertEqual([row[2] for row in seen], ['python', 'go', 'python'])
        self.assertEqual([row[4] for row in seen], ['Письмо 0', 'Письмо 1', 'Письмо 2'])
        self.assertTrue(all(bot_store.settings(42, cid)['report'] for cid in self.ids))
        texts = [call.args[0].text for call in self.send.call_args_list if hasattr(call.args[0], 'text')]
        self.assertTrue(any('Подтверждено новых откликов: 3' in text for text in texts))
        self.assertEqual(self.jobs, {})

    async def test_busy_batch_is_deferred_and_missed_days_are_not_replayed(self):
        self.batches[42] = (Event(), None)
        await self.scheduler.tick(self.bot, self.dispatcher, now=self.due)
        self.assertEqual(len(due_schedules(self.due)), 1)
        self.batches.clear()
        launch = AsyncMock()
        self.scheduler.launch = launch
        await self.scheduler.tick(self.bot, self.dispatcher, now=self.due + timedelta(days=2))
        launch.assert_not_awaited()
        self.assertEqual(due_schedules(self.due + timedelta(days=2)), [])

    async def test_time_ui_and_category_buttons_guard_stale_selection(self):
        with patch('bot_schedule.utc_now', return_value=self.now):
            await self.feed(SCHEDULE)
            await self.feed('25:00')
            self.assertIn('ЧЧ:ММ', self.send.call_args.args[0].text)
            await self.feed('11:45')
        self.assertEqual(schedule_settings(42)['run_time'], '11:45')
        await self.feed(SCHEDULE)
        await self.feed('выкл')
        self.assertFalse(schedule_settings(42)['enabled'])
        # Navigation works even while the bot is waiting for a time.
        await self.feed(SCHEDULE)
        await self.feed(CANDIDATES)
        self.assertIn('Выбери кандидата', self.send.call_args_list[-2].args[0].text)
        await self.feed(CATEGORY)
        selected = self.ids[-1]
        await self.click(f'category:{selected}:dotnet')
        await self.click(f'level:{selected}:dotnet:senior')
        self.assertEqual(bot_store.settings(42, selected)['category'], 'dotnet')
        await self.click(f'level:{selected}:go:junior')
        self.assertEqual(bot_store.settings(42, selected)['category'], 'dotnet')


if __name__ == '__main__':
    unittest.main()
