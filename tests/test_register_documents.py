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


def make_pdf(path, lines):
    pypdf = pytest.importorskip('pypdf')
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject as Name

    writer = pypdf.PdfWriter()
    page = writer.add_blank_page(width=400, height=200)
    page[Name('/Resources')] = DictionaryObject({Name('/Font'): DictionaryObject({Name('/F1'): DictionaryObject({
        Name('/Type'): Name('/Font'), Name('/Subtype'): Name('/Type1'), Name('/BaseFont'): Name('/Helvetica'),
    })})})
    content = DecodedStreamObject()
    commands = ' '.join(f'({line}) Tj T*' for line in lines)
    content.set_data(f'BT /F1 12 Tf 14 TL 10 180 Td {commands} ET'.encode('ascii'))
    page.replace_contents(content)
    writer.write(path)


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
