"""Implement the operator CLI for inventory, publication, and withdrawal.

Publication currently copies originals to private local storage and exposes
only reviewed excerpts through the catalog. It does not upload to S3.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from sqlalchemy.orm import Session

from catalog.db import Base, Evidence, Source, Version, engine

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


def publish(session: Session, root: Path, storage: Path, entry: dict) -> str:
    if entry.get('approved') is not True:
        return 'skipped: not approved'
    source_id, scope, title = (entry[key] for key in ('id', 'scope', 'title'))
    if not KEY.fullmatch(source_id) or not KEY.fullmatch(scope) or not 1 <= len(title) <= 300:
        raise ValueError('invalid source metadata')
    relative = Path(entry['file'])
    original = (root / relative).resolve(strict=True)
    if relative.is_absolute() or not original.is_relative_to(root) or not original.is_file():
        raise ValueError('original must be a regular file under the input root')
    if original.suffix.lower() == '.crdownload':
        return 'skipped: incomplete download'
    excerpts = entry['evidence']
    if not isinstance(excerpts, list) or not 1 <= len(excerpts) <= 1000:
        raise ValueError('expected 1–1000 approved excerpts')
    locators = set()
    for excerpt in excerpts:
        locator, text = excerpt['locator'], excerpt['text']
        if not 1 <= len(locator) <= 300 or locator in locators or not 1 <= len(text.strip()) <= 4000:
            raise ValueError('invalid or duplicate evidence')
        locators.add(locator)
    data = read_bounded(original, LIMIT)
    object_key = digest(data)
    canonical = json.dumps([source_id, scope, object_key, title, excerpts], sort_keys=True).encode()
    version_id = digest(canonical)
    source = session.get(Source, source_id)
    if source and source.scope != scope:
        raise ValueError('cannot change an existing source scope through import')
    if source and source.active == version_id:
        return 'unchanged'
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
    if not source:
        source = Source(id=source_id, scope=scope)
        session.add(source)
        session.flush()
    if not session.get(Version, version_id):
        session.add(Version(id=version_id, source_id=source_id, title=title, object_key=object_key, attributes={}))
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
    if args.action == 'withdraw':
        with Session(db) as session, session.begin():
            source = session.get(Source, args.source_id)
            if source is None:
                cli.error('unknown source')
            source.active = None
        return 0
    root, storage = args.root.resolve(strict=True), Path(os.environ['CATALOG_PRIVATE_ROOT']).resolve()
    if storage.is_relative_to(root) or root.is_relative_to(storage):
        cli.error('input and private storage roots must be separate')
    entries = json.loads(read_bounded(args.manifest, 4 * 1024 * 1024))
    if not isinstance(entries, list):
        cli.error('manifest must be a JSON list')
    failed = False
    for index, entry in enumerate(entries, 1):
        try:
            with Session(db) as session, session.begin():
                status = publish(session, root, storage, entry)
            print(f'{index}: {status}')
        except (TypeError, ValueError, KeyError, OSError, AttributeError) as error:
            failed = True
            print(f'{index}: failed ({type(error).__name__})')
    return int(failed)
