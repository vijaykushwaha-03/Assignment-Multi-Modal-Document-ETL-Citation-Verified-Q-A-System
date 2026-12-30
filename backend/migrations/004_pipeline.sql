-- Table layout for stitching, fact ranking, the shared LLM budget and search indexes.

ALTER TABLE document_tables
    ADD region_id    bigint NOT NULL UNIQUE REFERENCES regions ON DELETE CASCADE,
    ADD page_no      int NOT NULL,
    ADD header_rows  int NOT NULL DEFAULT 0,
    ADD columns      real[] NOT NULL DEFAULT '{}',  -- right edge of each value column, 0-1
    -- Set when this table carries on from one on the previous page. Cells are never moved,
    -- so stitching can be repeated and a citation still opens the page the row is on.
    ADD continues_id bigint REFERENCES document_tables ON DELETE SET NULL;

ALTER TABLE facts
    ADD row_path    text[] NOT NULL DEFAULT '{}',
    ADD column_path text[] NOT NULL DEFAULT '{}',
    ADD period_type text NOT NULL DEFAULT 'year' CHECK (period_type IN ('year', 'quarter')),
    ADD is_primary  boolean NOT NULL DEFAULT false;  -- from a main financial statement

CREATE INDEX facts_lookup ON facts (document_id, metric_key, fiscal_year);
CREATE INDEX facts_label ON facts USING gin (to_tsvector('english', metric_raw));
CREATE INDEX chunks_search ON chunks USING gin (search);
CREATE INDEX chunks_embedding ON chunks USING hnsw (embedding vector_cosine_ops);

-- Issues found while joining and checking tables are rebuilt with the document stage.
ALTER TABLE extraction_issues ADD stage text NOT NULL DEFAULT 'extract';

-- One row per LLM request. All processes share this budget.
CREATE TABLE llm_calls (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    interactive boolean NOT NULL,
    started_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    lease_until timestamptz NOT NULL,
    finished_at timestamptz
);
CREATE INDEX ON llm_calls (started_at);

CREATE TABLE llm_pause (
    only_row     boolean PRIMARY KEY DEFAULT true CHECK (only_row),
    paused_until timestamptz NOT NULL
);
INSERT INTO llm_pause (paused_until) VALUES ('-infinity');
