"""Exercise the operator intake queue with synthetic files and local SQLite."""
import json

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from catalog.db import Base, Evidence, Source, UploadJob
from catalog.ingest.exceptions import list_exceptions, set_exception_status
from catalog.ingest.submit import submit


@pytest.fixture
def intake(tmp_path, monkeypatch):
    monkeypatch.setenv('CATALOG_RUN_REGISTER_COLLECTIONS', '{"registers":"ops","other":"ops"}')
    root = tmp_path / 'inbox'
    root.mkdir()
    db = create_engine(f'sqlite:///{tmp_path / "queue.db"}')
    Base.metadata.create_all(db)
    return db, root, tmp_path / 'objects'


def test_submit_persists_only_exception_metadata(intake):
    db, root, storage = intake
    (root / 'nested').mkdir()
    (root / 'nested' / 'bad.csv').write_text('Private-only synthetic text', encoding='utf-8')
    (root / 'unsupported.html').write_text('Never publish this', encoding='utf-8')
    (root / 'loading.crdownload').touch()
    outcomes = {row['file']: row for row in submit(db, root, 'registers', storage=storage)}
    assert outcomes['loading.crdownload'] == {'file': 'loading.crdownload', 'status': 'incomplete'}
    reopened = create_engine(str(db.url))
    try:
        pending = {row['path']: row for row in list_exceptions(reopened)}
    finally:
        reopened.dispose()
    assert pending == {
        path: {'id': outcomes[path]['exception_id'], 'path': path, 'status': 'open',
               'collection': 'registers', 'reason': reason}
        for path, reason in [('nested/bad.csv', 'register_requires_review'),
                             ('unsupported.html', 'unsupported_register_format')]
    }
    assert 'Private-only' not in json.dumps(outcomes)
    assert not storage.exists()
    with Session(db) as session:
        assert session.scalar(select(func.count()).select_from(Source)) == 0
        assert session.scalar(select(func.count()).select_from(Evidence)) == 0


def test_dismiss_reopen_and_retry_follow_normal_intake(intake):
    db, root, storage = intake
    path = root / 'register.csv'
    path.write_text('Malformed', encoding='utf-8')

    def retry():
        return next(submit(db, root, 'registers', storage=storage))

    key = retry()['exception_id']
    assert retry()['exception_id'] == key
    assert set_exception_status(db, key, 'dismissed')['status'] == 'dismissed'
    assert retry()['exception_id'] == key
    assert list_exceptions(db) == []
    assert set_exception_status(db, key, 'open')['status'] == 'open'
    assert retry()['status'] == 'needs_review'
    with pytest.raises(ValueError, match='only dismiss or reopen'):
        set_exception_status(db, key, 'resolved')
    assert not storage.exists()

    path.write_text('Run ID,Status,Run Date\nR-17,Complete,2026-11-15\n', encoding='utf-8')
    assert retry()['status'] == 'published'
    assert list_exceptions(db) == []
    assert [row['id'] for row in list_exceptions(db, status='resolved')] == [key]
    with pytest.raises(ValueError, match='already resolved'):
        set_exception_status(db, key, 'open')
    path.write_text('Malformed again', encoding='utf-8')
    assert retry()['exception_id'] == key
    assert [row['id'] for row in list_exceptions(db)] == [key]


def test_successful_local_staging_resolves_without_s3_or_publication(intake, monkeypatch):
    db, root, storage = intake
    stage = root.with_name('staging')
    stage.mkdir()
    monkeypatch.setenv('CATALOG_STAGING_ROOT', str(stage))
    path = root / 'register.csv'
    path.touch()
    failure, = submit(db, root, 'registers', bucket='synthetic-bucket')
    path.write_text('Run ID,Status,Run Date\nR-17,Complete,2026-11-15\n', encoding='utf-8')
    retry, = submit(db, root, 'registers', bucket='synthetic-bucket')
    assert retry['status'] == 'queued'
    assert [row['id'] for row in list_exceptions(db, status='resolved')] == [failure['exception_id']]
    assert not storage.exists()
    with Session(db) as session:
        assert session.get(UploadJob, retry['job_id']).state == 'queued'
        assert session.scalar(select(func.count()).select_from(Evidence)) == 0


def test_listing_is_bounded_and_filterable(intake):
    db, root, storage = intake
    for name in ('one.html', 'two.html', 'three.html'):
        (root / name).touch()
    list(submit(db, root, 'registers', storage=storage))
    list(submit(db, root, 'other', storage=storage))
    first, = list_exceptions(db, collection='registers', limit=1)
    second = list_exceptions(db, collection='registers', limit=2, after=first['id'])
    assert [first, *second] == list_exceptions(db, collection='registers')
    assert len(second) == 2
    assert len(list_exceptions(db, status='all')) == 6
    for kwargs in ({'limit': 0}, {'limit': 201}, {'status': 'unknown'}, {'after': 'invalid'}):
        with pytest.raises(ValueError):
            list_exceptions(db, **kwargs)


def test_handoff_failure_records_safe_code(intake):
    db, root, storage = intake
    (root / 'register.csv').write_text('Run ID,Status,Run Date\nR-17,Complete,2026-11-15\n', encoding='utf-8')
    storage.touch()  # A file cannot be used as a directory.
    outcome, = submit(db, root, 'registers', storage=storage)
    assert outcome['status'] == 'failed'
    assert outcome['reason'] == 'handoff_failed'
    entry, = list_exceptions(db)
    assert entry['id'] == outcome['exception_id']
    assert str(storage) not in json.dumps(entry)
    with Session(db) as session:
        assert session.scalar(select(func.count()).select_from(Source)) == 0
