"""Test publication against an existing object receipt without AWS writes."""
import base64
from hashlib import sha256
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from catalog.api import create_app
from catalog.db import Base, Source, Version
from catalog.ingest.publish import withdraw_source
from catalog.ingest.stored_evidence import publish_stored


@pytest.fixture
def registered(tmp_path):
    db = create_engine(f'sqlite:///{tmp_path / "catalog.db"}')
    Base.metadata.create_all(db)
    content = b'Equipment maintenance was scheduled for Tuesday.'
    checksum = sha256(content).hexdigest()
    entry = dict(source_id='fixture', catalog_version_id='a' * 64, source_sha256=checksum,
                 approved_non_sensitive=True, evidence=[dict(locator='line 1', text=content.decode())])
    with Session(db) as session, session.begin():
        session.add(Source(id='fixture', scope='maintenance'))
        session.flush()
        session.add(Version(id='a' * 64, source_id='fixture', title='Equipment log', object_key='logs/log.txt',
                            attributes=dict(backend='s3', bucket='test-bucket', version_id='object-v1',
                                            sha256=checksum, size=len(content), coverage='stored_only')))

    def head(**kwargs):
        assert kwargs == dict(Bucket='test-bucket', Key='logs/log.txt', VersionId='object-v1',
                              ExpectedBucketOwner='123456789012', ChecksumMode='ENABLED')
        return dict(VersionId='object-v1', ContentLength=len(content),
                    ChecksumSHA256=base64.b64encode(bytes.fromhex(checksum)).decode())

    return db, entry, SimpleNamespace(head_object=head)


def test_publish_and_resolve_reviewed_content(registered):
    db, entry, s3 = registered
    assert publish_stored(db, s3, entry, bucket='test-bucket', owner='123456789012') == 'published'
    token, denied = 'x' * 32, 'z' * 32
    headers = {'Authorization': f'Bearer {token}'}
    with TestClient(create_app(db, {token: ['maintenance'], denied: ['other']})) as api:
        reply = api.get('/api/v1/search', params={'q': 'Tuesday'}, headers=headers)
        reply.raise_for_status()
        citation, = reply.json()['citations']
        assert citation['locator'] == 'line 1' and citation['excerpt'] == entry['evidence'][0]['text']
        url = '/api/v1/evidence/' + citation['id']
        assert api.get(url, headers=headers).json() == citation
        assert api.get(url, headers={'Authorization': f'Bearer {denied}'}).status_code == 404
    with Session(db) as session, session.begin():
        assert session.get(Version, citation['version_id']).attributes['version_id'] == 'object-v1'
        session.get(Source, 'fixture').active = None
    with pytest.raises(ValueError, match='active version or an unpublished registration'):
        publish_stored(db, s3, entry, bucket='test-bucket', owner='123456789012')


def test_publish_reviewed_excerpt_on_active_structure_revision(registered):
    db, entry, s3 = registered
    with Session(db) as session, session.begin():
        record = session.get(Version, entry['catalog_version_id'])
        record.attributes = {**record.attributes, 'coverage': 'pdf_structure_only'}
        session.get(Source, 'fixture').active = record.id
    assert publish_stored(db, s3, entry, bucket='test-bucket', owner='123456789012') == 'published'
    with Session(db) as session:
        active = session.get(Source, 'fixture').active
        assert active != entry['catalog_version_id']
        assert session.get(Version, active).attributes['version_id'] == 'object-v1'
    with pytest.raises(ValueError, match='active version'):
        publish_stored(db, s3, entry, bucket='test-bucket', owner='123456789012')


@pytest.mark.parametrize('during_verification', [False, True])
def test_withdrawal_blocks_first_publication(registered, during_verification):
    db, entry, s3 = registered

    def withdraw():
        with Session(db) as session, session.begin():
            assert withdraw_source(session, 'fixture')
            assert withdraw_source(session, 'fixture')  # Repeated requests are safe.

    if during_verification:
        head = s3.head_object

        def head_and_withdraw(**kwargs):
            withdraw()
            return head(**kwargs)

        s3.head_object = head_and_withdraw
    else:
        withdraw()
    with pytest.raises(ValueError, match='source is withdrawn'):
        publish_stored(db, s3, entry, bucket='test-bucket', owner='123456789012')
    with Session(db) as session:
        assert session.get(Source, 'fixture').active is None


def test_checksum_mismatch_does_not_publish(registered):
    db, entry, s3 = registered
    head = s3.head_object
    s3.head_object = lambda **kw: {**head(**kw), 'ChecksumSHA256': 'bad'}
    with pytest.raises(ValueError, match='could not be verified'):
        publish_stored(db, s3, entry, bucket='test-bucket', owner='123456789012')
    with Session(db) as session:
        assert session.get(Source, 'fixture').active is None


def test_approval_required_before_s3(registered):
    db, entry, _ = registered
    with pytest.raises(ValueError, match='approval is required'):
        publish_stored(db, None, {**entry, 'approved_non_sensitive': False},
                       bucket='test-bucket', owner='123456789012')
