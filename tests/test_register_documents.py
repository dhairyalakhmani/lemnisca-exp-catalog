"""Exercise upload-only PDF and DOCX intake with synthetic administrative records."""
from xml.etree.ElementTree import Element, SubElement, tostring
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from catalog.api import create_app
from catalog.db import Base
from catalog.ingest.register_documents import W
from catalog.ingest.submit import submit


def make_pdf(path, lines, *, blank_pages=0):
    pypdf = pytest.importorskip('pypdf')
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject as Name

    writer = pypdf.PdfWriter()
    for _ in range(blank_pages):
        writer.add_blank_page(width=400, height=200)
    page = writer.add_blank_page(width=400, height=200)
    page[Name('/Resources')] = DictionaryObject({Name('/Font'): DictionaryObject({Name('/F1'): DictionaryObject({
        Name('/Type'): Name('/Font'), Name('/Subtype'): Name('/Type1'), Name('/BaseFont'): Name('/Helvetica'),
    })})})
    content = DecodedStreamObject()
    commands = ' '.join(f'({line}) Tj T*' for line in lines)
    content.set_data(f'BT /F1 12 Tf 14 TL 10 180 Td {commands} ET'.encode('ascii'))
    page.replace_contents(content)
    writer.write(path)


def test_upload_only_document_content_reaches_chat(tmp_path, monkeypatch):
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from catalog.db import Version

    monkeypatch.setenv('CATALOG_NON_SENSITIVE_DOCUMENT_COLLECTIONS', '{"documents":"ops"}')
    monkeypatch.setenv('CATALOG_ENABLE_HOSTED_ANSWERS', '0')
    root = tmp_path / 'input'
    root.mkdir()
    make_pdf(root / 'maintenance.pdf', ['The freight elevator inspection is on Tuesday.'], blank_pages=9)
    make_docx(root / 'schedule.docx')
    workbook = pytest.importorskip('openpyxl').Workbook()
    workbook.active.append(['Generator replacement is on Thursday.'])
    workbook.save(root / 'schedule.xlsx')
    db = create_engine(f'sqlite:///{tmp_path / "catalog.db"}')
    Base.metadata.create_all(db)
    outcomes = {row['file']: row for row in submit(db, root, 'documents', storage=tmp_path / 'objects')}
    assert all(row['status'] == 'published' for row in outcomes.values())
    assert 'page_1_has_no_extractable_text' in outcomes['maintenance.pdf']['extraction_warnings']
    with Session(db) as session:
        assert all(v.attributes['coverage'] == 'automatically_extracted_text' for v in session.scalars(select(Version)))
    token, other = 'a' * 32, 'b' * 32
    with TestClient(create_app(db, {token: ['ops'], other: ['other']})) as client:
        for file, term, locator, expected in [
            ('maintenance.pdf', 'elevator', 'page 10', 'Tuesday'),
            ('schedule.xlsx', 'generator', "'Sheet'!A1:A1", 'Thursday'),
            ('schedule.docx', '2026-11-16', 'DOCX table 1, row 2', 'Complete'),
        ]:
            payload = {'question': term, 'source_id': outcomes[file]['source_id']}
            result = client.post('/api/v1/chat', json=payload, headers={'Authorization': f'Bearer {token}'})
            citation, = result.json()['citations']
            assert citation['locator'] == locator and expected in citation['excerpt']
            denied = {'Authorization': f'Bearer {other}'}
            assert client.post('/api/v1/chat', json=payload, headers=denied).json()['citations'] == []
            assert client.get('/api/v1/evidence/' + citation['id'], headers=denied).status_code == 404


def test_pdf_heading_draft_cli_keeps_only_exact_allowlisted_lines(tmp_path, monkeypatch):
    from hashlib import sha256
    import json
    import sys

    from catalog.ingest.publish import main

    original = tmp_path / 'report.pdf'
    make_pdf(original, ['Revision History', 'Copyright notice and internal notes', 'Other text'])
    output = tmp_path / 'draft.json'
    monkeypatch.delenv('CATALOG_DATABASE_URL', raising=False)
    monkeypatch.setattr(sys, 'argv', ['catalog-import', 'draft-pdf-headings', str(original), '--output', str(output)])
    assert main() == 0
    result = json.loads(output.read_text())
    assert result == {
        'approved_non_sensitive': False, 'source_sha256': sha256(original.read_bytes()).hexdigest(),
        'coverage': 'administrative_headings_only', 'pages_checked': 1,
        'pages_without_extractable_text': [],
        'evidence': [{'locator': 'page 1, extracted text line 1', 'text': 'Revision History'}],
    }
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert json.loads(output.read_text()) == result


def make_docx(path, *, extra_text=False):
    pytest.importorskip('defusedxml')
    document = Element(W + 'document')
    body = SubElement(document, W + 'body')
    table = SubElement(body, W + 'tbl')
    for values in [('Run ID', 'Status', 'Run Date'), ('R-18', 'Complete', '2026-11-16')]:
        row = SubElement(table, W + 'tr')
        for value in values:
            cell = SubElement(row, W + 'tc')
            SubElement(SubElement(SubElement(cell, W + 'p'), W + 'r'), W + 't').text = value
    if extra_text:
        SubElement(SubElement(SubElement(body, W + 'p'), W + 'r'), W + 't').text = 'Unrelated note'
    with ZipFile(path, 'w') as archive:
        archive.writestr('word/document.xml', tostring(document))


def test_document_batch_publishes_only_supported_layouts(tmp_path, monkeypatch):
    monkeypatch.setenv('CATALOG_RUN_REGISTER_COLLECTIONS', '{"registers":"ops"}')
    root = tmp_path / 'incoming'
    root.mkdir()
    header = 'Run ID | Status | Run Date'
    make_pdf(root / 'register.pdf', [header, 'R-17 | Complete | 2026-11-15'])
    make_pdf(root / 'notes.pdf', [header, 'R-19 | Complete | 2026-11-15', 'Unrelated note'])
    make_pdf(root / 'blank.pdf', [])
    (root / 'broken.pdf').write_bytes(b'not a PDF')
    make_docx(root / 'register.docx')
    make_docx(root / 'notes.docx', extra_text=True)
    db = create_engine(f'sqlite:///{tmp_path / "catalog.db"}')
    Base.metadata.create_all(db)
    report = {row['file']: row['status'] for row in submit(db, root, 'registers', storage=tmp_path / 'private')}
    assert report == {'blank.pdf': 'needs_review', 'broken.pdf': 'needs_review', 'notes.docx': 'needs_review',
                      'notes.pdf': 'needs_review', 'register.docx': 'published', 'register.pdf': 'published'}
    token = 'a' * 32
    with TestClient(create_app(db, {token: ['ops']})) as client:
        headers = {'Authorization': f'Bearer {token}'}
        for run, locator in [('R-17', 'page 1, extracted text line 2'), ('R-18', 'DOCX table 1, row 2')]:
            result = client.get(f'/api/v1/runs/{run}', headers=headers).json()
            assert result['status']['value'] == 'completed'
            assert result['status']['citations'][0]['locator'] == locator
        assert client.get('/api/v1/runs/R-19', headers=headers).status_code == 404
