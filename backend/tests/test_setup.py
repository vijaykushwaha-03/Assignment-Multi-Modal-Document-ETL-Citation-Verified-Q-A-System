import psycopg
import pytest
from app.config import Settings
from app.db import migrate
from app.llm.providers import detect
from pydantic import ValidationError

from conftest import NO_KEYS


def test_missing_setting_stops_startup(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(ValidationError, match="database_url"):
        Settings(_env_file=None, **NO_KEYS)


@pytest.mark.parametrize("keys", [{}, {"openai_api_key": ""}, {"gemini_api_key": "replace-with-your-key"}, {"llm_api_key": "secret-value"}])
def test_startup_without_an_ai_key_names_the_variables(keys):
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None, database_url="x", **NO_KEYS | keys)
    assert all(name in str(error.value) for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL"))
    assert "secret-value" not in str(error.value)


@pytest.mark.parametrize("name", ["openai_api_key", "anthropic_api_key", "gemini_api_key"])
def test_one_key_is_enough_and_stays_hidden(name):
    s = Settings(_env_file=None, database_url="x", **NO_KEYS | {name: "secret-value"})
    assert "secret-value" not in repr(s) + repr(detect(s)) and len(detect(s)) == 1


def test_blank_lines_in_env_mean_not_set(monkeypatch, tmp_path):
    for name in ("OPENAI_API_KEY", "OPENAI_MODEL", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "LLM_API_KEY", "LLM_MAX_TPM"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_text("DATABASE_URL=x\nOPENAI_API_KEY=key\nOPENAI_MODEL=\nANTHROPIC_API_KEY=\nGEMINI_API_KEY=replace-with-your-key\nLLM_MAX_TPM=\n")
    s = Settings(_env_file=env)
    assert [p.name for p in detect(s)] == ["openai"] and s.openai_model == Settings.model_fields["openai_model"].default and s.llm_max_tpm == 60_000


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
