"""Operator-only metadata for files that could not complete normal intake."""
import hashlib
import json
import re

from sqlalchemy import CheckConstraint, Index, String, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from catalog.db import Base

MAX_LIMIT = 200
STATUSES = frozenset({'open', 'dismissed', 'resolved'})
REASONS = frozenset({'unsupported_register_format', 'register_requires_review',
                     'link_or_reparse_point', 'not_regular_file', 'scan_failed', 'handoff_failed'})


class IntakeException(Base):
    __tablename__ = 'intake_exceptions'
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    collection: Mapped[str] = mapped_column(String(128))
    path: Mapped[str] = mapped_column(String(4096))
    reason: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(9))
    __table_args__ = (
        CheckConstraint("status IN ('open', 'dismissed', 'resolved')", name='ck_intake_exception_status'),
        Index('ix_intake_exceptions_status_id', 'status', 'id'),
        Index('ix_intake_exceptions_collection_id', 'collection', 'id'),
    )


def validate_collection(collection):
    if not isinstance(collection, str) or not 1 <= len(collection) <= 128 or not collection.isprintable():
        raise ValueError('collection must be a printable name of 1–128 characters')


def exception_id(collection, path):
    # Keep identity stable across statuses and display shortening; never hash contents.
    return hashlib.sha256(json.dumps([collection, path]).encode('ascii')).hexdigest()


def record_exception(session, collection, path, reason):
    """One entry per logical intake location. A recurrence after resolution reopens it."""
    validate_collection(collection)
    if reason not in REASONS:
        raise ValueError('invalid intake exception reason')
    key = exception_id(collection, path)
    # Keep control characters and non-UTF-8 filenames out of stored display metadata.
    display = ''.join(c if c.isprintable() else ascii(c)[1:-1] for c in path)
    if len(display) > 4096:
        display = display[:4093] + '...'
    insert = pg_insert if session.bind.dialect.name == 'postgresql' else sqlite_insert
    statement = insert(IntakeException).values(id=key, collection=collection, path=display,
                                               reason=reason, status='open')
    session.execute(statement.on_conflict_do_update(
        index_elements=[IntakeException.id], set_={'reason': reason, 'status': 'open'},
        where=IntakeException.status != 'dismissed'))
    return key


def resolve_exception(session, collection, path):
    """Called in the same transaction as a successful intake handoff."""
    session.execute(update(IntakeException).where(
        IntakeException.id == exception_id(collection, path), IntakeException.status != 'resolved'
    ).values(status='resolved'))


def _view(entry):
    return {field: getattr(entry, field) for field in ('id', 'collection', 'path', 'reason', 'status')}


def _validate_id(key):
    if not isinstance(key, str) or not re.fullmatch(r'[0-9a-f]{64}', key):
        raise ValueError('invalid intake exception ID')


def list_exceptions(db, *, collection=None, status='open', limit=50, after=None):
    """List a bounded page in stable ID order; pass its last ID to fetch the next page."""
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f'limit must be between 1 and {MAX_LIMIT}')
    statement = select(IntakeException).order_by(IntakeException.id).limit(limit)
    if status != 'all':
        if status not in STATUSES:
            raise ValueError('invalid intake exception status')
        statement = statement.where(IntakeException.status == status)
    if collection is not None:
        validate_collection(collection)
        statement = statement.where(IntakeException.collection == collection)
    if after is not None:
        _validate_id(after)
        statement = statement.where(IntakeException.id > after)
    with Session(db) as session:
        return [_view(entry) for entry in session.scalars(statement)]


def set_exception_status(db, exception_id, status):
    """Dismiss or reopen unresolved metadata; never read or publish the file."""
    _validate_id(exception_id)
    if status not in ('open', 'dismissed'):
        raise ValueError('operators can only dismiss or reopen intake exceptions')
    statement = (update(IntakeException).where(IntakeException.id == exception_id,
                                               IntakeException.status != 'resolved')
                 .values(status=status).returning(IntakeException))
    with Session(db) as session, session.begin():
        entry = session.scalars(statement).one_or_none()
        if entry is None:
            raise ValueError('intake exception not found or already resolved')
        return _view(entry)
