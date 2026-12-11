import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
import unittest
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from aiogram.types import Update

from bot import RUN_ALL, STOP_ALL, make_router
from bot_auth import Logins
import bot_store
from main import LOCAL


class ParallelBatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        LOCAL.mkdir(exist_ok=True)
        folder = self.enterContext(TemporaryDirectory(dir=LOCAL))
        self.enterContext(patch.object(bot_store, 'BOT_DIR', Path(folder)))
        self.send = self.enterContext(patch.object(Bot, '__call__', new_callable=AsyncMock))
        self.bot = await self.enterAsyncContext(Bot('123456:fake_test_token'))
        self.jobs, self.batches = {}, {}
        self.dispatcher = Dispatcher()
        self.dispatcher.include_router(make_router(self.jobs, Logins(), self.batches))
        self.ids = []
        for index, category in enumerate(('python', 'go', 'python', 'dotnet')):
            cid = bot_store.save_link(42, f'account-{index}', None, f'Кандидат {index}')
            bot_store.save_category(42, cid, category, 'middle')
            bot_store.save(42, 'letter', f'Письмо {index}')
            self.ids.append(cid)

    async def feed(self, text):
        await self.dispatcher.feed_update(self.bot, Update.model_validate({'update_id': 1, 'message': {
            'message_id': 1, 'date': 0, 'chat': {'id': 42, 'type': 'private'},
            'from': {'id': 42, 'is_bot': False, 'first_name': 'Тест'}, 'text': text}}))

    def report(self, stop, **changes):
        return {'found': 1, 'applied': 1, 'skipped': 0, 'failed': 0, 'applications': [],
                'errors': [], 'stopped': stop.is_set(), **changes}

    async def assert_overlap(self, same_category):
        if same_category:
            bot_store.save_category(42, self.ids[1], 'python', 'middle')
        both_started, release = Event(), Event()
        lock = Lock()
        seen, active, maximum = [], 0, 0

        def worker(owner, prefs, stop, **kwargs):
            nonlocal active, maximum
            with lock:
                seen.append((prefs['candidate_id'], prefs['category'], prefs['letter']))
                active += 1
                maximum = max(maximum, active)
                if active == 2:
                    both_started.set()
            release.wait(5)
            with lock:
                active -= 1
            return self.report(stop)

        with patch('bot.run_for_user', side_effect=worker):
            await self.feed(RUN_ALL)
            task = self.batches[42][1]
            try:
                self.assertTrue(await asyncio.to_thread(both_started.wait, 2))
                self.assertEqual(len(seen), 2)
                self.assertEqual({row[1] for row in seen}, {'python'} if same_category else {'python', 'go'})
                await self.feed(RUN_ALL)
                self.assertIs(self.batches[42][1], task)
            finally:
                release.set()
                await asyncio.wait_for(task, 5)
        self.assertEqual(maximum, 2)
        self.assertEqual(len(seen), 4)
        self.assertEqual(len({row[0] for row in seen}), 4)
        self.assertTrue(all(bot_store.settings(42, cid)['report']['result']['applied'] == 1 for cid in self.ids))
        self.assertEqual(self.jobs, {})
        self.assertEqual(self.batches, {})

    async def test_same_category_accounts_overlap_with_separate_reports(self):
        await self.assert_overlap(True)

    async def test_different_categories_overlap_and_concurrency_is_bounded(self):
        await self.assert_overlap(False)

    async def test_rate_limit_stops_other_worker_and_does_not_start_queued_accounts(self):
        second_started = Event()
        seen = []

        def worker(owner, prefs, stop, **kwargs):
            seen.append(prefs['candidate_id'])
            if prefs['candidate_id'] == self.ids[0]:
                if not second_started.wait(3):
                    raise AssertionError('Second account did not start concurrently')
                return self.report(stop, applied=0, failed=1, rate_limited=True)
            second_started.set()
            stop.wait(5)
            return self.report(stop, applied=0, skipped=1)

        with patch('bot.run_for_user', side_effect=worker):
            await self.feed(RUN_ALL)
            await asyncio.wait_for(self.batches[42][1], 6)
        self.assertEqual(set(seen), set(self.ids[:2]))
        self.assertTrue(bot_store.settings(42, self.ids[1])['report']['result']['stopped'])
        self.assertIsNone(bot_store.settings(42, self.ids[2])['report'])
        self.assertEqual(self.jobs, {})

    async def test_stop_all_stops_both_running_accounts(self):
        started = Event()
        lock = Lock()
        seen = []

        def worker(owner, prefs, stop, **kwargs):
            with lock:
                seen.append(prefs['candidate_id'])
                if len(seen) == 2:
                    started.set()
            stop.wait(5)
            return self.report(stop, applied=0, skipped=1)

        with patch('bot.run_for_user', side_effect=worker):
            await self.feed(RUN_ALL)
            task = self.batches[42][1]
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                await self.feed(STOP_ALL)
            finally:
                for stop, _ in list(self.jobs.values()):
                    stop.set()
                await asyncio.wait_for(task, 6)
        self.assertEqual(set(seen), set(self.ids[:2]))
        self.assertTrue(all(bot_store.settings(42, cid)['report']['result']['stopped'] for cid in self.ids[:2]))
        self.assertEqual(self.jobs, {})


if __name__ == '__main__':
    unittest.main()
