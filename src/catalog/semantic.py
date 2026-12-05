"""Optional local semantic indexing and rank fusion for approved non-sensitive sources."""
import json
import math
import os
from pathlib import Path

from pgvector.sqlalchemy import VECTOR
from sqlalchemy import ForeignKey, Index, String, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from catalog.db import Evidence, Source, Version

DIMENSIONS = 384


class SemanticBase(DeclarativeBase):
    pass


class EvidenceEmbedding(SemanticBase):
    __tablename__ = 'evidence_embeddings'
    # Refer to the existing table without adding optional vector DDL to init-db.
    evidence_id: Mapped[str] = mapped_column(ForeignKey(Evidence.__table__.c.id, ondelete='CASCADE'), primary_key=True)
    revision: Mapped[str] = mapped_column(String(128), primary_key=True)
    embedding: Mapped[list[float]] = mapped_column(VECTOR(DIMENSIONS))
    __table_args__ = (Index('ix_evidence_embedding_cosine', 'embedding', postgresql_using='hnsw',
                            postgresql_ops={'embedding': 'vector_cosine_ops'}),)


class LocalEncoder:
    def __init__(self, path, revision):
        from sentence_transformers import SentenceTransformer

        self.revision = revision
        self.model = SentenceTransformer(str(Path(path).resolve(strict=True)), device='cpu',
                                         local_files_only=True, trust_remote_code=False)
        if self.model.get_sentence_embedding_dimension() != DIMENSIONS:
            raise ValueError(f'Expected a {DIMENSIONS}-dimensional local embedding model')

    def encode(self, texts):
        vectors = self.model.encode(texts, normalize_embeddings=True, show_progress_bar=False).tolist()
        if len(vectors) != len(texts) or not all(
            len(v) == DIMENSIONS and all(math.isfinite(x) for x in v) and any(v) for v in vectors
        ):
            raise ValueError('Invalid semantic embeddings')
        return vectors


def configuration(db):
    path = os.getenv('CATALOG_EMBEDDING_MODEL_DIR')
    if not path or db.dialect.name != 'postgresql':
        return None, ()
    revision = os.environ['CATALOG_EMBEDDING_REVISION']
    sources = json.loads(os.environ['CATALOG_SEMANTIC_SOURCES'])
    if (not 1 <= len(revision) <= 128 or not isinstance(sources, list) or not sources
            or any(not isinstance(s, str) or not 1 <= len(s) <= 128 for s in sources)):
        raise ValueError('Configure a model revision and explicit non-sensitive source IDs')
    return LocalEncoder(path, revision), tuple(set(sources))


def init_semantic(db):
    if db.dialect.name != 'postgresql':
        raise ValueError('Semantic indexing requires PostgreSQL with pgvector')
    with db.begin() as conn:
        conn.execute(text('CREATE EXTENSION IF NOT EXISTS vector'))
        EvidenceEmbedding.__table__.create(conn, checkfirst=True)


def index_batch(db, encoder, sources, limit):
    indexed = select(EvidenceEmbedding.evidence_id).where(
        EvidenceEmbedding.evidence_id == Evidence.id, EvidenceEmbedding.revision == encoder.revision
    ).exists()
    with Session(db) as session:
        rows = session.execute(select(Evidence.id, Evidence.text).join(Version, Evidence.version_id == Version.id)
                               .join(Source, (Source.id == Version.source_id) & (Source.active == Version.id))
                               .where(Source.id.in_(sources), ~indexed).order_by(Evidence.id).limit(limit)).all()
    if not rows:
        return 0
    vectors = encoder.encode([row.text for row in rows])
    with db.begin() as conn:
        conn.execute(insert(EvidenceEmbedding).on_conflict_do_nothing(), [
            dict(evidence_id=row.id, revision=encoder.revision, embedding=vector)
            for row, vector in zip(rows, vectors, strict=True)
        ])
    return len(rows)


def similarity_cutoff():
    """Read a cosine-similarity minimum, not a cosine-distance maximum."""
    cutoff = float(os.getenv('CATALOG_MIN_SEMANTIC_SIMILARITY', '0.35'))
    if not 0 < cutoff <= 1:
        raise ValueError('CATALOG_MIN_SEMANTIC_SIMILARITY must be in (0, 1]')
    return cutoff


def semantic_candidates(visible, query_vector, revision, sources, limit, min_similarity=0.35):
    distance = EvidenceEmbedding.embedding.cosine_distance(query_vector)
    return (visible.join(EvidenceEmbedding, EvidenceEmbedding.evidence_id == Evidence.id)
            .where(EvidenceEmbedding.revision == revision, Source.id.in_(sources), distance <= 1 - min_similarity)
            .with_only_columns(Evidence.id).order_by(distance).limit(limit))


def fuse(*rankings):
    scores = {}
    for ranking in rankings:
        for rank, key in enumerate(dict.fromkeys(ranking), 1):
            scores[key] = scores.get(key, 0) + 1 / (60 + rank)
    return sorted(scores, key=lambda key: (-scores[key], key))
