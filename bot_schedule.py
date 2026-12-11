"""Persistent daily schedule; runs the existing batch launcher, never sends directly."""
import asyncio
from datetime import datetime, time, timedelta, timezone
import logging
import re
import sqlite3

from bot_store import connection
from search_config import load_config


log = logging.getLogger(__name__)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def schedule_zone(schedule: dict):
    return timezone(timedelta(minutes=schedule['utc_offset_minutes']))


def next_run_at(run_time: str, offset: int, now: datetime) -> float:
    if now.tzinfo is None:
        raise ValueError('Timezone-aware datetime required')
    local = now.astimezone(timezone(timedelta(minutes=offset)))
    target = datetime.combine(local.date(), time.fromisoformat(run_time), tzinfo=local.tzinfo)
    if target <= local:
        target += timedelta(days=1)
    return target.timestamp()


def schedule_settings(user_id: int) -> dict | None:
    with connection() as db:
        db.row_factory = sqlite3.Row
        row = db.execute('SELECT * FROM daily_schedules WHERE user_id=?', (user_id,)).fetchone()
    return dict(row) if row else None


def configure_schedule(user_id: int, run_time: str | None, *, now: datetime | None = None) -> dict | None:
    now = now or utc_now()
    if run_time is None:
        with connection() as db:
            db.execute('UPDATE daily_schedules SET enabled=0, next_run_at=NULL WHERE user_id=?', (user_id,))
    else:
        if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', run_time):
            raise ValueError('Укажи время в формате ЧЧ:ММ, например 09:30.')
        options = load_config()['schedule']
        offset = options['utc_offset_minutes']
        due = next_run_at(run_time, offset, now)
        with connection() as db:
            local_day = now.astimezone(timezone(timedelta(minutes=offset))).date().isoformat()
            if db.execute('SELECT 1 FROM scheduled_runs WHERE user_id=? AND run_date=?',
                          (user_id, local_day)).fetchone():
                target = datetime.fromtimestamp(due, timezone(timedelta(minutes=offset)))
                if target.date().isoformat() == local_day:
                    due = (target + timedelta(days=1)).timestamp()
            db.execute('INSERT OR REPLACE INTO daily_schedules VALUES (?, ?, 1, ?, ?, ?)',
                       (user_id, run_time, offset, options['timezone_label'], due))
    return schedule_settings(user_id)


def due_schedules(now: datetime) -> list[dict]:
    with connection() as db:
        db.row_factory = sqlite3.Row
        rows = db.execute('SELECT * FROM daily_schedules WHERE enabled=1 AND next_run_at<=?',
                          (now.timestamp(),)).fetchall()
    return [dict(row) for row in rows]


def advance_schedule(schedule: dict, now: datetime, *, claim=False) -> bool:
    """CAS plus unique local day prevents a second scheduled launch after restart."""
    with connection() as db:
        db.execute('BEGIN IMMEDIATE')
        changed = db.execute('UPDATE daily_schedules SET next_run_at=? '
                             'WHERE user_id=? AND enabled=1 AND next_run_at=? AND next_run_at<=?',
                             (next_run_at(schedule['run_time'], schedule['utc_offset_minutes'], now),
                              schedule['user_id'], schedule['next_run_at'], now.timestamp())).rowcount
        if not changed or not claim:
            return False
        date = now.astimezone(schedule_zone(schedule)).date().isoformat()
        return bool(db.execute('INSERT OR IGNORE INTO scheduled_runs VALUES (?, ?, ?)',
                               (schedule['user_id'], date, now.timestamp())).rowcount)


class DailyScheduler:
    def __init__(self):
        self.launch = None
        self.poll_seconds = load_config()['schedule']['poll_seconds']

    async def tick(self, bot, dispatcher, *, now: datetime | None = None):
        now = now or utc_now()
        grace = load_config()['schedule']['catch_up_minutes'] * 60
        for schedule in due_schedules(now):
            try:
                due = datetime.fromtimestamp(schedule['next_run_at'], schedule_zone(schedule))
                local = now.astimezone(schedule_zone(schedule))
                if due.date() != local.date() or now.timestamp() - schedule['next_run_at'] > grace:
                    advance_schedule(schedule, now)
                    continue
                if self.launch is not None:
                    await self.launch(bot, dispatcher, schedule, now)
            except Exception:
                # One unavailable chat/account must not starve other owners' schedules.
                # Omit exception text: HTTP and Telegram payloads can contain secrets.
                log.error('Не удалось запустить одно расписание; остальные будут проверены.')

    async def run(self, bot, dispatcher):
        while True:
            try:
                await self.tick(bot, dispatcher)
            except Exception:
                # No exception text: browser/Telegram errors may include private payloads.
                log.error('Не удалось проверить расписание; проверка будет повторена.')
            await asyncio.sleep(self.poll_seconds)
