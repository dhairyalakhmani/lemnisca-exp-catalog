"""Build internal approvals for explicitly enabled administrative run-register collections."""
import csv
from datetime import date, datetime
import io
import json
import os
from pathlib import Path
import re
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from sqlalchemy.orm import Session

from catalog.ingest.inventory import scan_tree
from catalog.ingest.publish import KEY, digest, publish, read_bounded
from catalog.ingest.register_documents import docx_register, pdf_register
from catalog.runs import RUN_ID, STATUSES

MAX_REGISTER_BYTES = 4 * 1024 * 1024
MAX_ROWS = 500
HEADER = ('run id', 'status', 'run date')


def collection_scope(name):
    collections = json.loads(os.environ.get('CATALOG_RUN_REGISTER_COLLECTIONS', '{}'))
    scope = collections.get(name) if isinstance(collections, dict) else None
    if not isinstance(scope, str) or not KEY.fullmatch(scope):
        raise ValueError('collection is not enabled for automatic run-register publication')
    return scope


def spreadsheet(data):
    from openpyxl import load_workbook

    with ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > 500 or sum(item.file_size for item in entries) > 16 * 1024 * 1024:
            raise ValueError('workbook exceeds parser limits')
    book = load_workbook(io.BytesIO(data), read_only=True, data_only=False, keep_links=False)
    try:
        if len(book.sheetnames) != 1 or len(book.worksheets) != 1 or book.worksheets[0].sheet_state != 'visible':
            raise ValueError('expected one visible worksheet')
        sheet = book.worksheets[0]
        sheet.reset_dimensions()  # Do not trust a declared used range to hide extra cells.
        for index, cells in enumerate(sheet.iter_rows(), 1):
            if len(cells) > 3 and any(cell.value is not None for cell in cells[3:]):
                raise ValueError('unexpected columns')
            if any(cell.data_type == 'f' for cell in cells[:3]):
                raise ValueError('formula cells require review')
            name = sheet.title.replace("'", "''")
            yield f"'{name}'!A{index}:C{index}", tuple(cell.value for cell in cells[:3])
    finally:
        book.close()


REGISTER_ADAPTERS = {'.xlsx': spreadsheet, '.pdf': pdf_register, '.docx': docx_register}
REGISTER_TYPES = {'.csv', *REGISTER_ADAPTERS}


def register_approval(root, path, collection, scope):
    """Expose only a closed set of normalized administrative fields, never arbitrary text."""
    suffix = path.suffix.lower()
    data = read_bounded(path, MAX_REGISTER_BYTES)
    if suffix == '.csv':
        rows = ((f'CSV record {n}', row) for n, row in enumerate(
            csv.reader(io.StringIO(data.decode('utf-8-sig'), newline=''), strict=True), 1))
    else:
        rows = REGISTER_ADAPTERS[suffix](data)
    evidence, facts, seen = [], [], set()
    try:
        _, header = next(rows, ('', ()))
        if tuple(str(cell).strip().lower() for cell in header) != HEADER:
            raise ValueError('unrecognized register headers')
        for index, (locator, cells) in enumerate(rows, 1):
            if index > MAX_ROWS:
                raise ValueError('register row limit exceeded')
            if not any(cell not in ('', None) for cell in cells):
                continue
            if len(cells) != 3:
                raise ValueError('incomplete register row')
            run, status, when = cells
            if not isinstance(run, str) or not re.fullmatch(RUN_ID, run.strip()):
                raise ValueError('invalid run ID')
            run = run.strip().upper()
            normalized = str(status).strip().lower().replace(' ', '_')
            normalized = {'complete': 'completed', 'canceled': 'cancelled'}.get(normalized, normalized)
            if normalized not in STATUSES or run in seen:
                raise ValueError('invalid status or duplicate run ID')
            if isinstance(when, datetime):
                if when.time() != datetime.min.time():
                    raise ValueError('expected a date without a time')
                when = when.date()
            if isinstance(when, date):
                when = when.isoformat()
            if not isinstance(when, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', when):
                raise ValueError('expected ISO run date')
            date.fromisoformat(when)
            seen.add(run)
            evidence.append({'locator': locator, 'text': f'Run ID: {run}; Status: {normalized}; Run Date: {when}'})
            facts.extend({'run_id': run, 'kind': kind, 'value': value, 'locator': locator}
                         for kind, value in (('status', normalized), ('run_date', when)))
    finally:
        rows.close()
    if not evidence:
        raise ValueError('no publishable rows')
    relative = path.relative_to(root).as_posix()
    identity = digest(json.dumps([collection, relative], ensure_ascii=False).encode())
    return {'id': f'auto-{identity}', 'scope': scope, 'title': 'Administrative run register',
            'file': relative, 'approved': True, 'source_sha256': digest(data),
            'evidence': evidence, 'run_facts': facts}


def submit(db, root, collection, *, storage=None, bucket=None):
    """Report nested intake outcomes without changing eligibility for publication."""
    scope = collection_scope(collection)
    for item in scan_tree(root):
        row = {'file': item['path']}
        if item['status'] != 'regular':
            status = 'skipped_nonregular' if item['status'] == 'skipped' else item['status']
            yield {**row, 'status': status, 'reason': item['reason']}
            continue
        path = root / item['path']
        try:
            if path.suffix.lower() == '.crdownload':
                yield {**row, 'status': 'incomplete'}
                continue
            if path.suffix.lower() not in REGISTER_TYPES:
                yield {**row, 'status': 'needs_review', 'reason': 'unsupported_register_format'}
                continue
            approval = register_approval(root, path, collection, scope)
        except (ValueError, OSError, ImportError, BadZipFile, csv.Error, KeyError, ParseError) as error:
            yield {**row, 'status': 'needs_review', 'reason': type(error).__name__}
            continue
        try:
            with Session(db) as session, session.begin():
                if bucket:
                    from catalog.ingest.uploads import enqueue
                    outcome = enqueue(session, root, approval, bucket)
                else:
                    outcome = publish(session, root, storage, approval)
            yield {**row, 'source_id': approval['id'], 'status': outcome}
        except (OSError, ValueError) as error:
            yield {**row, 'status': 'failed', 'reason': type(error).__name__}
