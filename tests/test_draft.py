"""Check local draft locators, approval gates, and source checksum binding."""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from catalog.db import Base
from catalog.ingest.draft import draft
from catalog.ingest.publish import publish
from catalog.ingest.uploads import enqueue


def test_draft_review_and_publish(tmp_path):
    from fastapi.testclient import TestClient
    from catalog.api import create_app

    root = tmp_path / 'input'
    root.mkdir()
    original = root / 'log.txt'
    original.write_text('Instrument unavailable.\nInternal scheduling note.', encoding='utf-8')
    entry = draft(root, 'log.txt', 'demo', 'team', 'Equipment log')
    assert entry['evidence'][0] == {'locator': 'line 1', 'text': 'Instrument unavailable.'}
    assert entry['approved'] is False
    db = create_engine(f'sqlite:///{tmp_path / "catalog.db"}')
    Base.metadata.create_all(db)
    token = 'x' * 32
    with TestClient(create_app(db, {token: ['team']})) as client:
        headers = {'Authorization': f'Bearer {token}'}
        with Session(db) as session, session.begin():
            assert publish(session, root, tmp_path / 'private', entry).startswith('skipped')
        assert not client.get('/api/v1/search', params={'q': 'instrument'}, headers=headers).json()['citations']
        entry['evidence'].pop()
        entry['approved'] = True
        with Session(db) as session, session.begin():
            assert publish(session, root, tmp_path / 'private', entry) == 'published'
        citation, = client.get('/api/v1/search', params={'q': 'instrument'}, headers=headers).json()['citations']
        assert citation['locator'] == 'line 1'
        assert not client.get('/api/v1/search', params={'q': 'scheduling'}, headers=headers).json()['citations']
    original.write_text('Revised original.', encoding='utf-8')
    staging = tmp_path / 'staging'
    staging.mkdir()
    with pytest.raises(ValueError, match='source changed'), Session(db) as session, session.begin():
        publish(session, root, tmp_path / 'private', entry)
    with pytest.raises(ValueError, match='source changed'), Session(db) as session, session.begin():
        enqueue(session, root, entry, 'private-test-bucket', staging)
    assert list(staging.iterdir()) == []


def test_workbook_coordinates_and_hidden_sheet(tmp_path):
    openpyxl = pytest.importorskip('openpyxl')
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = 'Equipment'
    sheet['B2'] = 'Status'
    sheet['D2'] = 'Offline'
    hidden = book.create_sheet('Hidden')
    hidden.sheet_state = 'hidden'
    hidden['A1'] = 'not drafted'
    book.save(tmp_path / 'status.xlsx')
    result = draft(tmp_path, 'status.xlsx', 'demo', 'team', 'Status')
    assert result['evidence'] == [{'locator': "'Equipment'!B2:D2", 'text': 'B2: Status; D2: Offline'}]
    assert 'hidden_worksheet_skipped' in result['draft_warnings']


def test_pdf_page_locations_and_empty_page(tmp_path):
    pypdf = pytest.importorskip('pypdf')
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=100, height=100)
    page = writer.add_blank_page(width=100, height=100)
    name = NameObject
    page[name('/Resources')] = DictionaryObject({name('/Font'): DictionaryObject({name('/F1'): DictionaryObject({
        name('/Type'): name('/Font'), name('/Subtype'): name('/Type1'), name('/BaseFont'): name('/Helvetica'),
    })})})
    contents = DecodedStreamObject()
    contents.set_data(b'BT /F1 12 Tf 10 50 Td (Instrument offline) Tj ET')
    page[name('/Contents')] = writer._add_object(contents)
    writer.write(tmp_path / 'status.pdf')
    result = draft(tmp_path, 'status.pdf', 'demo', 'team', 'Status')
    assert result['evidence'] == [{'locator': 'page 2', 'text': 'Instrument offline'}]
    assert 'page_1_has_no_extractable_text' in result['draft_warnings']


def test_csv_counts_logical_records(tmp_path):
    (tmp_path / 'log.csv').write_bytes(b'Status,Note\r\nOffline,"line one\nline two"\r\n')
    result = draft(tmp_path, 'log.csv', 'demo', 'team', 'Log')
    assert result['evidence'][1] == {'locator': 'CSV record 2', 'text': 'Offline | line one\nline two'}
