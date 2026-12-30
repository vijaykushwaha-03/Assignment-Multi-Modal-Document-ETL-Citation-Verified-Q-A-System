-- Each AI provider has its own limits, so a limit at one must not block the other.
ALTER TABLE llm_calls ADD COLUMN provider text NOT NULL DEFAULT '';

DROP TABLE llm_pause;
CREATE TABLE llm_pause (
    provider     text PRIMARY KEY,
    paused_until timestamptz NOT NULL
);