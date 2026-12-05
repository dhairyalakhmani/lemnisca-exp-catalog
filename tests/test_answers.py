"""Exercise cited answers over synthetic administrative evidence without a model call."""
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from catalog import api
from catalog.db import Base, Evidence
from catalog.ingest.publish import publish, withdraw_source


def test_hosted_configuration_budgets_payload_and_discards_refusals(monkeypatch):
    import sys
    from types import SimpleNamespace

    from catalog.answers import configuration

    calls = []

    def create(**request):
        calls.append(request)
        return SimpleNamespace(stop_reason='refusal', content=[SimpleNamespace(type='text', text='ignored')])

    def client(**options):
        assert options == {'timeout': 12.0, 'max_retries': 0}
        return SimpleNamespace(messages=SimpleNamespace(create=create))

    class SDKError(Exception):
        pass

    monkeypatch.setitem(sys.modules, 'anthropic', SimpleNamespace(
        Anthropic=client, APIStatusError=SDKError, APIConnectionError=SDKError))
    monkeypatch.setenv('CATALOG_ENABLE_HOSTED_ANSWERS', '1')
    monkeypatch.setenv('CATALOG_HOSTED_ANSWER_EVIDENCE', json.dumps(['a' * 64]))
    choose, ids = configuration()
    assert ids == {'a' * 64}
    assert choose('When is inspection?', ['Inspection is Tuesday.']) is None
    request, = calls
    message, = request['messages']
    assert json.loads(message['content']) == {'question': 'When is inspection?',
                                              'excerpts': [{'ref': 1, 'text': 'Inspection is Tuesday.'}]}
    assert request['max_tokens'] == 2048


@pytest.mark.parametrize('scenario', ['valid', 'invented', 'no_answer', 'withdrawn', 'failure', 'disabled'])
def test_cited_answer(tmp_path, monkeypatch, scenario):
    db = create_engine(f'sqlite:///{tmp_path / "catalog.db"}')
    Base.metadata.create_all(db)
    root = tmp_path / 'input'
    root.mkdir()
    quote = 'The elevator inspection is scheduled for Tuesday.'
    (root / 'report.txt').write_text(quote)
    with Session(db) as session, session.begin():
        for source, scope, excerpt in [('visible', 'ops', quote), ('restricted', 'other', 'Elevator inspection is confidential.'),
                                       ('not-approved-for-model', 'ops', 'Elevator equipment inventory.')]:
            publish(session, root, tmp_path / 'store', {
                'id': source, 'scope': scope, 'file': 'report.txt', 'title': 'Equipment log', 'approved': True,
                'evidence': [{'locator': 'line 1', 'text': excerpt}],
            })
    with Session(db) as session:
        evidence_id = session.scalar(select(Evidence.id).where(Evidence.text == quote))
        restricted_id = session.scalar(select(Evidence.id).where(Evidence.text.contains('confidential')))
    calls = []

    def choose(question, excerpts):
        calls.append(question)
        assert excerpts == [quote]
        if scenario == 'withdrawn':
            with Session(db) as session, session.begin():
                assert withdraw_source(session, 'visible')
        if scenario == 'failure':
            return None
        selected = 'The inspection is on Friday.' if scenario == 'invented' else quote
        return json.dumps({'quotes': [] if scenario == 'no_answer' else [{'ref': 1, 'quote': selected}]})

    monkeypatch.setattr(api, 'answer_configuration', lambda: (
        None if scenario == 'disabled' else choose, {evidence_id, restricted_id}))
    token = 'a' * 32
    headers = {'Authorization': f'Bearer {token}'}
    with TestClient(api.create_app(db, {token: ['ops']})) as client:
        url = '/api/v1/chat'
        assert client.post(url, json={'question': 'bananabicycles'}, headers=headers).json()['answer'] == []
        assert not calls
        reply = client.post(url, json={'question': 'When is the elevator inspection?'}, headers=headers)
        assert reply.status_code == 200
        body = reply.json()
        if scenario == 'valid':
            assert body['status'] == 'answered'
            assert body['answer'] == [{'quote': quote, 'evidence_id': evidence_id}]
            citation, = body['citations']
            assert client.get(f'/api/v1/evidence/{evidence_id}', headers=headers).json() == citation
        else:
            assert body['answer'] == []
            if scenario in ('no_answer', 'withdrawn'):
                assert body['status'] == 'insufficient_evidence' and body['citations'] == []
            else:
                assert body['status'] == 'matches'
        assert len(calls) == (0 if scenario == 'disabled' else 1)
