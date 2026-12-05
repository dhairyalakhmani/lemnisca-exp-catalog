"""Verify the same multipart workflow and recovery path for small and large files."""
import base64
from hashlib import sha256
from io import BytesIO
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from catalog.db import Base, Evidence, Source, UploadJob, Version
from catalog.ingest import uploads
from catalog.ingest.publish import withdraw_source
from catalog.ingest.submit import submit  # Register the intake exception model before fixture bootstrap.
from catalog.ingest.staging import MIB, MAX_OBJECT, MAX_PARTS, part_size


def s3_error(status, code=None):
    return ClientError({'ResponseMetadata': {'HTTPStatusCode': status},
                        'Error': {'Code': code or str(status)}}, 'TestS3')


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.uploads = {}
        self.created = 0
        self.part_calls = []
        self.complete_calls = 0
        self.fail_part = None
        self.crash_part = None
        self.crash_complete = False

    def head_object(self, Bucket, Key, VersionId=None):
        if (Bucket, Key) not in self.objects:
            raise s3_error(404)
        item = self.objects[Bucket, Key]
        assert VersionId in (None, 'v1')
        return {'VersionId': 'v1', 'ContentLength': len(item)}

    def create_multipart_upload(self, Bucket, Key, ChecksumAlgorithm, ChecksumType):
        assert (ChecksumAlgorithm, ChecksumType) == ('SHA256', 'COMPOSITE')
        self.created += 1
        upload_id = str(self.created)
        self.uploads[upload_id] = {}
        return {'UploadId': upload_id}

    def list_parts(self, Bucket, Key, UploadId, PartNumberMarker=0):
        if UploadId not in self.uploads:
            raise s3_error(404, 'NoSuchUpload')
        numbers = sorted(n for n in self.uploads[UploadId] if n > PartNumberMarker)
        return {'Parts': [self.uploads[UploadId][n][1] for n in numbers[:1]],
                'IsTruncated': len(numbers) > 1, 'NextPartNumberMarker': numbers[0] if numbers else 0}

    def upload_part(self, Bucket, Key, UploadId, PartNumber, Body, ContentLength, ChecksumSHA256):
        if PartNumber == self.fail_part:
            self.fail_part = None
            raise s3_error(503)
        data = Body.read()
        assert len(data) == ContentLength
        assert base64.b64encode(sha256(data).digest()).decode() == ChecksumSHA256
        receipt = dict(PartNumber=PartNumber, Size=len(data), ChecksumSHA256=ChecksumSHA256, ETag=str(PartNumber))
        self.uploads[UploadId][PartNumber] = (data, receipt)
        self.part_calls.append(PartNumber)
        if PartNumber == self.crash_part:
            self.crash_part = None
            raise KeyboardInterrupt
        return receipt

    def complete_multipart_upload(self, Bucket, Key, UploadId, MultipartUpload, IfNoneMatch,
                                  ChecksumType, MpuObjectSize):
        assert IfNoneMatch == '*' and ChecksumType == 'COMPOSITE'
        self.complete_calls += 1
        if (Bucket, Key) in self.objects:
            raise s3_error(412)
        chunks = [self.uploads[UploadId][p['PartNumber']][0] for p in MultipartUpload['Parts']]
        assert all(len(chunk) >= 5 * MIB for chunk in chunks[:-1])
        assert sum(map(len, chunks)) == MpuObjectSize
        self.objects[Bucket, Key] = b''.join(chunks)
        del self.uploads[UploadId]
        if self.crash_complete:
            raise KeyboardInterrupt
        return {'VersionId': 'v1'}

    def get_object(self, Bucket, Key, VersionId):
        assert VersionId == 'v1'
        return {'Body': BytesIO(self.objects[Bucket, Key])}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    db = create_engine(f'sqlite:///{tmp_path / "uploads.db"}')
    Base.metadata.create_all(db)
    clock = SimpleNamespace(now=1000)
    monkeypatch.setattr(uploads, 'time', SimpleNamespace(time=lambda: clock.now))
    root, staging = tmp_path / 'incoming', tmp_path / 'staging'
    root.mkdir()
    staging.mkdir()

    def queue(data):
        original = root / 'demo.txt'
        original.write_bytes(data)
        entry = {'id': 'demo', 'scope': 'team', 'title': 'Report', 'file': 'demo.txt',
                 'approved': True, 'evidence': [{'locator': 'line 1', 'text': 'Reviewed report'}]}
        with Session(db) as session, session.begin():
            status = uploads.enqueue(session, root, entry, 'private-test-bucket', staging)
            assert uploads.enqueue(session, root, entry, 'private-test-bucket', staging) == status
        original.unlink()
        assert status.status == 'queued'
        return status.job_id

    return db, clock, staging, queue


@pytest.mark.parametrize('size, parts', [(17, [1]), (21 * MIB, [1, 2, 3])])
def test_unified_pipeline(setup, size, parts):
    db, _, staging, queue = setup
    job_id = queue(b'x' * size)
    s3 = FakeS3()
    assert uploads.run_one(db, s3, staging) == 'complete'
    assert s3.part_calls == parts and s3.created == s3.complete_calls == 1
    assert list(staging.iterdir()) == []
    with Session(db) as session:
        job = session.get(UploadJob, job_id)
        version = session.get(Version, session.get(Source, 'demo').active)
        assert version.attributes['version_id'] == 'v1'
        assert version.attributes['sha256'] == job.checksum
        assert session.scalars(select(Evidence.text)).all() == ['Reviewed report']


@pytest.mark.parametrize('after_completion', [False, True])
def test_crash_reclaims_job_without_resending_accepted_parts(setup, after_completion):
    db, clock, staging, queue = setup
    job_id = queue(b'x' * (17 * MIB))
    s3 = FakeS3()
    s3.crash_complete = after_completion
    s3.crash_part = None if after_completion else 2
    with pytest.raises(KeyboardInterrupt):
        uploads.run_one(db, s3, staging)
    with Session(db) as session:
        assert session.get(Source, 'demo').active is None
        assert session.get(UploadJob, job_id).upload_id == '1'
    assert uploads.run_one(db, s3, staging) is None
    clock.now += uploads.LEASE_SECONDS + 1
    assert uploads.run_one(db, s3, staging) == 'complete'
    assert s3.part_calls == [1, 2, 3] and s3.created == s3.complete_calls == 1


def test_transient_failure_waits_then_retries(setup):
    db, clock, staging, queue = setup
    job_id = queue(b'x' * (9 * MIB))
    s3 = FakeS3()
    s3.fail_part = 2
    assert uploads.run_one(db, s3, staging) == 'queued'
    with Session(db) as session:
        job = session.get(UploadJob, job_id)
        assert job.error == 's3_http_503' and (staging / job_id).exists()
        assert session.get(Source, 'demo').active is None
        retry_at = job.available_at
    assert uploads.run_one(db, s3, staging) is None
    clock.now = retry_at
    assert uploads.run_one(db, s3, staging) == 'complete'
    assert s3.part_calls == [1, 2]


def test_bad_checksum_never_publishes(setup):
    db, _, staging, queue = setup
    job_id = queue(b'good')
    s3 = FakeS3()
    with Session(db) as session:
        job = session.get(UploadJob, job_id)
        s3.objects[job.bucket, job.object_key] = b'fake'
    assert uploads.run_one(db, s3, staging) == 'failed'
    with Session(db) as session:
        assert session.get(Source, 'demo').active is None
        assert session.get(UploadJob, job_id).error == 's3_checksum_mismatch'
    assert uploads.retry_failed(db, job_id)


def test_resubmit_recovers_failed_job_with_missing_spool(setup, monkeypatch):
    from catalog.ingest.submit import submit

    db, clock, staging, _ = setup
    root = staging.parent / 'incoming'
    content = b'Run ID|Status|Run Date\nSYN-01|completed|2026-11-15\n'
    (root / 'register.txt').write_bytes(content)
    monkeypatch.setenv('CATALOG_STAGING_ROOT', str(staging))
    monkeypatch.setenv('CATALOG_RUN_REGISTER_COLLECTIONS', '{"registers":"team"}')

    def submit_one():
        result, = submit(db, root, 'registers', bucket='private-test-bucket')
        return result

    first = submit_one()
    assert first['status'] == 'queued'
    old_id = first['job_id']
    (staging / old_id).unlink()
    work = uploads.claim(db, clock.now)
    assert uploads.finish(db, work, error='FileNotFoundError') == 'failed'

    second = submit_one()
    new_id = second['job_id']
    assert new_id != old_id and second['status'] == 'queued'
    assert second['source_id'] == first['source_id']
    assert (staging / new_id).read_bytes() == content
    assert submit_one() == second
    assert not uploads.retry_failed(db, old_id)
    assert uploads.run_one(db, FakeS3(), staging) == 'complete'
    assert submit_one() == {**second, 'status': 'complete'}
    with Session(db) as session:
        assert session.get(UploadJob, old_id).state == 'failed'
        assert session.get(Source, first['source_id']).active is not None


def test_document_text_is_indexed_only_after_s3_verification(setup, monkeypatch):
    from catalog.ingest.submit import submit

    db, _, staging, _ = setup
    root = staging.parent / 'incoming'
    (root / 'maintenance.txt').write_text('The lobby lights will be replaced on Tuesday.')
    monkeypatch.setenv('CATALOG_STAGING_ROOT', str(staging))
    monkeypatch.setenv('CATALOG_NON_SENSITIVE_DOCUMENT_COLLECTIONS', '{"documents":"team"}')
    result, = submit(db, root, 'documents', bucket='private-test-bucket')
    assert result['status'] == 'queued'
    with Session(db) as session:
        assert session.get(Source, result['source_id']).active is None
        assert session.scalars(select(Evidence)).all() == []
    assert uploads.run_one(db, FakeS3(), staging) == 'complete'
    with Session(db) as session:
        source = session.get(Source, result['source_id'])
        version = session.get(Version, source.active)
        assert version.attributes['coverage'] == 'automatically_extracted_text'
        assert version.attributes['version_id'] == 'v1'
        evidence, = session.scalars(select(Evidence).where(Evidence.version_id == version.id))
        assert evidence.locator == 'line 1' and 'Tuesday' in evidence.text


def test_withdrawal_fences_inflight_worker(setup):
    db, clock, staging, queue = setup
    job_id = queue(b'good')
    work = uploads.claim(db, clock.now)
    with Session(db) as session:
        job = session.get(UploadJob, job_id)
        session.expunge(job)
    receipt = uploads.verified_object(FakeS3(), job, staging / job_id, uploads.checkpoint(db, work))
    with Session(db) as session, session.begin():
        assert withdraw_source(session, 'demo')
    assert uploads.finish(db, work, receipt=receipt) == 'superseded'
    with Session(db) as session:
        assert session.get(Source, 'demo').active is None
        assert session.scalars(select(Evidence)).all() == []


def test_spool_preflight_is_read_only_and_paginated(setup):
    db, _, staging, queue = setup
    old_id = queue(b'obsolete')
    job_id = queue(b'current')
    (staging / old_id).unlink()  # Superseded jobs should not be reported.
    assert uploads.check_spool(db, staging, limit=1) == dict(checked=1, issues=[], next_cursor=None)
    (staging / job_id).write_bytes(b'x')
    result = uploads.check_spool(db, staging)
    assert result['issues'] == [dict(job_id=job_id, state='queued', reason='size_mismatch')]
    assert uploads.check_spool(db, staging, after=job_id)['checked'] == 0
    (staging / job_id).unlink()
    assert uploads.check_spool(db, staging)['issues'][0]['reason'] == 'missing'
    with Session(db) as session:
        job = session.get(UploadJob, job_id)
        assert job.state == 'queued' and job.attempts == 0


def test_part_limits():
    assert part_size(1) >= 5 * MIB
    size = part_size(MAX_OBJECT)
    assert (MAX_OBJECT + size - 1) // size <= MAX_PARTS
    with pytest.raises(ValueError):
        part_size(0)
