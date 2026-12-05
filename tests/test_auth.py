"""Exercise catalog authorization against synthetic identities and evidence only."""
import json
from time import monotonic, sleep

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from catalog.api import create_app
from catalog.db import Base, Evidence, RunFact, Source, Version


SECRET = '42' * 32  # Synthetic only.
TOKEN = 'dev-token-' + 'x' * 24
URL = '/api/v1/search?q=reactor'


@pytest.fixture(autouse=True)
def clean_auth_settings(monkeypatch):
    for name in ('CATALOG_GATEWAY_SECRET', 'CATALOG_GATEWAY_PRINCIPALS', 'CATALOG_ENABLE_STATIC_TOKENS',
                 'CATALOG_ACCESS_KEYS', 'CATALOG_EMBEDDING_MODEL_DIR'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('CATALOG_DEEP_SEARCH_SOURCES', '["team-a", "team-b"]')


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f'sqlite:///{tmp_path / "auth.sqlite"}')
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session, session.begin():
            for suffix, run_id in (('a', 'RUN-101'), ('b', 'RUN-102')):
                source, version, evidence = f'team-{suffix}', f'v-{suffix}', f'e-{suffix}'
                session.add(Source(id=source, active=version, scope=source))
                session.add(Version(id=version, source_id=source, title='Synthetic log',
                                    object_key=f'synthetic-{suffix}', attributes={}))
                session.add(Evidence(id=evidence, version_id=version, locator='line 1', text='Reactor downtime.'))
                session.add(RunFact(run_id=run_id,
                                    evidence_id=evidence, kind='status', status='completed'))
        yield engine
    finally:
        engine.dispose()


def configure_gateway(monkeypatch, staff_scopes=None):
    monkeypatch.setenv('CATALOG_GATEWAY_SECRET', SECRET)
    monkeypatch.setenv('CATALOG_GATEWAY_PRINCIPALS', json.dumps({
        'staff': {'subject-1': ['team-a'] if staff_scopes is None else staff_scopes, 'peer': ['team-a']},
        'integration': {'subject-1': ['team-b']},
    }))


def gateway(kind='staff', subject='subject-1', secret=SECRET):
    return {'X-Catalog-Gateway-Secret': secret, 'X-Catalog-Principal-Kind': kind, 'X-Catalog-Principal-Id': subject}


def test_gateway_maps_staff_and_integration_to_explicit_scopes(db, monkeypatch):
    configure_gateway(monkeypatch)
    with TestClient(create_app(db)) as client:
        assert client.get(URL).status_code == 401
        staff, integration = gateway(), gateway(kind='integration')
        assert [c['source_id'] for c in client.get(URL, headers=staff).json()['citations']] == ['team-a']
        assert [c['source_id'] for c in client.get(URL, headers=integration).json()['citations']] == ['team-b']
        assert client.get(URL + '&source_id=team-b', headers=staff).json()['citations'] == []
        assert client.get('/api/v1/evidence/e-a', headers=staff).status_code == 200
        assert client.get('/api/v1/evidence/e-a', headers=integration).status_code == 404
        assert client.get('/api/v1/runs/RUN-101', headers=staff).status_code == 200
        assert client.get('/api/v1/runs/RUN-101', headers=integration).status_code == 404
        denied = client.post('/api/v1/chat', headers=staff,
                             json={'question': 'reactor', 'source_id': 'team-b'})
        assert denied.json()['citations'] == []
        # A caller cannot declare permissions via arbitrary extra headers.
        forged = {**staff, 'X-Catalog-Scopes': 'team-b'}
        assert client.get('/api/v1/evidence/e-b', headers=forged).status_code == 404
        assert 'id="token"' not in client.get('/').text


def test_gateway_requires_authenticated_unambiguous_forwarding(db, monkeypatch):
    configure_gateway(monkeypatch)
    static = {'Authorization': f'Bearer {TOKEN}'}
    with TestClient(create_app(db, {TOKEN: ['team-b']})) as client:
        assert client.get(URL, headers=static).status_code == 200
        for headers in (
            gateway(secret='43' * 32), gateway(kind='admin'), gateway(subject='not-mapped'),
            {'X-Catalog-Principal-Id': 'subject-1'},
            {**static, 'X-Catalog-Principal-Id': 'subject-1'}, {**static, **gateway()},
            [*gateway().items(), ('X-Catalog-Principal-Id', 'peer')],
            [*static.items(), ('Authorization', 'Bearer other')],
        ):
            response = client.get(URL, headers=headers)
            assert response.status_code == 401
            assert response.headers['Cache-Control'] == 'no-store'
            assert SECRET not in response.text and TOKEN not in response.text


def test_static_environment_requires_explicit_opt_in(db, monkeypatch):
    monkeypatch.setenv('CATALOG_ACCESS_KEYS', json.dumps({TOKEN: ['team-a']}))
    with pytest.raises(ValueError, match='explicitly enable static'):
        create_app(db)
    configure_gateway(monkeypatch)
    headers = {'Authorization': f'Bearer {TOKEN}'}
    with TestClient(create_app(db)) as client:
        assert client.get(URL, headers=headers).status_code == 401
    monkeypatch.delenv('CATALOG_GATEWAY_SECRET')
    monkeypatch.delenv('CATALOG_GATEWAY_PRINCIPALS')
    monkeypatch.setenv('CATALOG_ENABLE_STATIC_TOKENS', '1')
    with TestClient(create_app(db)) as client:
        assert client.get(URL, headers=headers).status_code == 200
        assert 'id="token"' in client.get('/').text


@pytest.mark.parametrize(('settings', 'setting'), [
    ({'CATALOG_GATEWAY_SECRET': SECRET}, 'CATALOG_GATEWAY_PRINCIPALS'),
    ({'CATALOG_GATEWAY_PRINCIPALS': '{}'}, 'CATALOG_GATEWAY_SECRET'),
    ({'CATALOG_GATEWAY_SECRET': 'too-short'}, 'CATALOG_GATEWAY_SECRET'),
    ({'CATALOG_GATEWAY_SECRET': SECRET, 'CATALOG_GATEWAY_PRINCIPALS': '{"admin":{"x":["team-a"]}}'},
     'CATALOG_GATEWAY_PRINCIPALS'),
    ({'CATALOG_GATEWAY_SECRET': SECRET, 'CATALOG_GATEWAY_PRINCIPALS': '{"staff":{"x":[]}}'},
     'CATALOG_GATEWAY_PRINCIPALS'),
    ({'CATALOG_GATEWAY_SECRET': SECRET,
      'CATALOG_GATEWAY_PRINCIPALS': '{"staff":{"x":["team-a"],"x":["team-b"]}}'},
     'CATALOG_GATEWAY_PRINCIPALS'),
    ({'CATALOG_ENABLE_STATIC_TOKENS': 'yes'}, 'CATALOG_ENABLE_STATIC_TOKENS'),
    ({'CATALOG_ENABLE_STATIC_TOKENS': '1'}, 'CATALOG_ACCESS_KEYS'),
])
def test_invalid_configuration_fails_closed(db, monkeypatch, settings, setting):
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=setting):
        create_app(db)


def test_deep_search_owner_is_identity_and_submission_permissions(db, monkeypatch):
    configure_gateway(monkeypatch)
    staff = gateway()
    with TestClient(create_app(db)) as client:
        started = client.post('/api/v1/deep-searches', headers=staff, json={'question': 'reactor'})
        assert started.status_code == 202
        url = f'/api/v1/deep-searches/{started.json()["id"]}'
        for other in (gateway(subject='peer'), gateway(kind='integration')):
            assert client.get(url, headers=other).status_code == 404
            assert client.delete(url, headers=other).status_code == 404
        deadline = monotonic() + 3
        while True:
            result = client.get(url, headers=gateway()).json()
            if result['state'] not in ('queued', 'running') or monotonic() >= deadline:
                break
            sleep(0.01)
        assert result['state'] == 'complete'
        assert [c['source_id'] for c in result['citations']] == ['team-a']

        # Share the actual job manager across fresh auth configurations to isolate
        # the ownership check from normal startup clearing all in-memory jobs.
        for scopes in (['team-a', 'team-b'], ['team-b']):
            configure_gateway(monkeypatch, staff_scopes=scopes)
            app = create_app(db)
            app.state.deep = client.app.state.deep
            current = TestClient(app)  # Don't restart the shared manager via lifespan.
            try:
                assert current.get(url, headers=staff).status_code == 404
                assert current.delete(url, headers=staff).status_code == 404
            finally:
                current.close()

        # Reapplying scope checks also denies evidence moved to a hidden scope.
        with Session(db) as session, session.begin():
            session.get(Source, 'team-a').scope = 'team-b'
        assert client.get(url, headers=staff).json()['citations'] == []
