import argparse
import base64
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from html import unescape
import json
from pathlib import Path
import re
import sqlite3
from string import Formatter
import sys
from tempfile import TemporaryDirectory
from time import sleep
from urllib.parse import urlencode, urljoin, urlsplit


ROOT = Path(__file__).resolve().parent
LOCAL = ROOT / '.local'
SITE = 'https://getmatch.ru'
PAGE_SIZE = 20
HEADERS = {'Accept': 'application/json', 'X-Client-Platform': 'web',
           'Referer': SITE + '/vacancies'}
LETTER_FIELDS = {'vacancy', 'skills', 'full_name', 'resume'}
PROFILE_FIELDS = {
    'first_name': 'first_name', 'last_name': 'last_name',
    'salary_currency': 'salary_expectations_currency',
    'salary_from': 'salary_expectations_from', 'location_id': 'location_id',
    'citizenships': 'citizenships', 'work_permits': 'work_permits',
}


class GetmatchError(Exception):
    pass


class SiteHTTPError(GetmatchError):
    def __init__(self, endpoint, status):
        self.status = status
        super().__init__(f'{endpoint} вернул HTTP {status}.')


@dataclass
class Draft:
    vacancy_id: int
    title: str
    url: str
    skills: list[str]
    letter: str
    supports_apply: bool


def load_candidate(path):
    cfg = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(cfg, dict) or not isinstance(cfg.get('filters'), dict):
        raise GetmatchError('В файле кандидата нужен объект filters.')
    for key in ('full_name', 'resume', 'cover_letter'):
        if not isinstance(cfg.get(key), str):
            raise GetmatchError(f'Поле {key} должно быть строкой.')
    for data, key in ((cfg, 'stack'), (cfg['filters'], 'title_contains_any'),
                      (cfg['filters'], 'exclude_title')):
        values = data.get(key)
        if not isinstance(values, list) or any(
            not isinstance(item, str) or not item.strip() for item in values
        ):
            raise GetmatchError(f'Поле {key} должно быть списком непустых строк.')
    if not cfg['stack'] or not cfg['cover_letter'].strip():
        raise GetmatchError('Заполните stack и cover_letter.')
    fields = Formatter().parse(cfg['cover_letter'])
    if any(field is not None and (field not in LETTER_FIELDS or spec or conversion)
           for _, field, spec, conversion in fields):
        raise GetmatchError('Проверьте подстановки в cover_letter.')
    stack_size = len({skill.strip().casefold() for skill in cfg['stack']})
    for key, maximum in (('min_stack_matches', stack_size), ('max_pages', 5),
                         ('max_results', 15)):
        value = cfg['filters'].get(key)
        if type(value) is not int or not 1 <= value <= maximum:
            raise GetmatchError(f'Для {key} укажите целое число от 1 до {maximum}.')
    return cfg


def contains(text, term):
    return re.search(r'(?<!\w)' + re.escape(term.strip().casefold()) + r'(?!\w)', text)


def vacancy_drafts(offers, cfg, *, skipped: Counter | None = None):
    filters = cfg['filters']
    drafts = {}
    if skipped is None:
        skipped = Counter()
    for offer in offers:
        if not isinstance(offer, dict):
            skipped['invalid_card'] += 1
            continue
        vacancy_id, title, path = (offer.get(key) for key in ('id', 'position', 'url'))
        if offer.get('application'):
            skipped['already_applied'] += 1
            continue
        if (offer.get('is_active') is not True or type(vacancy_id) is not int or not isinstance(title, str)
                or not isinstance(path, str)):
            skipped['invalid_card'] += 1
            continue
        url = urljoin(SITE, path)
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or parsed.netloc != 'getmatch.ru'
                or not re.fullmatch(rf'/vacancies/{vacancy_id}-[^/]+', parsed.path)):
            skipped['invalid_card'] += 1
            continue
        title_normalized = title.casefold()
        wanted = filters['title_contains_any']
        if wanted and not any(term.strip().casefold() in title_normalized for term in wanted):
            skipped['title'] += 1
            continue
        if any(term.strip().casefold() in title_normalized for term in filters['exclude_title']):
            skipped['title'] += 1
            continue
        description = str(offer.get('description_html') or offer.get('offer_description') or '')
        text = unescape(re.sub(r'<[^>]+>', ' ', description))
        tags = ' '.join(str(skill.get('name', '')) for skill in offer.get('skills_objects') or []
                        if isinstance(skill, dict))
        searchable = f'{title} {text} {tags}'.casefold()
        matches = {}
        for skill in cfg['stack']:
            if contains(searchable, skill):
                matches.setdefault(skill.strip().casefold(), skill.strip())
        if len(matches) < filters['min_stack_matches']:
            skipped['stack'] += 1
            continue
        skills = list(matches.values())
        letter = cfg['cover_letter'].format(vacancy=title, skills=', '.join(skills),
                                             full_name=cfg['full_name'], resume=cfg['resume'])
        supports_apply = offer.get('type') in {'web_and_tg', 'only_web'} and offer.get('offer_type') == 'vacancy'
        drafts[vacancy_id] = Draft(vacancy_id, title, url, skills, letter.strip(), supports_apply)
    return sorted(drafts.values(), key=lambda draft: -len(draft.skills))[:filters['max_results']]


def read_har(path):
    entries = json.loads(path.read_text(encoding='utf-8-sig'))['log']['entries']
    for entry in reversed(entries):
        req, res = entry['request'], entry['response']
        url = urlsplit(req['url'])
        if (req['method'] != 'GET' or url.netloc != 'getmatch.ru'
                or url.path != '/api/offers' or res['status'] != 200):
            continue
        content = res['content']
        if not content.get('text'):
            continue
        text = content['text']
        if content.get('encoding') == 'base64':
            text = base64.b64decode(text).decode('utf-8')
        return json.loads(text)['offers']
    raise GetmatchError('В HAR не найден успешный GET /api/offers с телом ответа.')


def demo_offers():
    return [
        {'id': 101, 'url': '/vacancies/101-demo-python', 'position': 'Python Backend Developer',
         'is_active': True, 'type': 'web_and_tg', 'offer_type': 'vacancy',
         'offer_description': 'Python, FastAPI и PostgreSQL. Разработка API.'},
        {'id': 102, 'url': '/vacancies/102-demo-java', 'position': 'Java Backend Developer',
         'is_active': True, 'offer_description': 'Java, Spring и Kafka.'},
    ]


def write_drafts(drafts, source):
    lines = ['# Черновики откликов', '', source, '']
    for draft in drafts:
        lines.extend([f'## {draft.title} · {draft.vacancy_id}', '', draft.url, '',
                      f'Совпадения стека — {", ".join(draft.skills)}', '', draft.letter, ''])
    if not drafts:
        lines.append('Совпадений нет. Проверьте фильтры и минимальное число совпадений.')
    LOCAL.mkdir(exist_ok=True)
    report = LOCAL / 'drafts.md'
    report.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print(f'Подобрано вакансий — {len(drafts)}. Черновики — {report}')


def api_json(response, endpoint):
    try:
        if not response.ok:
            raise SiteHTTPError(endpoint, response.status)
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError('expected an object')
        return data
    except ValueError:
        raise GetmatchError(f'{endpoint} вернул неожиданный ответ. Остановка.') from None
    finally:
        response.dispose()


def api_get(request, endpoint, params=None, *, base_url=SITE):
    response = request.get(base_url + endpoint, params=params, headers=HEADERS,
                           max_redirects=0, timeout=15000)
    return api_json(response, endpoint)


def browser_login(context):
    page = context.pages[0] if context.pages else context.new_page()
    page.goto(SITE + '/vacancies', wait_until='domcontentloaded', timeout=20000)
    input('Войдите в открывшемся Edge. Когда вход завершится, нажмите Enter здесь: ')
    profile = api_get(context.request, '/api/profiles')
    if not profile.get('id'):
        raise GetmatchError('Сессия не дала доступ к профилю кандидата.')
    return profile


def get_offers(request, max_pages, *, base_url=SITE, stopped=lambda: False, filters=None):
    offers = []
    offset = 0
    page_number = 1
    initial_total = None
    while not stopped() and (max_pages is None or page_number <= max_pages):
        params = {'sa': 'any', 'p': page_number, 'offset': offset, 'limit': PAGE_SIZE, 'pa': 'all'}
        if filters:
            params = urlencode({**params, **filters}, doseq=True)
        data = api_get(request, '/api/offers', params, base_url=base_url)
        page, meta = data.get('offers'), data.get('meta')
        if not isinstance(page, list) or not isinstance(meta, dict):
            raise GetmatchError('Изменилась структура списка вакансий.')
        if meta.get('offset') != offset:
            raise GetmatchError('Сайт вернул другую страницу. Укажите max_pages=1.')
        offers.extend(page)
        limit, total = meta.get('limit'), meta.get('total')
        if not page:
            break
        if type(limit) is not int or limit <= 0 or type(total) is not int or total < 0:
            if max_pages is None:
                raise GetmatchError('Getmatch не вернул данные для просмотра всей выдачи.')
            break
        if initial_total is None:
            initial_total = total
        scan_total = min(initial_total, total) if max_pages is None else total
        if offset + limit >= scan_total:
            break
        offset += limit
        page_number += 1
        if max_pages is None or page_number <= max_pages:
            sleep(1)
    return offers


def name_tokens(value):
    return set(re.findall(r'[\w-]+', value.casefold().replace('ё', 'е')))


def account_matches(data, full_name):
    first = name_tokens(str(data.get('first_name') or ''))
    last = name_tokens(str(data.get('last_name') or ''))
    return bool(first and last and (first | last) <= name_tokens(full_name))


def make_form(profile, letter):
    form = {'cover_letter': letter, 'web_apply_source': 'offers_list'}
    for field, source in PROFILE_FIELDS.items():
        value = profile.get(source)
        if field in ('citizenships', 'work_permits'):
            if not isinstance(value, list):
                raise GetmatchError(f'Проверьте поле {field} в профиле Getmatch.')
            form[field] = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
        elif type(value) not in (str, int) or value == '':
            raise GetmatchError(f'Проверьте поле {field} в профиле Getmatch.')
        else:
            form[field] = str(value)
    return form


def validate_sender(cfg):
    if len(name_tokens(cfg['full_name'])) < 2:
        raise GetmatchError('Перед отправкой заполните full_name.')
    fields = Formatter().parse(cfg['cover_letter'])
    if not cfg['resume'].strip() and any(field == 'resume' for _, field, _, _ in fields):
        raise GetmatchError('Заполните resume для подстановки {resume} в письмо.')


def init_attempts(db):
    db.execute('''CREATE TABLE IF NOT EXISTS attempts (
        account TEXT, vacancy_id INTEGER, status TEXT,
        PRIMARY KEY (account, vacancy_id))''')


def apply_draft(request, db, draft: Draft, full_name: str, *, base_url=SITE,
                stopped=lambda: False, confirm=lambda: 'send', profile_id=None,
                before_post=lambda endpoint: None) -> str:
    if stopped():
        return 'stop'
    if not draft.supports_apply:
        return 'skip'
    check = {'vacancy_id': draft.vacancy_id, 'check_digest': 'true'}
    account = api_get(request, '/api/auth/me', check, base_url=base_url)
    if not account.get('id') or not account_matches(account, full_name):
        raise GetmatchError('Войдите в аккаунт кандидата и проверьте имя и фамилию.')
    key = (sha256(str(account['id']).encode()).hexdigest(), draft.vacancy_id)
    if account.get('already_applied') is True:
        return 'skip'
    if account.get('already_applied') is not False:
        raise GetmatchError('Getmatch не подтвердил возможность проверки дублей.')
    if db.execute('SELECT 1 FROM attempts WHERE account=? AND vacancy_id=?', key).fetchone():
        return 'skip'
    decision = confirm()
    if decision != 'send':
        return decision
    if stopped():
        return 'stop'
    profile = api_get(request, '/api/profiles', base_url=base_url)
    latest = api_get(request, '/api/auth/me', check, base_url=base_url)
    if (latest.get('id') != account['id'] or not account_matches(profile, full_name)
            or (profile_id is not None and profile.get('id') != profile_id)):
        raise GetmatchError('Не удалось подтвердить профиль кандидата перед отправкой.')
    if latest.get('already_applied') is not False:
        return 'skip'
    form = make_form(profile, draft.letter)
    if stopped():
        return 'stop'
    with db:
        reserved = db.execute("INSERT OR IGNORE INTO attempts VALUES (?, ?, 'pending')", key)
    if not reserved.rowcount:
        return 'skip'
    if stopped():
        with db:
            db.execute("DELETE FROM attempts WHERE account=? AND vacancy_id=? AND status='pending'", key)
        return 'stop'
    endpoint = f'/api/offers/{draft.vacancy_id}/apply'
    before_post(endpoint)
    result = api_json(request.post(base_url + endpoint, multipart=form,
                                  headers={**HEADERS, 'Origin': base_url}, max_redirects=0,
                                  max_retries=0, timeout=15000), endpoint)
    if not isinstance(result.get('application_id'), str) or not result['application_id']:
        raise GetmatchError('Подтверждение не получено. Проверьте «Мои отклики».')
    with db:
        db.execute("UPDATE attempts SET status='sent' WHERE account=? AND vacancy_id=?", key)
    return 'applied'


def confirm_cli(draft: Draft, automatic: bool) -> str:
    print(f'\n{draft.title}\n{draft.url}\n\n{draft.letter}\n')
    if automatic:
        return 'send'
    answer = input(f'Введите {draft.vacancy_id} для отправки, Enter для пропуска, q для выхода: ').strip()
    if answer.casefold() == 'q':
        return 'stop'
    return 'send' if answer == str(draft.vacancy_id) else 'skip'


def send_drafts(request, drafts, cfg, *, auto_limit=None, base_url=SITE, state_db=None):
    if not drafts:
        return
    validate_sender(cfg)
    sent = 0
    with closing(sqlite3.connect(state_db or LOCAL / 'sent.sqlite3')) as db:
        init_attempts(db)
        for draft in drafts:
            if not draft.supports_apply:
                print(f'{draft.vacancy_id} — этот тип вакансии можно проверить вручную на сайте.')
                continue
            result = apply_draft(request, db, draft, cfg['full_name'], base_url=base_url,
                                 confirm=lambda: confirm_cli(draft, auto_limit is not None),
                                 before_post=lambda endpoint: print(f'POST {endpoint}'))
            if result == 'stop':
                return
            if result == 'skip':
                print(f'{draft.vacancy_id} — пропущено. Проверьте «Мои отклики» и локальную историю.')
                continue
            print(f'{draft.vacancy_id} — сервер подтвердил отклик.')
            sent += 1
            if auto_limit is not None and sent >= auto_limit:
                break
            sleep(1)
    if auto_limit is not None:
        print(f'Подтверждено за запуск: {sent} из {auto_limit} по лимиту.')


def demo_send(playwright):
    from demo_server import serve_demo

    cfg = load_candidate(ROOT / 'demo_candidate.json')
    print('ДЕМО. Локальный сервер, вымышленные данные. Сайт Getmatch не используется.')
    with serve_demo(demo_offers()) as (base_url, applied), TemporaryDirectory(dir=LOCAL) as folder:
        request = playwright.request.new_context()
        try:
            offers = get_offers(request, 1, base_url=base_url)
            drafts = vacancy_drafts(offers, cfg)
            print(f'Получено вакансий: {len(offers)}. Подошло по стеку: {len(drafts)}.')
            db = Path(folder) / 'demo.sqlite3'
            send_drafts(request, drafts, cfg, auto_limit=1, base_url=base_url, state_db=db)
            print('Повторная проверка той же вакансии:')
            send_drafts(request, drafts, cfg, auto_limit=1, base_url=base_url, state_db=db)
            if applied != {101}:
                raise GetmatchError('Демо не получило ожидаемое подтверждение.')
            print('Итог демо: сервер принял 1 тестовый отклик с письмом. Повтор пропущен.')
        finally:
            request.dispose()


def main():
    parser = argparse.ArgumentParser(description='Подбор вакансий и отклики на Getmatch')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--demo', action='store_true', help='учебный пример без доступа к сайту')
    mode.add_argument('--har', type=Path, help='черновики из HAR без доступа к сайту')
    mode.add_argument('--login', action='store_true', help='открыть Edge для входа вручную')
    mode.add_argument('--send', action='store_true', help='отправка с подтверждением каждого отклика')
    mode.add_argument('--auto', type=int, metavar='ЛИМИТ', choices=range(1, 6),
                      help='реальная автоматическая отправка, от 1 до 5 откликов за запуск')
    mode.add_argument('--demo-send', action='store_true', help='автоматическая отправка на локальный тестовый сервер')
    parser.add_argument('--candidate', type=Path, help='путь к JSON с данными кандидата')
    parser.add_argument('--vacancy-id', type=int, help='отправить только на указанный ID (с --auto 1)')
    args = parser.parse_args()
    if args.vacancy_id is not None and (args.auto != 1 or args.vacancy_id <= 0):
        parser.error('--vacancy-id требует положительный ID и режим --auto 1')

    if not (args.login or args.demo_send):
        private_candidate = ROOT / 'candidate.local.json'
        path = args.candidate or (private_candidate if private_candidate.exists() else ROOT / 'candidate.json')
        cfg = load_candidate(path)
    if args.demo:
        if not cfg['full_name'].strip():
            cfg['full_name'] = 'Анна Примерова'
        write_drafts(vacancy_drafts(demo_offers(), cfg), 'Учебный пример. Вакансии вымышлены.')
        return
    if args.har:
        write_drafts(vacancy_drafts(read_har(args.har), cfg), 'Исторические данные из HAR.')
        return

    try:
        from playwright.sync_api import Error as PlaywrightError, sync_playwright
    except ImportError:
        raise GetmatchError('Установите Playwright командой python -m pip install -r requirements.txt.') from None
    if args.send or args.auto:
        validate_sender(cfg)

    LOCAL.mkdir(exist_ok=True)
    try:
        with sync_playwright() as playwright:
            if args.demo_send:
                demo_send(playwright)
                return
            context = playwright.chromium.launch_persistent_context(
                LOCAL / 'edge-profile', channel='msedge', headless=not args.login,
            )
            try:
                if args.login:
                    browser_login(context)
                    print('Профиль доступен. Сессия сохранена в отдельном профиле Edge.')
                    return
                offers = get_offers(context.request, cfg['filters']['max_pages'])
                if args.vacancy_id is not None:
                    offers = [offer for offer in offers
                              if isinstance(offer, dict) and offer.get('id') == args.vacancy_id]
                drafts = vacancy_drafts(offers, cfg)
                if args.vacancy_id is None:
                    write_drafts(drafts, 'Текущая выдача Getmatch.')
                elif not drafts or not drafts[0].supports_apply:
                    raise GetmatchError('Выбранная вакансия недоступна для отправки в текущей выдаче.')
                if args.send or args.auto:
                    send_drafts(context.request, drafts, cfg, auto_limit=args.auto)
            finally:
                context.close()
    except PlaywrightError:
        raise GetmatchError('Ошибка Edge или сети. Проверьте установку Edge, соединение '
                            'и закройте другое окно проекта с профилем Edge.') from None


if __name__ == '__main__':
    try:
        main()
    except (GetmatchError, OSError, ValueError, KeyError, EOFError, sqlite3.Error) as error:
        print(f'Остановка — {error}', file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
