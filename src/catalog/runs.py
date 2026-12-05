"""Validate reviewed run facts and recognize explicit, single-run lookup questions."""
from datetime import date
import re

RUN_ID = r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}'
STATUSES = frozenset({'planned', 'in_progress', 'completed', 'stopped', 'failed', 'cancelled'})
PATTERNS = (
    ('status', rf'(?:what (?:is|was) the )?(?:run )?status (?:of|for) (?:run )?(?P<id>{RUN_ID})'),
    ('run_date', rf'(?:what (?:is|was) the )?(?:run )?date (?:of|for) (?:run )?(?P<id>{RUN_ID})'),
    ('run_date', rf'when did (?:run )?(?P<id>{RUN_ID}) (?:run|take place)'),
    ('run_date', rf'when was (?:run )?(?P<id>{RUN_ID}) (?:run|conducted)'),
)


def lookup_intent(question):
    for kind, pattern in PATTERNS:
        if match := re.fullmatch(pattern, question.strip().removesuffix('?').strip(), re.I | re.ASCII):
            return match['id'].upper(), kind
    return None


def validate_facts(items, locators):
    if not isinstance(items, list) or len(items) > 1000:
        raise ValueError('run_facts must be a list of at most 1000 facts')
    facts, seen = [], set()
    for item in items:
        if not isinstance(item, dict) or set(item) != {'run_id', 'kind', 'value', 'locator'}:
            raise ValueError('expected run_id, kind, value, and locator for each run fact')
        run_id, kind, value, locator = (item[key] for key in ('run_id', 'kind', 'value', 'locator'))
        if not all(isinstance(field, str) for field in (run_id, kind, value, locator)):
            raise ValueError('run fact fields must be strings')
        if not re.fullmatch(RUN_ID, run_id) or locator not in locators:
            raise ValueError('run fact needs a valid run ID and an approved evidence locator')
        run_id = run_id.upper()
        if kind == 'status' and value in STATUSES:
            pass
        elif kind == 'run_date' and re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
            date.fromisoformat(value)
        else:
            raise ValueError('invalid run status or run date (use YYYY-MM-DD)')
        key = (run_id, kind, locator)
        if key in seen:
            raise ValueError('duplicate run fact for this locator')
        seen.add(key)
        facts.append(dict(run_id=run_id, kind=kind, value=value, locator=locator))
    return facts
