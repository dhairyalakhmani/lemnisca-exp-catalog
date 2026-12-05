"""The operator CLI publishes only explicitly reviewed evidence."""
import json
import sys

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from catalog.db import Evidence
from catalog.ingest.publish import main


def test_only_reviewed_manifest_publishes(tmp_path, monkeypatch):
    root = tmp_path / 'incoming'
    root.mkdir()
    (root / 'log.txt').write_text('Equipment inspection completed.')
    manifest = tmp_path / 'manifest.json'
    db_url = f'sqlite:///{tmp_path / "catalog.db"}'
    monkeypatch.setenv('CATALOG_DATABASE_URL', db_url)
    monkeypatch.setenv('CATALOG_PRIVATE_ROOT', str(tmp_path / 'private'))

    def run(*args):
        monkeypatch.setattr(sys, 'argv', ['catalog-import', *args])
        return main()

    assert run('init-db') == 0
    with pytest.raises(SystemExit) as error:
        run('submit', str(root), '--collection', 'ops')
    assert error.value.code == 2
    entry = {'id': 'fixture', 'scope': 'ops', 'title': 'Equipment log', 'file': 'log.txt',
             'approved': False, 'evidence': [{'locator': 'line 1', 'text': 'Equipment inspection completed.'}]}
    manifest.write_text(json.dumps([entry]))
    run('publish', str(root), str(manifest))
    with Session(create_engine(db_url)) as session:
        assert session.scalars(select(Evidence)).all() == []
    manifest.write_text(json.dumps([{**entry, 'approved': True}]))
    assert run('publish', str(root), str(manifest)) == 0
    with Session(create_engine(db_url)) as session:
        evidence, = session.scalars(select(Evidence))
        assert evidence.locator == 'line 1' and evidence.text == entry['evidence'][0]['text']
