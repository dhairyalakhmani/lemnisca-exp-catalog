"""Draft local evidence from operator-selected, non-sensitive files; never publish it."""
import csv
import io
from pathlib import Path
from zipfile import ZipFile

from catalog.ingest.publish import KEY, digest, read_bounded, resolve_original

MAX_INPUT = 20 * 1024 * 1024
MAX_EXCERPTS = 200
MAX_TEXT = 900  # Keep locators precise and excerpts within the current API preview.
MAX_SCAN = 10_000


def plain(data):
    for line, value in enumerate(data.decode('utf-8-sig').splitlines(), 1):
        if line > MAX_SCAN:
            yield None, 'line_limit_reached'
            break
        if value.strip():
            yield f'line {line}', value


def pdf(data):
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    yield None, 'pdf_text_only_no_ocr_or_visual_extraction'
    try:
        yield from pdf_pages(PdfReader(io.BytesIO(data), strict=True))
    except (PyPdfError, TypeError, IndexError, RecursionError, NotImplementedError) as error:
        raise ValueError('PDF requires review') from error


def pdf_pages(reader):
    if reader.is_encrypted:
        raise ValueError('encrypted PDFs are not supported')
    for page_no, page in enumerate(reader.pages, 1):
        if page_no > 200:
            yield None, 'page_limit_reached'
            break
        text = page.extract_text() or ''
        if not text.strip():
            yield None, f'page_{page_no}_has_no_extractable_text'
        else:
            yield f'page {page_no}', text


def workbook(data):
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter

    # A workbook is itself a ZIP; bound the declared expansion before parsing.
    with ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > 5000 or sum(item.file_size for item in entries) > 64 * 1024 * 1024:
            raise ValueError('workbook expansion limit exceeded')
    yield None, 'workbook_visible_cells_only_no_charts_images_or_formula_evaluation'
    book = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
    try:
        for sheet in book.worksheets:
            if sheet.sheet_state != 'visible':
                yield None, 'hidden_worksheet_skipped'
                continue
            if ((sheet.max_row or 0) > 1000 or (sheet.max_column or 0) > 40
                    or sheet.max_row is None or sheet.max_column is None):
                yield None, 'worksheet_scan_bounded_to_1000_rows_and_40_columns'
            for index, row in enumerate(sheet.iter_rows(max_row=min(sheet.max_row or 1000, 1000),
                                                         max_col=min(sheet.max_column or 40, 40),
                                                         values_only=True), 1):
                cells = [(get_column_letter(col), str(value)) for col, value in enumerate(row, 1) if value is not None]
                if cells:
                    name = sheet.title.replace("'", "''")
                    yield f"'{name}'!{cells[0][0]}{index}:{cells[-1][0]}{index}", '; '.join(f'{col}{index}: {text}' for col, text in cells)
    finally:
        book.close()


def tabular(data):
    reader = csv.reader(io.StringIO(data.decode('utf-8-sig'), newline=''))
    for index, row in enumerate(reader, 1):
        if index > MAX_SCAN:
            yield None, 'row_limit_reached'
            break
        if any(value.strip() for value in row):
            yield f'CSV record {index}', ' | '.join(row)


def document(data):
    from defusedxml import ElementTree
    from defusedxml.common import DefusedXmlException
    from catalog.ingest.register_documents import W

    with ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if (len(entries) > 5000 or sum(e.file_size for e in entries) > 64 * 1024 * 1024
                or len({e.filename for e in entries}) != len(entries)):
            raise ValueError('invalid DOCX container or parser limit exceeded')
        with archive.open('word/document.xml') as stream:
            xml = stream.read(4 * 1024 * 1024 + 1)
    if len(xml) > 4 * 1024 * 1024:
        raise ValueError('DOCX body exceeds parser limit')
    try:
        root = ElementTree.fromstring(xml, forbid_dtd=True)
    except DefusedXmlException as error:
        raise ValueError('unsafe DOCX XML') from error
    body = root.find(W + 'body')
    if root.tag != W + 'document' or body is None:
        raise ValueError('missing DOCX body')
    yield None, 'docx_body_only_no_images_headers_or_footnotes'
    table = paragraph = 0
    for block in body:
        if block.tag == W + 'p':
            paragraph += 1
            yield f'DOCX paragraph {paragraph}', ''.join(node.text or '' for node in block.iter(W + 't'))
        elif block.tag == W + 'tbl':
            table += 1
            for index, row in enumerate(block.findall(W + 'tr'), 1):
                values = [' '.join(''.join(n.text or '' for n in p.iter(W + 't'))
                                   for p in cell.findall(W + 'p')) for cell in row.findall(W + 'tc')]
                if any(value.strip() for value in values):
                    yield f'DOCX table {table}, row {index}', ' | '.join(values)
        elif block.tag != W + 'sectPr':
            yield None, 'unsupported_docx_body_block'


ADAPTERS = {'.txt': plain, '.csv': tabular, '.pdf': pdf, '.xlsx': workbook, '.docx': document}


def draft(root: Path, file: str, source_id: str, scope: str, title: str, *, max_excerpts=MAX_EXCERPTS) -> dict:
    if not KEY.fullmatch(source_id) or not KEY.fullmatch(scope) or not 1 <= len(title) <= 300:
        raise ValueError('invalid source metadata')
    source = resolve_original(root, file)
    adapter = ADAPTERS.get(source.suffix.lower())
    if adapter is None:
        raise ValueError('unsupported draft format; supported: TXT, CSV, PDF, XLSX, DOCX')
    data = read_bounded(source, MAX_INPUT)
    result = {'id': source_id, 'scope': scope, 'title': title, 'file': file,
              'approved': False, 'source_sha256': digest(data), 'evidence': [], 'draft_warnings': []}
    warnings = result['draft_warnings']
    for locator, raw in adapter(data):
        if locator is None:
            if raw not in warnings:
                warnings.append(raw)
            continue
        text = raw.strip()
        while text:
            if len(result['evidence']) >= max_excerpts:
                warnings.append('excerpt_limit_reached')
                return result
            offset = len(raw.strip()) - len(text)
            end = len(text) if len(text) <= MAX_TEXT else MAX_TEXT
            if end < len(text):
                split = text.rfind(' ', MAX_TEXT // 2, end)
                end = split if split != -1 else end
            suffix = f', text characters {offset + 1}–{offset + end}' if len(raw.strip()) > MAX_TEXT else ''
            result['evidence'].append({'locator': locator + suffix, 'text': text[:end]})
            text = text[end:].lstrip()
    if not result['evidence']:
        warnings.append('no_evidence_extracted')
    return result
