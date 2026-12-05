"""Scoped evidence API and optional reviewed operator uploads."""
from datetime import date
import json
from time import monotonic
from contextlib import asynccontextmanager
import logging
import os
import re
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from catalog.answers import MAX_PASSAGES, configuration as answer_configuration, validate_selection
from catalog.auth import Access, build_authorizer
from catalog.db import Evidence, RunFact, Source, Version, engine, evidence_vector
from catalog.operator_upload import MAX_BODY, MAX_ORIGINAL, OPERATOR, OperatorUploads, ReviewedUpload, UploadReply, upload_schema
from catalog.runs import RUN_ID, lookup_intent
from catalog.ui import GATEWAY_PAGE, PAGE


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
    follow_up_run_id: str | None = Field(default=None, pattern=f'^{RUN_ID}$')


class VerifiedRunValue(BaseModel):
    status: str  # verified, conflict, or unknown
    value: str | date | None = None
    citations: list[Citation]


class RunReply(BaseModel):
    run_id: str
    status: VerifiedRunValue
    run_date: VerifiedRunValue


class AnswerPassage(BaseModel):
    quote: str
    evidence_id: str


class SearchReply(BaseModel):
    status: str
    mode: str = 'cited_search'
    message: str
    citations: list[Citation]
    retried: bool = False
    deep_search_available: bool = False
    follow_up_run_id: str | None = None
    answer: list[AnswerPassage] = Field(default_factory=list)


class DeepReply(BaseModel):
    id: str
    state: str
    source_id: str | None
    citations: list[Citation]
    scope_limited: bool


STOP_WORDS = frozenset('a an the did do does was were is are it of to in on for what when why how which we our that this'.split())
ALIASES = {
    'downtime': ('offline', 'unavailable', 'outage'),
    'offline': ('downtime', 'unavailable', 'outage'),
    'outage': ('downtime', 'unavailable', 'offline'),
    'equipment': ('instrument', 'device'),
    'instrument': ('equipment', 'device'),
    'cancelled': ('canceled',),
    'canceled': ('cancelled',),
}


def create_app(database=None, credentials=None):
    from catalog.semantic import configuration, fuse, semantic_candidates, similarity_cutoff

    authorize, gateway_enabled = build_authorizer(credentials)
    page = GATEWAY_PAGE if gateway_enabled else PAGE
    db = database if database is not None else engine()
    encoder, semantic_sources = configuration(db)
    select_quotes, answer_ids = answer_configuration()
    min_similarity = similarity_cutoff() if encoder is not None else None
    from catalog.deep_search import DeepSearch

    @asynccontextmanager
    async def lifespan(app):
        app.state.deep = DeepSearch()
        try:
            yield
        finally:
            app.state.deep.close()

    app = FastAPI(title='Experiment Catalog', version='0.1.0', lifespan=lifespan)
    uploads = OperatorUploads(db)

    @app.get('/api/v1/session')
    def session_info(access: Access = Depends(authorize)):
        return dict(upload_scopes=uploads.scopes(access), max_upload_bytes=MAX_ORIGINAL)

    @app.post('/api/v1/operator/uploads', response_model=UploadReply, status_code=201,
              openapi_extra={'requestBody': {'required': True, 'content': {
                  'application/json': {'schema': upload_schema()}}}})
    async def operator_upload(request: Request, access: Access = Depends(authorize)):
        if not uploads.scopes(access):
            raise HTTPException(403, 'Operator access is required')
        if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
            raise HTTPException(415, 'Expected application/json')
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > MAX_BODY:
                raise HTTPException(413, 'Upload request exceeds the size limit')
            raw.extend(chunk)
        try:
            body = ReviewedUpload.model_validate_json(bytes(raw))
        except ValidationError:
            raise HTTPException(422, 'Supply a complete, explicitly approved upload with valid excerpts') from None
        return await run_in_threadpool(uploads.submit, access, body)

    @app.get('/api/v1/operator/uploads/{job_id}', response_model=UploadReply)
    def operator_upload_status(job_id: str, access: Access = Depends(authorize)):
        return uploads.status(access, job_id)

    def authorized_scopes(access: Access = Depends(authorize)) -> tuple[str, ...]:
        return tuple(scope for scope in access.scopes if scope != OPERATOR)

    def visible(scopes: tuple[str, ...]):
        return (select(Evidence, Version.title, Source.id).join(Version, Evidence.version_id == Version.id)
                .join(Source, Version.source_id == Source.id)
                .where(Source.scope.in_(scopes), Source.scope != OPERATOR, Source.active == Version.id))

    def evidence_record(row) -> Citation:
        item, title, source_id = row
        return Citation(id=item.id, source_id=source_id, version_id=item.version_id,
                        title=title, locator=item.locator, excerpt=item.text[:1000])

    configured_sources = json.loads(os.getenv('CATALOG_DEEP_SEARCH_SOURCES', '[]'))
    if not isinstance(configured_sources, list) or any(
        not isinstance(source, str) or not 1 <= len(source) <= 128 for source in configured_sources
    ):
        raise ValueError('CATALOG_DEEP_SEARCH_SOURCES must be a JSON array of source IDs')
    deep_sources = tuple(dict.fromkeys(configured_sources))

    def search_base(scopes, source_id, recovery=False):
        base = visible(scopes)
        if source_id is not None:
            base = base.where(Source.id == source_id)
        if encoder is not None:
            base = base.where(Source.id.in_(semantic_sources))
        if recovery:
            base = base.where(Source.id.in_(deep_sources))
        return base

    def terms_for(query):
        return list(dict.fromkeys(re.findall(r'[^\W_]+', query.lower())))[:16]

    def broaden(terms):
        useful = [term for term in terms if term not in STOP_WORDS]
        return list(dict.fromkeys(useful + [alias for term in useful for alias in ALIASES.get(term, ())]))[:32]

    def lexical_rank(base, terms):
        stmt = base
        if terms:
            if db.dialect.name == 'postgresql':
                vector = evidence_vector()
                tsquery = func.to_tsquery(text("'simple'::regconfig"), ' | '.join(terms))
                stmt = stmt.where(vector.op('@@')(tsquery)).order_by(func.ts_rank(vector, tsquery).desc())
            else:
                stmt = stmt.where(or_(*(Evidence.text.icontains(term, autoescape=True) for term in terms)))
        else:
            stmt = stmt.where(False)
        return stmt.order_by(Evidence.id)

    def lookup(query: str, scopes: tuple[str, ...], source_id: str | None, limit: int) -> SearchReply:
        terms = [term for term in terms_for(query) if term not in STOP_WORDS]
        if not terms:
            return SearchReply(status='insufficient_evidence', message='Enter a specific search term.', citations=[])
        base = search_base(scopes, source_id)
        ranked = lexical_rank(base, terms)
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
                        base, vector, encoder.revision, semantic_sources, depth, min_similarity)).all()
                    mode = 'hybrid_search'
                except (DBAPIError, ValueError, OSError, RuntimeError):
                    session.rollback()
                    logging.getLogger(__name__).warning('Semantic search unavailable; using keyword results')
                ids = fuse(lexical, semantic)
                # Reapply active-version and authorization filters when resolving citations.
                rows = {row[0].id: row for row in session.execute(base.where(Evidence.id.in_(ids)))} if ids else {}
                citations = [evidence_record(rows[key]) for key in ids if key in rows][:limit]
        recovery_enabled = bool(set(deep_sources) & set(semantic_sources) if encoder is not None else deep_sources)
        recovery_enabled &= source_id is None or (source_id in deep_sources and
                                                   (encoder is None or source_id in semantic_sources))
        weak = len(citations) < min(2, limit)
        expanded = broaden(terms)
        retried = weak and recovery_enabled and expanded != terms
        if retried:
            with Session(db) as session:
                retry = lexical_rank(search_base(scopes, source_id, recovery=True), expanded)
                more = [evidence_record(row) for row in session.execute(retry.limit(32))]
            known = {citation.id for citation in citations}
            citations = (citations + [citation for citation in more if citation.id not in known])[:limit]
        options = dict(mode=mode, retried=retried, deep_search_available=recovery_enabled and len(citations) < min(2, limit))
        if not citations:
            return SearchReply(status='insufficient_evidence',
                               message='No matching approved excerpts were found. This does not establish absence.',
                               citations=[], **options)
        return SearchReply(status='matches', message='Matching excerpts, not a generated answer.',
                           citations=citations, **options)

    def deep_candidates(job, question, scopes):
        with Session(db) as session:
            if db.dialect.name == 'postgresql':
                session.connection(execution_options={'isolation_level': 'REPEATABLE READ'})

            def remaining():
                ms = int((job.deadline - monotonic()) * 1000)
                if job.stopped.is_set() or ms <= 0:
                    return False
                if db.dialect.name == 'postgresql':
                    session.execute(select(func.set_config('statement_timeout', str(ms), True)))
                return True

            base = search_base(scopes, question.source_id, recovery=True)
            terms = broaden(terms_for(question.question))
            depth = 128
            if not remaining():
                return [], True
            lexical = session.scalars(lexical_rank(base, terms).with_only_columns(Evidence.id).limit(depth + 1)).all()
            semantic = []
            vector_unavailable = False
            if encoder is not None and remaining():
                try:
                    vector, = encoder.encode([question.question])
                    if remaining():
                        with session.begin_nested():
                            semantic = session.scalars(semantic_candidates(
                                base, vector, encoder.revision, semantic_sources, depth + 1, min_similarity)).all()
                    else:
                        vector_unavailable = True
                except (DBAPIError, ValueError, OSError, RuntimeError):
                    vector_unavailable = True
            ids = fuse(lexical[:depth], semantic[:depth])
            return ids[:8], vector_unavailable or max(len(lexical), len(semantic)) > depth or len(ids) > 8

    def run_question_intent(question: Question):
        phrase = question.question.strip().casefold().rstrip('?.').strip()
        follow_ups = {'and the date': 'run_date', 'what about the date': 'run_date',
                      'when was it conducted': 'run_date', 'and the status': 'status',
                      'what about the status': 'status'}
        if phrase in follow_ups:
            return (question.follow_up_run_id.upper() if question.follow_up_run_id else None,
                    follow_ups[phrase])
        return lookup_intent(question.question)

    @app.post('/api/v1/deep-searches', status_code=202, response_model=DeepReply)
    def start_deep_search(question: Question, access: Access = Depends(authorize)):
        if not deep_sources:
            raise HTTPException(404, 'Deep search is not enabled')
        if not broaden(terms_for(question.question)) or run_question_intent(question):
            raise HTTPException(422, 'Deep search requires an open-ended search question')
        key = app.state.deep.start(access.owner, question.source_id,
                                   lambda job: deep_candidates(job, question, access.scopes))
        if key is None:
            raise HTTPException(429, 'Deep search capacity reached; try again later')
        return DeepReply(id=key, state='queued', source_id=question.source_id, citations=[], scope_limited=False)

    def deep_reply(key, access: Access, cancel=False):
        snapshot = app.state.deep.access(key, access.owner, cancel=cancel)
        if snapshot is None:
            raise HTTPException(404, 'Deep search not available')
        state, source_id, ids, limited = snapshot
        citations = []
        if ids:
            with Session(db) as session:
                stmt = search_base(access.scopes, source_id, recovery=True).where(Evidence.id.in_(ids))
                rows = {row[0].id: row for row in session.execute(stmt)}
                citations = [evidence_record(rows[key]) for key in ids if key in rows]
        return DeepReply(id=key, state=state, source_id=source_id, citations=citations, scope_limited=limited)

    @app.get('/api/v1/deep-searches/{key}', response_model=DeepReply)
    def deep_status(key: str, access: Access = Depends(authorize)):
        return deep_reply(key, access)

    @app.delete('/api/v1/deep-searches/{key}', response_model=DeepReply)
    def cancel_deep(key: str, access: Access = Depends(authorize)):
        return deep_reply(key, access, cancel=True)

    def verified_run(run_id: str, scopes: tuple[str, ...], source_id: str | None = None) -> RunReply:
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
    def run_details(run_id: str, scopes: tuple[str, ...] = Depends(authorized_scopes)):
        if not re.fullmatch(RUN_ID, run_id):
            raise HTTPException(422, 'Invalid run ID')
        result = verified_run(run_id.upper(), scopes)
        if result.status.status == result.run_date.status == 'unknown':
            raise HTTPException(404, 'Verified run facts not available')
        return result

    @app.get('/', response_class=HTMLResponse, include_in_schema=False)
    def index():
        return page

    @app.get('/api/v1/search', response_model=SearchReply)
    def search(q: Annotated[str, Query(min_length=1, max_length=500)],
               limit: Annotated[int, Query(ge=1, le=8)] = 5,
               source_id: Annotated[str | None, Query(max_length=128)] = None,
               scopes: tuple[str, ...] = Depends(authorized_scopes)):
        return lookup(q, scopes, source_id, limit)

    @app.post('/api/v1/chat', response_model=SearchReply)
    def chat(question: Question, scopes: tuple[str, ...] = Depends(authorized_scopes)):
        if intent := run_question_intent(question):
            run_id, kind = intent
            if run_id is None:
                return SearchReply(status='unknown', mode='verified_run_lookup',
                                   message='Which run are you asking about?', citations=[])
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
                               citations=field.citations,
                               follow_up_run_id=run_id if field.citations else None)
        result = lookup(question.question, scopes, question.source_id, 5)
        if select_quotes is None or not result.citations:
            return result
        candidates = [citation for citation in result.citations if citation.id in answer_ids][:MAX_PASSAGES]
        if not candidates:
            return result
        excerpts = [citation.excerpt for citation in candidates]
        selection = validate_selection(select_quotes(question.question, excerpts), excerpts)
        # Even an uncited candidate may have influenced the selected passages.
        # If any input changed, discard the whole answer rather than pruning it.
        with Session(db) as session:
            stmt = search_base(scopes, question.source_id).where(
                Evidence.id.in_([citation.id for citation in result.citations]))
            current = {row[0].id: evidence_record(row) for row in session.execute(stmt)}
        if any(current.get(citation.id) != citation for citation in candidates):
            selection = []
        options = dict(mode='extractive_answer', retried=result.retried,
                       deep_search_available=result.deep_search_available)
        if selection is None:
            return SearchReply(status='matches' if current else 'insufficient_evidence',
                               message='Cited answers are temporarily unavailable.',
                               citations=[c for c in result.citations if current.get(c.id) == c], **options)
        if not selection:
            return SearchReply(status='insufficient_evidence',
                               message='The retrieved evidence did not support a cited answer.',
                               citations=[], **options)
        passages = [AnswerPassage(quote=item.quote, evidence_id=candidates[item.ref - 1].id)
                    for item in selection]
        cited_ids = dict.fromkeys(item.evidence_id for item in passages)
        return SearchReply(status='answered', message='Answer from approved excerpts:',
                           answer=passages, citations=[current[key] for key in cited_ids], **options)

    @app.get('/api/v1/evidence/{evidence_id}', response_model=Citation)
    def evidence(evidence_id: str, scopes: tuple[str, ...] = Depends(authorized_scopes)):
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
