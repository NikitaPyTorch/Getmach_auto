from contextlib import closing, contextmanager
import json
from pathlib import Path
import re
import sqlite3

from main import LOCAL


BOT_DIR = LOCAL / 'telegram'


def default_filters() -> dict:
    return {'minimum': 1, 'pages': None, 'limit': None, 'exclude': []}


def browser_dir(user_id: int, profile_tag: str | None = None) -> Path:
    if profile_tag is not None:
        if not re.fullmatch(r'login-[a-f0-9]{32}', profile_tag):
            raise ValueError('Invalid browser profile')
        return BOT_DIR / 'login-profiles' / str(user_id) / profile_tag
    return BOT_DIR / 'profiles' / str(user_id)


@contextmanager
def connection():
    BOT_DIR.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(BOT_DIR / 'users.sqlite3')) as db, db:
        db.execute('''CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY, account TEXT, letter TEXT, query TEXT,
            stack TEXT, filters TEXT, report TEXT)''')
        db.execute('''CREATE TABLE IF NOT EXISTS candidates (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, account TEXT NOT NULL,
            profile_tag TEXT, name TEXT NOT NULL, letter TEXT, query TEXT,
            stack TEXT, filters TEXT, report TEXT, UNIQUE(user_id, account))''')
        db.execute('''CREATE TABLE IF NOT EXISTS active_candidates (
            user_id INTEGER PRIMARY KEY, candidate_id INTEGER)''')
        db.execute('''CREATE TABLE IF NOT EXISTS candidate_sequence (
            id INTEGER PRIMARY KEY CHECK (id=1), value INTEGER NOT NULL)''')
        db.execute('''CREATE TABLE IF NOT EXISTS candidate_categories (
            candidate_id INTEGER PRIMARY KEY, category TEXT NOT NULL, level TEXT NOT NULL)''')
        db.execute('''CREATE TABLE IF NOT EXISTS daily_schedules (
            user_id INTEGER PRIMARY KEY, run_time TEXT NOT NULL, enabled INTEGER NOT NULL,
            utc_offset_minutes INTEGER NOT NULL, timezone_label TEXT NOT NULL, next_run_at REAL)''')
        db.execute('''CREATE TABLE IF NOT EXISTS scheduled_runs (
            user_id INTEGER NOT NULL, run_date TEXT NOT NULL, started_at REAL NOT NULL,
            PRIMARY KEY(user_id, run_date))''')
        yield db


def next_candidate_id(db) -> int:
    db.execute('INSERT OR IGNORE INTO candidate_sequence VALUES (1, 0)')
    db.execute('UPDATE candidate_sequence SET value=MAX(value, '
               '(SELECT COALESCE(MAX(id),0) FROM candidates))+1 WHERE id=1')
    return db.execute('SELECT value FROM candidate_sequence WHERE id=1').fetchone()[0]


def ensure_user(db, user_id: int) -> None:
    if db.execute('SELECT 1 FROM active_candidates WHERE user_id=?', (user_id,)).fetchone():
        return
    row = db.execute('SELECT account, letter, query, stack, filters, report FROM users WHERE user_id=?',
                     (user_id,)).fetchone()
    candidate_id = None
    if row and row[0]:
        link = json.loads(row[0]) if row[0].startswith('{') else {'account': row[0], 'profile_tag': None}
        cursor = db.execute('''INSERT INTO candidates
            (id, user_id, account, profile_tag, name, letter, query, stack, filters, report)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (next_candidate_id(db), user_id, link['account'], link.get('profile_tag'), 'Сохранённый кандидат', *row[1:]))
        candidate_id = cursor.lastrowid
    db.execute('INSERT INTO active_candidates VALUES (?, ?)', (user_id, candidate_id))


def candidate_row(db, user_id: int, candidate_id: int | None):
    ensure_user(db, user_id)
    if candidate_id is None:
        candidate_id, = db.execute('SELECT candidate_id FROM active_candidates WHERE user_id=?', (user_id,)).fetchone()
    row = db.execute('SELECT id, account, profile_tag, name, letter, query, stack, filters, report '
                     'FROM candidates WHERE user_id=? AND id=?', (user_id, candidate_id)).fetchone()
    if candidate_id is not None and row is None:
        raise ValueError('Кандидат не найден в вашем списке.')
    return row


def settings(user_id: int, candidate_id: int | None = None) -> dict:
    with connection() as db:
        row = candidate_row(db, user_id, candidate_id)
        category = db.execute('SELECT category, level FROM candidate_categories WHERE candidate_id=?',
                              (row[0],)).fetchone() if row else None
    if row is None:
        row = (None, None, None, '', None, None, None, None, None)
    candidate_id, account, tag, name, letter, query, stack, filters, report = row
    return {
        'candidate_id': candidate_id, 'name': name, 'account': account, 'profile_tag': tag,
        'letter': letter, 'query': query,
        'category': category[0] if category else None,
        'level': category[1] if category else None,
        'stack': json.loads(stack) if stack else [],
        'filters': json.loads(filters) if filters else default_filters(),
        'report': json.loads(report) if report else None,
    }


def candidates(user_id: int) -> list[dict]:
    with connection() as db:
        ensure_user(db, user_id)
        rows = db.execute('SELECT c.id, c.name, c.account, c.profile_tag, p.category, p.level '
                          'FROM candidates c LEFT JOIN candidate_categories p ON p.candidate_id=c.id '
                          'WHERE c.user_id=? ORDER BY c.id',
                          (user_id,)).fetchall()
    return [dict(zip(('candidate_id', 'name', 'account', 'profile_tag', 'category', 'level'), row)) for row in rows]


def select_candidate(user_id: int, candidate_id: int) -> None:
    with connection() as db:
        candidate_row(db, user_id, candidate_id)
        db.execute('UPDATE active_candidates SET candidate_id=? WHERE user_id=?', (candidate_id, user_id))


def save_link(user_id: int, account: str, profile_tag: str | None, name: str = '') -> int:
    with connection() as db:
        ensure_user(db, user_id)
        existing = db.execute('SELECT id FROM candidates WHERE user_id=? AND account=?', (user_id, account)).fetchone()
        if existing is None:
            candidate_id = next_candidate_id(db)
            db.execute('INSERT INTO candidates (id,user_id,account,profile_tag,name) VALUES (?, ?, ?, ?, ?)',
                       (candidate_id, user_id, account, profile_tag, name or 'Кандидат'))
        else:
            candidate_id, = existing
            db.execute("UPDATE candidates SET profile_tag=?, name=CASE WHEN ?='' THEN name ELSE ? END WHERE id=?",
                       (profile_tag, name, name, candidate_id))
        db.execute('UPDATE active_candidates SET candidate_id=? WHERE user_id=?', (candidate_id, user_id))
    return candidate_id


def delete_candidate(user_id: int, candidate_id: int) -> dict:
    with connection() as db:
        row = candidate_row(db, user_id, candidate_id)
        db.execute('INSERT OR IGNORE INTO candidate_sequence VALUES (1, 0)')
        db.execute('UPDATE candidate_sequence SET value=MAX(value, ?) WHERE id=1', (candidate_id,))
        db.execute('DELETE FROM candidates WHERE user_id=? AND id=?', (user_id, candidate_id))
        db.execute('DELETE FROM candidate_categories WHERE candidate_id=?', (candidate_id,))
        db.execute('DELETE FROM users WHERE user_id=?', (user_id,))
        replacement = db.execute('SELECT id FROM candidates WHERE user_id=? ORDER BY id LIMIT 1', (user_id,)).fetchone()
        db.execute('UPDATE active_candidates SET candidate_id=? WHERE user_id=? AND candidate_id=?',
                   (replacement[0] if replacement else None, user_id, candidate_id))
    return {'candidate_id': row[0], 'profile_tag': row[2], 'name': row[3]}


def save_category(user_id: int, candidate_id: int, category: str | None, level: str | None) -> None:
    from search_config import load_config

    config = load_config()
    if category is not None and (category not in config['categories'] or level not in config['levels']):
        raise ValueError('Неизвестная категория или уровень.')
    with connection() as db:
        if candidate_row(db, user_id, candidate_id) is None:
            raise ValueError('Сначала добавьте кандидата.')
        if category is None:
            db.execute('DELETE FROM candidate_categories WHERE candidate_id=?', (candidate_id,))
        else:
            db.execute('INSERT OR REPLACE INTO candidate_categories VALUES (?, ?, ?)',
                       (candidate_id, category, level))


def save(user_id: int, field: str, value, *, candidate_id: int | None = None) -> None:
    if field == 'account':
        save_link(user_id, value, None)
        return
    if field not in {'letter', 'query', 'stack', 'filters', 'report'}:
        raise ValueError('Unknown settings field')
    if field in {'stack', 'filters', 'report'}:
        value = json.dumps(value, ensure_ascii=False)
    with connection() as db:
        row = candidate_row(db, user_id, candidate_id)
        if row is None:
            raise ValueError('Сначала добавьте кандидата.')
        db.execute(f'UPDATE candidates SET {field}=? WHERE user_id=? AND id=?', (value, user_id, row[0]))
