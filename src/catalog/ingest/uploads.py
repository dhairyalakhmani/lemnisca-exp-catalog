"""Queue reviewed originals, verify versioned S3 objects, and publish after recovery-safe upload."""

import base64
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
import random
import tempfile
import time
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError, ConnectionError, HTTPClientError
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from catalog.db import SourceWithdrawal, UploadIntent, UploadJob
from catalog.ingest.publish import activate, digest, lock_source, reviewed_input, verify_reviewed_hash
from catalog.ingest.staging import CHUNK, configured_root, stage

MAX_ATTEMPTS = 8
LEASE_SECONDS = 180


class VerificationError(Exception):
    """The staged bytes or the S3 object did not satisfy the publish contract."""


@dataclass(frozen=True)
class Claim:
    job_id: str
    lease: str
    attempt: int


@dataclass(frozen=True)
class Submission:
    status: str
    job_id: str | None = None


def enqueue(session, root, entry, bucket, staging=None, *, allow_restore=False):
    reviewed = reviewed_input(root, entry)
    if reviewed is None:
        return Submission('skipped: not approved or incomplete')
    approval, original = reviewed
    if not allow_restore and session.get(SourceWithdrawal, approval['id']) is not None:
        return Submission('withdrawn')
    staging = staging if staging is not None else configured_root()
    if staging.is_relative_to(root) or root.is_relative_to(staging):
        raise ValueError('input and staging roots must be separate')
    job_id = uuid4().hex
    size, checksum, parts = stage(original, staging, job_id)
    try:
        verify_reviewed_hash(approval, checksum)
    except ValueError:
        (staging / job_id).unlink(missing_ok=True)
        raise
    scope_hash = digest(approval['scope'].encode())[:32]
    key = f'originals/{scope_hash}/{checksum}'
    source = lock_source(session, approval['id'], approval['scope'])
    # Recheck under the same source lock as withdraw_source: staging can be slow.
    if not allow_restore and session.get(SourceWithdrawal, source.id) is not None:
        (staging / job_id).unlink(missing_ok=True)
        return Submission('withdrawn')
    intent = session.get(UploadIntent, source.id)
    if intent:
        current = session.get(UploadJob, intent.job_id, with_for_update=True)
        if (current.state in ('queued', 'uploading', 'complete')
                and (current.bucket, current.object_key, current.approval) == (bucket, key, approval)):
            (staging / job_id).unlink()
            return Submission(current.state, current.id)
        # A failed job's spool may be missing or corrupt. Keep its history but
        # use the newly synced bytes and a fresh retry budget for the new intent.
    session.add(UploadJob(id=job_id, source_id=source.id, bucket=bucket, object_key=key,
                          checksum=checksum, size=size, part_size=parts, approval=approval,
                          state='queued', available_at=time.time()))
    session.flush()
    if intent:
        intent.job_id = job_id
    else:
        session.add(UploadIntent(source_id=source.id, job_id=job_id))
    return Submission('queued', job_id)


def claim(db, now):
    # Compare-and-swap on the ready row, including when a former lease has expired.
    with Session(db) as session, session.begin():
        ready = UploadJob.state.in_(('queued', 'uploading')) & (UploadJob.available_at <= now)
        session.execute(update(UploadJob).where(ready, UploadJob.attempts >= MAX_ATTEMPTS)
                        .values(state='failed', error='attempt_limit', lease=None))
        candidate = (select(UploadJob.id).where(ready, UploadJob.attempts < MAX_ATTEMPTS)
                     .order_by(UploadJob.available_at, UploadJob.id).limit(1).scalar_subquery())
        lease = uuid4().hex
        row = session.execute(update(UploadJob).where(UploadJob.id == candidate, ready)
                              .values(state='uploading', lease=lease, available_at=now + LEASE_SECONDS,
                                      attempts=UploadJob.attempts + 1)
                              .returning(UploadJob.id, UploadJob.attempts)).one_or_none()
        return Claim(row.id, lease, row.attempts) if row else None


class LeaseLost(Exception):
    """Another worker owns the job now."""


def http_status(error):
    return error.response.get('ResponseMetadata', {}).get('HTTPStatusCode', 0)


def pulse(db, work, **values):
    with Session(db) as session, session.begin():
        result = session.execute(update(UploadJob).where(
            UploadJob.id == work.job_id, UploadJob.state == 'uploading', UploadJob.lease == work.lease
        ).values(available_at=time.time() + LEASE_SECONDS, **values))
        if result.rowcount != 1:
            raise LeaseLost


def checkpoint(db, work):
    next_renewal = 0

    def renew(force=False, **values):
        nonlocal next_renewal
        if force or values or time.time() >= next_renewal:
            pulse(db, work, **values)
            next_renewal = time.time() + LEASE_SECONDS / 3

    return renew


def multipart(s3, identity, job, path, renew):
    upload_id = job.upload_id
    if not upload_id:
        renew(force=True)
        result = s3.create_multipart_upload(**identity, ChecksumAlgorithm='SHA256', ChecksumType='COMPOSITE')
        upload_id = result['UploadId']
        renew(upload_id=upload_id)
    target = dict(identity, UploadId=upload_id)
    try:
        existing, marker = {}, {}
        while True:
            renew()
            page = s3.list_parts(**target, **marker)
            existing.update((part['PartNumber'], part) for part in page.get('Parts', []))
            if not page.get('IsTruncated'):
                break
            marker = {'PartNumberMarker': page['NextPartNumberMarker']}
        completed, whole, offset = [], sha256(), 0
        with path.open('rb') as original:
            while offset < job.size:
                size = min(job.part_size, job.size - offset)
                number = len(completed) + 1
                checksum = sha256()
                # Use a seekable scratch file for the SDK, with bounded memory per worker.
                with tempfile.TemporaryFile(dir=path.parent) as body:
                    remaining = size
                    while remaining:
                        renew()
                        chunk = original.read(min(CHUNK, remaining))
                        if not chunk:
                            raise VerificationError('staged_bytes_mismatch')
                        checksum.update(chunk)
                        whole.update(chunk)
                        body.write(chunk)
                        remaining -= len(chunk)
                    encoded = base64.b64encode(checksum.digest()).decode('ascii')
                    part = existing.get(number, {})
                    if part.get('Size') != size or part.get('ChecksumSHA256') != encoded:
                        body.seek(0)
                        renew(force=True)
                        part = s3.upload_part(**target, PartNumber=number, Body=body,
                                              ContentLength=size, ChecksumSHA256=encoded)
                        if part.get('ChecksumSHA256') != encoded:
                            raise VerificationError('s3_part_checksum_mismatch')
                    completed.append(dict(PartNumber=number, ETag=part['ETag'], ChecksumSHA256=encoded))
                offset += size
            if original.read(1) or whole.hexdigest() != job.checksum:
                raise VerificationError('staged_bytes_mismatch')
        renew(force=True)
        return s3.complete_multipart_upload(**target, MultipartUpload={'Parts': completed},
                                            IfNoneMatch='*', ChecksumType='COMPOSITE', MpuObjectSize=job.size)
    except ClientError as error:
        if error.response.get('Error', {}).get('Code') == 'NoSuchUpload' or http_status(error) == 409:
            # S3 requires a new upload after a conditional completion conflict.
            renew(upload_id=None)
        raise


def verified_object(s3, job, path, renew):
    identity = {'Bucket': job.bucket, 'Key': job.object_key}
    try:
        head = s3.head_object(**identity)
    except ClientError as error:
        if http_status(error) != 404:
            raise
        try:
            result = multipart(s3, identity, job, path, renew)
        except ClientError as conflict:
            if http_status(conflict) != 412 and conflict.response.get('Error', {}).get('Code') != 'NoSuchUpload':
                raise
            try:
                head = s3.head_object(**identity)
            except ClientError as missing:
                if http_status(missing) == 404:
                    raise conflict from missing
                raise
        else:
            version = result.get('VersionId')
            if not version or version == 'null':
                raise VerificationError('bucket_versioning_required')
            head = s3.head_object(**identity, VersionId=version)
    version = head.get('VersionId')
    if not version or version == 'null':
        raise VerificationError('bucket_versioning_required')
    if head.get('ContentLength') != job.size:
        raise VerificationError('s3_size_mismatch')
    # Multipart SHA-256 is composite; verify the full checksum against the exact stored version.
    response = s3.get_object(**identity, VersionId=version)
    checksum, size = sha256(), 0
    with closing(response['Body']) as body:
        while chunk := body.read(CHUNK):
            renew()
            size += len(chunk)
            if size > job.size:
                raise VerificationError('s3_size_mismatch')
            checksum.update(chunk)
    if size != job.size or checksum.hexdigest() != job.checksum:
        raise VerificationError('s3_checksum_mismatch')
    return {'backend': 's3', 'bucket': job.bucket, 'version_id': version,
            'sha256': job.checksum, 'size': job.size}


def finish(db, work, receipt=None, error=None, transient=False):
    with Session(db) as session, session.begin():
        source_id = session.scalar(select(UploadJob.source_id).where(UploadJob.id == work.job_id))
        source = lock_source(session, source_id)
        job = session.scalar(select(UploadJob).where(UploadJob.id == work.job_id).with_for_update())
        if job.state != 'uploading' or job.lease != work.lease:
            return 'lease_lost'
        intent = session.get(UploadIntent, source_id)
        if not intent or intent.job_id != job.id:
            job.state = 'superseded'
        elif receipt is not None:
            activate(session, source, job.approval, job.object_key, receipt)
            job.state = 'complete'
        elif transient and work.attempt < MAX_ATTEMPTS:
            job.state = 'queued'
            job.available_at = time.time() + min(300, 2 ** work.attempt) + random.random()
        else:
            job.state = 'failed'
        job.error, job.lease = error, None
        return job.state


def run_one(db, s3, staging=None):
    work = claim(db, time.time())
    if work is None:
        return None
    try:
        with Session(db) as session:
            job = session.get(UploadJob, work.job_id)
            if job.lease != work.lease:
                return 'lease_lost'
            # Release the database connection before making network calls.
            session.expunge(job)
        root = staging if staging is not None else configured_root()
        path = root / work.job_id
        receipt = verified_object(s3, job, path, checkpoint(db, work))
    except LeaseLost:
        return 'lease_lost'
    except OSError as error:
        return finish(db, work, error=type(error).__name__, transient=True)
    except VerificationError as error:
        return finish(db, work, error=str(error))
    except ClientError as error:
        status = error.response.get('ResponseMetadata', {}).get('HTTPStatusCode', 0)
        retry = (status in (408, 409, 412, 429) or status >= 500
                 or error.response.get('Error', {}).get('Code') == 'NoSuchUpload')
        return finish(db, work, error=f's3_http_{status}', transient=retry)
    except BotoCoreError as error:
        return finish(db, work, error=type(error).__name__,
                      transient=isinstance(error, (ConnectionError, HTTPClientError)))
    state = finish(db, work, receipt=receipt)
    if state in ('complete', 'superseded'):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass  # The commit succeeded; leftover staging can be reclaimed offline.
    return state


def check_spool(db, staging, *, limit=100, after=None):
    """Inspect one page of current unfinished intents without changing queue state."""
    import re
    import stat

    if not 1 <= limit <= 200 or (after is not None and not re.fullmatch(r'[0-9a-f]{32}', after)):
        raise ValueError('limit must be 1–200 and cursor must be a job ID')
    stmt = (select(UploadJob.id, UploadJob.state, UploadJob.size)
            .join(UploadIntent, UploadIntent.job_id == UploadJob.id)
            .where(UploadJob.state.in_(('queued', 'uploading', 'failed'))).order_by(UploadJob.id))
    if after is not None:
        stmt = stmt.where(UploadJob.id > after)
    with Session(db) as session:
        rows = session.execute(stmt.limit(limit + 1)).all()
    issues = []
    for job_id, state, size in rows[:limit]:
        try:
            observed = (staging / job_id).lstat()
        except FileNotFoundError:
            reason = 'missing'
        except OSError:
            reason = 'unreadable'
        else:
            if stat.S_ISREG(observed.st_mode) and observed.st_size == size:
                continue
            reason = 'not_regular' if not stat.S_ISREG(observed.st_mode) else 'size_mismatch'
        issues.append(dict(job_id=job_id, state=state, reason=reason))
    return dict(checked=min(len(rows), limit), issues=issues,
                next_cursor=rows[limit - 1].id if len(rows) > limit else None)


def retry_failed(db, job_id):
    """Requeue retained staging after the operator fixes a terminal error."""
    with Session(db) as session, session.begin():
        source_id = session.scalar(select(UploadJob.source_id).where(UploadJob.id == job_id))
        if source_id is None:
            return False
        lock_source(session, source_id)
        intent = session.get(UploadIntent, source_id)
        if not intent or intent.job_id != job_id:
            return False
        result = session.execute(update(UploadJob).where(UploadJob.id == job_id, UploadJob.state == 'failed')
                                 .values(state='queued', attempts=0, error=None, lease=None,
                                         available_at=time.time()))
        return result.rowcount == 1


def worker(db, once=False):
    import boto3
    from botocore.config import Config

    s3 = boto3.client('s3', config=Config(connect_timeout=5, read_timeout=30,
                                         retries={'total_max_attempts': 1}))
    while True:
        state = run_one(db, s3)
        if state:
            print(state, flush=True)
        if once:
            return
        if state is None:
            time.sleep(2)
