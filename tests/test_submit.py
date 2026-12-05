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
