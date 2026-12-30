"""Tests use a real PostgreSQL database named docetl_test, which is dropped and rebuilt each run."""

import os

import app  # noqa: F401  (sets the DLL path before pymupdf loads)
import httpx
import psycopg
import pymupdf
import pytest
from app.config import Settings
from app.llm.client import LLM
from app.main import create_app
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict, make_conninfo

TEST_DB = os.environ.get("TEST_DATABASE", "docetl_test")  # give each run its own name to run several at once

# Only the database address comes from .env. Which keys the developer has must not change a result.
NO_KEYS = dict(openai_api_key=None, anthropic_api_key=None, gemini_api_key=None, llm_base_url=None, llm_api_key=None, llm_model=None,
               llm_fallback_base_url=None, llm_fallback_api_key=None, llm_fallback_model=None, llm_order="")
SETTINGS = Settings(**NO_KEYS | dict(llm_base_url="https://one.test/v1", llm_api_key="first-key", llm_model="main"),
                    llm_max_rpm=10, llm_max_tpm=0, llm_max_tokens_per_day=0, llm_max_concurrency=2, llm_reserved_interactive_rpm=4)


def make_pdf(pages: int, text: str = "Page", **save) -> bytes:
    with pymupdf.open() as pdf:
        for n in range(1, pages + 1):
            pdf.new_page().insert_text((72, 300), f"{text} {n}")
        return pdf.tobytes(**save)


@pytest.fixture(scope="session")
def database_url():
    base = SETTINGS.database_url
    assert conninfo_to_dict(base).get("dbname") != TEST_DB
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {TEST_DB}")
    return make_conninfo(base, dbname=TEST_DB)


@pytest.fixture(scope="session")
def client(database_url, tmp_path_factory):
    settings = SETTINGS.model_copy(update={
        "database_url": database_url, "storage_dir": tmp_path_factory.mktemp("storage"),
        "max_upload_mb": 1, "max_pages": 60,
    })
    with TestClient(create_app(settings, warm_up=False)) as c:
        yield c


@pytest.fixture
def db(client, database_url):
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute("TRUNCATE documents, queries, llm_cache CASCADE")
        yield conn


@pytest.fixture
def upload(client, db):
    def send(data: bytes, name: str = "report.pdf"):
        return client.post("/api/documents", files={"file": (name, data, "application/pdf")})
    return send


@pytest.fixture
def pool(client, db):
    db.execute("TRUNCATE llm_calls, llm_pause")
    return client.app.state.pool


@pytest.fixture
def make_llm(pool):
    """The real client with a fake network."""
    return lambda handler, **settings: LLM(SETTINGS.model_copy(update=settings), pool, httpx.MockTransport(handler))
