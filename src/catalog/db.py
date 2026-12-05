"""Define the source, version, and evidence tables and the PostgreSQL search index."""

from datetime import date

from sqlalchemy import CheckConstraint, Date, ForeignKey, String, Text, JSON, UniqueConstraint, Index, BigInteger, Integer, Float, create_engine, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
import os


class Base(DeclarativeBase):
    pass


class Source(Base):
    __tablename__ = 'sources'
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    scope: Mapped[str] = mapped_column(String(128), index=True)
    active: Mapped[str | None] = mapped_column(String(64))


class SourceWithdrawal(Base):
    """Distinguish an explicit withdrawal from a never-published registration."""

    __tablename__ = 'source_withdrawals'
    source_id: Mapped[str] = mapped_column(ForeignKey('sources.id'), primary_key=True)


class Version(Base):
    __tablename__ = 'source_versions'
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_id: Mapped[str] = mapped_column(ForeignKey('sources.id'), index=True)
    title: Mapped[str] = mapped_column(String(300))
    object_key: Mapped[str] = mapped_column(String(128))
    attributes: Mapped[dict] = mapped_column(JSON().with_variant(JSONB(), 'postgresql'))


class Evidence(Base):
    __tablename__ = 'evidence'
    __table_args__ = (UniqueConstraint('version_id', 'locator'),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    version_id: Mapped[str] = mapped_column(ForeignKey('source_versions.id'), index=True)
    locator: Mapped[str] = mapped_column(String(300))
    text: Mapped[str] = mapped_column(Text)


class UploadJob(Base):
    """Durable work and approval snapshot; no evidence is visible until publication."""

    __tablename__ = 'upload_jobs'
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    source_id: Mapped[str] = mapped_column(ForeignKey('sources.id'), index=True)
    bucket: Mapped[str] = mapped_column(String(63))
    object_key: Mapped[str] = mapped_column(String(128))
    checksum: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(BigInteger)
    upload_id: Mapped[str | None] = mapped_column(Text)
    part_size: Mapped[int] = mapped_column(BigInteger)
    approval: Mapped[dict] = mapped_column(JSON().with_variant(JSONB(), 'postgresql'))
    state: Mapped[str] = mapped_column(String(20))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    available_at: Mapped[float] = mapped_column(Float)
    lease: Mapped[str | None] = mapped_column(String(32))
    error: Mapped[str | None] = mapped_column(String(64))
    __table_args__ = (Index('ix_upload_jobs_ready', 'state', 'available_at'),)


class UploadIntent(Base):
    """Only the latest operator intent may change a source's active version."""

    __tablename__ = 'upload_intents'
    source_id: Mapped[str] = mapped_column(ForeignKey('sources.id'), primary_key=True)
    job_id: Mapped[str] = mapped_column(ForeignKey('upload_jobs.id'))


class RunFact(Base):
    """Operator-verified run metadata backed by one approved evidence row."""

    __tablename__ = 'run_facts'
    run_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    evidence_id: Mapped[str] = mapped_column(ForeignKey('evidence.id'), primary_key=True)
    kind: Mapped[str] = mapped_column(String(8), primary_key=True)
    status: Mapped[str | None] = mapped_column(String(20))
    run_date: Mapped[date | None] = mapped_column(Date)
    __table_args__ = (CheckConstraint(
        "(kind = 'status' AND status IS NOT NULL AND run_date IS NULL) OR "
        "(kind = 'run_date' AND status IS NULL AND run_date IS NOT NULL)",
        name='ck_run_fact_value'),)


def evidence_vector():
    return func.to_tsvector(text("'simple'::regconfig"), Evidence.text)


Index('ix_evidence_fts', evidence_vector(), postgresql_using='gin').ddl_if(dialect='postgresql')


def engine():
    return create_engine(os.environ['CATALOG_DATABASE_URL'], pool_pre_ping=True)
