import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from aiogram import Bot, Dispatcher
from aiogram.types import Update

from bot import AUTH, FILTERS, RUN, RUN_ACTION, STOP, make_router
import bot_store
from bot_auth import Logins
from bot_service import account_key, run_applications
from main import LOCAL, demo_offers, get_offers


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
            self.assertIn('сопроводительное письмо', send.call_args.args[0].text)
            await feed('Тестовое письмо')
            markup = send.call_args.args[0].reply_markup
            self.assertEqual(markup.inline_keyboard[0][0].callback_data, RUN_ACTION)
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
                'id': 'test-click', 'chat_instance': 'test', 'data': RUN_ACTION,
                'from': {'id': 42, 'is_bot': False, 'first_name': 'Тест'},
                'message': {'message_id': 2, 'date': 0, 'chat': {'id': 42, 'type': 'private'},
                            'from': {'id': 123456, 'is_bot': True, 'first_name': 'Бот'}},
            }})
            await dispatcher.feed_update(bot, callback)
            _, task = jobs[42]
            await feed(RUN)
            self.assertIn('уже выполняется', send.call_args.args[0].text)
            await feed(STOP)
            await asyncio.wait_for(task, 5)
            self.assertEqual(work.call_count, 1)
            self.assertTrue(bot_store.settings(42)['report']['result']['stopped'])
            self.assertIn('No new applications were sent.', send.call_args.args[0].text)
            self.assertNotIn(42, jobs)
            bot_store.save_link(42, account_key(PROFILE), 'login-' + 'a' * 32)
            self.assertEqual(bot_store.settings(42)['letter'], 'Тестовое письмо')
            bot_store.save_link(42, 'another-account', 'login-' + 'b' * 32)
            self.assertIsNone(bot_store.settings(42)['letter'])
            self.assertIsNone(bot_store.settings(42)['report'])


if __name__ == '__main__':
    unittest.main()
