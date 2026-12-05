"""Bounded, authenticated browser ingestion of originals and manually reviewed evidence."""
from base64 import b64decode
from binascii import Error
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from catalog.db import Source, UploadJob
from catalog.ingest.publish import KEY, digest, publish

OPERATOR = 'catalog-operator'
MAX_ORIGINAL = 4 * 1024 * 1024
MAX_BODY = 8 * 1024 * 1024


class ReviewedExcerpt(BaseModel):
    model_config = ConfigDict(extra='forbid')
    locator: str = Field(min_length=1, max_length=300)
    text: str = Field(min_length=1, max_length=4000)


class ReviewedFact(BaseModel):
    model_config = ConfigDict(extra='forbid')
    run_id: str = Field(max_length=128)
    kind: Literal['status', 'run_date']
    value: str = Field(max_length=20)
    locator: str = Field(max_length=300)


class ReviewedUpload(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source_id: str = Field(min_length=1, max_length=128)
    scope: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=300)
    filename: str = Field(min_length=1, max_length=240)
    original_base64: str = Field(max_length=4 * ((MAX_ORIGINAL + 2) // 3))
    approved: Literal[True]
    evidence: list[ReviewedExcerpt] = Field(min_length=1, max_length=100)
    run_facts: list[ReviewedFact] = Field(default_factory=list, max_length=200)


def upload_schema():
    schema = ReviewedUpload.model_json_schema()
    definitions = schema.pop('$defs', {})

    def inline(node):
        if isinstance(node, list):
            return [inline(item) for item in node]
        if isinstance(node, dict):
            if '$ref' in node:
                return inline(definitions[node['$ref'].rsplit('/', 1)[-1]])
            return {key: inline(value) for key, value in node.items()}
        return node

    return inline(schema)


class UploadReply(BaseModel):
    source_id: str
    status: str
    job_id: str | None = None


class OperatorUploads:
    def __init__(self, db):
        self.db = db
        self.backend = os.getenv('CATALOG_OPERATOR_UPLOAD_BACKEND', '')
        self.storage = self.bucket = None
        if self.backend == 'local':
            self.storage = Path(os.environ['CATALOG_PRIVATE_ROOT']).resolve()
        elif self.backend == 's3':
            self.bucket = os.environ['CATALOG_S3_BUCKET']
            if not re.fullmatch(r'[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]', self.bucket):
                raise ValueError('Configure the approved S3 bucket')
        elif self.backend:
            raise ValueError('Operator upload backend must be local or s3')

    def scopes(self, access):
        if not self.backend or OPERATOR not in access.scopes:
            return []
        return [scope for scope in access.scopes if scope != OPERATOR and KEY.fullmatch(scope)]

    def submit(self, access, body):
        if body.scope not in self.scopes(access):
            raise HTTPException(403, 'Operator access is required for this collection')
        filename = body.filename
        if not filename.isprintable() or any(c in filename for c in '/\\:') or not filename.strip(' .'):
            raise HTTPException(422, 'Provide a plain filename')
        if filename.lower().endswith('.crdownload'):
            raise HTTPException(422, 'Incomplete downloads cannot be published')
        try:
            original = b64decode(body.original_base64, validate=True)
        except (Error, ValueError):
            raise HTTPException(422, 'Original data is not valid base64') from None
        if not 0 < len(original) <= MAX_ORIGINAL:
            raise HTTPException(422, 'Original must be nonempty and no larger than 4 MiB')
        # Never use the supplied filename as a filesystem path or parse the original bytes.
        manifest = dict(id=body.source_id, scope=body.scope, title=body.title, file='original.bin',
                        approved=True, source_sha256=digest(original),
                        evidence=[item.model_dump() for item in body.evidence],
                        run_facts=[item.model_dump() for item in body.run_facts])
        try:
            with TemporaryDirectory(prefix='catalog-operator-') as directory:
                root = Path(directory).resolve()
                (root / manifest['file']).write_bytes(original)
                with Session(self.db) as session, session.begin():
                    if self.backend == 's3':
                        from catalog.ingest.uploads import enqueue
                        result = enqueue(session, root, manifest, self.bucket)
                        status, job_id = result.status, result.job_id
                    else:
                        status, job_id = publish(session, root, self.storage, manifest), None
        except ValueError:
            raise HTTPException(422, 'Invalid evidence, source ID, facts, or source scope') from None
        except OSError:
            raise HTTPException(503, 'Upload storage is temporarily unavailable') from None
        if status == 'withdrawn':
            raise HTTPException(409, 'This source was withdrawn. Restore it through the reviewed operator CLI.')
        return UploadReply(source_id=body.source_id, status=status, job_id=job_id)

    def status(self, access, job_id):
        scopes = self.scopes(access)
        if not scopes:
            raise HTTPException(403, 'Operator access is required')
        with Session(self.db) as session:
            job = session.get(UploadJob, job_id)
            if job is None or session.get(Source, job.source_id).scope not in scopes:
                raise HTTPException(404, 'Upload job not found')
            return UploadReply(source_id=job.source_id, status=job.state, job_id=job.id)
