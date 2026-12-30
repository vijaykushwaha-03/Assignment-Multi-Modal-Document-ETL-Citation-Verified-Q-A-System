-- Extracted content. Every row leads back to a region, and so to a page and a box.

-- Boxes are {x, y, width, height} as fractions (0-1) of the page.
CREATE FUNCTION valid_bbox(b double precision[]) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$
    SELECT array_ndims(b) = 1 AND cardinality(b) = 4 AND array_position(b, NULL) IS NULL
       AND b[1] >= 0 AND b[2] >= 0 AND b[3] > 0 AND b[4] > 0
       AND b[1] + b[3] <= 1.000001 AND b[2] + b[4] <= 1.000001
$$;

CREATE TABLE regions (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    document_id uuid NOT NULL,
    page_no     int NOT NULL,
    type        text NOT NULL CHECK (type IN ('heading', 'text', 'table', 'figure')),
    seq         int NOT NULL,  -- reading order on the page
    bbox        double precision[] NOT NULL CHECK (valid_bbox(bbox)),
    text        text NOT NULL DEFAULT '',
    method      text NOT NULL CHECK (method IN ('text_layer', 'ocr', 'vision')),
    confidence  real CHECK (confidence BETWEEN 0 AND 1),
    FOREIGN KEY (document_id, page_no) REFERENCES pages ON DELETE CASCADE,
    UNIQUE (document_id, page_no, seq)
);

CREATE TABLE chunks (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    document_id  uuid NOT NULL REFERENCES documents ON DELETE CASCADE,
    seq          int NOT NULL,
    kind         text NOT NULL CHECK (kind IN ('prose', 'table_summary')),
    section_path text[] NOT NULL DEFAULT '{}',
    text         text NOT NULL,
    search       tsvector GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
    embedding    vector(384),
    UNIQUE (document_id, seq)
);
CREATE TABLE chunk_regions (
    chunk_id  bigint NOT NULL REFERENCES chunks ON DELETE CASCADE,
    region_id bigint NOT NULL REFERENCES regions ON DELETE CASCADE,
    PRIMARY KEY (chunk_id, region_id)
);
CREATE INDEX ON chunk_regions (region_id);

-- A logical table. After stitching, its cells may come from regions on several pages.
CREATE TABLE document_tables (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    document_id uuid NOT NULL REFERENCES documents ON DELETE CASCADE,
    title       text,
    unit_note   text  -- for example "in millions, except per share data"
);
CREATE INDEX ON document_tables (document_id);

CREATE TABLE table_cells (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    table_id    bigint NOT NULL REFERENCES document_tables ON DELETE CASCADE,
    region_id   bigint NOT NULL REFERENCES regions ON DELETE CASCADE,
    row_no      int NOT NULL,
    col_no      int NOT NULL,
    row_path    text[] NOT NULL DEFAULT '{}',
    column_path text[] NOT NULL DEFAULT '{}',
    raw_text    text NOT NULL,
    bbox        double precision[] NOT NULL CHECK (valid_bbox(bbox)),
    UNIQUE (table_id, row_no, col_no)
);
CREATE INDEX ON table_cells (region_id);

CREATE TABLE facts (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    document_id  uuid NOT NULL REFERENCES documents ON DELETE CASCADE,
    cell_id      bigint NOT NULL UNIQUE REFERENCES table_cells ON DELETE CASCADE,
    company      text NOT NULL,
    metric_raw   text NOT NULL,
    metric_key   text,             -- NULL when the label is not in the synonym list
    period_label text NOT NULL,    -- "2022", as printed
    fiscal_year  int,
    period_end   date,
    value        numeric NOT NULL, -- scale already applied
    unit         text NOT NULL,    -- "USD", "USD/share", "percent", "shares"
    scale        numeric NOT NULL DEFAULT 1
);
CREATE INDEX ON facts (document_id);
