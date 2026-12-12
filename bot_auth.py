import asyncio
from contextlib import suppress
import re
from shutil import rmtree
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.async_api import Error as BrowserError, TimeoutError as BrowserTimeoutError, async_playwright

import bot_store
from bot_service import account_key, browser_profile_options
from bot_store import browser_dir, candidates, save_link
from main import HEADERS, SITE, GetmatchError
from session_store import save_session


EMAIL = re.compile(r'[A-Za-z0-9.!#$%&\x27*+/=?^_\x60{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+')
CODE = re.compile(r'[0-9]{4}')
CODE_INPUT = 'input[autocomplete="one-time-code"]:visible'
LOGIN_FAILURES = {
    'browser': 'Не удалось запустить браузер для входа. Проверь, что он установлен и доступен боту.',
    'page': 'Страница Getmatch не загрузилась. Проверь доступ к getmatch.ru и повтори.',
    'form': 'Форма входа Getmatch не открылась. Попробуй повторить вход позже.',
    'request': 'Getmatch не ответил на запрос кода. Подожди минуту и повтори вход.',
    'code': 'Getmatch принял запрос, но поле кода не появилось. Попробуй повторить вход позже.',
}


def otp_result(status: int, data: dict) -> str:
    errors = {
        400: 'Getmatch отклонил запрос кода (HTTP 400). Проверь email в настройках аккаунта на сайте.',
        401: 'Getmatch не разрешил запрос кода (HTTP 401). Проверь вход на сайте.',
        403: 'Getmatch запретил запрос кода (HTTP 403). Проверь вход и возможную проверку на сайте.',
        404: 'Getmatch не нашёл аккаунт для этого email (HTTP 404). Проверь email или сначала зарегистрируй кандидата на сайте.',
        429: 'Getmatch ограничил запросы кода (HTTP 429). Подожди и повтори позже.',
    }
    if status in errors:
        raise GetmatchError(errors[status])
    if not 200 <= status < 300:
        raise GetmatchError(f'Запрос кода завершился ошибкой Getmatch (HTTP {status}). Повтори позже.')
    if not isinstance(data, dict):
        raise GetmatchError('Getmatch вернул неожиданный ответ на запрос кода.')
    if data.get('password'):
        raise GetmatchError('Getmatch открыл вход по паролю для этого аккаунта. '
                            'Проверь настройки входа на сайте: форма кода для него не показана.')
    return 'telegram' if data.get('sent_tg') else 'email'


def valid_email(value: str) -> bool:
    return len(value) <= 254 and EMAIL.fullmatch(value) is not None


def is_otp_response(response) -> bool:
    url = urlsplit(response.url)
    return (url.scheme == 'https' and url.netloc == 'getmatch.ru'
            and url.path == '/api/auth/otp' and response.request.method == 'POST')


def remove_profile(user_id: int, tag: str | None) -> bool:
    folder = browser_dir(user_id, tag)
    # Chromium stores credentials in the profile. Remove only this login's directory.
    resolved = folder.resolve()
    if (resolved.is_relative_to(bot_store.BOT_DIR.resolve())
            and resolved.parent == folder.parent.resolve() and not folder.is_symlink()):
        try:
            if folder.exists():
                rmtree(folder)
            return True
        except OSError:
            return False
    return False


class LoginFlow:
    def __init__(self, user_id: int):
        self.user_id = user_id
        self.tag = 'login-' + uuid4().hex
        self.playwright = None
        self.context = None
        self.page = None
        self.timer = None
        self.attempts = 0
        self.destination = 'email'
        self.expected_account = None

    async def open_login_page(self) -> None:
        url = SITE + '/vacancies'
        try:
            response = await self.page.goto(url, wait_until='commit', timeout=15000)
        except BrowserError as error:
            if not isinstance(error, BrowserTimeoutError) and 'net::ERR_CONNECTION_REFUSED' not in str(error):
                raise
            response = await self.page.goto(url, wait_until='commit', timeout=15000)
        if response is not None and response.status >= 400:
            raise GetmatchError(f'Getmatch вернул HTTP {response.status} при открытии страницы входа.')

    async def fill_login_email(self, email: str) -> None:
        field = self.page.locator('input[name="login_username"]:visible')
        if not await field.is_visible():
            button = self.page.get_by_role('button', name='Войти', exact=True).filter(visible=True).first
            await button.click(timeout=15000)
            try:
                await field.wait_for(timeout=4000)
            except BrowserTimeoutError:
                # The login button can render before Getmatch installs its click handler.
                if not await field.is_visible():
                    await button.click(timeout=10000)
        await field.fill(email, timeout=15000)

    async def request_code(self, email: str) -> None:
        folder = browser_dir(self.user_id, self.tag)
        folder.parent.mkdir(parents=True, exist_ok=True)
        stage = 'browser'
        try:
            self.playwright = await async_playwright().start()
            self.context = await self.playwright.chromium.launch_persistent_context(
                **browser_profile_options(folder), headless=True, timeout=20000,
            )
            self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
            stage = 'page'
            await self.open_login_page()
            stage = 'form'
            await self.fill_login_email(email)
            stage = 'request'
            async with self.page.expect_response(is_otp_response, timeout=20000) as event:
                await self.page.get_by_role('button', name='Войти по коду', exact=True).click(timeout=10000)
            response = await event.value
            try:
                data = await response.json() if response.ok else {}
            except ValueError:
                raise GetmatchError('Getmatch вернул неожиданный ответ на запрос кода.') from None
            self.destination = otp_result(response.status, data)
            stage = 'code'
            await self.page.locator(CODE_INPUT).wait_for(timeout=15000)
        except BrowserError as error:
            print(f'Getmatch login stage={stage} error={type(error).__name__}')
            raise GetmatchError(LOGIN_FAILURES[stage]) from None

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
            try:
                if self.context is not None:
                    try:
                        if keep:
                            state = await self.context.storage_state(indexed_db=True)
                            save_session(browser_dir(self.user_id, self.tag), state)
                    finally:
                        with suppress(BrowserError):
                            await self.context.close()
            finally:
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

    async def request(self, user_id: int, email: str, *, expected_account: str | None = None) -> str:
        now = monotonic()
        if now < self.cooldown.get(user_id, 0):
            raise GetmatchError('Перед повторным запросом кода подожди минуту.')
        self.cooldown[user_id] = now + 60
        await self.discard(user_id)
        flow = LoginFlow(user_id)
        flow.expected_account = expected_account
        try:
            await flow.request_code(email)
        except (Exception, asyncio.CancelledError):
            await flow.close()
            raise
        self.pending[user_id] = flow
        flow.timer = asyncio.create_task(self.expire(user_id, flow))
        return flow.destination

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
            key = account_key(profile)
            if getattr(flow, 'expected_account', None) not in (None, key):
                raise GetmatchError('Этот email относится к другому аккаунту Getmatch. '
                                    'Для обновления входа используй почту выбранного кандидата.')
            if self.pending.get(user_id) is not flow:
                raise GetmatchError('Время ожидания истекло. Запроси новый код.')
            self.pending.pop(user_id)
            flow.timer.cancel()
            previous = next((item for item in candidates(user_id)
                             if item['account'] == key), None)
            await flow.close(keep=True)
            name = ' '.join(str(profile.get(field) or '').strip() for field in ('first_name', 'last_name')).strip()
            save_link(user_id, key, flow.tag, name)
            if previous is not None:
                await asyncio.to_thread(remove_profile, user_id, previous['profile_tag'])
        except (Exception, asyncio.CancelledError):
            if self.pending.get(user_id) is flow:
                await self.discard(user_id)
            else:
                await asyncio.to_thread(remove_profile, user_id, flow.tag)
            raise
        return True

    async def close(self) -> None:
        await asyncio.gather(*(self.discard(user_id) for user_id in list(self.pending)))
