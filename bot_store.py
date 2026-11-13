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
        yield db


def settings(user_id: int) -> dict:
    with connection() as db:
        db.execute('INSERT OR IGNORE INTO users (user_id) VALUES (?)', (user_id,))
        row = db.execute('SELECT account, letter, query, stack, filters, report FROM users WHERE user_id=?',
                         (user_id,)).fetchone()
    account, letter, query, stack, filters, report = row
    link = json.loads(account) if account and account.startswith('{') else {'account': account, 'profile_tag': None}
    return {
        **link, 'letter': letter, 'query': query,
        'stack': json.loads(stack) if stack else [],
        'filters': json.loads(filters) if filters else default_filters(),
        'report': json.loads(report) if report else None,
    }


def save_link(user_id: int, account: str, profile_tag: str | None) -> None:
    linked = json.dumps({'account': account, 'profile_tag': profile_tag})
    with connection() as db:
        db.execute('INSERT OR IGNORE INTO users (user_id) VALUES (?)', (user_id,))
        previous, = db.execute('SELECT account FROM users WHERE user_id=?', (user_id,)).fetchone()
        if previous and previous.startswith('{'):
            previous = json.loads(previous)['account']
        if previous and previous != account:
            db.execute('UPDATE users SET account=?, letter=NULL, query=NULL, stack=NULL, filters=NULL, '
                       'report=NULL WHERE user_id=?', (linked, user_id))
        else:
            db.execute('UPDATE users SET account=? WHERE user_id=?', (linked, user_id))


def save(user_id: int, field: str, value) -> None:
    if field not in {'account', 'letter', 'query', 'stack', 'filters', 'report'}:
        raise ValueError('Unknown settings field')
    if field in {'stack', 'filters', 'report'}:
        value = json.dumps(value, ensure_ascii=False)
    with connection() as db:
        db.execute('INSERT OR IGNORE INTO users (user_id) VALUES (?)', (user_id,))
        db.execute(f'UPDATE users SET {field}=? WHERE user_id=?', (value, user_id))
