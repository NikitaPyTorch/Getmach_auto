import asyncio
from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from aiogram import Bot, Dispatcher
from aiogram.types import Update
from playwright.async_api import TimeoutError as BrowserTimeoutError

from bot import (ADD_CANDIDATE, AUTH, CANDIDATES, FILTERS, RUN, RUN_ACTION,
                 RUN_ALL, RUN_ALL_ACTION, STOP, STOP_ALL, DELETE, RELOGIN, make_router)
import bot_store
from bot_auth import LoginFlow, Logins, is_otp_response, otp_result
from bot_service import account_key, profile_stack, run_applications
from main import LOCAL, GetmatchError, demo_offers, get_offers
from session_store import load_session, save_session


PROFILE = {'id': 7, 'first_name': 'Анна', 'last_name': 'Примерова',
           'salary_expectations_currency': 'RUB', 'salary_expectations_from': 100,
           'location_id': 'test', 'citizenships': [], 'work_permits': [],
           'skills': [{'name': 'Python'}, {'name': 'FastAPI'}]}


class Response:
    def __init__(self, data, status=200):
        self.data = data
        self.status = status
        self.ok = status == 200

    def json(self):
        return self.data

    def dispose(self):
        pass


class FakeSite:
    def __init__(self, status=200, stop=None):
        offer = demo_offers()[0]
        self.offers = [offer, {**offer, 'id': 103, 'url': '/vacancies/103-demo-python'}, demo_offers()[1]]
        self.posts = []
        self.status = status
        self.stop = stop

    def get(self, url, *, params, **kwargs):
        path = urlsplit(url).path
        if path == '/api/profiles':
            return Response(PROFILE)
        if path == '/api/offers':
            return Response({'offers': self.offers, 'meta': {'offset': 0, 'limit': 20, 'total': 3}})
        if path == '/api/auth/me':
            if self.stop is not None:
                self.stop.set()
            return Response({**PROFILE, 'id': 'site-account', 'already_applied': False})
        raise AssertionError(path)

    def post(self, url, *, multipart, **kwargs):
        self.posts.append((urlsplit(url).path, multipart['cover_letter']))
        return Response({'application_id': 'confirmed'}, self.status if len(self.posts) == 1 else 200)


class ApplicationTests(unittest.TestCase):
    def test_profile_stack_uses_resume_experience_and_normalizes_duplicates(self):
        profile = {'skills': [{'name': 'Python'}], 'skills_detailed': [{'name': 'python'}, {'name': 'Django'}],
                   'experience': [{'skills': [{'name': 'FastAPI'}, {'name': 'Django'}]}, None]}
        self.assertEqual(profile_stack(profile), ['Python', 'Django', 'FastAPI'])

    def setUp(self):
        LOCAL.mkdir(exist_ok=True)
        folder = self.enterContext(TemporaryDirectory(dir=LOCAL))
        self.ledger = Path(folder) / 'attempts.sqlite3'
        self.prefs = {'account': account_key(PROFILE), 'letter': 'Привет! {Текст}', 'query': 'Python',
                      'stack': ['Python', 'FastAPI'],
                      'filters': {'minimum': 2, 'pages': 1, 'limit': 2, 'exclude': []}}
        self.stop = Event()

    def run_site(self, site):
        return run_applications(site, self.prefs, self.stop, self.ledger)

    def test_continue_after_error_and_persist_deduplication(self):
        site = FakeSite(status=500)
        result = self.run_site(site)
        self.assertEqual([result[key] for key in ('found', 'applied', 'skipped', 'failed')], [2, 1, 0, 1])
        self.assertEqual(site.posts[0], ('/api/offers/101/apply', 'Привет! {Текст}'))
        self.assertIn('/103-', result['applications'][0]['url'])
        with closing(sqlite3.connect(self.ledger)) as db:
            self.assertEqual(db.execute('SELECT status FROM attempts ORDER BY vacancy_id').fetchall(),
                             [('pending',), ('sent',)])
        new_site = FakeSite()
        self.assertEqual(self.run_site(new_site)['skipped'], 2)
        self.assertFalse(new_site.posts)

    def test_stop_on_rate_limit(self):
        site = FakeSite(status=429)
        result = self.run_site(site)
        self.assertEqual(result['failed'], 1)
        self.assertEqual(len(site.posts), 1)
        self.assertTrue(result['rate_limited'])

    def test_stop_before_sending(self):
        site = FakeSite(stop=self.stop)
        result = self.run_site(site)
        self.assertTrue(result['stopped'])
        self.assertEqual(result['skipped'], 2)
        self.assertFalse(site.posts)

    def test_profile_mismatch(self):
        self.prefs['account'] = 'other'
        site = FakeSite()
        self.assertIn('другой аккаунт', self.run_site(site)['errors'][0])
        self.assertFalse(site.posts)

    def test_profile_stack_without_manual_filters(self):
        self.prefs.update(query=None, stack=[])
        site = FakeSite()
        site.offers[2] = {**site.offers[0], 'id': 104, 'url': '/vacancies/104-ml',
                          'position': 'Ведущий ML-инженер'}
        result = self.run_site(site)
        self.assertEqual(result['found'], 2)
        self.assertEqual(result['applied'], 2)
        self.assertEqual(result['scope'], 'Python development')
        self.assertNotIn('/api/offers/104/apply', [path for path, _ in site.posts])

    def test_all_mode_processes_more_than_fifteen_matches(self):
        self.prefs['filters']['limit'] = None
        site = FakeSite()
        offer = site.offers[0]
        site.offers = [{**offer, 'id': i, 'url': f'/vacancies/{i}-python'} for i in range(101, 118)]
        with patch.object(self.stop, 'wait'):
            result = self.run_site(site)
        self.assertEqual(result['applied'], 17)
        self.assertEqual(result['skipped'], 0)

    def test_report_counts_only_relevant_manual_vacancies(self):
        site = FakeSite()
        base = site.offers[0]
        site.offers = [base,
                       {**base, 'id': 104, 'url': '/vacancies/104-django',
                        'position': 'Django Developer', 'type': 'external'},
                       {**base, 'id': 105, 'url': '/vacancies/105-python', 'type': 'external',
                        'position': 'Python Developer', 'offer_description': ''}]
        result = self.run_site(site)
        self.assertEqual(result['found'], 3)
        self.assertEqual(result['matched'], 2)
        self.assertEqual(result['unsupported'], 1)
        self.assertEqual(result['filter_reasons'], {'stack': 1})
        self.assertEqual(result['manual'][0]['title'], 'Django Developer')

    def test_site_only_uses_internal_apply_but_external_does_not(self):
        site = FakeSite()
        base = {**site.offers[0], 'type': 'only_web'}
        site.offers = [base, {**base, 'id': 104, 'url': '/vacancies/104-python',
                             'offer_type': 'external'}]
        result = self.run_site(site)
        self.assertEqual(result['applied'], 1)
        self.assertEqual(result['unsupported'], 1)
        self.assertEqual([path for path, _ in site.posts], ['/api/offers/101/apply'])

    def test_auto_uses_all_specializations_from_site_profile(self):
        self.prefs.update(query=None, stack=[])
        site = FakeSite()
        site.offers[1] = {**site.offers[1], 'position': 'Fullstack Engineer'}
        site.offers[2] = {**site.offers[0], 'id': 104, 'url': '/vacancies/104-ml-infrastructure',
                          'position': 'Senior Backend Engineer — Machine Learning Infrastructure'}
        original_get = site.get

        def get(url, *, params, **kwargs):
            path = urlsplit(url).path
            if path == '/api/auth/me' and params is None:
                return Response({'id': 'site-account', 'specializations': ['python', 'fullstack'],
                                 'locations': ['remote', 'unknown'], 'salary': 'salary_200_plus'})
            if path == '/api/offers':
                query = parse_qs(params)
                if 'sp' in query:
                    self.assertEqual(query['sp'], ['python', 'fullstack'])
                self.assertEqual(query['l'], ['remote'])
                self.assertEqual(query['sa'], ['200000'])
            return original_get(url, params=params, **kwargs)

        with patch.object(site, 'get', side_effect=get):
            result = self.run_site(site)
        self.assertTrue(result['profile_filters'])
        self.assertIn('Fullstack Engineer', [item['title'] for item in result['applications']])
        self.assertNotIn('/api/offers/104/apply', [path for path, _ in site.posts])

    def test_python_profile_expands_to_fullstack_with_python_backend(self):
        self.prefs.update(query=None, stack=['Python', 'Django'])
        self.prefs['filters'].update(minimum=1, limit=None)
        site = FakeSite()
        base = site.offers[0]
        site.offers = [
            {**base, 'id': index, 'url': f'/vacancies/{index}-test', 'position': title,
             'offer_description': description}
            for index, title, description in (
                (101, 'Full-stack Engineer', 'Django, React'),
                (102, 'Fullstack Engineer', 'React, TypeScript'),
                (103, 'Django Developer', 'Разработка API'),
                (104, 'ML Engineer', 'Python, Django'),
            )
        ]
        original_get = site.get

        def get(url, *, params, **kwargs):
            path = urlsplit(url).path
            if path == '/api/auth/me' and params is None:
                return Response({'id': 'site-account', 'specializations': ['python']})
            if path == '/api/offers' and isinstance(params, str):
                self.assertEqual(parse_qs(params)['sp'], ['python', 'fullstack'])
            return original_get(url, params=params, **kwargs)

        with patch.object(site, 'get', side_effect=get), patch.object(self.stop, 'wait'):
            result = self.run_site(site)
        self.assertEqual(result['found'], 2)
        self.assertEqual([path for path, _ in site.posts],
                         ['/api/offers/101/apply', '/api/offers/103/apply'])

    def test_preview_merges_broader_results_without_sending(self):
        self.prefs.update(query=None, letter=None)
        site = FakeSite()
        original_get = site.get
        base = site.offers[0]
        site.offers = [base]

        def get(url, *, params, **kwargs):
            path = urlsplit(url).path
            if path == '/api/auth/me' and params is None:
                return Response({'id': 'site-account', 'specializations': ['python']})
            if path == '/api/offers':
                rows = [base]
                if not isinstance(params, str):
                    rows += [{**base, 'id': 105, 'url': '/vacancies/105-fullstack', 'position': 'Fullstack Engineer'},
                             {**base, 'id': 106, 'url': '/vacancies/106-ml', 'position': 'ML Engineer'}]
                return Response({'offers': rows, 'meta': {'offset': 0, 'limit': 20, 'total': len(rows)}})
            return original_get(url, params=params, **kwargs)

        with patch.object(site, 'get', side_effect=get), patch.object(self.stop, 'wait'):
            result = run_applications(site, self.prefs, self.stop, self.ledger, preview=True)
        self.assertEqual((result['extra_scanned'], result['extra_matched']), (2, 1))
        self.assertEqual(len(result['ready']), 2)
        self.assertEqual(result['skipped'], 0)
        self.assertFalse(site.posts)

    def test_scan_all_pages_includes_matches_after_page_five(self):
        site = FakeSite()
        offsets = []

        def get_page(url, *, params, **kwargs):
            offset = params['offset']
            offsets.append(offset)
            return Response({'offers': [{'id': offset + 1}],
                             'meta': {'offset': offset, 'limit': 20, 'total': 121}})

        with patch.object(site, 'get', side_effect=get_page), patch('main.sleep'):
            offers = get_offers(site, None)
        self.assertEqual(offsets, [0, 20, 40, 60, 80, 100, 120])
        self.assertEqual(offers[-1]['id'], 121)


class TelegramTests(unittest.IsolatedAsyncioTestCase):
    async def test_dialog_isolation_and_single_job(self):
        LOCAL.mkdir(exist_ok=True)
        folder = self.enterContext(TemporaryDirectory(dir=LOCAL))
        self.enterContext(patch.object(bot_store, 'BOT_DIR', Path(folder)))
        send = self.enterContext(patch.object(Bot, '__call__', new_callable=AsyncMock))
        jobs = {}
        dispatcher = Dispatcher()
        logins = Logins()

        async def fake_verify(user_id, code):
            if code != '1234':
                return False
            bot_store.save(user_id, 'account', account_key(PROFILE))
            return True

        logins.request = AsyncMock()
        logins.verify = AsyncMock(side_effect=fake_verify)
        dispatcher.include_router(make_router(jobs, logins))

        def fake_run(user_id, prefs, stop, *, preview=False):
            stop.wait(3)
            return {'found': 2, 'applied': 0, 'skipped': 2, 'failed': 0,
                    'applications': [], 'errors': [], 'stopped': stop.is_set()}

        work = self.enterContext(patch('bot.run_for_user', side_effect=fake_run))
        async with Bot('123456:fake_test_token') as bot:
            async def feed(text, user_id=42):
                update = Update.model_validate({'update_id': 1, 'message': {
                    'message_id': 1, 'date': 0, 'chat': {'id': user_id, 'type': 'private'},
                    'from': {'id': user_id, 'is_bot': False, 'first_name': 'Тест'}, 'text': text,
                }})
                await dispatcher.feed_update(bot, update)

            await feed('/start')
            self.assertIn('необходимо авторизоваться', send.call_args.args[0].text)
            await feed(AUTH)
            self.assertIn('email', send.call_args.args[0].text)
            await feed('bad-email')
            logins.request.assert_not_awaited()
            await feed('name@example.com')
            logins.request.assert_awaited_once_with(42, 'name@example.com')
            await feed('0000')
            self.assertIn('Неверный', send.call_args.args[0].text)
            await feed('1234')
            cid = bot_store.settings(42)['candidate_id']
            for data in (f'category:{cid}:python', f'level:{cid}:python:middle'):
                await dispatcher.feed_update(bot, Update.model_validate({'update_id': 2, 'callback_query': {
                    'id': 'category-click', 'chat_instance': 'test', 'data': data,
                    'from': {'id': 42, 'is_bot': False, 'first_name': 'Тест'},
                    'message': {'message_id': 2, 'date': 1, 'chat': {'id': 42, 'type': 'private'},
                                'from': {'id': 123456, 'is_bot': True, 'first_name': 'Бот'}}}}))
            self.assertEqual(bot_store.settings(42)['category'], 'python')
            self.assertEqual(bot_store.settings(42)['level'], 'middle')
            self.assertIn('сопроводительное письмо', send.call_args.args[0].text)
            await feed('Тестовое письмо')
            markup = send.call_args.args[0].reply_markup
            first_id = bot_store.settings(42)['candidate_id']
            self.assertEqual(markup.inline_keyboard[0][0].callback_data, f'{RUN_ACTION}:{first_id}')
            self.assertEqual(bot_store.settings(42)['letter'], 'Тестовое письмо')
            self.assertIsNone(bot_store.settings(43)['letter'])
            defaults = {'minimum': 1, 'pages': None, 'limit': None, 'exclude': []}
            self.assertEqual(bot_store.settings(43)['filters'], defaults)
            custom = {'minimum': 1, 'pages': 2, 'limit': 1, 'exclude': ['Lead']}
            bot_store.save(42, 'filters', custom)
            self.assertEqual(bot_store.settings(42)['filters'], custom)
            await feed(FILTERS)
            await feed('по умолчанию')
            self.assertEqual(bot_store.settings(42)['filters'], defaults)
            callback = Update.model_validate({'update_id': 2, 'callback_query': {
                'id': 'test-click', 'chat_instance': 'test', 'data': f'{RUN_ACTION}:{first_id}',
                'from': {'id': 42, 'is_bot': False, 'first_name': 'Тест'},
                'message': {'message_id': 2, 'date': 1, 'chat': {'id': 42, 'type': 'private'},
                            'from': {'id': 123456, 'is_bot': True, 'first_name': 'Бот'}},
            }})
            await dispatcher.feed_update(bot, callback)
            _, task = jobs[42, first_id]
            await feed(RUN)
            self.assertIn('уже выполняется', send.call_args.args[0].text)
            await feed(STOP)
            await asyncio.wait_for(task, 5)
            self.assertEqual(work.call_count, 1)
            self.assertTrue(bot_store.settings(42)['report']['result']['stopped'])
            self.assertIn('No new applications were sent.', send.call_args.args[0].text)
            self.assertNotIn((42, first_id), jobs)
            bot_store.save_link(42, account_key(PROFILE), 'login-' + 'a' * 32)
            self.assertEqual(bot_store.settings(42)['letter'], 'Тестовое письмо')
            bot_store.save_link(42, 'another-account', 'login-' + 'b' * 32)
            self.assertIsNone(bot_store.settings(42)['letter'])
            self.assertIsNone(bot_store.settings(42)['report'])
            self.assertEqual(bot_store.settings(42, first_id)['letter'], 'Тестовое письмо')

    async def test_select_and_run_two_candidates_independently(self):
        LOCAL.mkdir(exist_ok=True)
        folder = self.enterContext(TemporaryDirectory(dir=LOCAL))
        self.enterContext(patch.object(bot_store, 'BOT_DIR', Path(folder)))
        send = self.enterContext(patch.object(Bot, '__call__', new_callable=AsyncMock))
        first = bot_store.save_link(42, 'account-a', 'login-' + 'a' * 32, 'Анна')
        bot_store.save(42, 'letter', 'Письмо Анны')
        second = bot_store.save_link(42, 'account-b', 'login-' + 'b' * 32, 'Борис')
        bot_store.save(42, 'letter', 'Письмо Бориса')
        bot_store.save(42, 'query', 'Go')
        jobs = {}
        logins = Logins()
        dispatcher = Dispatcher()
        dispatcher.include_router(make_router(jobs, logins))
        started = {first: Event(), second: Event()}
        releases = {first: Event(), second: Event()}

        def fake_run(user_id, prefs, stop, **kwargs):
            candidate_id = prefs['candidate_id']
            started[candidate_id].set()
            releases[candidate_id].wait(15)
            return {'found': candidate_id, 'applied': 0, 'skipped': candidate_id, 'failed': 0,
                    'applications': [], 'errors': [], 'stopped': stop.is_set()}

        work = self.enterContext(patch('bot.run_for_user', side_effect=fake_run))
        tasks = []
        async with Bot('123456:fake_test_token') as bot:
            async def feed(text):
                await dispatcher.feed_update(bot, Update.model_validate({'update_id': 1, 'message': {
                    'message_id': 1, 'date': 0, 'chat': {'id': 42, 'type': 'private'},
                    'from': {'id': 42, 'is_bot': False, 'first_name': 'Тест'}, 'text': text}}))

            async def click(data, user_id=42):
                await dispatcher.feed_update(bot, Update.model_validate({'update_id': 2, 'callback_query': {
                    'id': 'test', 'chat_instance': 'test', 'data': data,
                    'from': {'id': user_id, 'is_bot': False, 'first_name': 'Тест'},
                    'message': {'message_id': 2, 'date': 1, 'chat': {'id': user_id, 'type': 'private'},
                                'from': {'id': 123456, 'is_bot': True, 'first_name': 'Бот'}}}}))

            try:
                await feed(CANDIDATES)
                await click(f'candidate:{first}')
                await click(RUN_ACTION)
                self.assertIn('/start', send.call_args.args[0].text)
                self.assertFalse(jobs)
                await click(f'{RUN_ACTION}:{first}')
                tasks.append(jobs[42, first][1])
                self.assertTrue(await asyncio.to_thread(started[first].wait, 2))
                await click(f'candidate:{second}')
                self.assertEqual(bot_store.settings(42)['letter'], 'Письмо Бориса')
                await click(f'{RUN_ACTION}:{first}')
                self.assertIn('Сначала выбери', send.call_args.args[0].text)
                self.assertNotIn((42, second), jobs)
                await feed(RUN)
                tasks.append(jobs[42, second][1])
                self.assertTrue(await asyncio.to_thread(started[second].wait, 2))
                self.assertEqual(len(jobs), 2)
                await feed(RUN)
                self.assertEqual(len(jobs), 2)
                await click(f'candidate:{first}', user_id=43)
                self.assertIsNone(bot_store.settings(43)['account'])
                await click(f'candidate:{first}')
                await feed(STOP)
                self.assertTrue(jobs[42, first][0].is_set())
                self.assertFalse(jobs[42, second][0].is_set())
                releases[second].set()
                await asyncio.wait_for(tasks[1], 3)
                self.assertIsNone(bot_store.settings(42, first)['report'])
                self.assertEqual(bot_store.settings(42, second)['report']['result']['found'], second)
                releases[first].set()
                await asyncio.wait_for(tasks[0], 3)
                self.assertEqual(bot_store.settings(42, first)['report']['result']['found'], first)
                self.assertEqual(work.call_count, 2)
                self.assertEqual(work.call_args_list[0].args[1]['letter'], 'Письмо Анны')
                self.assertEqual(work.call_args_list[1].args[1]['letter'], 'Письмо Бориса')
                await feed(ADD_CANDIDATE)
                self.assertIn('email', send.call_args.args[0].text)
            finally:
                for event in releases.values():
                    event.set()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def test_login_keeps_other_candidate_session(self):
        LOCAL.mkdir(exist_ok=True)
        folder = self.enterContext(TemporaryDirectory(dir=LOCAL))
        self.enterContext(patch.object(bot_store, 'BOT_DIR', Path(folder)))
        first_tag = 'login-' + 'a' * 32
        second_tag = 'login-' + 'b' * 32
        first = bot_store.save_link(42, account_key(PROFILE), first_tag, 'Анна')
        bot_store.save(42, 'letter', 'Письмо Анны')
        logins = Logins()
        remove = self.enterContext(patch('bot_auth.remove_profile'))

        async def verify(profile, tag):
            timer = asyncio.create_task(asyncio.sleep(60))
            flow = SimpleNamespace(tag=tag, attempts=0, timer=timer,
                                   verify_code=AsyncMock(return_value=profile), close=AsyncMock())
            logins.pending[42] = flow
            try:
                self.assertTrue(await logins.verify(42, '1234'))
                flow.close.assert_awaited_once_with(keep=True)
            finally:
                timer.cancel()
                await asyncio.gather(timer, return_exceptions=True)

        await verify({**PROFILE, 'id': 8, 'first_name': 'Борис'}, second_tag)
        remove.assert_not_called()
        second = bot_store.settings(42)['candidate_id']
        bot_store.save(42, 'letter', 'Письмо Бориса')
        await verify(PROFILE, 'login-' + 'c' * 32)
        remove.assert_called_once_with(42, first_tag)
        self.assertEqual(bot_store.settings(42)['candidate_id'], first)
        self.assertEqual(bot_store.settings(42)['letter'], 'Письмо Анны')
        self.assertEqual(bot_store.settings(42, second)['profile_tag'], second_tag)
        self.assertEqual(bot_store.settings(42, second)['letter'], 'Письмо Бориса')

    async def test_refresh_rejects_wrong_account_without_losing_saved_candidate(self):
        LOCAL.mkdir(exist_ok=True)
        folder = self.enterContext(TemporaryDirectory(dir=LOCAL))
        self.enterContext(patch.object(bot_store, 'BOT_DIR', Path(folder)))
        cid = bot_store.save_link(42, 'saved-account', 'login-' + 'a' * 32, 'Анна')
        bot_store.save(42, 'letter', 'Сохранённое письмо')
        timer = asyncio.create_task(asyncio.sleep(60))
        flow = SimpleNamespace(tag='login-' + 'b' * 32, attempts=0, timer=timer,
                               expected_account='saved-account', verify_code=AsyncMock(return_value=PROFILE),
                               close=AsyncMock())
        logins = Logins()
        logins.pending[42] = flow
        try:
            with self.assertRaisesRegex(GetmatchError, 'другому аккаунту'):
                await logins.verify(42, '1234')
        finally:
            timer.cancel()
            await asyncio.gather(timer, return_exceptions=True)
        self.assertEqual(bot_store.settings(42)['candidate_id'], cid)
        self.assertEqual(bot_store.settings(42)['letter'], 'Сохранённое письмо')
        flow.close.assert_awaited_once_with()


class BatchTelegramTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # These tests cover queue order/skip semantics with one worker. Parallel
        # overlap, cancellation and rate limits are covered in test_parallel_batch.
        from search_config import load_config
        config = load_config()
        config['batch_concurrency'] = 1
        self.enterContext(patch('bot.load_config', return_value=config))
        LOCAL.mkdir(exist_ok=True)
        folder = self.enterContext(TemporaryDirectory(dir=LOCAL))
        self.enterContext(patch.object(bot_store, 'BOT_DIR', Path(folder)))
        self.send = self.enterContext(patch.object(Bot, '__call__', new_callable=AsyncMock))
        self.bot = await self.enterAsyncContext(Bot('123456:fake_test_token'))
        self.jobs = {}
        self.batches = {}
        self.logins = Logins()
        self.dispatcher = Dispatcher()
        self.dispatcher.include_router(make_router(self.jobs, self.logins, self.batches))
        self.ids = []
        for index in range(4):
            candidate_id = bot_store.save_link(42, f'account-{index}', 'login-' + str(index) * 32, f'Кандидат {index}')
            self.ids.append(candidate_id)
            bot_store.save(42, 'letter', f'Письмо {index}')
            bot_store.save(42, 'query', 'ручной запрос')
            bot_store.save(42, 'stack', ['Ручной стек'])
            bot_store.save(42, 'filters', {'minimum': 1, 'pages': 1, 'limit': 1, 'exclude': ['Lead']})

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

    def result(self, stop):
        return {'found': 2, 'applied': 1, 'skipped': 1, 'failed': 0,
                'applications': [], 'errors': [], 'stopped': stop.is_set()}

    async def test_group_button_uses_automatic_snapshots_and_continues_after_failure(self):
        started, release = Event(), Event()
        bot_store.save(42, 'letter', None, candidate_id=self.ids[2])

        def worker(user_id, prefs, stop, **kwargs):
            self.assertEqual(user_id, 42)
            self.assertEqual(prefs['filters'], bot_store.default_filters())
            self.assertIsNone(prefs['query'])
            self.assertEqual(prefs['stack'], [])
            if prefs['candidate_id'] == self.ids[0]:
                started.set()
                release.wait(10)
            if prefs['candidate_id'] == self.ids[1]:
                self.assertEqual(prefs['letter'], 'Письмо 1')
                raise RuntimeError('mock site failure')
            return self.result(stop)

        work = self.enterContext(patch('bot.run_for_user', side_effect=worker))
        await self.click(RUN_ALL_ACTION)
        task = self.batches[42][1]
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            self.assertEqual(len(self.jobs), 4)
            await self.feed(RUN_ALL)
            self.assertIn('активный запуск', self.send.call_args.args[0].text)
            self.assertIs(self.batches[42][1], task)
            await self.click(f'candidate:{self.ids[1]}')
            await self.feed(RUN)
            self.assertIn('групповой запуск', self.send.call_args.args[0].text)
            bot_store.save(42, 'letter', 'Новое письмо после запуска', candidate_id=self.ids[1])
        finally:
            release.set()
            await asyncio.wait_for(task, 5)
        self.assertEqual(work.call_count, 3)
        self.assertEqual(self.jobs, {})
        self.assertEqual(self.batches, {})
        reports = [bot_store.settings(42, cid)['report'] for cid in self.ids]
        self.assertEqual([item['result']['applied'] for item in reports], [1, 0, 0, 1])
        self.assertIn('сопроводительное письмо', reports[2]['result']['errors'][0])
        self.assertIn('Подтверждено новых откликов: 2', self.send.call_args.args[0].text)
        self.assertEqual(bot_store.settings(42, self.ids[0])['query'], 'ручной запрос')

    async def test_stop_all_does_not_start_remaining_candidates(self):
        started = Event()

        def worker(user_id, prefs, stop, **kwargs):
            started.set()
            stop.wait(10)
            return self.result(stop)

        work = self.enterContext(patch('bot.run_for_user', side_effect=worker))
        await self.feed(RUN_ALL)
        task = self.batches[42][1]
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            await self.feed(STOP_ALL)
        finally:
            for stop, _ in self.jobs.values():
                stop.set()
            self.batches[42][0].set()
            await asyncio.wait_for(task, 5)
        self.assertEqual(work.call_count, 1)
        self.assertTrue(bot_store.settings(42, self.ids[0])['report']['result']['stopped'])
        self.assertIsNone(bot_store.settings(42, self.ids[1])['report'])
        self.assertEqual(self.jobs, {})
        self.assertEqual(self.batches, {})

    async def test_site_rate_limit_stops_the_entire_batch(self):
        def worker(user_id, prefs, stop, **kwargs):
            report = self.result(stop)
            report.update(applied=0, failed=1, rate_limited=True)
            return report

        work = self.enterContext(patch('bot.run_for_user', side_effect=worker))
        await self.feed(RUN_ALL)
        task = self.batches[42][1]
        await asyncio.wait_for(task, 5)
        self.assertEqual(work.call_count, 1)
        self.assertIsNone(bot_store.settings(42, self.ids[1])['report'])
        self.assertEqual(self.jobs, {})
        self.assertEqual(self.batches, {})

    async def test_delete_requires_confirmation_and_keeps_other_candidates(self):
        await self.feed(DELETE)
        self.assertEqual(len(bot_store.candidates(42)), 4)
        await self.click('cancel_delete')
        self.assertEqual(len(bot_store.candidates(42)), 4)
        await self.feed(DELETE)
        self.assertEqual(self.send.call_args.args[0].reply_markup.inline_keyboard[0][0].callback_data,
                         f'delete_candidate:{self.ids[-1]}')
        await self.click(f'delete_candidate:{self.ids[-1]}')
        self.assertEqual(len(bot_store.candidates(42)), 3)
        self.assertEqual(bot_store.settings(42)['candidate_id'], self.ids[0])
        self.assertEqual(bot_store.settings(42)['letter'], 'Письмо 0')
        new_id = bot_store.save_link(42, 'replacement', 'login-' + 'e' * 32, 'Новый')
        self.assertGreater(new_id, self.ids[-1])

    async def test_refresh_button_binds_login_to_selected_account(self):
        self.logins.request = AsyncMock(return_value='email')
        selected = bot_store.settings(42)
        await self.feed(RELOGIN)
        await self.feed('test@example.invalid')
        self.logins.request.assert_awaited_once_with(42, 'test@example.invalid', expected_account=selected['account'])
        self.assertEqual(len(bot_store.candidates(42)), 4)
        await self.feed(DELETE)
        self.assertIn('Заверши вход', self.send.call_args.args[0].text)


class CandidateStorageTests(unittest.TestCase):
    def test_migrates_legacy_user_and_preserves_settings_after_restart(self):
        LOCAL.mkdir(exist_ok=True)
        folder = self.enterContext(TemporaryDirectory(dir=LOCAL))
        self.enterContext(patch.object(bot_store, 'BOT_DIR', Path(folder)))
        with bot_store.connection() as db:
            db.execute('INSERT INTO users VALUES (?, ?, ?, ?, ?, ?, ?)', (
                42, '{"account":"legacy", "profile_tag":"login-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}',
                'Письмо', 'Python', '["Python"]', '{"minimum":1,"pages":5,"limit":1,"exclude":[]}',
                '{"query":"Python","result":{"applied":1}}',
            ))
        first = bot_store.settings(42)
        self.assertEqual(first['account'], 'legacy')
        self.assertEqual(first['letter'], 'Письмо')
        self.assertEqual(first['report']['result']['applied'], 1)
        self.assertEqual(first['filters']['limit'], 1)
        second_id = bot_store.save_link(42, 'new', 'login-' + 'b' * 32, 'Новый')
        bot_store.save(42, 'letter', 'Новое письмо')
        self.assertEqual(len(bot_store.candidates(42)), 2)
        bot_store.select_candidate(42, first['candidate_id'])
        self.assertEqual(bot_store.settings(42), first)
        self.assertEqual(bot_store.settings(42, second_id)['letter'], 'Новое письмо')
        same_id = bot_store.save_link(42, 'new', 'login-' + 'c' * 32, 'Новый')
        self.assertEqual(same_id, second_id)
        self.assertEqual(bot_store.settings(42)['letter'], 'Новое письмо')
        self.assertEqual(len(bot_store.candidates(42)), 2)
        for action in (
            lambda: bot_store.select_candidate(43, second_id),
            lambda: bot_store.settings(43, second_id),
            lambda: bot_store.save(43, 'letter', 'Чужое письмо', candidate_id=second_id),
        ):
            with self.assertRaises(ValueError):
                action()
        self.assertEqual(bot_store.browser_dir(42, first['profile_tag']).name, first['profile_tag'])

    def test_expired_login_keeps_candidate_until_explicit_delete(self):
        LOCAL.mkdir(exist_ok=True)
        folder = self.enterContext(TemporaryDirectory(dir=LOCAL))
        self.enterContext(patch.object(bot_store, 'BOT_DIR', Path(folder)))
        cid = bot_store.save_link(42, account_key(PROFILE), 'login-' + 'a' * 32, 'Анна')
        bot_store.save(42, 'letter', 'Письмо')
        site = FakeSite()
        site.get = lambda *args, **kwargs: Response({}, 401)
        report = run_applications(site, bot_store.settings(42), Event(), Path(folder) / 'sent.sqlite3')
        self.assertIn('Обновить вход', report['errors'][0])
        self.assertEqual(bot_store.settings(42)['candidate_id'], cid)
        self.assertEqual(bot_store.settings(42)['letter'], 'Письмо')
        with self.assertRaises(ValueError):
            bot_store.delete_candidate(43, cid)
        deleted = bot_store.delete_candidate(42, cid)
        self.assertEqual(deleted['candidate_id'], cid)
        self.assertEqual(bot_store.candidates(42), [])
        self.assertIsNone(bot_store.settings(42)['account'])
        new_id = bot_store.save_link(42, 'new-account', 'login-' + 'b' * 32, 'Новый')
        self.assertGreater(new_id, cid)
        with self.assertRaises(ValueError):
            bot_store.settings(42, cid)


@unittest.skipUnless(os.name == 'nt', 'Windows DPAPI')
class SessionStorageTests(unittest.TestCase):
    def test_encrypted_state_survives_restart_with_session_cookie(self):
        from playwright.sync_api import sync_playwright

        LOCAL.mkdir(exist_ok=True)
        folder = Path(self.enterContext(TemporaryDirectory(dir=LOCAL)))
        state = {'cookies': [{'name': 'test_login', 'value': 'test-only-secret', 'domain': 'example.invalid',
                              'path': '/', 'expires': -1, 'httpOnly': True, 'secure': True, 'sameSite': 'Lax'}],
                 'origins': []}
        save_session(folder, state)
        self.assertNotIn(b'test-only-secret', (folder / 'session.dpapi').read_bytes())
        with sync_playwright() as playwright:
            for _ in range(2):
                context = playwright.chromium.launch_persistent_context(folder / 'browser', channel='msedge', headless=True)
                try:
                    context.set_storage_state(load_session(folder))
                    self.assertEqual(context.cookies('https://example.invalid')[0]['value'], 'test-only-secret')
                    save_session(folder, context.storage_state(indexed_db=True))
                finally:
                    context.close()
        self.assertEqual(load_session(folder)['cookies'][0]['expires'], -1)

    def test_corrupt_snapshot_reports_relogin_without_deleting_it(self):
        LOCAL.mkdir(exist_ok=True)
        folder = Path(self.enterContext(TemporaryDirectory(dir=LOCAL)))
        path = folder / 'session.dpapi'
        path.write_bytes(b'corrupt')
        with self.assertRaisesRegex(GetmatchError, 'Кандидат сохранён'):
            load_session(folder)
        self.assertEqual(path.read_bytes(), b'corrupt')


class LoginResponseTests(unittest.IsolatedAsyncioTestCase):
    async def test_login_page_retries_a_transient_navigation_failure(self):
        flow = LoginFlow(42)
        flow.page = SimpleNamespace(goto=AsyncMock(side_effect=[
            BrowserTimeoutError('navigation timeout'), SimpleNamespace(status=200),
        ]))
        await flow.open_login_page()
        self.assertEqual(flow.page.goto.await_count, 2)

    async def test_login_page_does_not_retry_rate_limiting(self):
        flow = LoginFlow(42)
        flow.page = SimpleNamespace(goto=AsyncMock(return_value=SimpleNamespace(status=429)))
        with self.assertRaisesRegex(GetmatchError, 'HTTP 429'):
            await flow.open_login_page()
        self.assertEqual(flow.page.goto.await_count, 1)

    async def test_login_form_retries_only_if_the_email_field_stays_hidden(self):
        for delayed_form in (False, True):
            with self.subTest(delayed_form=delayed_form):
                button = SimpleNamespace(click=AsyncMock())
                email = SimpleNamespace(
                    is_visible=AsyncMock(return_value=False),
                    wait_for=AsyncMock(side_effect=BrowserTimeoutError('field hidden') if delayed_form else None),
                    fill=AsyncMock(),
                )
                flow = LoginFlow(42)
                flow.page = SimpleNamespace(
                    locator=lambda _: email,
                    get_by_role=lambda *args, **kwargs: SimpleNamespace(
                        filter=lambda **kwargs: SimpleNamespace(first=button),
                    ),
                )
                await flow.fill_login_email('test@example.invalid')
                self.assertEqual(button.click.await_count, 2 if delayed_form else 1)
                email.fill.assert_awaited_once_with('test@example.invalid', timeout=15000)

    def test_otp_status_and_delivery(self):
        self.assertEqual(otp_result(200, {'password': False, 'sent_tg': False}), 'email')
        self.assertEqual(otp_result(200, {'sent_tg': True}), 'telegram')
        for status in (400, 401, 403, 404, 429, 500):
            with self.subTest(status=status), self.assertRaisesRegex(GetmatchError, str(status)):
                otp_result(status, {})
        with self.assertRaisesRegex(GetmatchError, 'парол'):
            otp_result(200, {'password': True})
        with self.assertRaises(GetmatchError):
            otp_result(200, [])

    def test_waits_for_correct_site_request(self):
        response = SimpleNamespace(url='https://getmatch.ru/api/auth/otp', request=SimpleNamespace(method='POST'))
        self.assertTrue(is_otp_response(response))
        response.url = 'https://unrelated.example/api/auth/otp'
        self.assertFalse(is_otp_response(response))
        response.url = 'https://getmatch.ru/api/auth/otp'
        response.request.method = 'GET'
        self.assertFalse(is_otp_response(response))

    async def test_rejected_login_closes_profile_without_replacing_existing_account(self):
        LOCAL.mkdir(exist_ok=True)
        folder = self.enterContext(TemporaryDirectory(dir=LOCAL))
        self.enterContext(patch.object(bot_store, 'BOT_DIR', Path(folder)))
        candidate_id = bot_store.save_link(42, 'existing-account', 'login-' + 'a' * 32, 'Анна')
        flow = SimpleNamespace(request_code=AsyncMock(side_effect=GetmatchError('HTTP 404')),
                               close=AsyncMock())
        logins = Logins()
        with patch('bot_auth.LoginFlow', return_value=flow):
            with self.assertRaisesRegex(GetmatchError, '404'):
                await logins.request(42, 'test@example.invalid')
        self.assertNotIn(42, logins.pending)
        flow.close.assert_awaited_once_with()
        self.assertEqual(bot_store.settings(42)['candidate_id'], candidate_id)
        self.assertEqual(bot_store.settings(42)['profile_tag'], 'login-' + 'a' * 32)


if __name__ == '__main__':
    unittest.main()
