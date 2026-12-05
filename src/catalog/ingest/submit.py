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

from catalog.ingest.exceptions import record_exception, resolve_exception, validate_collection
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


def text_register(data):
    """Read UTF-8 Run ID|Status|Run Date registers, without quoting or continuations."""
    for number, line in enumerate(io.StringIO(data.decode('utf-8-sig'), newline=None), 1):
        line = line.strip(' \t\n')
        if not line:
            yield f'TXT line {number}', ()  # Preserve line numbers and count toward the row limit.
            continue
        cells = tuple(cell.strip(' \t') for cell in line.split('|'))
        if not any(cells):
            raise ValueError('empty pipe-delimited row')
        yield f'TXT line {number}', cells


REGISTER_ADAPTERS = {'.xlsx': spreadsheet, '.pdf': pdf_register, '.docx': docx_register, '.txt': text_register}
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


def _exception_outcome(db, collection, relative, status, reason):
    with Session(db) as session, session.begin():
        key = record_exception(session, collection, relative, reason)
    return {'file': relative, 'status': status, 'reason': reason, 'exception_id': key}


def submit(db, root, collection, *, storage=None, bucket=None):
    """Index eligible documents or strict registers according to the collection policy."""
    from catalog.ingest.draft import ADAPTERS, draft

    validate_collection(collection)
    documents = json.loads(os.environ.get('CATALOG_NON_SENSITIVE_DOCUMENT_COLLECTIONS', '{}'))
    if not isinstance(documents, dict):
        raise ValueError('document collections must map collection names to scopes')
    document_mode = collection in documents
    scope = documents[collection] if document_mode else collection_scope(collection)
    if not isinstance(scope, str) or not KEY.fullmatch(scope):
        raise ValueError('invalid document collection scope')
    for item in scan_tree(root):
        relative = item['path']
        if item['status'] != 'regular':
            skipped = item['status'] == 'skipped'
            yield _exception_outcome(db, collection, relative,
                                     'skipped_nonregular' if skipped else 'failed',
                                     item['reason'] if skipped else 'scan_failed')
            continue
        path = root / relative
        if path.suffix.lower() == '.crdownload':
            yield {'file': relative, 'status': 'incomplete'}
            continue
        if path.suffix.lower() not in (ADAPTERS if document_mode else REGISTER_TYPES):
            yield _exception_outcome(db, collection, relative, 'needs_review', 'unsupported_register_format')
            continue
        try:
            if document_mode:
                identity = digest(json.dumps([collection, relative], ensure_ascii=False).encode())
                approval = draft(root, relative, f'auto-{identity}', scope, path.name[:300], max_excerpts=1000)
                if not approval['evidence']:
                    raise ValueError('document has no extractable evidence')
                coverage = approval.pop('draft_warnings')
                approval['extraction_warnings'] = coverage
                approval['approved'] = True
            else:
                approval = register_approval(root, path, collection, scope)
                coverage = []
        except (ValueError, OSError, ImportError, BadZipFile, csv.Error, KeyError, ParseError):
            yield _exception_outcome(db, collection, relative, 'needs_review', 'register_requires_review')
            continue
        try:
            with Session(db) as session, session.begin():
                if bucket:
                    from catalog.ingest.uploads import enqueue
                    queued = enqueue(session, root, approval, bucket)
                    outcome = {'status': queued.status, 'job_id': queued.job_id}
                    accepted = queued.job_id is not None
                else:
                    outcome = {'status': publish(session, root, storage, approval)}
                    accepted = outcome['status'] in ('published', 'unchanged')
                if accepted:
                    resolve_exception(session, collection, relative)
        except (OSError, ValueError):
            yield _exception_outcome(db, collection, relative, 'failed', 'handoff_failed')
            continue
        if not accepted and outcome['status'] != 'withdrawn':
            yield _exception_outcome(db, collection, relative, 'failed', 'handoff_failed')
        else:
            yield {'file': relative, 'source_id': approval['id'], **outcome,
                   **({'extraction_warnings': coverage} if document_mode else {})}
