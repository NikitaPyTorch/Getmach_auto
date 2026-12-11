"""Local category rules. No undocumented Getmatch filter parameters are assumed."""
import json
from html import unescape
from pathlib import Path
import re

from main import GetmatchError


CONFIG_PATH = Path(__file__).with_name('config.json')
CATEGORIES = {'python', 'go', 'devops', 'dotnet', 'aqa_java'}
LEVELS = {'junior', 'middle', 'senior'}


def load_config(path: Path | None = None) -> dict:
    try:
        config = json.loads((path or CONFIG_PATH).read_text(encoding='utf-8-sig'))
        if (not isinstance(config, dict) or not isinstance(config['categories'], dict)
                or not isinstance(config['levels'], dict)):
            raise ValueError
        if set(config['categories']) != CATEGORIES or set(config['levels']) != LEVELS:
            raise ValueError
        for rules in config['categories'].values():
            if not isinstance(rules['label'], str) or not rules['label']:
                raise ValueError
            for key in ('technology', 'role', 'exclude_title'):
                validate_patterns(rules[key], allow_empty=key != 'role')
            if 'description_technology' in rules:
                validate_patterns(rules['description_technology'])
        for patterns in config['levels'].values():
            validate_patterns(patterns)
        if type(config['include_ungraded']) is not bool:
            raise ValueError
        if type(config['batch_concurrency']) is not int or not 1 <= config['batch_concurrency'] <= 4:
            raise ValueError
        schedule = config['schedule']
        for key, low, high in (('utc_offset_minutes', -720, 840),
                               ('poll_seconds', 5, 60), ('catch_up_minutes', 1, 240)):
            if type(schedule[key]) is not int or not low <= schedule[key] <= high:
                raise ValueError
        if not isinstance(schedule['timezone_label'], str) or not schedule['timezone_label']:
            raise ValueError
        return config
    except (OSError, ValueError, KeyError, TypeError, re.error) as error:
        raise GetmatchError('Ошибка config.json: проверь категории, уровни, регулярные выражения и расписание.') from error


def validate_patterns(patterns, *, allow_empty=False):
    if not isinstance(patterns, list) or (not patterns and not allow_empty):
        raise ValueError
    for pattern in patterns:
        if not isinstance(pattern, str) or not pattern or re.compile(pattern).search(''):
            raise ValueError


def matches(patterns: list[str], text: str) -> bool:
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)


def category_matches(offer: dict, category: str, config: dict) -> bool:
    rules = config['categories'][category]
    title = str(offer.get('position') or '')
    if matches(rules['exclude_title'], title) or not matches(rules['role'], title):
        return False
    if not rules['technology']:
        return True
    tags = [str(skill.get('name', '')) for skill in (offer.get('skills_objects') or [])
            if isinstance(skill, dict)]
    description = str(offer.get('description_html') or offer.get('offer_description') or '')
    description = unescape(re.sub(r'<[^>]+>', ' ', description))
    return (matches(rules['technology'], ' '.join([title, *tags])) or
            matches(rules.get('description_technology', rules['technology']), description))


def level_matches(offer: dict, level: str, config: dict) -> tuple[bool, bool]:
    """Return (accepted, ungraded). Grade is inferred only from the vacancy title."""
    title = str(offer.get('position') or '')
    grades = {key for key, patterns in config['levels'].items() if matches(patterns, title)}
    if not grades:
        return config['include_ungraded'], True
    return level in grades, False
