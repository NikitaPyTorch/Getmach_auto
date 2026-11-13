import argparse
import asyncio
from contextlib import suppress
from os import getenv
import sqlite3
from threading import Event

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           KeyboardButton, LinkPreviewOptions, Message, ReplyKeyboardMarkup)
from dotenv import load_dotenv
from playwright.async_api import Error as BrowserError

from bot_auth import CODE, Logins, valid_email
from bot_service import link_account, message_for, run_for_user
from bot_store import default_filters, save, settings
from main import ROOT, GetmatchError


AUTH = '🔐 Авторизоваться'
RESEND = '🔄 Запросить новый код'
RUN = '🚀 Начать поиск и отклики'
PREVIEW = '👀 Предпросмотр вакансий'
QUERY = '🔎 Изменить поисковый запрос'
LETTER = '📝 Изменить сопроводительное письмо'
STACK = '🧰 Изменить стек'
FILTERS = '⚙️ Фильтры'
REPORT = '📊 Последний отчёт'
ACCOUNT = '👤 Аккаунт'
STOP = '🛑 Остановить выполнение'
ASK_LETTER = '📝 Отправь сопроводительное письмо, которое будет использоваться при откликах на вакансии.'
ASK_QUERY = '🔎 Введи название должности или «авто», чтобы искать по настройкам профиля Getmatch.'


class Edit(StatesGroup):
    email = State()
    code = State()
    letter = State()
    query = State()
    stack = State()
    filters = State()


def keyboard(*rows: tuple[str, ...]) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=label) for label in row]
                                         for row in rows], resize_keyboard=True)


MENU = keyboard((RUN,), (PREVIEW,), (QUERY, STACK), (LETTER, FILTERS), (REPORT, ACCOUNT), (STOP,))
LOGIN_MENU = keyboard((AUTH,))
CODE_MENU = keyboard((RESEND,))
RUN_ACTION = 'start_applications'
PREVIEW_ACTION = 'preview_applications'
RUN_BUTTON = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text=RUN, callback_data=RUN_ACTION)],
    [InlineKeyboardButton(text=PREVIEW, callback_data=PREVIEW_ACTION)],
])


def format_report(query: str, result: dict) -> str:
    scope = result.get('scope') or query or 'candidate profile'
    applied = (f"New applications sent: {result['applied']}." if result['applied']
               else 'No new applications were sent.')
    if result.get('preview'):
        applied = f"Предпросмотр без отправки. Подходит для автоотклика без известных дублей: {len(result.get('ready', []))}."
    lines = [f"{result['found']} vacancies found for {scope} scope", '', applied,
             f"Skipped: {result['skipped']}. Failed: {result['failed']}.",
             'Stopped' if result['stopped'] else 'Done']
    if 'scanned' in result:
        lines.append(f"Просмотрено уникальных вакансий: {result['scanned']}.")
    if 'extra_scanned' in result:
        lines.append(f"Дополнительный поиск: +{result['extra_scanned']} карточек, "
                     f"+{result.get('extra_matched', 0)} после фильтров.")
    if result.get('extra_applied'):
        lines.append(f"Откликов из дополнительного поиска: {result['extra_applied']}.")
    if result.get('profile_filters'):
        lines.append('К выдаче применены фильтры профиля Getmatch.')
    if 'matched' in result:
        lines.append(f"Прошли фильтр по стеку и без отметки об отклике в выдаче: {result['matched']}.")
    reasons = result.get('filter_reasons', {})
    for key, label in (('already_applied', 'В выдаче уже есть отклик'),
                       ('stack', 'Недостаточно совпадений по стеку'),
                       ('title', 'Исключены по названию'),
                       ('invalid_card', 'Карточка не прошла проверку')):
        if reasons.get(key):
            lines.append(f'{label}: {reasons[key]}.')
    if result.get('unsupported'):
        lines.append(f"Из них без автоотклика: {result['unsupported']}.")
    if result.get('limit_skipped'):
        lines.append(f"Осталось после достижения лимита: {result['limit_skipped']}.")
    for error in dict.fromkeys(result['errors']):
        lines.append(f'⚠️ {error}')
    if result.get('manual'):
        lines.extend(['', 'Первые 5 карточек для ручной проверки:'])
        for item in result['manual'][:5]:
            lines.extend([item['title'][:120], item['url'] if len(item['url']) <= 250 else ''])
    for item in result['applications']:
        lines.extend(['', item['title'][:120], item['url'] if len(item['url']) <= 250 else ''])
    if result.get('ready'):
        lines.extend(['', 'Первые 5 вакансий для автоотклика:'])
        for item in result['ready'][:5]:
            lines.extend([item['title'][:120], item['url'] if len(item['url']) <= 250 else ''])
    return '\n'.join(lines)[:3900]


def make_router(jobs: dict[int, tuple[Event, asyncio.Task]], logins: Logins) -> Router:
    router = Router()
    router.message.filter(F.chat.type == ChatType.PRIVATE, F.from_user)

    @router.message(CommandStart())
    async def start(message: Message, state: FSMContext):
        await logins.discard(message.from_user.id)
        await state.clear()
        prefs = settings(message.from_user.id)
        if prefs['account']:
            await message.answer('Выбери действие в меню.', reply_markup=MENU)
            if prefs['letter']:
                await message.answer('Письмо сохранено. Кнопка запускает реальные отклики.',
                                     reply_markup=RUN_BUTTON)
        else:
            await state.set_state(Edit.email)
            await message.answer(
                '👋 Привет! Я бот для автоматического поиска вакансий и отправки откликов.\n\n'
                'Я помогу тебе найти подходящие вакансии и отправить на них сопроводительное письмо.\n\n'
                'Для начала необходимо авторизоваться.\n\n'
                '📧 Введи email, который используется для авторизации на Getmatch.', reply_markup=LOGIN_MENU)

    @router.message(Command('login'))
    @router.message(F.text.in_({AUTH, RESEND}))
    async def login(message: Message, state: FSMContext):
        user_id = message.from_user.id
        if user_id in jobs:
            await message.answer('Сначала останови текущий запуск.')
            return
        await state.set_state(Edit.email)
        await message.answer('📧 Введи email, который используется для авторизации на Getmatch.')

    @router.message(F.text == ACCOUNT)
    async def account(message: Message):
        status = 'Аккаунт подключён.' if settings(message.from_user.id)['account'] else 'Аккаунт ещё не подключён.'
        await message.answer(status + ' Для нового входа нажми «Авторизоваться».', reply_markup=LOGIN_MENU)

    @router.message(Edit.email, F.text, ~F.text.in_({RUN, PREVIEW, QUERY, STACK, LETTER, FILTERS, REPORT, STOP}))
    async def request_code(message: Message, state: FSMContext):
        email = message.text.strip()
        if not valid_email(email):
            await message.answer('Введи корректный email, например name@example.com.')
            return
        try:
            await logins.request(message.from_user.id, email)
        except GetmatchError as error:
            await message.answer(str(error))
            return
        except BrowserError:
            await message.answer('Не удалось запросить код на Getmatch. Проверь email и попробуй позже.')
            return
        await state.set_state(Edit.code)
        await message.answer('📨 Getmatch запросил код для указанной почты. Введи полученный код из 4 цифр.\n'
                             'Чат с ботом не имеет сквозного шифрования. Я попробую удалить сообщение с кодом.',
                             reply_markup=CODE_MENU)

    @router.message(Edit.code, F.text, ~F.text.in_({RUN, PREVIEW, QUERY, STACK, LETTER, FILTERS, REPORT, STOP}))
    async def verify_code(message: Message, state: FSMContext):
        code = message.text.strip()
        with suppress(TelegramAPIError):
            await message.delete()
        if not CODE.fullmatch(code):
            await message.answer('Введи код из четырёх цифр.')
            return
        try:
            authorized = await logins.verify(message.from_user.id, code)
        except (GetmatchError, BrowserError) as error:
            await state.set_state(Edit.email)
            explanation = str(error) if isinstance(error, GetmatchError) else 'Getmatch не подтвердил вход.'
            await message.answer(f'{explanation}\nВведи email для повторного входа.', reply_markup=LOGIN_MENU)
            return
        if not authorized:
            await message.answer('❌ Неверный или просроченный код. Попробуй ещё раз.')
            return
        await state.set_state(Edit.letter)
        await message.answer(f'✅ Авторизация успешно выполнена!\n\n{ASK_LETTER}', reply_markup=MENU)

    @router.message(F.text.in_({LETTER, QUERY, STACK, FILTERS}))
    async def edit(message: Message, state: FSMContext):
        if not settings(message.from_user.id)['account']:
            await message.answer('Сначала подключи аккаунт.', reply_markup=LOGIN_MENU)
            return
        field, prompt = {
            LETTER: (Edit.letter, ASK_LETTER), QUERY: (Edit.query, ASK_QUERY),
            STACK: (Edit.stack, 'Введи технологии через запятую или отправь «из профиля».'),
            FILTERS: (Edit.filters, 'Введи минимум технологий / число страниц / лимит откликов. '
                     'Пример: 1 / все / все. Для страниц и откликов укажи число от 1 до 5 или «все». '
                     'Через ещё один / можно указать исключения по названию через запятую. '
                     'Отправь «по умолчанию», чтобы сбросить фильтры.'),
        }[message.text]
        await state.set_state(field)
        await message.answer(prompt)

    @router.message(F.text == REPORT)
    async def last_report(message: Message):
        saved = settings(message.from_user.id)['report']
        await message.answer(format_report(saved['query'], saved['result']) if saved else 'Отчётов пока нет.',
                             link_preview_options=LinkPreviewOptions(is_disabled=True))

    @router.message(F.text == STOP)
    async def stop_run(message: Message):
        job = jobs.get(message.from_user.id)
        if job is None:
            await message.answer('Активного запуска нет.')
            return
        job[0].set()
        await message.answer('Останавливаю. Если запрос уже ушёл на сайт, дождусь его результата.')

    async def run_job(message: Message, user_id: int, prefs: dict, stop: Event, preview: bool):
        try:
            await message.answer('🔄 Проверяю вакансии без отправки...' if preview else
                                 '🔄 Начинаю поиск вакансий и отправку откликов...')
            try:
                result = await asyncio.to_thread(run_for_user, user_id, prefs, stop, preview=preview)
            except Exception as error:
                result = {'found': 0, 'applied': 0, 'skipped': 0, 'failed': 0,
                          'applications': [], 'errors': [message_for(error)], 'stopped': stop.is_set(),
                          'preview': preview}
            if not preview:
                try:
                    save(user_id, 'report', {'query': prefs['query'], 'result': result})
                except sqlite3.Error:
                    result['errors'].append('Не удалось сохранить последний отчёт.')
            await message.answer(format_report(prefs['query'], result), reply_markup=MENU,
                                 link_preview_options=LinkPreviewOptions(is_disabled=True))
        except TelegramAPIError:
            pass
        finally:
            jobs.pop(user_id, None)

    async def start_job(message: Message, state: FSMContext, user_id: int, *, preview: bool = False):
        if user_id in jobs:
            await message.answer('Поиск уже выполняется.')
            return
        prefs = settings(user_id)
        if not prefs['account']:
            await message.answer('Сначала подключи аккаунт.', reply_markup=LOGIN_MENU)
            return
        if user_id in logins.pending or await state.get_state() in {Edit.email.state, Edit.code.state}:
            await message.answer('Заверши вход или отправь /start, чтобы вернуться в меню.')
            return
        if not preview and not prefs['letter']:
            await state.set_state(Edit.letter)
            await message.answer(ASK_LETTER)
            return
        await state.clear()
        stop = Event()
        jobs[user_id] = (stop, asyncio.create_task(run_job(message, user_id, prefs, stop, preview)))

    @router.message(F.text.in_({RUN, PREVIEW}))
    async def run(message: Message, state: FSMContext):
        await start_job(message, state, message.from_user.id, preview=message.text == PREVIEW)

    @router.callback_query(F.data.in_({RUN_ACTION, PREVIEW_ACTION}))
    async def run_from_button(callback: CallbackQuery, state: FSMContext):
        message = callback.message
        if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE:
            await callback.answer()
            return
        if message.chat.id != callback.from_user.id:
            await callback.answer()
            return
        await callback.answer()
        await start_job(message, state, callback.from_user.id, preview=callback.data == PREVIEW_ACTION)

    @router.message(Edit.letter, F.text)
    async def save_letter(message: Message, state: FSMContext):
        value = message.text.strip()
        if not 1 <= len(value) <= 2000:
            await message.answer('Введи письмо длиной до 2000 символов.')
            return
        save(message.from_user.id, 'letter', value)
        await state.clear()
        await message.answer('✅ Сопроводительное письмо сохранено. Для реальной отправки нажми '
                             '«Начать поиск и отклики». Стек берётся из профиля Getmatch, '
                             'его можно изменить в меню.', reply_markup=RUN_BUTTON)

    @router.message(Edit.query, F.text)
    async def save_query(message: Message, state: FSMContext):
        value = message.text.strip()
        if not 1 <= len(value) <= 100:
            await message.answer('Введи запрос длиной до 100 символов.')
            return
        if value.casefold() in {'авто', 'auto'}:
            save(message.from_user.id, 'query', None)
            await state.clear()
            await message.answer('Поиск по профилю Getmatch включён.', reply_markup=MENU)
            return
        save(message.from_user.id, 'query', value)
        if not settings(message.from_user.id)['stack']:
            await state.set_state(Edit.stack)
            await message.answer('Запрос сохранён. Введи технологии через запятую.')
        else:
            await state.clear()
            await message.answer('Запрос сохранён.', reply_markup=MENU)

    @router.message(Edit.stack, F.text)
    async def save_stack(message: Message, state: FSMContext):
        if message.text.strip().casefold() == 'из профиля':
            save(message.from_user.id, 'stack', [])
            await state.clear()
            await message.answer('Буду брать стек из профиля Getmatch.', reply_markup=MENU)
            return
        value = list(dict.fromkeys(part.strip().casefold() for part in message.text.split(',') if part.strip()))
        prefs = settings(message.from_user.id)
        if not prefs['filters']['minimum'] <= len(value) <= 20 or any(len(x) > 60 for x in value):
            await message.answer(f"Введи от {prefs['filters']['minimum']} до 20 технологий через запятую.")
            return
        save(message.from_user.id, 'stack', value)
        await state.clear()
        await message.answer('Стек сохранён. Для реальной отправки нажми «Начать поиск и отклики».', reply_markup=MENU)

    @router.message(Edit.filters, F.text)
    async def save_filters(message: Message, state: FSMContext):
        if message.text.strip().casefold() == 'по умолчанию':
            save(message.from_user.id, 'filters', default_filters())
            await state.clear()
            await message.answer('Установлены фильтры по умолчанию: 1 / все / все.', reply_markup=MENU)
            return
        parts = message.text.split('/', 3)
        prefs = settings(message.from_user.id)
        try:
            if len(parts) < 3:
                raise ValueError
            minimum = int(parts[0])
            pages_text = parts[1].strip().casefold()
            pages = None if pages_text in {'все', 'all'} else int(pages_text)
            limit_text = parts[2].strip().casefold() if len(parts) >= 3 else ''
            limit = None if limit_text in {'все', 'all'} else int(limit_text)
            if not (1 <= minimum <= max(1, len(prefs['stack'])) and (pages is None or 1 <= pages <= 5)
                    and (limit is None or 1 <= limit <= 5)):
                raise ValueError
        except ValueError:
            await message.answer('Проверь значения. Пример: 1 / 5 / 1.')
            return
        exclude = [value.strip() for value in parts[3].split(',') if value.strip()] if len(parts) == 4 else []
        save(message.from_user.id, 'filters', {'minimum': minimum, 'pages': pages, 'limit': limit, 'exclude': exclude})
        await state.clear()
        await message.answer('Фильтры сохранены.', reply_markup=MENU)

    @router.message()
    async def help_message(message: Message):
        await message.answer('Используй кнопки меню или отправь текст, который запросил бот.')

    @router.error()
    async def handle_error(event):
        message = event.update.message
        if message and message.chat.type == ChatType.PRIVATE:
            with suppress(TelegramAPIError):
                await message.answer('Операцию не удалось завершить. Попробуй ещё раз.')
        return True

    return router


async def polling(token: str) -> None:
    jobs = {}
    logins = Logins()
    dispatcher = Dispatcher(events_isolation=SimpleEventIsolation())
    dispatcher.include_router(make_router(jobs, logins))
    async with Bot(token) as bot:
        try:
            await dispatcher.start_polling(bot, allowed_updates=['message', 'callback_query'],
                                           close_bot_session=False)
        finally:
            running = list(jobs.values())
            for stop, _ in running:
                stop.set()
            await asyncio.gather(*(task for _, task in running), return_exceptions=True)
            await logins.close()


def main() -> None:
    parser = argparse.ArgumentParser(description='Telegram-бот Getmatch')
    parser.add_argument('--login', type=int, metavar='TELEGRAM_ID')
    args = parser.parse_args()
    if args.login is not None:
        if not 0 < args.login < 2**63:
            parser.error('Укажите корректный Telegram ID.')
        try:
            link_account(args.login)
        except Exception as error:
            parser.exit(1, f'{message_for(error)}\n')
        print('Аккаунт подключён. Нажмите «Проверить вход» в боте.')
        return
    load_dotenv(ROOT / '.env')
    token = getenv('TELEGRAM_BOT_TOKEN', '').strip()
    if not token:
        parser.exit(1, 'Укажите TELEGRAM_BOT_TOKEN в файле .env.\n')
    try:
        asyncio.run(polling(token))
    except KeyboardInterrupt:
        pass
    except Exception:
        parser.exit(1, 'Бот не запустился. Проверьте токен, сеть и другие экземпляры бота.\n')


if __name__ == '__main__':
    main()
