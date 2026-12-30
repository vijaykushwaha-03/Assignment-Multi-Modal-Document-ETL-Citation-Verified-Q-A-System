import psycopg
import pytest
from app.config import Settings
from app.db import migrate
from pydantic import ValidationError


def test_missing_setting_stops_startup(monkeypatch):
    for name in ("DATABASE_URL", "LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValidationError, match="llm_api_key"):
        Settings(_env_file=None)


def test_key_is_hidden_when_settings_are_printed():
    s = Settings(_env_file=None, database_url="x", llm_base_url="x", llm_model="x", llm_api_key="secret-value")
    assert "secret-value" not in repr(s)


def test_migrations_run_once_and_reject_edits(database_url, client, tmp_path):
    assert migrate(database_url) == []
    file = tmp_path / "900_example.sql"
    file.write_text("CREATE TABLE example_900 (id int)")
    try:
        assert migrate(database_url, tmp_path) == ["900_example.sql"]
        assert migrate(database_url, tmp_path) == []
        file.write_text("CREATE TABLE example_900 (id bigint)")
        with pytest.raises(RuntimeError, match="changed after it was applied"):
            migrate(database_url, tmp_path)
        # A broken migration must leave no trace.
        (tmp_path / "901_bad.sql").write_text("CREATE TABLE example_901 (id int); SELECT nope")
        file.write_text("CREATE TABLE example_900 (id int)")
        with pytest.raises(psycopg.Error):
            migrate(database_url, tmp_path)
        with psycopg.connect(database_url) as conn:
            assert conn.execute("SELECT to_regclass('example_901')").fetchone() == (None,)
    finally:
        with psycopg.connect(database_url) as conn:
            conn.execute("DROP TABLE IF EXISTS example_900")
            conn.execute("DELETE FROM schema_migrations WHERE name LIKE '90%'")
