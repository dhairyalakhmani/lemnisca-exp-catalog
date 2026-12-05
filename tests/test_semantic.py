"""Test hybrid ranking, failover, and active-evidence boundaries without model weights."""
from types import SimpleNamespace

import pytest

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.schema import CreateIndex, CreateTable
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from catalog import semantic
from catalog.api import create_app
from catalog.db import Base, Evidence, Source, Version
from catalog.ingest.publish import publish


@pytest.mark.parametrize('raw', ['nan', 'inf', '0', '-0.1', '1.1', 'invalid'])
def test_reject_invalid_cutoff(monkeypatch, raw):
    monkeypatch.setenv('CATALOG_MIN_SEMANTIC_SIMILARITY', raw)
    with pytest.raises(ValueError):
        semantic.similarity_cutoff()


def test_fusion_and_pgvector_statement():
    assert semantic.fuse(['a', 'b', 'b'], ['b', 'c']) == ['b', 'a', 'c']
    dialect = postgresql.dialect()
    table = semantic.EvidenceEmbedding.__table__
    assert 'VECTOR(384)' in str(CreateTable(table).compile(dialect=dialect))
    assert 'USING hnsw (embedding vector_cosine_ops)' in str(
        CreateIndex(next(iter(table.indexes))).compile(dialect=dialect))
    visible = (select(Evidence, Version.title, Source.id).join(Version, Evidence.version_id == Version.id)
               .join(Source, Source.id == Version.source_id)
               .where(Source.scope.in_(['ops']), Source.active == Version.id))
    stmt = semantic.semantic_candidates(visible, [1.0] * 384, 'fixture', ['allowed'], 32)
    sql = str(stmt.compile(dialect=postgresql.dialect()))
    assert '<=>' in sql and 'sources.active = source_versions.id' in sql
    assert 'sources.scope IN' in sql and 'evidence_embeddings.revision =' in sql


def test_hybrid_route_finds_paraphrase_and_keeps_permissions(tmp_path, monkeypatch):
    root = tmp_path / 'incoming'
    root.mkdir()
    db = create_engine(f'sqlite:///{tmp_path / "demo.db"}')
    Base.metadata.create_all(db)
    records = {'allowed': ('ops', 'The instrument was unavailable.'),
               'private': ('private', 'A separate instrument was unavailable.'),
               'excluded': ('ops', 'Another instrument was unavailable.')}
    for name, (scope, excerpt) in records.items():
        (root / f'{name}.txt').write_text(excerpt)
        with Session(db) as session, session.begin():
            publish(session, root, tmp_path / 'store', dict(
                id=name, scope=scope, title=name, file=f'{name}.txt', approved=True,
                evidence=[dict(locator='line 1', text=excerpt)]))

    fail = False

    def encode(inputs):
        if fail:
            raise RuntimeError('unavailable')
        return [[1.0] * 384]

    monkeypatch.setattr(semantic, 'configuration', lambda db: (
        SimpleNamespace(revision='fixture', encode=encode), ('allowed', 'private')))
    # Replace vector ranking only; keep real eligibility and citation queries.
    monkeypatch.setattr(semantic, 'semantic_candidates', lambda base, *args: base.with_only_columns(Evidence.id))
    token = 'a' * 32
    headers = {'Authorization': f'Bearer {token}'}
    with TestClient(create_app(db, {token: ['ops']})) as client:
        def ask(question, **kwargs):
            return client.post('/api/v1/chat', json={'question': question, **kwargs}, headers=headers).json()

        result = ask('Equipment downtime?')
        assert result['mode'] == 'hybrid_search'
        assert [citation['source_id'] for citation in result['citations']] == ['allowed']
        assert not ask('Equipment downtime?', source_id='private')['citations']
        assert ask('Status of R-17?')['mode'] == 'verified_run_lookup'
        fail = True
        assert ask('instrument')['mode'] == 'cited_search'
        assert [citation['source_id'] for citation in ask('instrument')['citations']] == ['allowed']
        fail = False
        with Session(db) as session, session.begin():
            session.get(Source, 'allowed').active = None
        assert not ask('Equipment downtime?')['citations']
