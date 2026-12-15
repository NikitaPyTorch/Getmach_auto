"""Read-only Getmatch session check. Does not log in, send OTPs or applications.

Run today and again at least 24 hours later to check continued validity of the
same saved snapshot. Results are private local metadata; no credentials printed.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from dotenv import load_dotenv
from playwright.sync_api import Error as PlaywrightError, sync_playwright

from bot_service import account_key
from bot_store import BOT_DIR, browser_dir
from main import ROOT, GetmatchError, SiteHTTPError, api_get
from session_store import load_session, session_path


def saved_candidates(candidate_id=None) -> list[dict]:
    database = BOT_DIR / 'users.sqlite3'
    if not database.exists():
        return []
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        query = 'SELECT id, user_id, account, profile_tag FROM candidates'
        rows = db.execute(query + (' WHERE id=?' if candidate_id is not None else ''),
                          (candidate_id,) if candidate_id is not None else ()).fetchall()
    return [dict(row) for row in rows]


def verify_profile(request, expected_account: str) -> dict:
    try:
        profile = api_get(request, '/api/profiles')
        if not profile.get('id'):
            return {'status': 'reauthorization_required', 'http_status': 200}
        matched = account_key(profile) == expected_account
        return {'status': 'valid' if matched else 'wrong_account', 'http_status': 200}
    except SiteHTTPError as error:
        return {'status': 'reauthorization_required' if error.status == 401 else 'http_error',
                'http_status': error.status}
    except GetmatchError:
        return {'status': 'unexpected_response', 'http_status': None}
    except PlaywrightError as error:
        return {'status': 'connection_error', 'http_status': None, 'error_type': type(error).__name__}
    except Exception:
        return {'status': 'check_failed', 'http_status': None}


def record_check(database: Path, account: str, snapshot: str, result: dict, now: float) -> dict:
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('''CREATE TABLE IF NOT EXISTS checks (
            account TEXT NOT NULL, snapshot TEXT NOT NULL, first_valid_at REAL,
            last_checked_at REAL NOT NULL, last_status TEXT NOT NULL,
            PRIMARY KEY(account,snapshot))''')
        first = now if result['status'] == 'valid' else None
        db.execute('''INSERT INTO checks VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(account,snapshot) DO UPDATE SET
            first_valid_at=COALESCE(checks.first_valid_at,excluded.first_valid_at),
            last_checked_at=excluded.last_checked_at,last_status=excluded.last_status''',
            (account, snapshot, first, now, result['status']))
        first, = db.execute('SELECT first_valid_at FROM checks WHERE account=? AND snapshot=?',
                            (account, snapshot)).fetchone()
    return {**result, 'first_valid_at': (datetime.fromtimestamp(first, timezone.utc).isoformat()
                                       if first is not None else None),
            'valid_after_24_hours': bool(result['status'] == 'valid' and first is not None and now-first >= 86400)}


def check_all(candidate_id=None) -> list[dict]:
    results = []
    now = datetime.now(timezone.utc)
    with sync_playwright() as playwright:
        for candidate in saved_candidates(candidate_id):
            result = {'candidate_id': candidate['id'], 'checked_at': now.isoformat()}
            folder = browser_dir(candidate['user_id'], candidate['profile_tag'])
            path = session_path(folder)
            if not path.exists():
                results.append({**result, 'status': 'no_snapshot'})
                continue
            snapshot = sha256(path.read_bytes()).hexdigest()
            result['snapshot_age_hours'] = round((now.timestamp()-path.stat().st_mtime)/3600, 1)
            try:
                state = load_session(folder)
                # Bot API requests use cookies; APIRequestContext does not need DOM storage.
                request = playwright.request.new_context(storage_state={'cookies': state['cookies'], 'origins': []})
                try:
                    checked = verify_profile(request, candidate['account'])
                finally:
                    request.dispose()
            except Exception:
                checked = {'status': 'snapshot_or_connection_error', 'http_status': None}
            results.append({**result, **record_check(BOT_DIR / 'session_checks.sqlite3', candidate['account'],
                                                     snapshot, checked, now.timestamp())})
    return results


def main():
    parser = argparse.ArgumentParser(description='Проверить сессии Getmatch без отправки откликов и новой авторизации')
    parser.add_argument('--candidate', type=int, help='Номер кандидата; по умолчанию все')
    args = parser.parse_args()
    load_dotenv(ROOT / '.env')
    try:
        results = check_all(args.candidate)
    except Exception:
        parser.exit(1, 'Проверка не выполнена: проверь Python, Playwright и локальное хранилище.\n')
    print(json.dumps(results, ensure_ascii=False, indent=2))
    if not results:
        parser.exit(1, 'Нет сохранённых кандидатов для проверки.\n')
    if any(row['status'] != 'valid' for row in results):
        parser.exit(2)


if __name__ == '__main__':
    main()
