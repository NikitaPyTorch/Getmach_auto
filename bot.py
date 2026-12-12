import argparse
import asyncio
from contextlib import suppress
from datetime import datetime
import logging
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

from bot_auth import CODE, Logins, remove_profile, valid_email
from bot_service import link_account, message_for, run_for_user
from bot_store import candidates, default_filters, delete_candidate, save, save_category, select_candidate, settings
from bot_schedule import DailyScheduler, advance_schedule, configure_schedule, schedule_settings, schedule_zone
from main import ROOT, GetmatchError
from search_config import load_config
from session_store import validate_session_config


AUTH = '🔐 Авторизоваться'
RESEND = '🔄 Запросить новый код'
RUN = '🚀 Начать поиск и отклики'
RUN_ALL = '🚀 Запустить для всех кандидатов'
PREVIEW = '👀 Предпросмотр вакансий'
QUERY = '🔎 Изменить поисковый запрос'
LETTER = '📝 Изменить сопроводительное письмо'
STACK = '🧰 Изменить стек'
FILTERS = '⚙️ Фильтры'
REPORT = '📊 Последний отчёт'
ACCOUNT = '👤 Аккаунт'
CANDIDATES = '👥 Кандидаты'
ADD_CANDIDATE = '➕ Добавить кандидата'
RELOGIN = '🔑 Обновить вход'
DELETE = '🗑 Удалить кандидата'
STOP = '🛑 Остановить выполнение'
STOP_ALL = '🛑 Остановить все'
CATEGORY = '🏷 Категория и уровень'
SCHEDULE = '🕒 Расписание для всех'
ASK_LETTER = '📝 Отправь сопроводительное письмо, которое будет использоваться при откликах на вакансии.'
ASK_QUERY = '🔎 Введи название должности или «авто», чтобы искать по настройкам профиля Getmatch.'


class Edit(StatesGroup):
    email = State()
    code = State()
    letter = State()
    query = State()
    stack = State()
    filters = State()
    category = State()
    schedule = State()


def keyboard(*rows: tuple[str, ...]) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=label) for label in row]
                                         for row in rows], resize_keyboard=True)


MENU = keyboard((RUN_ALL,), (CANDIDATES, ADD_CANDIDATE), (RUN,), (PREVIEW,),
                (CATEGORY, SCHEDULE), (QUERY, STACK), (LETTER, FILTERS), (REPORT, ACCOUNT), (RELOGIN, DELETE), (STOP, STOP_ALL))
LOGIN_MENU = keyboard((AUTH, RELOGIN), (CANDIDATES, ADD_CANDIDATE))
MENU_ACTIONS = {button.text for row in MENU.keyboard for button in row}
CODE_MENU = keyboard((RESEND,))
RUN_ACTION = 'start_applications'
PREVIEW_ACTION = 'preview_applications'
RUN_ALL_ACTION = 'run_all_candidates'
def run_buttons(candidate_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=RUN, callback_data=f'{RUN_ACTION}:{candidate_id}')],
        [InlineKeyboardButton(text=PREVIEW, callback_data=f'{PREVIEW_ACTION}:{candidate_id}')],
        [InlineKeyboardButton(text=RUN_ALL, callback_data=RUN_ALL_ACTION)],
    ])


def candidate_label(prefs: dict) -> str:
    label = f"{prefs['name']} · #{prefs['candidate_id']}"
    if prefs.get('category'):
        label += f" · {prefs['category']}/{prefs['level']}"
    return label


class ChatOutput:
    """The batch engine only needs answer(); scheduled output has an explicit owner."""
    def __init__(self, bot: Bot, user_id: int):
        self.bot, self.user_id = bot, user_id

    async def answer(self, text, **kwargs):
        return await self.bot.send_message(self.user_id, text, **kwargs)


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
    for key, label in (('category_rejected', 'Не прошли категорию/запрос'),
                       ('level_rejected', 'Не прошли уровень'),
                       ('ungraded', 'Включены без указанного уровня в названии')):
        if result.get(key):
            lines.append(f'{label}: {result[key]}.')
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


def make_router(jobs: dict[tuple[int, int], tuple[Event, asyncio.Task]], logins: Logins,
                batches: dict | None = None, scheduler: DailyScheduler | None = None) -> Router:
    if batches is None:
        batches = {}
    router = Router()
    router.message.filter(F.chat.type == ChatType.PRIVATE, F.from_user)

    @router.message(CommandStart())
    async def start(message: Message, state: FSMContext):
        await logins.discard(message.from_user.id)
        await state.clear()
        prefs = settings(message.from_user.id)
        if prefs['account']:
            await message.answer(f"Выбран кандидат: {candidate_label(prefs)}. Выбери действие в меню.", reply_markup=MENU)
            if prefs['letter']:
                await message.answer('Письмо сохранено. Кнопка запускает реальные отклики.',
                                     reply_markup=run_buttons(prefs['candidate_id']))
        else:
            await state.set_state(Edit.email)
            await message.answer(
                '👋 Привет! Я бот для автоматического поиска вакансий и отправки откликов.\n\n'
                'Я помогу тебе найти подходящие вакансии и отправить на них сопроводительное письмо.\n\n'
                'Для начала необходимо авторизоваться.\n\n'
                '📧 Введи email, который используется для авторизации на Getmatch.', reply_markup=LOGIN_MENU)

    @router.message(Command('login', 'add_user_autosend'))
    @router.message(F.text.in_({AUTH, RESEND, ADD_CANDIDATE, RELOGIN}))
    async def login(message: Message, state: FSMContext):
        user_id = message.from_user.id
        if user_id in batches or any(owner == user_id for owner, _ in jobs):
            await message.answer('Перед новым входом дождись завершения текущих запусков.')
            return
        expected = None
        if message.text == RELOGIN:
            prefs = settings(user_id)
            if not prefs['account']:
                await message.answer('Сначала выбери кандидата из списка.', reply_markup=MENU)
                return
            expected = prefs['account']
        elif message.text == RESEND:
            expected = (await state.get_data()).get('reauth_account')
        await state.clear()
        if expected:
            await state.update_data(reauth_account=expected)
        await state.set_state(Edit.email)
        await message.answer('📧 Введи email, который используется для авторизации на Getmatch.')

    @router.message(Command('candidates'))
    @router.message(F.text == CANDIDATES)
    async def list_candidates(message: Message, state: FSMContext):
        await logins.discard(message.from_user.id)
        await state.clear()
        items = candidates(message.from_user.id)
        if not items:
            await message.answer('Добавь первого кандидата по email и коду Getmatch.', reply_markup=LOGIN_MENU)
            return
        selected = settings(message.from_user.id)['candidate_id']
        rows = [[InlineKeyboardButton(
            text=f"{'✅ ' if item['candidate_id'] == selected else ''}{candidate_label(item)}"[:64],
            callback_data=f"candidate:{item['candidate_id']}",
        )] for item in items]
        await message.answer('Выбери кандидата. Его письмо и настройки загрузятся автоматически.',
                             reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        await message.answer('Для подключения ещё одного аккаунта нажми «Добавить кандидата».', reply_markup=MENU)

    @router.callback_query(F.data.startswith('candidate:'))
    async def choose_candidate(callback: CallbackQuery, state: FSMContext):
        if not isinstance(callback.message, Message) or callback.message.chat.type != ChatType.PRIVATE:
            await callback.answer()
            return
        if callback.message.chat.id != callback.from_user.id:
            await callback.answer()
            return
        try:
            candidate_id = int(callback.data.split(':', 1)[1])
            select_candidate(callback.from_user.id, candidate_id)
            prefs = settings(callback.from_user.id, candidate_id)
        except ValueError:
            await callback.answer('Кандидат не найден.', show_alert=True)
            return
        await logins.discard(callback.from_user.id)
        await state.clear()
        await callback.answer()
        await callback.message.answer(f'Выбран кандидат: {candidate_label(prefs)}.', reply_markup=MENU)
        if prefs['letter']:
            await callback.message.answer('Можно запустить отклики для выбранного кандидата.',
                                           reply_markup=run_buttons(candidate_id))
        else:
            await state.set_state(Edit.letter)
            await callback.message.answer(ASK_LETTER)

    @router.message(F.text == ACCOUNT)
    async def account(message: Message):
        prefs = settings(message.from_user.id)
        status = f'Выбран кандидат: {candidate_label(prefs)}.' if prefs['account'] else 'Аккаунт ещё не подключён.'
        await message.answer(status + ' Чтобы восстановить сессию выбранного кандидата, нажми «Обновить вход».', reply_markup=LOGIN_MENU)

    @router.message(F.text == DELETE)
    async def ask_delete(message: Message, state: FSMContext):
        prefs = settings(message.from_user.id)
        if not prefs['account']:
            await message.answer('Выбери кандидата через «Кандидаты».', reply_markup=MENU)
            return
        if (message.from_user.id, prefs['candidate_id']) in jobs or message.from_user.id in batches:
            await message.answer('Дождись завершения запуска или останови его перед удалением.')
            return
        if message.from_user.id in logins.pending or await state.get_state() in {Edit.email.state, Edit.code.state}:
            await message.answer('Заверши вход или отправь /start перед удалением.')
            return
        await state.clear()
        await message.answer(
            f"Удалить из бота {candidate_label(prefs)}? Будут удалены карточка, письмо, настройки и локальная сессия.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text='Удалить из бота', callback_data=f"delete_candidate:{prefs['candidate_id']}")],
                [InlineKeyboardButton(text='Отмена', callback_data='cancel_delete')],
            ]),
        )

    @router.callback_query(F.data.startswith('delete_candidate:') | (F.data == 'cancel_delete'))
    async def confirm_delete(callback: CallbackQuery, state: FSMContext):
        message = callback.message
        if (not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE
                or message.chat.id != callback.from_user.id):
            await callback.answer()
            return
        if callback.data == 'cancel_delete':
            await callback.answer('Удаление отменено.')
            return
        user_id = callback.from_user.id
        if user_id in logins.pending or await state.get_state() in {Edit.email.state, Edit.code.state}:
            await callback.answer('Сначала заверши вход или отправь /start.', show_alert=True)
            return
        try:
            candidate_id = int(callback.data.split(':', 1)[1])
            if (user_id, candidate_id) in jobs or user_id in batches:
                await callback.answer('Сначала останови выполнение.', show_alert=True)
                return
            deleted = delete_candidate(user_id, candidate_id)
        except ValueError:
            await callback.answer('Кандидат уже удалён или недоступен.', show_alert=True)
            return
        await state.clear()
        await callback.answer('Кандидат удалён из бота.')
        cleaned = await asyncio.to_thread(remove_profile, user_id, deleted['profile_tag'])
        text = f"Удалён из бота: {candidate_label(deleted)}."
        if not cleaned:
            text += ' Локальная папка сессии занята. Закрой Edge и удали её вручную.'
        await message.answer(text, reply_markup=MENU)

    @router.message(Edit.email, F.text, ~F.text.in_({RUN, RUN_ALL, PREVIEW, QUERY, STACK, LETTER, FILTERS, REPORT, STOP, STOP_ALL, CANDIDATES, ADD_CANDIDATE, RELOGIN, DELETE, CATEGORY, SCHEDULE}))
    async def request_code(message: Message, state: FSMContext):
        email = message.text.strip()
        if not valid_email(email):
            await message.answer('Введи корректный email, например name@example.com.')
            return
        try:
            expected = (await state.get_data()).get('reauth_account')
            options = {'expected_account': expected} if expected else {}
            destination = await logins.request(message.from_user.id, email, **options)
        except GetmatchError as error:
            await message.answer(str(error))
            return
        except BrowserError:
            await message.answer('Ошибка соединения с Getmatch при запросе кода. Повтори вход позже.')
            return
        await state.set_state(Edit.code)
        delivery = ('Проверь Telegram, связанный с Getmatch, и почту.' if destination == 'telegram'
                    else 'Проверь почту, указанную для входа.')
        await message.answer(f'📨 {delivery} Введи полученный код из 4 цифр.\n'
                             'Чат с ботом не имеет сквозного шифрования. Я попробую удалить сообщение с кодом.',
                             reply_markup=CODE_MENU)

    @router.message(Edit.code, F.text, ~F.text.in_({RUN, RUN_ALL, PREVIEW, QUERY, STACK, LETTER, FILTERS, REPORT, STOP, STOP_ALL, CANDIDATES, ADD_CANDIDATE, RELOGIN, DELETE, CATEGORY, SCHEDULE}))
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
        prefs = settings(message.from_user.id)
        if not prefs['category']:
            await ask_category(message, state, prefs)
            return
        if prefs['letter']:
            await state.clear()
            await message.answer(f'✅ Подключён кандидат: {candidate_label(prefs)}.', reply_markup=MENU)
            await message.answer('Письмо уже сохранено для этого кандидата.', reply_markup=run_buttons(prefs['candidate_id']))
            return
        await state.set_state(Edit.letter)
        await message.answer(f'✅ Подключён кандидат: {candidate_label(prefs)}.\n\n{ASK_LETTER}', reply_markup=MENU)

    async def ask_category(message: Message, state: FSMContext, prefs: dict):
        config = load_config()
        await state.clear()
        await state.set_state(Edit.category)
        await state.update_data(category_candidate=prefs['candidate_id'])
        rows = [[InlineKeyboardButton(text=rules['label'], callback_data=f"category:{prefs['candidate_id']}:{key}")]
                for key, rules in config['categories'].items()]
        rows.append([InlineKeyboardButton(text='Авто из профиля (без уровня)',
                                         callback_data=f"category:{prefs['candidate_id']}:auto")])
        await message.answer(f"Кандидат: {candidate_label(prefs)}. Выбери категорию.",
                             reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        await message.answer('Правила категории и уровня применяются также при запуске для всех.', reply_markup=MENU)

    @router.message(Command('category'))
    @router.message(F.text == CATEGORY)
    async def edit_category(message: Message, state: FSMContext):
        prefs = settings(message.from_user.id)
        if not prefs['account']:
            await message.answer('Сначала добавь кандидата.', reply_markup=LOGIN_MENU)
            return
        if message.from_user.id in logins.pending or await state.get_state() in {Edit.email.state, Edit.code.state}:
            await message.answer('Сначала заверши вход или отправь /start.')
            return
        await ask_category(message, state, prefs)

    @router.callback_query(F.data.startswith('category:') | F.data.startswith('level:'))
    async def choose_category(callback: CallbackQuery, state: FSMContext):
        message, owner = callback.message, callback.from_user.id
        if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE or message.chat.id != owner:
            await callback.answer()
            return
        try:
            parts = callback.data.split(':')
            action, raw_id, category = parts[:3]
            cid = int(raw_id)
            prefs = settings(owner, cid)
            data = await state.get_data()
            if (await state.get_state() != Edit.category.state or data.get('category_candidate') != cid
                    or settings(owner)['candidate_id'] != cid):
                raise ValueError
            config = load_config()
            if category == 'auto' and action == 'category':
                save_category(owner, cid, None, None)
            elif category not in config['categories']:
                raise ValueError
            elif action == 'category':
                await state.update_data(chosen_category=category)
                rows = [[InlineKeyboardButton(text=level.title(), callback_data=f'level:{cid}:{category}:{level}')]
                        for level in config['levels']]
                await callback.answer()
                await message.answer('Выбери уровень кандидата. Вакансии без уровня в названии тоже попадут в поиск.',
                                     reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
                return
            else:
                if len(parts) != 4 or data.get('chosen_category') != category or parts[3] not in config['levels']:
                    raise ValueError
                save_category(owner, cid, category, parts[3])
            await state.clear()
            await callback.answer('Настройки сохранены.')
            prefs = settings(owner, cid)
            await message.answer(f'✅ {candidate_label(prefs)}.', reply_markup=MENU)
            if not prefs['letter']:
                await state.set_state(Edit.letter)
                await message.answer(ASK_LETTER)
        except (ValueError, IndexError):
            await callback.answer('Открой «Категория и уровень» заново для нужного кандидата.', show_alert=True)

    @router.message(Command('schedule'))
    @router.message(F.text == SCHEDULE)
    async def edit_schedule(message: Message, state: FSMContext):
        if message.from_user.id in logins.pending or await state.get_state() in {Edit.email.state, Edit.code.state}:
            await message.answer('Сначала заверши вход или отправь /start.')
            return
        current = schedule_settings(message.from_user.id)
        status = (f"Ежедневно в {current['run_time']} {current['timezone_label']}." if current and current['enabled']
                  else 'Автозапуск выключен.')
        options = load_config()['schedule']
        await state.clear()
        await state.set_state(Edit.schedule)
        await message.answer(f"{status}\nВведи ЧЧ:ММ (например 09:30), время {options['timezone_label']}, "
                             'или «выкл». В это время будут отправляться реальные отклики для всех сохранённых кандидатов. '
                             'Бот и компьютер должны работать. Изменение вступит в силу со следующего указанного времени.',
                             reply_markup=MENU)

    @router.message(Edit.schedule, F.text, ~F.text.startswith('/'), ~F.text.in_(MENU_ACTIONS))
    async def save_schedule(message: Message, state: FSMContext):
        value = message.text.strip().casefold()
        try:
            current = configure_schedule(message.from_user.id, None if value in {'выкл', 'off'} else value)
        except ValueError as error:
            await message.answer(str(error))
            return
        await state.clear()
        if not current or not current['enabled']:
            await message.answer('Ежедневный автозапуск выключен.', reply_markup=MENU)
        else:
            next_at = datetime.fromtimestamp(current['next_run_at'], schedule_zone(current))
            await message.answer(f"✅ Ежедневно в {current['run_time']} {current['timezone_label']} для всех кандидатов.\n"
                                 f"Ближайший запуск: {next_at:%d.%m.%Y %H:%M}. Отчёт придёт по каждому кандидату.",
                                 reply_markup=MENU)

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
        prefs = settings(message.from_user.id)
        saved = prefs['report']
        text = f"Кандидат: {candidate_label(prefs)}\n\n{format_report(saved['query'], saved['result'])}" if saved else 'Отчётов для выбранного кандидата пока нет.'
        await message.answer(text,
                             link_preview_options=LinkPreviewOptions(is_disabled=True))

    @router.message(F.text == STOP)
    async def stop_run(message: Message):
        prefs = settings(message.from_user.id)
        job = jobs.get((message.from_user.id, prefs['candidate_id']))
        if job is None:
            await message.answer('Активного запуска нет.')
            return
        job[0].set()
        await message.answer('Останавливаю. Если запрос уже ушёл на сайт, дождусь его результата.')

    @router.message(F.text == STOP_ALL)
    async def stop_all(message: Message):
        user_id = message.from_user.id
        if user_id in batches:
            batches[user_id][0].set()
        for (owner, _), (stop, _) in list(jobs.items()):
            if owner == user_id:
                stop.set()
        await message.answer('Останавливаю выполнение для всех твоих кандидатов.')

    async def run_job(message, user_id: int, prefs: dict, stop: Event, preview: bool, *, on_result=None):
        result = None
        try:
            action = '🔄 Проверяю вакансии без отправки...' if preview else '🔄 Начинаю поиск вакансий и отправку откликов...'
            await message.answer(f'{candidate_label(prefs)}\n{action}')
            try:
                if not preview and not prefs['letter']:
                    raise GetmatchError('Для этого кандидата нужно сохранить сопроводительное письмо.')
                result = await asyncio.to_thread(run_for_user, user_id, prefs, stop, preview=preview)
            except Exception as error:
                result = {'found': 0, 'applied': 0, 'skipped': 0, 'failed': 0,
                          'applications': [], 'errors': [message_for(error)], 'stopped': stop.is_set(),
                          'preview': preview}
            if on_result is not None:
                on_result(result)
            if not preview:
                try:
                    save(user_id, 'report', {'query': prefs['query'], 'result': result}, candidate_id=prefs['candidate_id'])
                except sqlite3.Error:
                    result['errors'].append('Не удалось сохранить последний отчёт.')
            await message.answer(f"Кандидат: {candidate_label(prefs)}\n\n{format_report(prefs['query'], result)}", reply_markup=MENU,
                                 link_preview_options=LinkPreviewOptions(is_disabled=True))
        except TelegramAPIError:
            pass
        finally:
            jobs.pop((user_id, prefs['candidate_id']), None)
        return result

    async def run_batch(message, user_id: int, snapshots: list[dict], stop_all_event: Event, *, scheduled=False):
        completed = 0
        applied = 0
        workers = []
        rate_limited = False

        def check_limits(result):
            nonlocal rate_limited
            if result.get('rate_limited'):
                rate_limited = True
                stop_all_event.set()
                for (owner, _), (stop, _) in list(jobs.items()):
                    if owner == user_id:
                        stop.set()

        async def worker(queue):
            nonlocal completed, applied
            for prefs in queue:
                if stop_all_event.is_set():
                    return
                entry = jobs.get((user_id, prefs['candidate_id']))
                if entry is None:
                    continue
                if entry[0].is_set():
                    await message.answer(f'Пропущен по остановке: {candidate_label(prefs)}.')
                    continue
                result = await run_job(message, user_id, prefs, entry[0], False, on_result=check_limits)
                completed += 1
                if result:
                    applied += result['applied']

        try:
            concurrency = min(load_config()['batch_concurrency'], len(snapshots))
            await message.answer(
                ('🕒 По расписанию.\n' if scheduled else '') +
                f'🔄 Запускаю всех кандидатов: {len(snapshots)}. Одновременно аккаунтов: {concurrency}. '
                'Использую категорию и уровень каждого, стек профиля, все страницы и все подходящие отклики.',
                reply_markup=MENU,
            )
            queue = iter(snapshots)
            workers = [asyncio.create_task(worker(queue)) for _ in range(concurrency)]
            await asyncio.gather(*workers)
            if rate_limited:
                await message.answer('Getmatch ограничил частоту запросов. Групповой запуск остановлен.')
            await message.answer(f'Групповой запуск завершён. Обработано кандидатов: {completed} '
                                 f'из {len(snapshots)}. Подтверждено новых откликов: {applied}.',
                                 reply_markup=MENU)
        except TelegramAPIError:
            pass
        finally:
            # Do not release account locks while a browser worker is still running.
            for prefs in snapshots:
                entry = jobs.get((user_id, prefs['candidate_id']))
                if entry:
                    entry[0].set()
            await asyncio.gather(*workers, return_exceptions=True)
            for prefs in snapshots:
                jobs.pop((user_id, prefs['candidate_id']), None)
            batches.pop(user_id, None)

    async def start_batch(message, state: FSMContext, user_id: int, *, scheduled=None, now=None):
        if user_id in batches or any(owner == user_id for owner, _ in jobs):
            if scheduled is None:
                await message.answer('Уже есть активный запуск. Дождись его завершения или нажми «Остановить все».')
            return
        if user_id in logins.pending or await state.get_state() in {Edit.email.state, Edit.code.state}:
            if scheduled is None:
                await message.answer('Сначала заверши добавление кандидата или отправь /start.')
            return
        snapshots = []
        for item in candidates(user_id):
            prefs = settings(user_id, item['candidate_id'])
            prefs.update(query=None, stack=[], filters=default_filters())
            snapshots.append(prefs)
        if not snapshots:
            if scheduled is not None:
                advance_schedule(scheduled, now, claim=True)
            await message.answer('Добавь кандидата через кнопку «Добавить кандидата».', reply_markup=MENU)
            return
        if scheduled is None:
            await state.clear()
        # A scheduler tick may interleave with a manual handler at an await above.
        if user_id in batches or any(owner == user_id for owner, _ in jobs):
            return
        if scheduled is not None and not advance_schedule(scheduled, now, claim=True):
            return
        stop = Event()
        task = asyncio.create_task(run_batch(message, user_id, snapshots, stop, scheduled=scheduled is not None))
        batches[user_id] = (stop, task)
        for prefs in snapshots:
            jobs[user_id, prefs['candidate_id']] = (Event(), task)

    if scheduler is not None:
        async def scheduled_batch(bot: Bot, dispatcher: Dispatcher, schedule: dict, now):
            owner = schedule['user_id']
            state = dispatcher.fsm.get_context(bot=bot, chat_id=owner, user_id=owner)
            # Share user-event isolation with handlers that edit/remove candidates.
            async with dispatcher.fsm.events_isolation.lock(key=state.key):
                await start_batch(ChatOutput(bot, owner), state, owner, scheduled=schedule, now=now)

        scheduler.launch = scheduled_batch

    @router.message(F.text == RUN_ALL)
    async def run_all(message: Message, state: FSMContext):
        await start_batch(message, state, message.from_user.id)

    @router.callback_query(F.data == RUN_ALL_ACTION)
    async def run_all_from_button(callback: CallbackQuery, state: FSMContext):
        message = callback.message
        if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE:
            await callback.answer()
            return
        if message.chat.id != callback.from_user.id:
            await callback.answer()
            return
        await callback.answer()
        await start_batch(message, state, callback.from_user.id)

    async def start_job(message: Message, state: FSMContext, user_id: int, *, preview: bool = False):
        if user_id in batches:
            await message.answer('Выполняется групповой запуск. Дождись завершения или нажми «Остановить все».')
            return
        prefs = settings(user_id)
        job_key = (user_id, prefs['candidate_id'])
        if job_key in jobs:
            await message.answer('Поиск уже выполняется.')
            return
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
        jobs[job_key] = (stop, asyncio.create_task(run_job(message, user_id, prefs, stop, preview)))

    @router.message(F.text.in_({RUN, PREVIEW}))
    async def run(message: Message, state: FSMContext):
        await start_job(message, state, message.from_user.id, preview=message.text == PREVIEW)

    @router.callback_query(F.data.in_({RUN_ACTION, PREVIEW_ACTION}) | F.data.startswith(RUN_ACTION + ':') | F.data.startswith(PREVIEW_ACTION + ':'))
    async def run_from_button(callback: CallbackQuery, state: FSMContext):
        message = callback.message
        if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE:
            await callback.answer()
            return
        if message.chat.id != callback.from_user.id:
            await callback.answer()
            return
        action, _, target_id = callback.data.partition(':')
        if not target_id:
            await callback.answer('Обнови меню через /start и выбери кандидата.', show_alert=True)
            return
        try:
            target = settings(callback.from_user.id, int(target_id))
        except ValueError:
            await callback.answer('Кандидат не найден.', show_alert=True)
            return
        if target['candidate_id'] != settings(callback.from_user.id)['candidate_id']:
            await callback.answer('Сначала выбери этого кандидата через «Кандидаты».', show_alert=True)
            return
        await callback.answer()
        await start_job(message, state, callback.from_user.id, preview=action == PREVIEW_ACTION)

    @router.message(Edit.letter, F.text)
    async def save_letter(message: Message, state: FSMContext):
        value = message.text.strip()
        if not 1 <= len(value) <= 2000:
            await message.answer('Введи письмо длиной до 2000 символов.')
            return
        save(message.from_user.id, 'letter', value)
        await state.clear()
        prefs = settings(message.from_user.id)
        await message.answer(f"✅ Письмо сохранено для {candidate_label(prefs)}. Для реальной отправки нажми "
                             '«Начать поиск и отклики». Стек берётся из профиля Getmatch, '
                             'его можно изменить в меню.', reply_markup=run_buttons(prefs['candidate_id']))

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
    batches = {}
    logins = Logins()
    scheduler = DailyScheduler()
    dispatcher = Dispatcher(events_isolation=SimpleEventIsolation())
    dispatcher.include_router(make_router(jobs, logins, batches, scheduler))
    async with Bot(token) as bot:
        schedule_task = asyncio.create_task(scheduler.run(bot, dispatcher))
        try:
            await dispatcher.start_polling(bot, allowed_updates=['message', 'callback_query'],
                                           close_bot_session=False)
        finally:
            schedule_task.cancel()
            await asyncio.gather(schedule_task, return_exceptions=True)
            running = list(jobs.values()) + list(batches.values())
            for stop, _ in running:
                stop.set()
            await asyncio.gather(*(task for _, task in running), return_exceptions=True)
            await logins.close()


def main() -> None:
    parser = argparse.ArgumentParser(description='Telegram-бот Getmatch')
    parser.add_argument('--login', type=int, metavar='TELEGRAM_ID')
    args = parser.parse_args()
    load_dotenv(ROOT / '.env')
    if args.login is not None:
        if not 0 < args.login < 2**63:
            parser.error('Укажите корректный Telegram ID.')
        try:
            validate_session_config()
            link_account(args.login)
        except Exception as error:
            parser.exit(1, f'{message_for(error)}\n')
        print('Кандидат подключён. Откройте список «Кандидаты» в боте.')
        return
    token = getenv('TELEGRAM_BOT_TOKEN', '').strip()
    if not token:
        parser.exit(1, 'Укажите TELEGRAM_BOT_TOKEN в файле .env.\n')
    try:
        load_config()
        validate_session_config()
        logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
        asyncio.run(polling(token))
    except GetmatchError as error:
        parser.exit(1, f'{error}\n')
    except KeyboardInterrupt:
        pass
    except Exception:
        parser.exit(1, 'Бот не запустился. Проверьте токен, сеть и другие экземпляры бота.\n')


if __name__ == '__main__':
    main()
