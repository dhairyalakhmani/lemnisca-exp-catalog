"""Verify reviewed publication, access scope isolation, and citation withdrawal."""

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from catalog.api import create_app
from catalog.db import Base, Source
from catalog.ingest.publish import publish


def test_reviewed_publication_and_visibility(tmp_path):
    db = create_engine(f'sqlite:///{tmp_path / "test.sqlite"}')
    Base.metadata.create_all(db)
    root = tmp_path / 'incoming'
    root.mkdir()
    private = tmp_path / 'private'
    (root / 'report.txt').write_text('The instrument was unavailable. Raw-only note.')
    entry = {'id': 'RUN-7', 'scope': 'team-a', 'title': 'Equipment log', 'file': 'report.txt',
             'approved': True, 'evidence': [{'locator': 'line 1', 'text': 'The instrument was unavailable.'}]}
    with Session(db) as session, session.begin():
        assert publish(session, root, private, {**entry, 'approved': False}).startswith('skipped')
        assert not private.exists()
        assert publish(session, root, private, entry) == 'published'
    with Session(db) as session, session.begin():
        assert publish(session, root, private, entry) == 'unchanged'
    assert len(list(private.iterdir())) == 1
    a, b = 'a' * 32, 'b' * 32
    client = TestClient(create_app(db, {a: ['team-a'], b: ['team-b']}))
    allowed, denied = {'Authorization': f'Bearer {a}'}, {'Authorization': f'Bearer {b}'}
    assert client.get('/').status_code == 200
    assert client.get('/openapi.json').status_code == 200
    assert client.get('/api/v1/search', params={'q': 'instrument'}).status_code == 401
    reply = client.post('/api/v1/chat', json={'question': 'instrument'}, headers=allowed).json()
    assert reply['status'] == 'matches'
    citation = reply['citations'][0]
    url = f"/api/v1/evidence/{citation['id']}"
    assert client.get(url, headers=allowed).json() == citation
    assert client.get(url, headers=denied).status_code == 404
    for query, headers in [('instrument', denied), ('raw-only', allowed)]:
        assert client.get('/api/v1/search', params={'q': query}, headers=headers).json()['citations'] == []
    with Session(db) as session, session.begin():
        session.get(Source, 'RUN-7').active = None
    assert client.get(url, headers=allowed).status_code == 404
