"""Exercise opt-in search, access boundaries, and cooperative cancellation."""
from threading import Event
from time import monotonic, sleep

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from catalog.api import create_app
from catalog.db import Base, Source
from catalog.deep_search import DeepSearch
from catalog.ingest.publish import publish


def test_retry_and_deep_search(tmp_path, monkeypatch):
    monkeypatch.setenv('CATALOG_DEEP_SEARCH_SOURCES', '["allowed", "hidden"]')
    db = create_engine(f'sqlite:///{tmp_path / "catalog.db"}')
    Base.metadata.create_all(db)
    incoming = tmp_path / 'input'
    incoming.mkdir()
    (incoming / 'report.txt').write_text('Device unavailable.', encoding='utf-8')
    for source, scope in [('allowed', 'ops'), ('hidden', 'private')]:
        with Session(db) as session, session.begin():
            publish(session, incoming, tmp_path / 'objects', dict(
                id=source, scope=scope, title='Equipment log', file='report.txt', approved=True,
                evidence=[dict(locator='line 1', text='Device unavailable.')]))
    token, peer = 'a' * 32, 'b' * 32
    auth = {'Authorization': f'Bearer {token}'}
    other = {'Authorization': f'Bearer {peer}'}
    payload = {'question': 'Downtime?', 'source_id': 'allowed'}
    with TestClient(create_app(db, {token: ['ops'], peer: ['ops']})) as client:
        normal = client.post('/api/v1/chat', json=payload, headers=auth).json()
        assert normal['retried'] and normal['deep_search_available']
        assert [c['source_id'] for c in normal['citations']] == ['allowed']
        hidden = client.post('/api/v1/chat', json={**payload, 'source_id': 'hidden'}, headers=auth).json()
        assert not hidden['citations']
        assert not client.app.state.deep.jobs  # Offering it is not consent to start it.
        started = client.post('/api/v1/deep-searches', json=payload, headers=auth)
        assert started.status_code == 202
        url = '/api/v1/deep-searches/' + started.json()['id']
        assert client.get(url, headers=other).status_code == 404
        assert client.delete(url, headers=other).status_code == 404
        deadline = monotonic() + 3
        while True:
            result = client.get(url, headers=auth).json()
            if result['state'] not in ('queued', 'running') or monotonic() >= deadline:
                break
            sleep(0.01)
        assert result['state'] == 'complete'
        assert [c['source_id'] for c in result['citations']] == ['allowed']
        with Session(db) as session, session.begin():
            session.get(Source, 'allowed').active = None
        assert not client.get(url, headers=auth).json()['citations']


def test_cancel_running_job_discards_results():
    manager = DeepSearch()
    started, released = Event(), Event()

    def search(job):
        started.set()
        assert job.stopped.wait(3)
        released.set()
        return ['discard'], False

    try:
        key = manager.start(b'owner', None, search)
        assert started.wait(3)
        assert manager.start(b'owner', None, search) is None
        assert manager.access(key, b'other', cancel=True) is None
        assert manager.access(key, b'owner', cancel=True)[0] == 'cancelled'
        assert released.wait(3)
        assert manager.access(key, b'owner') == ('cancelled', None, (), False)
    finally:
        manager.close()
