"""Offline HTTP acceptance checks for approved evidence retrieval.

Fast SQLite path (from the repository root):
    python -m pytest -q tests/test_retrieval_acceptance.py -k sqlite

Opt-in hybrid path (PowerShell): use a disposable local PostgreSQL database
with the vector extension already installed in public, and an already
provisioned, trusted 384-dimensional Sentence Transformers model directory.
The reference model is BAAI/bge-small-en-v1.5 (snapshot
5c38ec7c405ec4b44b94cc5a9bb96e735b38267a).

    $env:CATALOG_ACCEPTANCE_PG_URL = 'postgresql+psycopg://test:test@127.0.0.1:5432/catalog_test'
    $env:CATALOG_ACCEPTANCE_MODEL_DIR = 'C:\\models\\bge-small-en-v1.5'
    python -m pytest -q tests/test_retrieval_acceptance.py -k hybrid

Use installed project/test dependencies (including the semantic extra for
hybrid). Hybrid creates and drops a random schema in the test database; its
role needs permission to create schemas and use public.vector. Never point it
at a shared/catalog database. It does not start services, install extensions,
download weights, or use AWS. Normal application DB/storage settings are not
used. With neither acceptance variable set, hybrid is skipped; with either
set, an invalid or incomplete hybrid setup fails rather than quietly falling
back. TestClient exercises the HTTP routes via the ASGI app without a listener.
"""

import json
import os
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from catalog.api import create_app
from catalog.db import Base, Source
from catalog.ingest.publish import publish, withdraw_source
from catalog.semantic import EvidenceEmbedding, configuration, index_batch


SOURCE = 'acceptance-lift-maintenance'
CONTROL = 'acceptance-door-maintenance'
TITLE = 'Synthetic equipment maintenance log'
EXCERPT = 'The freight elevator was out of service after a broken drive belt.'
CONTROL_EXCERPT = 'The north lobby door closer is inspected monthly.'
KEYWORD = 'elevator'
PARAPHRASE = 'What caused the cargo lift to stop working?'
UNRELATED = 'Mesozoic dinosaur fossils'
TOKEN = 'acceptance-maintenance-token'
OTHER_TOKEN = 'acceptance-unrelated-token'
HEADERS = {'Authorization': f'Bearer {TOKEN}'}
CREDENTIALS = {TOKEN: ['maintenance'], OTHER_TOKEN: ['unrelated']}


@pytest.fixture(params=['sqlite', 'hybrid'])
def retrieval_db(request, tmp_path, monkeypatch):
    monkeypatch.delenv('CATALOG_GATEWAY_SECRET', raising=False)
    monkeypatch.delenv('CATALOG_GATEWAY_PRINCIPALS', raising=False)
    monkeypatch.delenv('CATALOG_ENABLE_STATIC_TOKENS', raising=False)
    monkeypatch.setenv('CATALOG_EMBEDDING_MODEL_DIR', '')
    monkeypatch.setenv('CATALOG_DEEP_SEARCH_SOURCES', '[]')
    if request.param == 'sqlite':
        db = create_engine(f'sqlite:///{tmp_path / "acceptance.sqlite"}')
        try:
            Base.metadata.create_all(db)
            yield db, None
        finally:
            db.dispose()
        return

    dsn = os.getenv('CATALOG_ACCEPTANCE_PG_URL')
    model_dir = os.getenv('CATALOG_ACCEPTANCE_MODEL_DIR')
    if not dsn and not model_dir:
        pytest.skip('hybrid requires CATALOG_ACCEPTANCE_PG_URL and CATALOG_ACCEPTANCE_MODEL_DIR')
    if not dsn or not model_dir:
        pytest.fail('hybrid requires both acceptance settings')
    url = make_url(dsn)
    if (url.drivername != 'postgresql+psycopg' or url.host not in ('127.0.0.1', '::1')
            or not url.database or url.query):
        pytest.fail('use an explicit loopback postgresql+psycopg acceptance DSN without query parameters')
    model = Path(model_dir)
    if not model.is_absolute() or model.drive.startswith('\\\\') or not model.is_dir():
        pytest.fail('acceptance model must be an existing directory on a local disk (absolute path)')
    monkeypatch.setenv('HF_HUB_OFFLINE', '1')
    monkeypatch.setenv('TRANSFORMERS_OFFLINE', '1')
    schema = f'retrieval_acceptance_{uuid4().hex}'
    admin = create_engine(url, connect_args={'hostaddr': url.host, 'connect_timeout': 5})
    db = None
    schema_created = False
    try:
        with admin.begin() as conn:
            assert conn.scalar(text("SELECT to_regtype('public.vector') IS NOT NULL")), 'install local pgvector first'
            conn.execute(text(f'CREATE SCHEMA {schema}'))
        schema_created = True
        db = create_engine(url, connect_args={
            'hostaddr': url.host, 'connect_timeout': 5, 'options': f'-csearch_path={schema},public',
        })
        Base.metadata.create_all(db, checkfirst=False)
        with db.begin() as conn:
            EvidenceEmbedding.__table__.create(conn)
        yield db, model
    finally:
        if db is not None:
            db.dispose()
        try:
            if schema_created:
                with admin.begin() as conn:
                    conn.execute(text(f'DROP SCHEMA {schema} CASCADE'))
        finally:
            admin.dispose()


def seed_approved_excerpts(db, root):
    incoming = root / 'incoming'
    incoming.mkdir()
    with Session(db) as session, session.begin():
        for source_id, excerpt in [(SOURCE, EXCERPT), (CONTROL, CONTROL_EXCERPT)]:
            file = incoming / f'{source_id}.txt'
            file.write_text(f'{excerpt}\nUnapproved source-only note: rawnotecanary.\n', encoding='utf-8')
            assert publish(session, incoming, root / 'private', {
                'id': source_id, 'scope': 'maintenance', 'title': TITLE, 'file': file.name,
                'approved': True, 'evidence': [{'locator': 'line 1', 'text': excerpt}],
            }) == 'published'
        return session.get(Source, SOURCE).active


def search(client, query, source_id=SOURCE, headers=HEADERS):
    response = client.get('/api/v1/search', params={'q': query, 'source_id': source_id}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def chat(client, question):
    response = client.post('/api/v1/chat', json={'question': question, 'source_id': SOURCE}, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def assert_no_answer(reply, mode):
    assert reply['mode'] == mode
    assert reply['status'] == 'insufficient_evidence'
    assert reply['citations'] == []


def assert_one_citation(reply, mode):
    assert reply['mode'] == mode
    assert reply['status'] == 'matches'
    citation, = reply['citations']
    return citation


def test_cited_search_acceptance(retrieval_db, tmp_path, monkeypatch):
    db, model = retrieval_db
    version_id = seed_approved_excerpts(db, tmp_path)
    mode = 'cited_search'
    if model is not None:
        # The same PostgreSQL data have no lexical hit for this question.
        with TestClient(create_app(db, CREDENTIALS)) as lexical:
            assert_no_answer(search(lexical, PARAPHRASE), mode)
        monkeypatch.setenv('CATALOG_EMBEDDING_MODEL_DIR', str(model))
        monkeypatch.setenv('CATALOG_EMBEDDING_REVISION', 'acceptance-v1')
        monkeypatch.setenv('CATALOG_SEMANTIC_SOURCES', json.dumps([SOURCE, CONTROL]))
        # Fixed acceptance cutoff: with the reference model the paraphrase is
        # ~0.75, while the unrelated query and raw-only canary are below 0.5.
        monkeypatch.setenv('CATALOG_MIN_SEMANTIC_SIMILARITY', '0.5')
        encoder, sources = configuration(db)
        assert index_batch(db, encoder, sources, 32) == 2
        assert index_batch(db, encoder, sources, 32) == 0
        mode = 'hybrid_search'

    with TestClient(create_app(db, CREDENTIALS)) as client:
        assert client.get('/api/v1/search', params={'q': KEYWORD}).status_code == 401
        known = assert_one_citation(search(client, KEYWORD), mode)
        assert known['id'] and version_id
        url = f"/api/v1/evidence/{known['id']}"
        assert known == {
            'id': known['id'], 'source_id': SOURCE, 'version_id': version_id,
            'title': TITLE, 'locator': 'line 1', 'excerpt': EXCERPT,
        }
        assert assert_one_citation(chat(client, KEYWORD), mode) == known
        response = client.get(url, headers=HEADERS)
        assert response.status_code == 200
        assert response.json() == known
        assert response.headers['Cache-Control'] == 'no-store'
        other_headers = {'Authorization': f'Bearer {OTHER_TOKEN}'}
        assert_no_answer(search(client, KEYWORD, headers=other_headers), mode)
        assert client.get(url, headers=other_headers).status_code == 404

        assert_no_answer(search(client, UNRELATED), mode)
        assert_no_answer(chat(client, UNRELATED), mode)
        assert_no_answer(search(client, 'rawnotecanary'), mode)
        if model is not None:
            assert assert_one_citation(search(client, PARAPHRASE), mode) == known

        # The API is read-only. Withdraw via the production operator function,
        # then repeat HTTP requests on the same app (without rebuilding indexes).
        with Session(db) as session, session.begin():
            assert withdraw_source(session, SOURCE)
        assert_no_answer(search(client, KEYWORD), mode)
        assert_no_answer(chat(client, KEYWORD), mode)
        if model is not None:
            assert_no_answer(search(client, PARAPHRASE), mode)
        assert client.get(url, headers=HEADERS).status_code == 404
        assert assert_one_citation(search(client, 'lobby', CONTROL), mode)['excerpt'] == CONTROL_EXCERPT
