-- Token budgets, and pauses that remember when a used-up daily limit starts again.
ALTER TABLE llm_calls ADD COLUMN tokens int NOT NULL DEFAULT 0;  -- estimated first, corrected after the reply
CREATE INDEX ON llm_calls (provider, started_at);
ALTER TABLE llm_pause
    ADD COLUMN daily     boolean NOT NULL DEFAULT false,
    ADD COLUMN resets_at timestamptz;  -- NULL when the service did not say

-- Text read from charts is searchable in chunks of its own.
ALTER TABLE chunks DROP CONSTRAINT chunks_kind_check;
ALTER TABLE chunks ADD CONSTRAINT chunks_kind_check CHECK (kind IN ('prose', 'table_summary', 'chart'));