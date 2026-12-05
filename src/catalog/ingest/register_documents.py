"""Read narrowly defined administrative registers from PDF text and DOCX tables."""
import io
import re
from zipfile import ZipFile

from catalog.runs import RUN_ID

PDF_HEADER = re.compile(r'run id\s*\|\s*status\s*\|\s*run date', re.I)
PDF_ROW = re.compile(rf'{RUN_ID}\s*\|\s*[A-Za-z_ ]+\s*\|\s*[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}')
W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'


def pdf_register(data):
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    try:
        reader = PdfReader(io.BytesIO(data), strict=True)
        if reader.is_encrypted or not 1 <= len(reader.pages) <= 30:
            raise ValueError('expected an unencrypted PDF of at most 30 pages')
        for number, page in enumerate(reader.pages, 1):
            if page.get('/Annots') or page.images:
                raise ValueError('PDF annotations or images require review')
            text = page.extract_text() or ''
            if len(text) > 100_000:
                raise ValueError('PDF page text exceeds parser limit')
            lines = [(n, line.strip()) for n, line in enumerate(text.splitlines(), 1) if line.strip()]
            if not lines or not PDF_HEADER.fullmatch(lines[0][1]):
                raise ValueError('expected a pipe-delimited register header on every page')
            if number == 1:
                yield 'page 1 header', tuple(cell.strip() for cell in lines[0][1].split('|'))
            if len(lines) < 2:
                raise ValueError('expected register data on every page')
            for line_no, line in lines[1:]:
                if not PDF_ROW.fullmatch(line):
                    raise ValueError('unexpected PDF text or ambiguous register row')
                yield f'page {number}, extracted text line {line_no}', tuple(cell.strip() for cell in line.split('|'))
    except (PyPdfError, TypeError, IndexError, RecursionError, NotImplementedError) as error:
        raise ValueError('PDF requires review') from error


def docx_register(data):
    from defusedxml import ElementTree
    from defusedxml.common import DefusedXmlException

    with ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if (len(entries) > 500 or sum(e.file_size for e in entries) > 16 * 1024 * 1024
                or len({e.filename for e in entries}) != len(entries)):
            raise ValueError('invalid DOCX container or parser limit exceeded')
        with archive.open('word/document.xml') as source:
            xml = source.read(2 * 1024 * 1024 + 1)
    if len(xml) > 2 * 1024 * 1024:
        raise ValueError('DOCX body exceeds parser limit')
    try:
        document = ElementTree.fromstring(xml, forbid_dtd=True)
    except DefusedXmlException as error:
        raise ValueError('unsafe DOCX XML') from error
    body = document.find(W + 'body')
    if document.tag != W + 'document' or body is None:
        raise ValueError('missing DOCX body')
    tables = []
    for child in body:
        if child.tag == W + 'tbl':
            tables.append(child)
        elif child.tag == W + 'p' and not any(node.tag != W + 'pPr' for node in child):
            continue
        elif child.tag != W + 'sectPr':
            raise ValueError('expected a table-only DOCX body')
    if len(tables) != 1:
        raise ValueError('expected exactly one DOCX table')
    if any(node.tag not in {W + 'tblPr', W + 'tblGrid', W + 'tr'} for node in tables[0]):
        raise ValueError('unsupported DOCX table structure')
    for number, row in enumerate(tables[0].findall(W + 'tr'), 1):
        cells = row.findall(W + 'tc')
        if len(cells) != 3 or any(node.tag not in {W + 'trPr', W + 'tc'} for node in row):
            raise ValueError('expected exactly three DOCX cells per row')
        if any(node.tag in {W + name for name in ('gridSpan', 'vMerge', 'hMerge', 'gridBefore', 'gridAfter')}
               for node in row.iter()):
            raise ValueError('merged or offset DOCX cells require review')
        values = []
        for cell in cells:
            paragraphs = cell.findall(W + 'p')
            if len(paragraphs) != 1 or any(node.tag not in {W + 'tcPr', W + 'p'} for node in cell):
                raise ValueError('expected plain text DOCX cells')
            paragraph, = paragraphs
            if any(node.tag not in {W + name for name in ('p', 'pPr', 'r', 'rPr', 't')}
                   for node in paragraph.iter()):
                raise ValueError('unsupported DOCX cell contents')
            values.append(''.join(node.text or '' for node in paragraph.iter(W + 't')).strip())
        yield f'DOCX table 1, row {number}', tuple(values)
