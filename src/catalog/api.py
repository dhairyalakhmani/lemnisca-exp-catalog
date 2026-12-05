"""Read-only API for approved evidence; no raw-document or upload routes."""
from datetime import date
import json
import logging
import os
import re
from secrets import compare_digest
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import DBAPIError
from fastapi.responses import HTMLResponse
from catalog.ui import PAGE
from sqlalchemy.orm import Session

from catalog.db import Evidence, RunFact, Source, Version, engine, evidence_vector
from catalog.runs import RUN_ID, lookup_intent


class Citation(BaseModel):
    id: str
    source_id: str
    version_id: str
    title: str
    locator: str
    excerpt: str


class Question(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    source_id: str | None = Field(default=None, max_length=128)


class VerifiedRunValue(BaseModel):
    status: str  # verified, conflict, or unknown
    value: str | date | None = None
    citations: list[Citation]


class RunReply(BaseModel):
    run_id: str
    status: VerifiedRunValue
    run_date: VerifiedRunValue


class SearchReply(BaseModel):
    status: str
    mode: str = 'cited_search'
    message: str
    citations: list[Citation]


def create_app(database=None, credentials=None):
    from catalog.semantic import configuration, fuse, semantic_candidates

    db = database if database is not None else engine()
    encoder, semantic_sources = configuration(db)
    keys = credentials if credentials is not None else json.loads(os.environ['CATALOG_ACCESS_KEYS'])
    if not isinstance(keys, dict) or not keys or any(
        not isinstance(key, str) or len(key) < 24 or not isinstance(scopes, list)
        or not scopes or any(not isinstance(scope, str) or not scope for scope in scopes)
        for key, scopes in keys.items()
    ):
        raise ValueError('Configure tokens of at least 24 characters and explicit scope lists')
    app = FastAPI(title='Experiment Catalog', version='0.1.0')
    bearer = HTTPBearer(auto_error=False)

    def authorize(auth: HTTPAuthorizationCredentials | None = Depends(bearer)) -> list[str]:
        if auth:
            supplied = auth.credentials.encode()
            for key, scopes in keys.items():
                if compare_digest(supplied, key.encode()):
                    return scopes
        raise HTTPException(401, 'Valid catalog credential required', headers={'WWW-Authenticate': 'Bearer'})

    def visible(scopes: list[str]):
        return (select(Evidence, Version.title, Source.id).join(Version, Evidence.version_id == Version.id)
                .join(Source, Version.source_id == Source.id)
                .where(Source.scope.in_(scopes), Source.active == Version.id))

    def evidence_record(row) -> Citation:
        item, title, source_id = row
        return Citation(id=item.id, source_id=source_id, version_id=item.version_id,
                        title=title, locator=item.locator, excerpt=item.text[:1000])

    def lookup(query: str, scopes: list[str], source_id: str | None, limit: int) -> SearchReply:
        base = visible(scopes)
        if source_id is not None:
            base = base.where(Source.id == source_id)
        # Hybrid retrieval is limited to explicitly enabled non-sensitive sources.
        if encoder is not None:
            base = base.where(Source.id.in_(semantic_sources))
        stmt = base
        terms = list(dict.fromkeys(re.findall(r'[^\W_]+', query.lower())))[:16]
        if terms:
            if db.dialect.name == 'postgresql':
                vector = evidence_vector()
                tsquery = func.to_tsquery(text("'simple'::regconfig"), ' | '.join(terms))
                stmt = stmt.where(vector.op('@@')(tsquery)).order_by(func.ts_rank(vector, tsquery).desc())
            else:
                stmt = stmt.where(or_(*(Evidence.text.icontains(term, autoescape=True) for term in terms)))
        else:
            return SearchReply(status='insufficient_evidence', message='Enter a search term.', citations=[])
        ranked = stmt.order_by(Evidence.id)
        mode = 'cited_search'
        with Session(db) as session:
            if encoder is None:
                citations = [evidence_record(row) for row in session.execute(ranked.limit(limit))]
            else:
                # Collect two bounded lists; a missing keyword match does not gate semantic search.
                depth = 32
                lexical = session.scalars(ranked.with_only_columns(Evidence.id).limit(depth)).all()
                semantic = []
                try:
                    vector, = encoder.encode([query])
                    semantic = session.scalars(semantic_candidates(
                        base, vector, encoder.revision, semantic_sources, depth)).all()
                    mode = 'hybrid_search'
                except (DBAPIError, ValueError, OSError, RuntimeError):
                    session.rollback()
                    logging.getLogger(__name__).warning('Semantic search unavailable; using keyword results')
                ids = fuse(lexical, semantic)
                # Reapply active-version and authorization filters when resolving citations.
                rows = {row[0].id: row for row in session.execute(base.where(Evidence.id.in_(ids)))} if ids else {}
                citations = [evidence_record(rows[key]) for key in ids if key in rows][:limit]
        if not citations:
            return SearchReply(status='insufficient_evidence', mode=mode,
                               message='No matching approved excerpts were found. This does not establish absence.', citations=[])
        return SearchReply(status='matches', mode=mode, message='Matching excerpts, not a generated answer.',
                           citations=citations)

    def verified_run(run_id: str, scopes: list[str], source_id: str | None = None) -> RunReply:
        # The run ID is the leading key of run_facts. No text matching is involved.
        stmt = (visible(scopes).add_columns(RunFact.kind, RunFact.status, RunFact.run_date)
                .join(RunFact, RunFact.evidence_id == Evidence.id)
                .where(RunFact.run_id == run_id).order_by(Evidence.id))
        if source_id is not None:
            stmt = stmt.where(Source.id == source_id)
        found = {'status': {}, 'run_date': {}}
        with Session(db) as session:
            for item, title, source, kind, status, run_date in session.execute(stmt):
                value = status if kind == 'status' else run_date
                # Two distinct values suffice to show a conflict, each with its own citation.
                matches = found[kind]
                if len(matches) < 2 and value not in matches:
                    matches[value] = evidence_record((item, title, source))

        def summarize(matches):
            if not matches:
                return VerifiedRunValue(status='unknown', citations=[])
            if len(matches) == 1:
                value, citation = next(iter(matches.items()))
                return VerifiedRunValue(status='verified', value=value, citations=[citation])
            return VerifiedRunValue(status='conflict', citations=list(matches.values()))

        return RunReply(run_id=run_id, status=summarize(found['status']),
                        run_date=summarize(found['run_date']))

    @app.get('/api/v1/runs/{run_id}', response_model=RunReply)
    def run_details(run_id: str, scopes: list[str] = Depends(authorize)):
        if not re.fullmatch(RUN_ID, run_id):
            raise HTTPException(422, 'Invalid run ID')
        result = verified_run(run_id.upper(), scopes)
        if result.status.status == result.run_date.status == 'unknown':
            raise HTTPException(404, 'Verified run facts not available')
        return result

    @app.get('/', response_class=HTMLResponse, include_in_schema=False)
    def index():
        return PAGE

    @app.get('/api/v1/search', response_model=SearchReply)
    def search(q: Annotated[str, Query(min_length=1, max_length=500)],
               limit: Annotated[int, Query(ge=1, le=8)] = 5,
               source_id: Annotated[str | None, Query(max_length=128)] = None,
               scopes: list[str] = Depends(authorize)):
        return lookup(q, scopes, source_id, limit)

    @app.post('/api/v1/chat', response_model=SearchReply)
    def chat(question: Question, scopes: list[str] = Depends(authorize)):
        if intent := lookup_intent(question.question):
            run_id, kind = intent
            result = verified_run(run_id, scopes, question.source_id)
            field = result.status if kind == 'status' else result.run_date
            label = 'status' if kind == 'status' else 'run date'
            if field.status == 'verified':
                value = str(field.value).replace('_', ' ')
                message = f'Verified {label} for {run_id}: {value}.'
            elif field.status == 'conflict':
                message = f'Approved sources disagree on the {label} for {run_id}.'
            else:
                message = f'No verified {label} is available for {run_id}.'
            return SearchReply(status=field.status, mode='verified_run_lookup', message=message,
                               citations=field.citations)
        return lookup(question.question, scopes, question.source_id, 5)

    @app.get('/api/v1/evidence/{evidence_id}', response_model=Citation)
    def evidence(evidence_id: str, scopes: list[str] = Depends(authorize)):
        with Session(db) as session:
            row = session.execute(visible(scopes).where(Evidence.id == evidence_id)).one_or_none()
            if row is None:
                raise HTTPException(404, 'Evidence not available')
            return evidence_record(row)

    @app.middleware('http')
    async def prevent_caching(request, call_next):
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        return response

    return app
