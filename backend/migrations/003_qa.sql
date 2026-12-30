-- Questions, verified claims, citations, usage and the LLM response cache.
CREATE TABLE queries (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    question     text NOT NULL,
    document_ids uuid[] NOT NULL,
    plan         jsonb,
    outcome      text CHECK (outcome IN ('answered', 'partial', 'refused', 'error')),
    reason       text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    finished_at  timestamptz
);

-- Rejected claims are kept: a rising rejection rate is the main quality alarm.
CREATE TABLE claims (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    query_id      uuid NOT NULL REFERENCES queries ON DELETE CASCADE,
    seq           int NOT NULL,
    text          text NOT NULL,
    accepted      boolean NOT NULL,
    reject_reason text,
    UNIQUE (query_id, seq),
    CHECK (accepted OR reject_reason IS NOT NULL)
);

-- Page and box are copied, so old answers still open correctly after re-extraction.
CREATE TABLE citations (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    claim_id    bigint NOT NULL REFERENCES claims ON DELETE CASCADE,
    document_id uuid NOT NULL REFERENCES documents ON DELETE CASCADE,
    page_no     int NOT NULL,
    bbox        double precision[] NOT NULL CHECK (valid_bbox(bbox)),
    label       text NOT NULL,
    region_id   bigint REFERENCES regions ON DELETE SET NULL
);
CREATE INDEX ON citations (claim_id);

CREATE TABLE usage_events (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    document_id   uuid REFERENCES documents ON DELETE CASCADE,
    query_id      uuid REFERENCES queries ON DELETE CASCADE,
    page_no       int,
    stage         text NOT NULL,
    provider      text NOT NULL DEFAULT 'local',
    model         text,
    input_tokens  int NOT NULL DEFAULT 0,
    output_tokens int NOT NULL DEFAULT 0,
    latency_ms    int NOT NULL,
    outcome       text NOT NULL,  -- "ok", "rate_limited", "timeout", "error", "cached"
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON usage_events (document_id);
CREATE INDEX ON usage_events (query_id);

CREATE TABLE llm_cache (
    key        text PRIMARY KEY,  -- hash of model, prompt version and input
    response   jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
