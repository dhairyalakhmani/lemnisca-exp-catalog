"""Verify that unannotated administrative registers reach search and direct lookup."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from catalog.api import create_app
from catalog.db import Base
from catalog.ingest.submit import submit


def test_folder_submit(tmp_path, monkeypatch):
    monkeypatch.setenv('CATALOG_RUN_REGISTER_COLLECTIONS', '{"registers":"ops"}')
    root = tmp_path / 'incoming'
    root.mkdir()
    (root / 'register.csv').write_text('Run ID,Status,Run Date\nR-17,Complete,2026-11-15\n')
    nested = root / 'week 1' / 'day 2'
    nested.mkdir(parents=True)
    (nested / 'register.csv').write_text('Run ID,Status,Run Date\nR-19,Complete,2026-11-16\n')
    (root / 'invalid.csv').write_text('Run ID,Status,Run Date,Notes\nR-18,Complete,2026-11-15,Private\n')
    (root / 'report.pdf').write_bytes(b'not parsed')
    (root / 'pending.crdownload').touch()
    db = create_engine(f'sqlite:///{tmp_path / "catalog.db"}')
    Base.metadata.create_all(db)
    storage = tmp_path / 'storage'
    with pytest.raises(ValueError, match='not enabled'):
        list(submit(db, root, 'other', storage=storage))
    rows = {row['file']: row for row in submit(db, root, 'registers', storage=storage)}
    assert {name: row['status'] for name, row in rows.items()} == {
        'register.csv': 'published', 'week 1/day 2/register.csv': 'published',
        'invalid.csv': 'needs_review', 'report.pdf': 'needs_review', 'pending.crdownload': 'incomplete',
    }
    assert rows['register.csv']['source_id'] != rows['week 1/day 2/register.csv']['source_id']
    assert len(list(storage.iterdir())) == 2
    assert any(row['status'] == 'unchanged' for row in submit(db, root, 'registers', storage=storage))
    token = 'a' * 32
    with TestClient(create_app(db, {token: ['ops']})) as client:
        headers = {'Authorization': f'Bearer {token}'}
        result = client.get('/api/v1/runs/R-17', headers=headers).json()
        assert result['status']['value'] == 'completed'
        assert result['run_date']['value'] == '2026-11-15'
        assert result['status']['citations'][0]['locator'] == 'CSV record 2'
        assert client.get('/api/v1/runs/R-19', headers=headers).json()['run_date']['value'] == '2026-11-16'
        assert client.get('/api/v1/runs/R-18', headers=headers).status_code == 404


@pytest.mark.parametrize('use_s3', [False, True])
def test_rescan_does_not_revive_withdrawal(tmp_path, monkeypatch, use_s3):
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session

    from catalog.db import Source, SourceWithdrawal, UploadIntent, UploadJob, Version
    from catalog.ingest.publish import withdraw_source

    monkeypatch.setenv('CATALOG_RUN_REGISTER_COLLECTIONS', '{"registers":"ops"}')
    root = tmp_path / 'incoming'
    root.mkdir()
    staging = tmp_path / 'staging'
    staging.mkdir()
    monkeypatch.setenv('CATALOG_STAGING_ROOT', str(staging))
    storage = tmp_path / 'storage'
    db = create_engine(f'sqlite:///{tmp_path / "catalog.db"}')
    Base.metadata.create_all(db)
    register = root / 'register.csv'
    header = 'Run ID,Status,Run Date\n'
    register.write_text(header + 'R-17,Complete,2026-11-15\n')
    options = {'bucket': 'fixture-bucket'} if use_s3 else {'storage': storage}
    first, = submit(db, root, 'registers', **options)
    assert first['status'] == ('queued' if use_s3 else 'published')
    source_id = first['source_id']
    token = 'a' * 32
    headers = {'Authorization': f'Bearer {token}'}
    with TestClient(create_app(db, {token: ['ops']})) as client:
        if not use_s3:
            assert client.get('/api/v1/runs/R-17', headers=headers).status_code == 200
        with Session(db) as session, session.begin():
            assert withdraw_source(session, source_id)
        for status in ('Complete', 'Stopped'):
            register.write_text(header + f'R-17,{status},2026-11-15\n')
            outcome, = submit(db, root, 'registers', **options)
            assert outcome['status'] == 'withdrawn' and outcome['source_id'] == source_id
            assert outcome.get('job_id') is None
            assert client.get('/api/v1/runs/R-17', headers=headers).status_code == 404
            assert client.get('/api/v1/search', params={'q': 'R-17'}, headers=headers).json()['citations'] == []
    with Session(db) as session:
        assert session.get(Source, source_id).active is None
        assert session.get(SourceWithdrawal, source_id) is not None
        assert session.get(UploadIntent, source_id) is None
        assert session.scalar(select(func.count()).select_from(UploadJob)) == int(use_s3)
        assert session.scalar(select(func.count()).select_from(Version)) == int(not use_s3)
    assert len(list(staging.iterdir())) == int(use_s3)
    if not use_s3:
        assert len(list(storage.iterdir())) == 1
        from catalog.ingest.publish import publish
        from catalog.ingest.submit import register_approval

        reviewed = register_approval(root, register, 'registers', 'ops')
        with Session(db) as session, session.begin():
            assert publish(session, root, storage, reviewed) == 'withdrawn'
            assert publish(session, root, storage, reviewed, allow_restore=True) == 'published'
        with Session(db) as session:
            assert session.get(SourceWithdrawal, source_id) is None
            assert session.get(Source, source_id).active is not None


def test_workbook_submit(tmp_path, monkeypatch):
    from datetime import date

    openpyxl = pytest.importorskip('openpyxl')
    monkeypatch.setenv('CATALOG_RUN_REGISTER_COLLECTIONS', '{"registers":"ops"}')
    root = tmp_path / 'incoming'
    root.mkdir()
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = 'Status'
    sheet.append(['Run ID', 'Status', 'Run Date'])
    sheet.append(['R-17', 'Complete', date(2026, 11, 15)])
    book.save(root / 'register.xlsx')
    sheet['B2'] = '=1'
    book.save(root / 'formula.xlsx')
    db = create_engine(f'sqlite:///{tmp_path / "catalog.db"}')
    Base.metadata.create_all(db)
    results = {row['file']: row['status'] for row in submit(db, root, 'registers', storage=tmp_path / 'objects')}
    assert results == {'formula.xlsx': 'needs_review', 'register.xlsx': 'published'}
