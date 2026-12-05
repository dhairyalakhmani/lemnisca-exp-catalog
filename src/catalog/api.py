"""Read-only API for approved evidence; no raw-document or upload routes."""
import json
import os
import re
from secrets import compare_digest
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select, text
from fastapi.responses import HTMLResponse
from catalog.ui import PAGE
from sqlalchemy.orm import Session

from catalog.db import Evidence, Source, Version, engine, evidence_vector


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


class SearchReply(BaseModel):
    status: str
    mode: str = 'cited_search'
    message: str
    citations: list[Citation]


def create_app(database=None, credentials=None):
    db = database if database is not None else engine()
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
        stmt = visible(scopes)
        if source_id:
            stmt = stmt.where(Source.id == source_id)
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
        with Session(db) as session:
            citations = [evidence_record(row) for row in session.execute(stmt.order_by(Evidence.id).limit(limit))]
        if not citations:
            return SearchReply(status='insufficient_evidence', message='No matching approved excerpts were found. This does not establish absence.', citations=[])
        return SearchReply(status='matches', message='Matching excerpts, not a generated answer.', citations=citations)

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
