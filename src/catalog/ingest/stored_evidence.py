"""Publish reviewed non-sensitive excerpts against an existing S3 object version."""
import base64
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from catalog.db import Source, SourceWithdrawal, UploadIntent, Version
from catalog.ingest.publish import KEY, activate, lock_source


def publish_stored(db, s3, entry, *, bucket, owner):
    """Verify the pinned original without downloading it or activating unreviewed content."""
    if entry.get('approved_non_sensitive') is not True:
        raise ValueError('explicit non-sensitive evidence approval is required')
    source_id, revision, expected = (entry[k] for k in ('source_id', 'catalog_version_id', 'source_sha256'))
    if not KEY.fullmatch(source_id) or any(not re.fullmatch(r'[0-9a-f]{64}', x) for x in (revision, expected)):
        raise ValueError('invalid source ID, catalog version, or checksum')
    excerpts = entry['evidence']
    if not isinstance(excerpts, list) or not 1 <= len(excerpts) <= 1000:
        raise ValueError('expected 1–1000 reviewed excerpts')
    clean, locators = [], set()
    for item in excerpts:
        locator, text = item['locator'], item['text']
        if (not isinstance(locator, str) or not isinstance(text, str)
                or not 1 <= len(locator.strip()) <= 300 or not 1 <= len(text.strip()) <= 4000
                or locator in locators):
            raise ValueError('invalid or duplicate excerpt locator')
        locators.add(locator)
        clean.append(dict(locator=locator, text=text))
    with Session(db) as session:
        source = session.get(Source, source_id)
        record = session.get(Version, revision)
        if source is None or record is None or record.source_id != source_id:
            raise ValueError('catalog version does not belong to source')
        prior, scope = source.active, source.scope
        attrs, title, key = dict(record.attributes), record.title, record.object_key
    if attrs.get('backend') != 's3' or attrs.get('bucket') != bucket or attrs.get('sha256') != expected:
        raise ValueError('registered S3 original does not match approval')
    if attrs.get('coverage') not in {'stored_only', 'file_metadata_only', 'workbook_structure_only',
                                    'pdf_structure_only', 'reviewed_non_sensitive_content'}:
        raise ValueError('expected an adopted sample record; use regular publication for other sources')
    object_version = attrs.get('version_id')
    if not object_version or object_version == 'null':
        raise ValueError('registered original has no S3 version')
    head = s3.head_object(Bucket=bucket, Key=key, VersionId=object_version,
                          ExpectedBucketOwner=owner, ChecksumMode='ENABLED')
    checksum = base64.b64encode(bytes.fromhex(expected)).decode('ascii')
    if (head.get('VersionId') != object_version or head.get('ContentLength') != attrs.get('size')
            or head.get('ChecksumType') == 'COMPOSITE' or head.get('ChecksumSHA256') != checksum):
        raise ValueError('S3 object version, size, or full SHA-256 could not be verified')
    with Session(db) as session, session.begin():
        source = lock_source(session, source_id)
        if source is None or source.scope != scope or source.active != prior:
            raise ValueError('source changed while verifying S3')
        if session.get(SourceWithdrawal, source_id) is not None:
            raise ValueError('source is withdrawn')
        if session.get(UploadIntent, source_id) is not None:
            raise ValueError('source has an upload intent; use the existing publication workflow')
        if prior != revision:
            # Allow a never-published registration, but do not undo a withdrawal.
            history = session.scalar(select(Version.id).where(
                Version.source_id == source_id, Version.id != revision).limit(1))
            if prior is not None or history is not None or attrs.get('coverage') != 'stored_only':
                raise ValueError('approval must target the active version or an unpublished registration')
        return activate(session, source, dict(id=source_id, scope=scope, title=title, evidence=clean),
                        key, {**attrs, 'coverage': 'reviewed_non_sensitive_content'})
