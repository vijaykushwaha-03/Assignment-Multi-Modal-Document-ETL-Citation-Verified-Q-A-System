"""HTTP API. Handlers are plain functions: FastAPI runs them in threads, so blocking
database and PDF work never stalls the event loop."""

import asyncio
import json
import threading
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import PurePath
from typing import Annotated, Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Path, Query, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import documents
from .config import Settings, get_settings
from .db import create_pool, migrate
from .ingest import embed, queue
from .llm.client import LLM
from .qa.answer import ask
from .storage import RejectedFile, Storage


class Issue(BaseModel):
    page: int
    severity: Literal["warning", "error"]
    type: str
    title: str
    detail: str
    retryable: bool


class Document(BaseModel):
    id: UUID
    filename: str
    company: str | None
    title: str | None
    fiscal_year: int | None
    page_count: int
    size_bytes: int
    created_at: datetime
    status: Literal["processing", "failed", "warnings", "ready"]
    pages: list[Literal["pending", "running", "done", "warning", "failed"]]
    tables: int
    facts: int
    tokens: int
    seconds: int
    issues: list[Issue]
    similar_to: str | None = None  # another document that shares most pages
    similar_pages: int | None = None
    duplicate: Literal["file", "content"] | None = None  # only in the reply to an upload


class Question(BaseModel):
    question: str = Field(min_length=3, max_length=1000)
    document_ids: list[UUID] = Field(min_length=1, max_length=50)


SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def sse(data) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


def create_app(settings: Settings | None = None, llm_factory=LLM, warm_up: bool = True) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        migrate(settings.database_url)
        app.state.storage = Storage(settings.storage_dir)
        app.state.pool = create_pool(settings.database_url)
        app.state.pool.open(wait=True)
        app.state.llm = llm_factory(settings, app.state.pool)
        if warm_up:  # load the embedding model now, not during the first question
            threading.Thread(target=embed.embed_query, args=("warm up",), daemon=True).start()
            threading.Thread(target=documents.fill_fingerprints, args=(app.state.pool, app.state.storage), daemon=True).start()
        yield
        app.state.pool.close()

    app = FastAPI(title="Document Q&A", lifespan=lifespan)

    @app.exception_handler(RejectedFile)
    async def rejected(_: Request, exc: RejectedFile):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    @app.get("/api/health")
    def health(request: Request) -> dict[str, str]:
        with request.app.state.pool.connection() as conn:
            conn.execute("SELECT 1")
        return {"status": "ok"}

    @app.post("/api/documents", status_code=201, response_model=Document)
    def upload(request: Request, response: Response, file: UploadFile):
        """Returns 201 for a new document, or 200 with the existing one if the file or its content is already here."""
        pdf = request.app.state.storage.save_pdf(file.file, settings.max_upload_mb << 20, settings.max_pages)
        name = PurePath((file.filename or "").replace("\\", "/")).name.replace("\x00", "")[:255] or "document.pdf"
        with request.app.state.pool.connection() as conn:
            document_id, duplicate = documents.register(conn, pdf, name)
            if duplicate:
                response.status_code = 200
            body = documents.get_document(conn, document_id) | {"duplicate": duplicate}
        if duplicate == "content":
            request.app.state.storage.discard_pdf(pdf.sha256)  # the first copy is kept
        return body

    @app.get("/api/documents", response_model=list[Document])
    def list_all(request: Request):
        with request.app.state.pool.connection() as conn:
            return documents.list_documents(conn)

    @app.get("/api/documents/{document_id}", response_model=Document)
    def get_one(request: Request, document_id: UUID):
        with request.app.state.pool.connection() as conn:
            row = documents.get_document(conn, document_id)
        if row is None:
            raise HTTPException(404, "Document not found.")
        return row

    @app.get("/api/documents/{document_id}/pages/{page_no}/image", response_class=FileResponse)
    def page_image(request: Request, document_id: UUID, page_no: Annotated[int, Path(ge=1, le=1_000_000)]):
        with request.app.state.pool.connection() as conn:
            sha256 = documents.page_file(conn, document_id, page_no)
        if sha256 is None:
            raise HTTPException(404, "Page not found.")
        path = request.app.state.storage.page_image(sha256, page_no)
        return FileResponse(path, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})

    @app.post("/api/documents/{document_id}/retry", response_model=Document)
    def retry(request: Request, document_id: UUID, page: Annotated[int | None, Query(ge=1)] = None):
        """Queue one page again, or every failed step when no page is given."""
        with request.app.state.pool.connection() as conn:
            if documents.get_document(conn, document_id) is None:
                raise HTTPException(404, "Document not found.")
            if queue.retry(conn, document_id, page) == 0:
                raise HTTPException(409, "There is nothing to retry here. The page may already be processing.")
            return documents.get_document(conn, document_id)

    @app.get("/api/events")
    async def library_events(request: Request):
        """Server-sent events: the whole library, sent again whenever something changes."""
        def snapshot() -> str:
            with request.app.state.pool.connection() as conn:
                rows = documents.list_documents(conn)
            return json.dumps([Document(**r).model_dump(mode="json") for r in rows], ensure_ascii=False)

        async def stream():
            last, quiet = None, 0
            while not await request.is_disconnected():
                current = await run_in_threadpool(snapshot)
                if current != last:
                    yield f"data: {current}\n\n"
                    last, quiet = current, 0
                elif (quiet := quiet + 1) % 15 == 0:
                    yield ": still here\n\n"
                await asyncio.sleep(1)

        return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)

    @app.post("/api/ask")
    def ask_question(request: Request, body: Question):
        """Server-sent events. Each claim is sent only after it has been verified."""
        state = request.app.state
        events = (sse(e) for e in ask(state.pool, state.llm, body.question.strip(), body.document_ids))
        return StreamingResponse(events, media_type="text/event-stream", headers=SSE_HEADERS)

    return app
