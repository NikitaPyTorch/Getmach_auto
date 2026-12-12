from collections import Counter
from contextlib import closing, contextmanager, suppress
from hashlib import sha256
import os
from pathlib import Path
import re
import sqlite3
from threading import Event
from uuid import uuid4

from playwright.sync_api import Error as PlaywrightError, sync_playwright

from bot_store import browser_dir, save_link
from main import (LOCAL, GetmatchError, SiteHTTPError, api_get, apply_draft,
                  browser_login, get_offers, init_attempts, vacancy_drafts)
from session_store import load_session, save_session
from search_config import category_matches, level_matches, load_config


PYTHON_QUERIES = {'python', 'питон', 'python developer', 'python backend',
                  'python backend developer', 'python-разработчик', 'разработчик python'}
PYTHON_TECH = {'python', 'django', 'fastapi', 'flask'}
PYTHON_TECH_PATTERN = re.compile(r'\b(?:python|django|fastapi|flask)\b', re.IGNORECASE)
OTHER_ROLES = re.compile(
    r'\b(?:ml|mlops|llm|dba|sre|devops|qa|data scientist|data engineer|data analyst|'
    r'machine learning|ai engineer|go|golang|java|kotlin|php|ruby|node\.js)\b|'
    r'машинн\w* обучен|аналитик|тестировщик|инженер данных', re.IGNORECASE,
)
PROFILE_LOCATIONS = {'moscow', 'saints_p', 'remote', 'relocate', 'regions_ru'}
PROFILE_SALARIES = {'salary_150_plus': '150000', 'salary_200_plus': '200000',
                    'salary_250_plus': '250000', 'salary_350_plus': '350000'}


def profile_filters(account: dict) -> dict:
    filters = {}
    specializations = account.get('specializations')
    if isinstance(specializations, list):
        slugs = [slug for slug in specializations if isinstance(slug, str) and re.fullmatch(r'[a-z0-9_-]+', slug)]
        if slugs:
            filters['sp'] = list(dict.fromkeys(slugs))
    locations = account.get('locations')
    if isinstance(locations, list):
        chosen = [location for location in locations if isinstance(location, str) and location in PROFILE_LOCATIONS]
        if chosen:
            filters['l'] = list(dict.fromkeys(chosen))
    salary = account.get('salary')
    if isinstance(salary, str) and salary in PROFILE_SALARIES:
        filters['sa'] = PROFILE_SALARIES[salary]
    return filters


def python_developer(offer: dict) -> bool:
    title = str(offer.get('position') or '').casefold()
    if OTHER_ROLES.search(title):
        return False
    backend = bool(re.search(r'\b(?:backend|back[ -]end|б[еэ]кенд)', title))
    fullstack = bool(re.search(r'\b(?:full[ -]?stack|фулл?[ -]?ст[еэ]к)', title))
    developer = backend or fullstack or bool(re.search(r'\bdeveloper\b|разработчик|инженер|\bengineer\b', title))
    if developer and PYTHON_TECH_PATTERN.search(title):
        return True
    if not (backend or fullstack):
        return False
    tags = [str(skill.get('name', '')) for skill in (offer.get('skills_objects') or [])
            if isinstance(skill, dict)]
    description = str(offer.get('description_html') or offer.get('offer_description') or '')
    return bool(PYTHON_TECH_PATTERN.search(' '.join([description, *tags])))


def browser_profile_options(folder: Path) -> dict:
    if os.name == 'nt':
        return {'user_data_dir': folder, 'channel': 'msedge'}
    # Playwright owns the temporary Chromium profile. Only the encrypted snapshot is kept.
    return {'user_data_dir': '', 'channel': 'chromium'}


@contextmanager
def user_browser(user_id: int, *, headless: bool = True, profile_tag: str | None = None):
    folder = browser_dir(user_id, profile_tag)
    folder.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            **browser_profile_options(folder), headless=headless, timeout=20000,
        )
        try:
            state = load_session(folder)
            if state is not None:
                context.set_storage_state(state)
            yield context
        finally:
            with suppress(PlaywrightError):
                context.close()


def account_key(profile: dict) -> str:
    if not profile.get('id'):
        raise GetmatchError('Getmatch не подтвердил вход. Кандидат сохранён. Выбери его и нажми «Обновить вход».')
    return sha256(str(profile['id']).encode()).hexdigest()


def link_account(user_id: int) -> None:
    tag = 'login-' + uuid4().hex
    with user_browser(user_id, headless=False, profile_tag=tag) as context:
        profile = browser_login(context)
        save_session(browser_dir(user_id, tag), context.storage_state(indexed_db=True))
    name = f"{profile.get('first_name') or ''} {profile.get('last_name') or ''}".strip()
    save_link(user_id, account_key(profile), tag, name)


def checked_profile(request, account: str, **site) -> dict:
    profile = api_get(request, '/api/profiles', **site)
    if account_key(profile) != account:
        raise GetmatchError('Открыт другой аккаунт. Подключите нужный аккаунт заново.')
    return profile


def profile_stack(profile: dict) -> list[str]:
    groups = [profile.get('skills'), profile.get('skills_detailed')]
    groups.extend(job.get('skills') for job in (profile.get('experience') or []) if isinstance(job, dict))
    technologies = {}
    for group in groups:
        if not isinstance(group, list):
            continue
        for item in group:
            name = item.get('name') if isinstance(item, dict) else item
            if isinstance(name, str) and name.strip():
                technologies.setdefault(name.strip().casefold(), name.strip())
    return list(technologies.values())


def message_for(error: Exception) -> str:
    if isinstance(error, SiteHTTPError):
        if error.status == 401:
            return 'Сессия Getmatch истекла. Кандидат и его данные сохранены. Выбери его и нажми «Обновить вход».'
        if error.status == 403:
            return 'Getmatch отказал в доступе. Проверьте аккаунт на сайте.'
        if error.status == 429:
            return 'Getmatch ограничил частоту запросов. Повторите позже.'
        return f'Getmatch вернул ошибку HTTP {error.status}.'
    if isinstance(error, PlaywrightError):
        return 'Проверьте соединение и доступность браузера.'
    if isinstance(error, GetmatchError):
        return str(error)
    return 'Не удалось завершить операцию. Проверьте файлы проекта и попробуйте снова.'


def run_applications(request, prefs: dict, stop: Event, ledger: Path,
                     *, base_url=None, preview: bool = False) -> dict:
    report = {'found': 0, 'applied': 0, 'skipped': 0, 'failed': 0,
              'applications': [], 'errors': [], 'stopped': False, 'preview': preview}
    if stop.is_set():
        report['stopped'] = True
        return report
    site = {'base_url': base_url} if base_url is not None else {}
    try:
        category, level = prefs.get('category'), prefs.get('level')
        search_config = load_config() if category else None
        if category and (category not in search_config['categories'] or level not in search_config['levels']):
            raise GetmatchError('Выбери категорию и уровень кандидата заново.')
        profile = checked_profile(request, prefs['account'], **site)
        full_name = f"{profile.get('first_name') or ''} {profile.get('last_name') or ''}".strip()
        if not profile.get('first_name') or not profile.get('last_name'):
            raise GetmatchError('Заполните имя и фамилию в профиле Getmatch.')
        stack = prefs['stack'] or profile_stack(profile)
        if not stack:
            raise GetmatchError('В профиле Getmatch нет стека. Укажи технологии через «Изменить стек».')
        query = (prefs['query'] or '').casefold()
        filters = {}
        if not query and not stop.is_set():
            account = api_get(request, '/api/auth/me', **site)
            if not account.get('id'):
                raise GetmatchError('Getmatch не подтвердил аккаунт кандидата.')
            filters = profile_filters(account)
        specializations = set(filters.get('sp', []))
        if 'python' in specializations and 'fullstack' not in specializations:
            filters['sp'] = [*filters['sp'], 'fullstack']
        python_scope = (query in PYTHON_QUERIES or (not query and (
            ('python' in specializations and specializations <= {'python', 'fullstack'}) or
            (not specializations and any(s.strip().casefold() in PYTHON_TECH for s in stack)))))
        if category:
            # Scan all specialization buckets; category rules run locally.
            filters.pop('sp', None)
            python_scope = False
        report['scope'] = 'Python development' if python_scope else (prefs['query'] or 'candidate profile')
        if category:
            report['scope'] = f"{search_config['categories'][category]['label']} / {level}"
        if filters:
            report['profile_filters'] = True
        options = prefs['filters']
        limit = options['limit']
        cfg = {
            'full_name': full_name, 'resume': '', 'stack': stack,
            'cover_letter': (prefs['letter'] or '').replace('{', '{{').replace('}', '}}'),
            'filters': {'title_contains_any': [], 'exclude_title': options['exclude'],
                        'min_stack_matches': options['minimum']},
        }
        offers = get_offers(request, options['pages'], stopped=stop.is_set, filters=filters, **site)
        primary_ids = {o['id'] for o in offers if isinstance(o, dict) and type(o.get('id')) is int}
        extra_ids = set()
        # The Python role filter can safely check vacancies outside the site's specialization buckets.
        if python_scope and filters.get('sp') and not stop.is_set():
            stop.wait(1)
            broader = get_offers(request, options['pages'], stopped=stop.is_set,
                                 filters={k: v for k, v in filters.items() if k != 'sp'}, **site)
            for offer in broader:
                if isinstance(offer, dict) and type(offer.get('id')) is int:
                    vacancy_id = offer['id']
                    if vacancy_id not in primary_ids and vacancy_id not in extra_ids:
                        offers.append(offer)
                        extra_ids.add(vacancy_id)
            report['extra_scanned'] = len(extra_ids)
        report['scanned'] = len({o['id'] for o in offers if isinstance(o, dict) and type(o.get('id')) is int})
        offers = [offer for offer in offers if isinstance(offer, dict)
                  and type(offer.get('id')) is int and offer.get('is_active') is True]
        offers = list({o['id']: o for o in offers}.values())
        if category:
            relevant = []
            report.update(category_rejected=0, level_rejected=0, ungraded=0)
            for offer in offers:
                if not category_matches(offer, category, search_config) or query not in str(offer.get('position') or '').casefold():
                    report['category_rejected'] += 1
                    continue
                accepted, ungraded = level_matches(offer, level, search_config)
                if not accepted:
                    report['level_rejected'] += 1
                    continue
                report['ungraded'] += int(ungraded)
                relevant.append(offer)
            offers = relevant
        else:
            offers = [offer for offer in offers if (python_developer(offer) if python_scope
                      else query in str(offer.get('position') or '').casefold())]
        report['found'] = len(offers)
        with closing(sqlite3.connect(ledger)) as db:
            init_attempts(db)
            cfg['filters']['max_results'] = len(offers)
            filtered = Counter()
            matches = vacancy_drafts(offers, cfg, skipped=filtered)
            report['filter_reasons'] = dict(filtered)
            report['matched'] = len(matches)
            report['extra_matched'] = sum(draft.vacancy_id in extra_ids for draft in matches)
            if preview:
                report['ready'] = []
            else:
                report['extra_applied'] = 0
            drafts = [draft for draft in matches if draft.supports_apply]
            report['manual'] = [{'title': draft.title, 'url': draft.url}
                                for draft in matches if not draft.supports_apply]
            report['unsupported'] = len(report['manual'])
            for index, draft in enumerate(drafts):
                if stop.is_set():
                    break
                if not preview and limit is not None and report['applied'] >= limit:
                    report['limit_skipped'] = len(drafts) - index
                    break
                try:
                    mode = {'confirm': lambda: 'ready'} if preview else {}
                    outcome = apply_draft(request, db, draft, full_name, stopped=stop.is_set,
                                          profile_id=profile['id'], **mode, **site)
                except (GetmatchError, PlaywrightError) as error:
                    report['failed'] += 1
                    report['errors'].append(message_for(error))
                    if isinstance(error, SiteHTTPError) and error.status == 429:
                        report['rate_limited'] = True
                    if isinstance(error, SiteHTTPError) and error.status in {401, 403, 429}:
                        break
                    stop.wait(1)
                    continue
                if outcome == 'applied':
                    report['applied'] += 1
                    report['extra_applied'] += int(draft.vacancy_id in extra_ids)
                    report['applications'].append({'title': draft.title, 'url': draft.url})
                elif outcome == 'ready':
                    report['ready'].append({'title': draft.title, 'url': draft.url})
                elif outcome == 'stop':
                    break
                if limit is None or report['applied'] < limit:
                    stop.wait(1)
    except (GetmatchError, PlaywrightError, sqlite3.Error, OSError) as error:
        report['errors'].append(message_for(error))
        if isinstance(error, SiteHTTPError) and error.status == 429:
            report['rate_limited'] = True
    report['stopped'] = stop.is_set()
    report['skipped'] = report['found'] - report['applied'] - report['failed'] - len(report.get('ready', []))
    return report


def run_for_user(user_id: int, prefs: dict, stop: Event, *, preview: bool = False) -> dict:
    with user_browser(user_id, profile_tag=prefs.get('profile_tag')) as context:
        report = run_applications(context.request, prefs, stop, LOCAL / 'sent.sqlite3', preview=preview)
        try:
            save_session(browser_dir(user_id, prefs.get('profile_tag')), context.storage_state(indexed_db=True))
        except (OSError, GetmatchError, PlaywrightError):
            report['errors'].append('Не удалось обновить сохранённую сессию. Кандидат остаётся в списке.')
        return report
