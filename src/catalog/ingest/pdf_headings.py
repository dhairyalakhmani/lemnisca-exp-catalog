"""Extract closed-list administrative headings for local evidence review only."""
from io import BytesIO

from catalog.ingest.publish import digest, read_bounded

MAX_BYTES = 4 * 1024 * 1024
MAX_PAGES = 2
HEADINGS = frozenset({'table of contents', 'document control', 'revision history',
                      'acknowledgements', 'acknowledgments', 'copyright'})


def draft_pdf_headings(path):
    """Return page-located candidates without copying adjacent document text."""
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    data = read_bounded(path, MAX_BYTES)
    candidates, blank = [], []
    try:
        pdf = PdfReader(BytesIO(data), strict=True)
        if pdf.is_encrypted:
            raise ValueError('encrypted PDF requires review')
        count = min(MAX_PAGES, len(pdf.pages))
        for number in range(1, count + 1):
            text = pdf.pages[number - 1].extract_text() or ''
            if len(text) > 100_000:
                raise ValueError('PDF page text exceeds review limit')
            if not text.strip():
                blank.append(number)
            for line_number, line in enumerate(text.splitlines(), 1):
                heading = line.strip()
                if heading.isascii() and heading.lower() in HEADINGS:
                    candidates.append({'locator': f'page {number}, extracted text line {line_number}',
                                       'text': heading})
    except (PyPdfError, TypeError, IndexError, RecursionError, NotImplementedError) as error:
        raise ValueError('PDF requires review') from error
    return {'approved_non_sensitive': False, 'source_sha256': digest(data),
            'coverage': 'administrative_headings_only', 'pages_checked': count,
            'pages_without_extractable_text': blank, 'evidence': candidates}
