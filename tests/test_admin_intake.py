"""Exercise upload-only TXT intake with synthetic administrative registers."""
import pytest
from sqlalchemy import create_engine

from catalog.db import Base
from catalog.ingest.submit import MAX_REGISTER_BYTES, MAX_ROWS, register_approval, submit

HEADER = b'Run ID|Status|Run Date\n'
VALID_ROW = b'SYN-01|Complete|2026-11-15\n'


@pytest.fixture
def intake(tmp_path, monkeypatch):
    monkeypatch.setenv('CATALOG_RUN_REGISTER_COLLECTIONS', '{"registers":"ops"}')
    root = tmp_path / 'incoming'
    root.mkdir()
    db = create_engine('sqlite://')
    Base.metadata.create_all(db)
    yield root, db, tmp_path / 'objects'
    db.dispose()


def test_txt_register_publishes_with_automatic_line_locators(intake):
    root, db, storage = intake
    path = root / 'synthetic.TXT'
    path.write_bytes(b'\xef\xbb\xbfRun ID | Status | Run Date\r\n'
                     b'syn-01 | Complete | 2026-11-15\r\n'
                     b'\r\nSYN-02|Canceled|2026-11-16')
    approval = register_approval(root, path, 'registers', 'ops')
    assert approval['evidence'] == [
        {'locator': 'TXT line 2', 'text': 'Run ID: SYN-01; Status: completed; Run Date: 2026-11-15'},
        {'locator': 'TXT line 4', 'text': 'Run ID: SYN-02; Status: cancelled; Run Date: 2026-11-16'},
    ]
    assert [(f['run_id'], f['kind'], f['value'], f['locator']) for f in approval['run_facts']] == [
        ('SYN-01', 'status', 'completed', 'TXT line 2'),
        ('SYN-01', 'run_date', '2026-11-15', 'TXT line 2'),
        ('SYN-02', 'status', 'cancelled', 'TXT line 4'),
        ('SYN-02', 'run_date', '2026-11-16', 'TXT line 4'),
    ]
    with pytest.raises(ValueError, match='not enabled'):
        list(submit(db, root, 'other', storage=storage))
    result, = submit(db, root, 'registers', storage=storage)
    assert result == {'file': path.name, 'source_id': approval['id'], 'status': 'published'}
    repeated, = submit(db, root, 'registers', storage=storage)
    assert repeated == {**result, 'status': 'unchanged'}


@pytest.mark.parametrize('data', [
    pytest.param(b'Ordinary prose, not a register.\n', id='prose'),
    pytest.param(b'Run ID,Status,Run Date\n' + VALID_ROW, id='wrong-delimiter'),
    pytest.param(b'Run ID|Status|Run Date|Notes\n' + VALID_ROW, id='extra-header'),
    pytest.param(HEADER, id='header-only'),
    pytest.param(HEADER + VALID_ROW + b'SYN-02|planned\n', id='missing-field'),
    pytest.param(HEADER + VALID_ROW + b'SYN-02|planned|2026-11-16|\n', id='extra-field'),
    pytest.param(HEADER + VALID_ROW + b'||\n', id='empty-fields'),
    pytest.param(HEADER + VALID_ROW + b'"SYN-02"|planned|2026-11-16\n', id='quoted-id'),
    pytest.param(HEADER + VALID_ROW + b'SYN-02|unknown|2026-11-16\n', id='invalid-status'),
    pytest.param(HEADER + VALID_ROW + b'SYN-02|planned|2026-02-30\n', id='invalid-date'),
    pytest.param(HEADER + VALID_ROW + b'syn-01|planned|2026-11-16\n', id='duplicate-id'),
    pytest.param(HEADER + VALID_ROW + b'\xff\n', id='invalid-utf8'),
    pytest.param(HEADER + VALID_ROW + b'\n' * MAX_ROWS, id='row-limit'),
    pytest.param(HEADER + VALID_ROW + b' ' * MAX_REGISTER_BYTES, id='byte-limit'),
])
def test_invalid_txt_register_requires_review_without_publication(intake, data):
    root, db, storage = intake
    path = root / 'synthetic.txt'
    path.write_bytes(data)
    result, = submit(db, root, 'registers', storage=storage)
    assert result['file'] == path.name
    assert result['status'] == 'needs_review'
    assert 'source_id' not in result
    assert not storage.exists()
