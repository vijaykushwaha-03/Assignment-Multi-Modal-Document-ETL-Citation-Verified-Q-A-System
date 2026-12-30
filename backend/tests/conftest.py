"""Tests use a real PostgreSQL database named docetl_test, which is dropped and rebuilt each run."""

import os

import app  # noqa: F401  (sets the DLL path before pymupdf loads)
import psycopg
import pymupdf
import pytest
from app.config import get_settings
from app.main import create_app
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict, make_conninfo

TEST_DB = os.environ.get("TEST_DATABASE", "docetl_test")  # give each run its own name to run several at once


def make_pdf(pages: int, text: str = "Page", **save) -> bytes:
    with pymupdf.open() as pdf:
        for n in range(1, pages + 1):
            pdf.new_page().insert_text((72, 300), f"{text} {n}")
        return pdf.tobytes(**save)


@pytest.fixture(scope="session")
def database_url():
    base = get_settings().database_url
    assert conninfo_to_dict(base).get("dbname") != TEST_DB
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {TEST_DB}")
    return make_conninfo(base, dbname=TEST_DB)


@pytest.fixture(scope="session")
def client(database_url, tmp_path_factory):
    settings = get_settings().model_copy(update={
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
