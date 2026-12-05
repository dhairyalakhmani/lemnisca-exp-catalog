"""Implement the operator CLI for inventory, publication, and withdrawal.

Local publication is synchronous; S3 publication queues a durable job.
Both expose only operator-reviewed excerpts.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from catalog.db import Base, Evidence, Source, UploadIntent, Version, engine

LIMIT = 20 * 1024 * 1024
KEY = re.compile(r'[A-Za-z0-9_.-]{1,128}\Z')


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def read_bounded(path: Path, limit: int) -> bytes:
    with path.open('rb') as file:
        value = file.read(limit + 1)
    if len(value) > limit:
        raise ValueError('input exceeds size limit')
    return value


def reviewed_input(root: Path, entry: dict):
    """Validate the approval manifest and resolve the original without reading it."""
    if entry.get('approved') is not True:
        return None
    source_id, scope, title = (entry[key] for key in ('id', 'scope', 'title'))
    if not KEY.fullmatch(source_id) or not KEY.fullmatch(scope) or not 1 <= len(title) <= 300:
        raise ValueError('invalid source metadata')
    relative = Path(entry['file'])
    original = (root / relative).resolve(strict=True)
    if relative.is_absolute() or not original.is_relative_to(root) or not original.is_file():
        raise ValueError('original must be a regular file under the input root')
    if original.suffix.lower() == '.crdownload':
        return None
    excerpts = entry['evidence']
    if not isinstance(excerpts, list) or not 1 <= len(excerpts) <= 1000:
        raise ValueError('expected 1–1000 approved excerpts')
    locators = set()
    for excerpt in excerpts:
        locator, text = excerpt['locator'], excerpt['text']
        if not 1 <= len(locator) <= 300 or locator in locators or not 1 <= len(text.strip()) <= 4000:
            raise ValueError('invalid or duplicate evidence')
        locators.add(locator)
    return {'id': source_id, 'scope': scope, 'title': title, 'evidence': excerpts}, original


def prepare(root: Path, entry: dict):
    reviewed = reviewed_input(root, entry)
    if reviewed is None:
        return None
    approval, original = reviewed
    return approval, read_bounded(original, LIMIT)


def lock_source(session: Session, source_id: str, scope: str | None = None):
    if scope is not None:
        insert = pg_insert if session.bind.dialect.name == 'postgresql' else sqlite_insert
        session.execute(insert(Source).values(id=source_id, scope=scope).on_conflict_do_nothing())
    source = session.scalar(select(Source).where(Source.id == source_id).with_for_update())
    if source and scope is not None and source.scope != scope:
        raise ValueError('cannot change an existing source scope through import')
    return source


def clear_intent(session: Session, source_id: str):
    if intent := session.get(UploadIntent, source_id):
        session.delete(intent)


def publish(session: Session, root: Path, storage: Path, entry: dict) -> str:
    prepared = prepare(root, entry)
    if prepared is None:
        return 'skipped: not approved or incomplete'
    metadata, data = prepared
    object_key = digest(data)
    source = lock_source(session, metadata['id'], metadata['scope'])
    clear_intent(session, source.id)
    storage.mkdir(parents=True, exist_ok=True)
    destination = storage / object_key
    if not destination.exists():
        with tempfile.NamedTemporaryFile(dir=storage, delete=False) as tmp:
            temporary = Path(tmp.name)
            tmp.write(data)
        try:
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
    return activate(session, source, metadata, object_key, {'backend': 'local'})


def activate(session: Session, source: Source, approval: dict, object_key: str, attributes: dict) -> str:
    excerpts = approval['evidence']
    version_id = digest(json.dumps([approval, object_key, attributes], sort_keys=True).encode())
    if source.active == version_id:
        return 'unchanged'
    if not session.get(Version, version_id):
        session.add(Version(id=version_id, source_id=source.id, title=approval['title'],
                            object_key=object_key, attributes=attributes))
        session.flush()
        for excerpt in excerpts:
            evidence_id = digest(f"{version_id}:{excerpt['locator']}".encode())
            session.add(Evidence(id=evidence_id, version_id=version_id, **{k: excerpt[k] for k in ('text', 'locator')}))
    source.active = version_id
    return 'published'


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    actions = cli.add_subparsers(dest='action', required=True)
    actions.add_parser('init-db')
    scanner = actions.add_parser('inventory')
    scanner.add_argument('root', type=Path)
    importer = actions.add_parser('publish')
    importer.add_argument('root', type=Path)
    importer.add_argument('manifest', type=Path)
    importer.add_argument('--s3', action='store_true', help='stage approved originals for the S3 worker')
    runner = actions.add_parser('worker')
    runner.add_argument('--once', action='store_true')
    status = actions.add_parser('upload-status')
    status.add_argument('job_id')
    retry = actions.add_parser('retry-upload')
    retry.add_argument('job_id')
    remover = actions.add_parser('withdraw')
    remover.add_argument('source_id')
    args = cli.parse_args()
    if args.action == 'inventory':
        from catalog.ingest.inventory import inventory
        for item in inventory(args.root):
            print(json.dumps(item))
        return 0
    db = engine()
    if args.action == 'init-db':
        Base.metadata.create_all(db)
        return 0
    if args.action == 'worker':
        from catalog.ingest.uploads import worker
        worker(db, args.once)
        return 0
    if args.action == 'upload-status':
        from catalog.db import UploadJob
        with Session(db) as session:
            job = session.get(UploadJob, args.job_id)
            if job is None:
                cli.error('unknown job')
            print(json.dumps({'id': job.id, 'state': job.state, 'attempts': job.attempts, 'error': job.error}))
        return 0
    if args.action == 'retry-upload':
        from catalog.ingest.uploads import retry_failed
        if not retry_failed(db, args.job_id):
            cli.error('job is not the current failed upload')
        return 0
    if args.action == 'withdraw':
        with Session(db) as session, session.begin():
            source = lock_source(session, args.source_id)
            if source is None:
                cli.error('unknown source')
            clear_intent(session, source.id)
            source.active = None
        return 0
    root = args.root.resolve(strict=True)
    if args.s3:
        from catalog.ingest.uploads import enqueue
        bucket = os.environ.get('CATALOG_S3_BUCKET', '')
        if not re.fullmatch(r'[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]', bucket):
            cli.error('set CATALOG_S3_BUCKET to the approved bucket name')
    else:
        storage = Path(os.environ['CATALOG_PRIVATE_ROOT']).resolve()
        if storage.is_relative_to(root) or root.is_relative_to(storage):
            cli.error('input and private storage roots must be separate')
    entries = json.loads(read_bounded(args.manifest, 4 * 1024 * 1024))
    if not isinstance(entries, list):
        cli.error('manifest must be a JSON list')
    failed = False
    for index, entry in enumerate(entries, 1):
        try:
            with Session(db) as session, session.begin():
                status = enqueue(session, root, entry, bucket) if args.s3 else publish(session, root, storage, entry)
            print(f'{index}: {status}')
        except (TypeError, ValueError, KeyError, OSError, AttributeError) as error:
            failed = True
            print(f'{index}: failed ({type(error).__name__})')
    return int(failed)
