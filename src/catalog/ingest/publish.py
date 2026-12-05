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

from datetime import date

from catalog.db import Evidence, RunFact, Source, SourceWithdrawal, UploadIntent, Version, engine
from catalog.runs import validate_facts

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


def resolve_original(root: Path, file: str) -> Path:
    relative = Path(file)
    original = (root / relative).resolve(strict=True)
    if relative.is_absolute() or not original.is_relative_to(root) or not original.is_file():
        raise ValueError('original must be a regular file under the input root')
    return original


def reviewed_input(root: Path, entry: dict):
    """Validate the approval manifest and resolve the original without reading it."""
    if entry.get('approved') is not True:
        return None
    source_id, scope, title = (entry[key] for key in ('id', 'scope', 'title'))
    if not KEY.fullmatch(source_id) or not KEY.fullmatch(scope) or not 1 <= len(title) <= 300:
        raise ValueError('invalid source metadata')
    original = resolve_original(root, entry['file'])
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
    approval = {'id': source_id, 'scope': scope, 'title': title, 'evidence': excerpts}
    if 'extraction_warnings' in entry:
        warnings = entry['extraction_warnings']
        if not isinstance(warnings, list) or len(warnings) > 250 or any(
            not isinstance(warning, str) or not re.fullmatch(r'[a-z0-9_]{1,100}', warning)
            for warning in warnings
        ):
            raise ValueError('invalid extraction warnings')
        approval['extraction_warnings'] = warnings
    if 'run_facts' in entry:
        approval['run_facts'] = validate_facts(entry['run_facts'], locators)
        if approval['run_facts'] and 'source_sha256' not in entry:
            raise ValueError('verified run facts require the reviewed source checksum')
    if 'source_sha256' in entry:
        expected = entry['source_sha256']
        if not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{64}', expected):
            raise ValueError('invalid source checksum')
        approval['source_sha256'] = expected
    return approval, original


def verify_reviewed_hash(approval: dict, checksum: str) -> None:
    if approval.get('source_sha256', checksum) != checksum:
        raise ValueError('source changed since evidence was drafted')


def prepare(root: Path, entry: dict):
    reviewed = reviewed_input(root, entry)
    if reviewed is None:
        return None
    approval, original = reviewed
    data = read_bounded(original, LIMIT)
    verify_reviewed_hash(approval, digest(data))
    return approval, data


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


def withdraw_source(session: Session, source_id: str) -> bool:
    source = lock_source(session, source_id)
    if source is None:
        return False
    clear_intent(session, source.id)
    source.active = None
    if session.get(SourceWithdrawal, source.id) is None:
        session.add(SourceWithdrawal(source_id=source.id))
    return True


def publish(session: Session, root: Path, storage: Path, entry: dict, *, allow_restore=False) -> str:
    prepared = prepare(root, entry)
    if prepared is None:
        return 'skipped: not approved or incomplete'
    metadata, data = prepared
    object_key = digest(data)
    source = lock_source(session, metadata['id'], metadata['scope'])
    if not allow_restore and session.get(SourceWithdrawal, source.id) is not None:
        return 'withdrawn'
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
    if 'extraction_warnings' in approval:
        attributes = {**attributes, 'coverage': 'automatically_extracted_text',
                      'extraction_warnings': approval['extraction_warnings']}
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
        facts = approval.get('run_facts', [])
        if facts:
            session.flush()  # Insert cited evidence before its dependent facts.
        for fact in facts:
            value = fact['value']
            session.add(RunFact(run_id=fact['run_id'], kind=fact['kind'],
                                evidence_id=digest(f"{version_id}:{fact['locator']}".encode()),
                                status=value if fact['kind'] == 'status' else None,
                                run_date=date.fromisoformat(value) if fact['kind'] == 'run_date' else None))
    if withdrawal := session.get(SourceWithdrawal, source.id):
        session.delete(withdrawal)  # A fresh, explicitly approved import may republish.
    source.active = version_id
    return 'published'


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    actions = cli.add_subparsers(dest='action', required=True)
    actions.add_parser('init-db')
    actions.add_parser('check-staging', help='check PostgreSQL TLS, pgvector, and private S3 settings')
    actions.add_parser('init-semantic', help='initialize the optional PostgreSQL vector index')
    indexer = actions.add_parser('index-semantic', help='embed one batch of eligible active excerpts')
    indexer.add_argument('--batch-size', type=int, default=32)
    scanner = actions.add_parser('inventory')
    scanner.add_argument('root', type=Path)
    extractor = actions.add_parser('draft', help='propose excerpts from a reviewed, non-sensitive input')
    extractor.add_argument('root', type=Path)
    extractor.add_argument('file')
    extractor.add_argument('--id', required=True)
    extractor.add_argument('--scope', required=True)
    extractor.add_argument('--title', required=True)
    extractor.add_argument('--output', type=Path, required=True)
    headings = actions.add_parser('draft-pdf-headings', help='draft allowlisted administrative headings locally')
    headings.add_argument('pdf', type=Path)
    headings.add_argument('--output', type=Path, required=True)
    importer = actions.add_parser('publish')
    importer.add_argument('root', type=Path)
    importer.add_argument('manifest', type=Path)
    importer.add_argument('--s3', action='store_true', help='stage approved originals for the S3 worker')
    importer.add_argument('--restore-withdrawn', action='store_true',
                          help='explicitly permit restoration from this reviewed manifest')
    stored = actions.add_parser('publish-stored', help='publish reviewed evidence for a registered S3 original')
    stored.add_argument('manifest', type=Path)
    runner = actions.add_parser('worker')
    runner.add_argument('--once', action='store_true')
    status = actions.add_parser('upload-status')
    status.add_argument('job_id')
    spool = actions.add_parser('check-upload-spool', help='find live upload intents missing staged originals')
    spool.add_argument('--limit', type=int, default=100)
    spool.add_argument('--after')
    retry = actions.add_parser('retry-upload')
    retry.add_argument('job_id')
    exceptions = actions.add_parser('intake-exceptions', help='list intake exceptions as JSON lines')
    exceptions.add_argument('--collection')
    exceptions.add_argument('--status', choices=('open', 'dismissed', 'resolved', 'all'), default='open')
    exceptions.add_argument('--limit', type=int, default=50)
    exceptions.add_argument('--after')
    exception_status = actions.add_parser('set-intake-exception', help='dismiss or reopen an intake exception')
    exception_status.add_argument('exception_id')
    exception_status.add_argument('status', choices=('dismissed', 'open'))
    remover = actions.add_parser('withdraw')
    remover.add_argument('source_id')
    args = cli.parse_args()
    if args.action == 'inventory':
        from catalog.ingest.inventory import inventory
        failed = False
        try:
            for item in inventory(args.root):
                print(json.dumps(item))
                failed |= item['status'] == 'failed'
        except (OSError, ValueError) as error:
            cli.error(str(error))
        return int(failed)
    if args.action == 'draft':
        from catalog.ingest.draft import draft
        try:
            result = draft(args.root.resolve(strict=True), args.file, args.id, args.scope, args.title)
            payload = json.dumps([result], indent=2, ensure_ascii=False)
            with args.output.open('x', encoding='utf-8') as output:
                output.write(payload + '\n')
        except (OSError, ValueError, ImportError) as error:
            cli.error(f'draft failed: {error}')
        print(f"Drafted {len(result['evidence'])} excerpts; review required before publication.")
        return 0
    if args.action == 'draft-pdf-headings':
        from catalog.ingest.pdf_headings import draft_pdf_headings

        try:
            result = draft_pdf_headings(args.pdf)
            with args.output.open('x', encoding='utf-8') as output:
                output.write(json.dumps(result, indent=2) + '\n')
        except (OSError, ValueError, ImportError) as error:
            cli.error(f'PDF heading draft failed ({type(error).__name__})')
        print(f"Drafted {len(result['evidence'])} administrative headings; review required.")
        return 0
    db = engine()
    if args.action in ('init-semantic', 'index-semantic'):
        from catalog.semantic import configuration, index_batch, init_semantic

        if args.action == 'init-semantic':
            init_semantic(db)
        else:
            if not 1 <= args.batch_size <= 128:
                cli.error('batch size must be between 1 and 128')
            encoder, sources = configuration(db)
            if encoder is None:
                cli.error('configure semantic search on PostgreSQL before indexing')
            print(f'Indexed {index_batch(db, encoder, sources, args.batch_size)} excerpts')
        return 0
    if args.action in ('intake-exceptions', 'set-intake-exception'):
        from catalog.ingest.exceptions import list_exceptions, set_exception_status

        try:
            if args.action == 'intake-exceptions':
                for row in list_exceptions(db, collection=args.collection, status=args.status,
                                           limit=args.limit, after=args.after):
                    print(json.dumps(row))
            else:
                print(json.dumps(set_exception_status(db, args.exception_id, args.status)))
        except ValueError as error:
            cli.error(str(error))
        return 0
    if args.action == 'init-db':
        from catalog.ingest.exceptions import IntakeException

        # Import the queue model before resolving the full bootstrap metadata.
        IntakeException.metadata.create_all(db)
        return 0
    if args.action == 'check-staging':
        import boto3
        from botocore.exceptions import BotoCoreError, ClientError
        from sqlalchemy.exc import SQLAlchemyError
        from catalog.staging import check_bucket, check_database

        bucket = os.getenv('CATALOG_S3_BUCKET', '')
        owner = os.getenv('CATALOG_S3_BUCKET_OWNER', '')
        if not bucket or not re.fullmatch(r'[0-9]{12}', owner):
            cli.error('configure CATALOG_S3_BUCKET and CATALOG_S3_BUCKET_OWNER')
        try:
            checks = check_bucket(boto3.client('s3'), bucket, owner)
            database = check_database(db)
        except (BotoCoreError, ClientError, SQLAlchemyError, KeyError, ValueError) as error:
            cli.error(f'staging check failed ({type(error).__name__})')
        print(json.dumps({'s3': checks, 'database': database}))
        vector_ready = not os.getenv('CATALOG_EMBEDDING_MODEL_DIR') or bool(database['pgvector_version'])
        return int(not (all(checks.values()) and database['tls_active'] and vector_ready))
    if args.action == 'publish-stored':
        import boto3
        from botocore.exceptions import BotoCoreError, ClientError
        from catalog.ingest.stored_evidence import publish_stored

        bucket = os.getenv('CATALOG_S3_BUCKET', '')
        owner = os.getenv('CATALOG_S3_BUCKET_OWNER', '')
        if not re.fullmatch(r'[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]', bucket) or not re.fullmatch(r'[0-9]{12}', owner):
            cli.error('configure CATALOG_S3_BUCKET and CATALOG_S3_BUCKET_OWNER')
        try:
            entry = json.loads(read_bounded(args.manifest, 4 * 1024 * 1024))
            if not isinstance(entry, dict):
                raise ValueError('expected one reviewed entry as a JSON object')
            outcome = publish_stored(db, boto3.client('s3'), entry, bucket=bucket, owner=owner)
        except (ValueError, TypeError, KeyError, OSError, ClientError, BotoCoreError) as error:
            cli.error(f'stored publication failed ({type(error).__name__})')
        print(outcome)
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
    if args.action == 'check-upload-spool':
        from catalog.ingest.staging import configured_root
        from catalog.ingest.uploads import check_spool

        try:
            result = check_spool(db, configured_root(), limit=args.limit, after=args.after)
        except (KeyError, ValueError, OSError):
            cli.error('configure a readable CATALOG_STAGING_ROOT and supply a valid limit and cursor')
        print(json.dumps(result))
        return int(bool(result['issues']))
    if args.action == 'retry-upload':
        from catalog.ingest.uploads import retry_failed
        if not retry_failed(db, args.job_id):
            cli.error('job is not the current failed upload')
        return 0
    if args.action == 'withdraw':
        with Session(db) as session, session.begin():
            if not withdraw_source(session, args.source_id):
                cli.error('unknown source')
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
    try:
        entries = json.loads(read_bounded(args.manifest, 4 * 1024 * 1024))
    except (OSError, ValueError) as error:
        cli.error(f'invalid manifest ({type(error).__name__})')
    if not isinstance(entries, list):
        cli.error('manifest must be a JSON list')
    failed = False
    for index, entry in enumerate(entries, 1):
        try:
            with Session(db) as session, session.begin():
                if args.s3:
                    result = enqueue(session, root, entry, bucket, allow_restore=args.restore_withdrawn)
                    status = f'{result.status}: {result.job_id}' if result.job_id else result.status
                else:
                    status = publish(session, root, storage, entry, allow_restore=args.restore_withdrawn)
            failed |= status == 'withdrawn'
            print(f'{index}: {status}')
        except (TypeError, ValueError, KeyError, OSError, AttributeError) as error:
            failed = True
            print(f'{index}: failed ({type(error).__name__})')
    return int(failed)
