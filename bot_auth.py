import asyncio
from contextlib import suppress
import re
from shutil import rmtree
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.async_api import Error as BrowserError, async_playwright

import bot_store
from bot_service import account_key
from bot_store import browser_dir, save_link, settings
from main import HEADERS, SITE, GetmatchError


EMAIL = re.compile(r'[A-Za-z0-9.!#$%&\x27*+/=?^_\x60{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+')
CODE = re.compile(r'[0-9]{4}')
CODE_INPUT = 'input[autocomplete="one-time-code"]:visible'


def valid_email(value: str) -> bool:
    return len(value) <= 254 and EMAIL.fullmatch(value) is not None


def remove_profile(user_id: int, tag: str) -> None:
    folder = browser_dir(user_id, tag)
    # Chromium stores credentials in the profile. Remove only this login's directory.
    resolved = folder.resolve()
    if (resolved.is_relative_to(bot_store.BOT_DIR.resolve())
            and resolved.parent == folder.parent.resolve() and not folder.is_symlink()):
        with suppress(OSError):
            rmtree(folder)


class LoginFlow:
    def __init__(self, user_id: int):
        self.user_id = user_id
        self.tag = 'login-' + uuid4().hex
        self.playwright = None
        self.context = None
        self.page = None
        self.timer = None
        self.attempts = 0

    async def request_code(self, email: str) -> None:
        folder = browser_dir(self.user_id, self.tag)
        folder.parent.mkdir(parents=True, exist_ok=True)
        self.playwright = await async_playwright().start()
        self.context = await self.playwright.chromium.launch_persistent_context(
            folder, channel='msedge', headless=True, timeout=20000,
        )
        self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        await self.page.goto(SITE + '/vacancies', wait_until='domcontentloaded', timeout=20000)
        await self.page.get_by_role('button', name='Войти', exact=True).filter(visible=True).first.click(timeout=8000)
        await self.page.locator('input[name="login_username"]:visible').fill(email, timeout=8000)
        await self.page.get_by_role('button', name='Войти по коду', exact=True).click(timeout=8000)
        await self.page.locator(CODE_INPUT).wait_for(timeout=12000)

    async def verify_code(self, code: str) -> dict | None:
        def is_authorize(response):
            url = urlsplit(response.url)
            return (url.scheme == 'https' and url.netloc == 'getmatch.ru'
                    and url.path.endswith('/auth/authorize') and response.request.method == 'POST')

        async with self.page.expect_response(is_authorize, timeout=12000) as event:
            field = self.page.locator(CODE_INPUT)
            await field.fill('', timeout=5000)
            await field.fill(code, timeout=5000)
        response = await event.value
        if response.status in {400, 401, 422}:
            return None
        if not response.ok:
            raise GetmatchError('Getmatch отклонил вход. Запроси новый код позже.')
        result = await response.json()
        if not isinstance(result, dict) or result.get('authorized') is not True:
            return None
        profile = await self.context.request.get(SITE + '/api/profiles', headers=HEADERS,
                                                 max_redirects=0, timeout=10000)
        try:
            if not profile.ok:
                raise GetmatchError('Не удалось подтвердить сессию после ввода кода.')
            data = await profile.json()
            if not isinstance(data, dict) or not data.get('id'):
                raise GetmatchError('Не удалось подтвердить сессию после ввода кода.')
            return data
        finally:
            await profile.dispose()

    async def close(self, *, keep: bool = False) -> None:
        try:
            if self.context is not None:
                with suppress(BrowserError):
                    await self.context.close()
            if self.playwright is not None:
                with suppress(BrowserError):
                    await self.playwright.stop()
        finally:
            if not keep:
                await asyncio.to_thread(remove_profile, self.user_id, self.tag)


class Logins:
    def __init__(self):
        self.pending: dict[int, LoginFlow] = {}
        self.cooldown: dict[int, float] = {}

    async def discard(self, user_id: int) -> None:
        flow = self.pending.pop(user_id, None)
        if flow is not None:
            if flow.timer is not None and flow.timer != asyncio.current_task():
                flow.timer.cancel()
            await flow.close()

    async def request(self, user_id: int, email: str) -> None:
        now = monotonic()
        if now < self.cooldown.get(user_id, 0):
            raise GetmatchError('Перед повторным запросом кода подожди минуту.')
        self.cooldown[user_id] = now + 60
        await self.discard(user_id)
        flow = LoginFlow(user_id)
        try:
            await flow.request_code(email)
        except (Exception, asyncio.CancelledError):
            await flow.close()
            raise
        self.pending[user_id] = flow
        flow.timer = asyncio.create_task(self.expire(user_id, flow))

    async def expire(self, user_id: int, flow: LoginFlow) -> None:
        await asyncio.sleep(300)
        if self.pending.get(user_id) is flow:
            await self.discard(user_id)

    async def verify(self, user_id: int, code: str) -> bool:
        flow = self.pending.get(user_id)
        if flow is None:
            raise GetmatchError('Время ожидания истекло. Запроси новый код.')
        flow.attempts += 1
        try:
            profile = await flow.verify_code(code)
            if profile is None:
                if flow.attempts >= 3:
                    raise GetmatchError('Три попытки исчерпаны. Запроси новый код.')
                return False
            if self.pending.get(user_id) is not flow:
                raise GetmatchError('Время ожидания истекло. Запроси новый код.')
            self.pending.pop(user_id)
            flow.timer.cancel()
            previous = settings(user_id).get('profile_tag')
            await flow.close(keep=True)
            save_link(user_id, account_key(profile), flow.tag)
            if previous:
                await asyncio.to_thread(remove_profile, user_id, previous)
        except (Exception, asyncio.CancelledError):
            if self.pending.get(user_id) is flow:
                await self.discard(user_id)
            else:
                await asyncio.to_thread(remove_profile, user_id, flow.tag)
            raise
        return True

    async def close(self) -> None:
        await asyncio.gather(*(self.discard(user_id) for user_id in list(self.pending)))
