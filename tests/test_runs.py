"""Verify structured run lookup, approval validation, and citation visibility."""
from hashlib import sha256

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from catalog.api import create_app
from catalog.db import Base, Source
from catalog.ingest.publish import publish, reviewed_input


@pytest.fixture
def catalog(tmp_path):
    db = create_engine(f'sqlite:///{tmp_path / "catalog.db"}')

    @event.listens_for(db, 'connect')
    def foreign_keys(connection, _):
        connection.execute('PRAGMA foreign_keys=ON')

    Base.metadata.create_all(db)
    root = tmp_path / 'incoming'
    root.mkdir()
    original = root / 'record.txt'
    original.write_bytes(b'Synthetic scheduling record.')
    manifest = {
        'id': 'schedule', 'scope': 'ops', 'title': 'Synthetic schedule',
        'file': original.name, 'approved': True,
        'source_sha256': sha256(original.read_bytes()).hexdigest(),
        'evidence': [{'locator': 'line 1', 'text': 'Synthetic scheduling record.'}],
        'run_facts': [{'run_id': 'r-17', 'kind': 'status', 'value': 'completed', 'locator': 'line 1'},
                      {'run_id': 'r-17', 'kind': 'run_date', 'value': '2026-11-15', 'locator': 'line 1'}],
    }
    with Session(db) as session, session.begin():
        publish(session, root, tmp_path / 'private', manifest)
    return db, root, tmp_path / 'private', manifest


def test_direct_lookup_and_chat_do_not_match_text(catalog):
    db, _, _, _ = catalog
    ops, denied = 'a' * 32, 'b' * 32
    headers = {'Authorization': f'Bearer {ops}'}
    with TestClient(create_app(db, {ops: ['ops'], denied: ['other']})) as client:
        url = '/api/v1/runs/r-17'
        assert client.get(url).status_code == 401
        assert client.get(url, headers={'Authorization': f'Bearer {denied}'}).status_code == 404
        result = client.get(url, headers=headers).json()
        assert result['status']['value'] == 'completed'
        assert result['run_date']['value'] == '2026-11-15'
        citation, = result['status']['citations']
        assert client.get(f"/api/v1/evidence/{citation['id']}", headers=headers).json() == citation
        for question, expected in [('What is the status of R-17?', 'completed'),
                                   ('When did run r-17 take place?', '2026-11-15')]:
            chat = client.post('/api/v1/chat', json={'question': question}, headers=headers).json()
            assert chat['mode'] == 'verified_run_lookup' and chat['status'] == 'verified'
            assert expected in chat['message']
        chat = client.post('/api/v1/chat', json={'question': 'Status of R-99?'}, headers=headers).json()
        assert chat['status'] == 'unknown' and not chat['citations']
        chat = client.post('/api/v1/chat', json={'question': 'scheduling record'}, headers=headers).json()
        assert chat['mode'] == 'cited_search'


@pytest.mark.parametrize('phrase', ['And the date?', 'When was it conducted?'])
def test_follow_up_rechecks_current_permissions_and_evidence(catalog, phrase, monkeypatch):
    monkeypatch.setenv('CATALOG_DEEP_SEARCH_SOURCES', '["schedule"]')
    db, _, _, _ = catalog
    token, other = 'a' * 32, 'b' * 32
    auth = {'Authorization': f'Bearer {token}'}
    with TestClient(create_app(db, {token: ['ops'], other: ['other']})) as client:
        first = client.post('/api/v1/chat', json={'question': 'Status of R-17?'}, headers=auth).json()
        follow_up = {'question': phrase, 'follow_up_run_id': first['follow_up_run_id']}
        assert client.post('/api/v1/deep-searches', json=follow_up, headers=auth).status_code == 422
        no_context = client.post('/api/v1/chat', json={'question': phrase}, headers=auth).json()
        assert no_context['status'] == 'unknown' and not no_context['citations']
        assert follow_up['follow_up_run_id'] == 'R-17'
        second = client.post('/api/v1/chat', json=follow_up, headers=auth).json()
        assert second['status'] == 'verified' and '2026-11-15' in second['message']
        assert second['citations']
        for payload, headers in ((follow_up, {'Authorization': f'Bearer {other}'}),
                                 ({**follow_up, 'source_id': 'unknown'}, auth)):
            result = client.post('/api/v1/chat', json=payload, headers=headers).json()
            assert result['status'] == 'unknown' and not result['citations']
        with Session(db) as session, session.begin():
            session.get(Source, 'schedule').active = None
        result = client.post('/api/v1/chat', json=follow_up, headers=auth).json()
        assert result['status'] == 'unknown' and result['follow_up_run_id'] is None


def test_conflict_then_withdrawal_and_revision(catalog):
    db, root, private, entry = catalog
    other = {**entry, 'id': 'other', 'run_facts': [{**entry['run_facts'][0], 'value': 'stopped'}]}
    with Session(db) as session, session.begin():
        publish(session, root, private, other)
    token = 'a' * 32
    headers = {'Authorization': f'Bearer {token}'}
    with TestClient(create_app(db, {token: ['ops']})) as client:
        url = '/api/v1/runs/R-17'
        result = client.get(url, headers=headers).json()
        assert result['status']['status'] == 'conflict' and result['status']['value'] is None
        assert len(result['status']['citations']) == 2
        assert result['run_date']['status'] == 'verified'
        with Session(db) as session, session.begin():
            session.get(Source, 'other').active = None
            publish(session, root, private, {**entry, 'run_facts': [entry['run_facts'][1]]})
        result = client.get(url, headers=headers).json()
        assert result['status'] == {'status': 'unknown', 'value': None, 'citations': []}
        assert result['run_date']['value'] == '2026-11-15'


@pytest.mark.parametrize('edit', [{'locator': 'missing'}, {'value': 'maybe'},
                                  {'kind': 'run_date', 'value': '2026-02-30'}])
def test_invalid_facts_rejected(catalog, edit):
    _, root, _, entry = catalog
    with pytest.raises(ValueError):
        reviewed_input(root, {**entry, 'run_facts': [{**entry['run_facts'][0], **edit}]})
    with pytest.raises(ValueError, match='checksum'):
        reviewed_input(root, {key: value for key, value in entry.items() if key != 'source_sha256'})
