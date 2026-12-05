"""Launch a disposable, loopback-only demo with synthetic equipment records."""
import argparse
from hashlib import sha256
import os
from pathlib import Path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
import uvicorn

from catalog.api import create_app
from catalog.ingest.exceptions import IntakeException
from catalog.ingest.publish import publish


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    with TemporaryDirectory(prefix='catalog-demo-') as directory:
        root = Path(directory).resolve()
        incoming = root / 'incoming'
        incoming.mkdir()
        original = 'Run ID: DEMO-01. Status: completed. Run date: 2026-11-15. Equipment: freight elevator.'
        (incoming / 'maintenance.txt').write_text(original, encoding='utf-8')
        for key in ('CATALOG_GATEWAY_SECRET', 'CATALOG_GATEWAY_PRINCIPALS', 'CATALOG_EMBEDDING_MODEL_DIR'):
            os.environ.pop(key, None)
        os.environ.update(CATALOG_OPERATOR_UPLOAD_BACKEND='local', CATALOG_ENABLE_HOSTED_ANSWERS='0',
                          CATALOG_PRIVATE_ROOT=str(root / 'objects'), CATALOG_DEEP_SEARCH_SOURCES='["demo-log"]')
        db = create_engine(f'sqlite:///{(root / "catalog.db").as_posix()}')
        IntakeException.metadata.create_all(db)
        with Session(db) as session, session.begin():
            publish(session, incoming, root / 'objects', {
                'id': 'demo-log', 'scope': 'demo', 'title': 'Synthetic equipment maintenance log',
                'file': 'maintenance.txt', 'approved': True,
                'source_sha256': sha256(original.encode()).hexdigest(),
                'evidence': [{'locator': 'line 1', 'text': original}],
                'run_facts': [{'run_id': 'DEMO-01', 'kind': 'status', 'value': 'completed', 'locator': 'line 1'},
                              {'run_id': 'DEMO-01', 'kind': 'run_date', 'value': '2026-11-15', 'locator': 'line 1'}],
            })
        reader, operator = token_urlsafe(32), token_urlsafe(32)
        app = create_app(db, {reader: ['demo'], operator: ['demo', 'catalog-operator']})
        print(f'http://127.0.0.1:{args.port}/\nDemo reader token: {reader}\nDemo operator token: {operator}', flush=True)
        try:
            uvicorn.run(app, host='127.0.0.1', port=args.port)
        finally:
            db.dispose()


if __name__ == '__main__':
    main()
