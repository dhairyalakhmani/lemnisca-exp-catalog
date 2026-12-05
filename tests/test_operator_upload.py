"""Verify browser upload permissions and the live catalog contract."""
import base64

from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from catalog.api import create_app
from catalog.db import Base


def test_reviewed_upload_is_searchable_and_operator_only(tmp_path, monkeypatch):
    monkeypatch.setenv('CATALOG_OPERATOR_UPLOAD_BACKEND', 'local')
    monkeypatch.setenv('CATALOG_PRIVATE_ROOT', str(tmp_path / 'private'))
    monkeypatch.setenv('CATALOG_ENABLE_HOSTED_ANSWERS', '0')
    db = create_engine(f'sqlite:///{tmp_path / "catalog.db"}')
    Base.metadata.create_all(db)
    reader, operator, outsider = 'r' * 32, 'o' * 32, 'x' * 32
    app = create_app(db, {reader: ['ops'], operator: ['ops', 'catalog-operator'], outsider: ['other']})

    def auth(token):
        return {'Authorization': f'Bearer {token}'}

    excerpt = 'The elevator inspection moved to Tuesday.'
    data = {'source_id': 'facility-log', 'scope': 'ops', 'title': 'Facilities log',
            'filename': 'log.txt', 'original_base64': base64.b64encode(excerpt.encode()).decode(),
            'approved': True, 'evidence': [{'locator': 'line 1', 'text': excerpt}]}
    with TestClient(app) as client:
        url = '/api/v1/operator/uploads'
        assert client.get('/api/v1/session', headers=auth(reader)).json()['upload_scopes'] == []
        assert client.get('/api/v1/session', headers=auth(operator)).json()['upload_scopes'] == ['ops']
        assert client.post(url, json=data).status_code == 401
        assert client.post(url, headers=auth(reader), json=data).status_code == 403
        assert client.post(url, headers=auth(operator), json={**data, 'scope': 'other'}).status_code == 403
        assert client.post(url, headers=auth(operator), json={**data, 'approved': False}).status_code == 422
        response = client.post(url, headers=auth(operator), json=data)
        assert response.status_code == 201 and response.json()['status'] == 'published'
        query = {'question': 'elevator inspection'}
        result = client.post('/api/v1/chat', headers=auth(reader), json=query).json()
        citation, = result['citations']
        assert citation['excerpt'] == excerpt and citation['locator'] == 'line 1'
        citation_path = '/api/v1/evidence/' + citation['id']
        assert client.get(citation_path, headers=auth(reader)).json() == citation
        assert client.get(citation_path, headers=auth(outsider)).status_code == 404
        specification = client.get('/openapi.json').json()
        assert url in specification['paths']
