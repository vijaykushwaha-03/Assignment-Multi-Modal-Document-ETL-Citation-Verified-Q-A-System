-- Documents, page tasks (the job queue and the checkpoints) and extraction issues.
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE documents (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    sha256           char(64) NOT NULL UNIQUE,
    filename         text NOT NULL,
    company          text,
    title            text,
    fiscal_year      int,
    page_count       int NOT NULL CHECK (page_count > 0),
    size_bytes       bigint NOT NULL,
    pipeline_version int NOT NULL DEFAULT 1,
    created_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE pages (
    document_id uuid NOT NULL REFERENCES documents ON DELETE CASCADE,
    page_no     int NOT NULL CHECK (page_no > 0),
    width_pt    real NOT NULL,
    height_pt   real NOT NULL,
    kind        text CHECK (kind IN ('digital', 'scanned')),  -- NULL until extracted
    PRIMARY KEY (document_id, page_no)
);

-- One row per unit of work. page_no = 0 marks a whole-document stage (stitch, facts, embed).
CREATE TABLE page_tasks (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    document_id uuid NOT NULL REFERENCES documents ON DELETE CASCADE,
    page_no     int NOT NULL CHECK (page_no >= 0),
    stage       text NOT NULL,
    status      text NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'running', 'done', 'failed')),
    priority    int NOT NULL DEFAULT 100,
    attempt     int NOT NULL DEFAULT 0,
    worker_id   text,
    lease_until timestamptz,
    run_after   timestamptz NOT NULL DEFAULT now(),
    last_error  text,
    started_at  timestamptz,
    finished_at timestamptz,
    UNIQUE (document_id, stage, page_no),
    CHECK (status <> 'running' OR (worker_id IS NOT NULL AND lease_until IS NOT NULL))
);
CREATE INDEX page_tasks_claim ON page_tasks (priority, run_after) WHERE status IN ('pending', 'running');

CREATE TABLE extraction_issues (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    document_id uuid NOT NULL,
    page_no     int NOT NULL,
    severity    text NOT NULL CHECK (severity IN ('warning', 'error')),
    type        text NOT NULL,
    title       text NOT NULL,
    detail      text NOT NULL DEFAULT '',
    retryable   boolean NOT NULL DEFAULT false,
    created_at  timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (document_id, page_no) REFERENCES pages ON DELETE CASCADE
);
CREATE INDEX ON extraction_issues (document_id, page_no);

-- Status is derived, never stored twice, so it cannot disagree with the tasks.
-- An expired lease shows as pending, because another worker may claim it.
CREATE VIEW page_status AS
SELECT p.document_id, p.page_no,
       CASE
           WHEN t.failed THEN 'failed'
           WHEN t.running THEN 'running'
           WHEN t.unfinished IS DISTINCT FROM false THEN 'pending'
           WHEN EXISTS (SELECT 1 FROM extraction_issues i
                        WHERE i.document_id = p.document_id AND i.page_no = p.page_no) THEN 'warning'
           ELSE 'done'
       END AS status
FROM pages p
LEFT JOIN LATERAL (
    SELECT bool_or(status = 'failed') AS failed,
           bool_or(status = 'running' AND lease_until >= now()) AS running,
           bool_or(status IN ('pending', 'running')) AS unfinished
    FROM page_tasks t
    WHERE t.document_id = p.document_id AND t.page_no = p.page_no
) t ON true;
