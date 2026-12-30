# Implementation Plan

Companion to [ARCHITECTURE.md](Deliverables/ARCHITECTURE.md). Work is split into 9 phases of small steps. Each phase ends with something you can run and a **done when** check.

**Rule:** do not start a phase until the previous check passes. A bad table found in Phase 2 is a parser fix; found in Phase 6, it looks like an LLM problem.

## Overview

| Phase | Result | Assignment requirement | Priority |
|---|---|---|---|
| 0. Setup | Tools and API key work | - | Must |
| 1. Foundation | Database, API, upload | Ingestion | Must |
| 2. Extraction | Text, tables and boxes from PDFs | Multi-modal content | Must |
| 3. Fault tolerance | Resume from the failed page | Checkpointed recovery | Must |
| 4. Facts and index | Typed numbers, searchable prose | Data modelling | Must |
| 5. Q&A | Verified answers and refusals | Citation-verified Q&A | Must |
| 6. Frontend | UI connected to the real API | Interactive frontend | Must |
| 7. Evaluation | Automated pass/fail report | Evaluation suite | Must |
| 8. Submission | Clean repository and demo | Deliverables | Must |
| 9. Extras | Deployment, chart reading | Optional | Later |

```mermaid
flowchart LR
  P0[0 Setup] --> P1[1 Foundation] --> P2[2 Extraction] --> P3[3 Fault tolerance]
  P3 --> P4[4 Facts + index] --> P5[5 Q&A] --> P7[7 Evaluation] --> P8[8 Submission]
  P1 --> P6[6 Frontend]
  P5 --> P6
  P6 --> P8
```

## Target folder structure

```text
backend/
  app/
    main.py           FastAPI routes
    documents.py      registration and library queries
    storage.py        PDF files and page images
    config.py         reads .env
    db.py             connection pool
    llm/              client.py, limiter.py (the cache is in client.py)
    ingest/           worker.py, queue.py, extract.py, ocr.py, tables.py, structure.py, metrics.py, embed.py
    qa/               planner.py, retrieve.py, evidence.py, answer.py, verify.py
  migrations/         numbered .sql files
  tests/
Deliverables/evaluation/  questions.yaml, holdout.yaml, run.py
frontend/             React UI
```

---

## Phase 0: Setup

- [x] 0.1 PostgreSQL 16 running on `localhost:5432`
- [x] 0.2 pgvector enabled in the `docetl` database
- [x] 0.3 Python packages installed; PyMuPDF and ONNX Runtime load
- [x] 0.4 LLM key tested: JSON schema, refusal, streaming, table image
- [x] 0.5 `.env`, `.env.example` and `.gitignore` created
- [ ] 0.6 First commit (`git init` is done, and `.env` is confirmed ignored)
- [x] 0.7 Run RapidOCR and the embedding model once (the first run downloads the embedding model)
- [x] 0.8 Download public 10-K PDFs (`scripts/fetch_corpus.py`)

**Done when:** OCR reads a test image and the embedding model returns a 384-value vector.

## Phase 1: Foundation

### 1A. Database
- [x] 1.1 Migration runner that applies numbered `.sql` files once
- [x] 1.2 `documents`, `pages`, `page_tasks`, `extraction_issues`
- [x] 1.3 `regions`, `chunks`, `table_cells`, `facts`
- [x] 1.4 `queries`, `claims`, `citations`, `usage_events`, `llm_cache`

### 1B. API
- [x] 1.5 `config.py`: fail at startup if a required setting is missing
- [x] 1.6 `POST /api/documents`: check type and size, hash, store, create one task per page
- [x] 1.7 `GET /api/documents` and `GET /api/documents/{id}`
- [x] 1.8 `GET /api/documents/{id}/pages/{n}/image`

**Done when:** uploading a 50-page PDF creates 50 pending tasks, and uploading it again creates none.

## Phase 2: Extraction

### 2A. Text
- [x] 2.1 Extract blocks with boxes normalised to 0-1
- [x] 2.2 Restore reading order on multi-column pages
- [x] 2.3 Detect headings and store the section path

### 2B. Scanned pages
- [x] 2.4 Classify each page as digital or scanned
- [x] 2.5 OCR scanned pages; store confidence and flag low values

### 2C. Tables
- [x] 2.6 One parser for ruled and borderless tables, from word positions (line detection was not needed)
- [x] 2.7 Borderless tables from aligned number columns
- [x] 2.8 Store each cell with its row path, column path and box
- [x] 2.9 Vision re-read of low-confidence OCR lines, using `gpt-6-2-sol`; boxes stay from OCR

### 2D. Figures
- [x] 2.10 Store the figure region and its caption

**Done when:** for 10 hand-picked pages, boxes drawn over the page image line up with the content, and three known financial tables have every value in the correct row and column.

## Phase 3: Fault tolerance

### 3A. Worker
- [x] 3.1 Claim tasks with `FOR UPDATE SKIP LOCKED`
- [x] 3.2 Lease, renewal, and an ownership check before commit
- [x] 3.3 Save the page output and checkpoint in one transaction
- [x] 3.4 Backoff and maximum attempts by error type

### 3B. LLM client
- [x] 3.5 One client for all calls, with timeout and schema validation
- [x] 3.6 Shared limiter: 10 requests per minute, 2 concurrent, 4 reserved for questions
- [x] 3.7 Honour `Retry-After` and pause every process
- [x] 3.8 Response cache, usage logging, fallback model

### 3C. Recovery controls
- [x] 3.9 `POST /api/documents/{id}/retry`, with an optional page number
- [x] 3.10 `GET /api/events` (SSE progress for the whole library)

**Done when** these automated tests pass:

| Test | Expected result |
|---|---|
| Page 37 of 50 fails, then retry | Only page 37 runs again |
| Worker killed mid-page | Lease expires, page is redone, no duplicate rows |
| Two workers on one document | No page is processed twice |
| Fake server returns 429 | Waits for `Retry-After`; retry budget unchanged |

## Phase 4: Facts and index

- [x] 4.1 Join tables split across pages; keep each row's original page
- [x] 4.2 Flag uncertain joins instead of merging them
- [x] 4.3 Parse numbers: `1,234`, `(1,234)`, `-`, `%`, "in millions"
- [x] 4.4 Parse periods and map metric names through a synonym list
- [x] 4.5 Write `facts`, each linked to its cell
- [x] 4.6 Flag tables whose parts do not match the stated total
- [x] 4.7 Chunk prose by section, and embed prose and table summaries
- [x] 4.8 Add HNSW, full-text and `(company, metric_key, period)` indexes

**Done when:** one SQL query returns R&D for three companies over two years, and each value matches its PDF.

## Phase 5: Q&A

### 5A. Planning and retrieval
- [x] 5.1 Planner returns a validated JSON plan
- [x] 5.2 Compile the plan to parameterised read-only SQL
- [x] 5.3 Vector and full-text search, combined with RRF, run per document
- [x] 5.4 Route questions; run both paths when unsure

### 5B. Answer and verification
- [x] 5.5 Build the evidence pack: facts `F1`, passages `P1`, calculations `D1`
- [x] 5.6 Pre-generation refusal when evidence is missing
- [x] 5.7 Generate claims, then normalise evidence IDs (`{F1}` to `F1`)
- [x] 5.8 Verify ID, scope, number, company and period in code
- [x] 5.9 Support check for prose claims, batched in one call
- [x] 5.10 `POST /api/ask`: stream verified claims over SSE

**Done when:** a comparison question gives cited values, a 2023 trap is refused, and unit tests show the verifier rejects a wrong number, wrong year and invented ID.

## Phase 6: Frontend

- [x] 6.1 Library screen: page strip, issues, retry controls
- [x] 6.2 Split-screen workspace: scope, claims, citations, viewer
- [x] 6.3 Citation click opens the page and highlights the region
- [x] 6.4 Refusal, partial-answer and warning states
- [x] 6.5 Add `src/httpApi.ts`, implementing the `Api` interface in `src/api.ts`
- [x] 6.6 Replace sample pages with server-rendered page images
- [x] 6.7 Connect upload and both SSE streams
- [x] 6.8 Handle errors: server down, stream cut off, file rejected

The original sample data is still available by adding `?demo` to the address.

**Done when:** clicking a citation on a real 10-K highlights the correct cell, on both a digital and a scanned page.

## Phase 7: Evaluation

- [x] 7.1 Grow the corpus to 5-15 documents, including one scanned
- [x] 7.2 Write 19 questions, with answers read from the PDFs **by hand**
- [x] 7.3 Add checks: value, unit, cited page, cited document, refusal
- [x] 7.4 `python Deliverables/evaluation/run.py` prints a report and exits non-zero on failure
- [x] 7.5 Report retrieval and answer results separately
- [x] 7.6 Check for overfitting with 11 held-out questions (`--holdout`) that are never used for tuning

| Type | Questions |
|---|---|
| Table lookup | 5 |
| Cross-document comparison | 3 |
| Narrative | 3 |
| Trap | 5 |
| Partial answer | 1 |
| Scanned page | 2 |

**Done when:** the report runs with one command, and every failure is either fixed or listed under known limitations.

## Phase 8: Submission

- [x] 8.1 README: setup, run commands, known limitations
- [x] 8.2 Replace targets in `ARCHITECTURE.md` with measured results
- [x] 8.3 Test the setup from a fresh clone
- [x] 8.4 Search the repository and git history for `coa_`; it must not appear
- [ ] 8.5 Rehearse the demo below

**Demo order**

1. Upload a PDF and show page-by-page progress.
2. Force one page to fail, retry it, and show that only that page runs.
3. Ask a cross-company question and click a number.
4. Ask a trap question and show the refusal.
5. Run the evaluation.

## Phase 9: Extras, only after Phase 8

- [ ] 9.1 Docker Compose
- [ ] 9.2 Live deployment, only where background workers can run reliably
- [x] 9.3 Chart reading, values marked approximate
- [x] 9.4 Second LLM provider for outages: Coarena first, Gemini as fallback
- [x] 9.5 Duplicate detection by page content, and reuse of embeddings for equal passages
- [x] 9.6 OpenAI, Claude and Gemini found by their key in `.env`; token budgets and daily limits
- [x] 9.7 Extracted data (tables, charts, metrics, organisations) in the Library
- [x] 9.8 Complex tables measured on PubTabNet; unrecognised tables are flagged

## If time runs short

Cut in this order: Phase 9, step 2.9 (vision fallback), step 5.9 (support check), then reduce the corpus to 5 documents.

**Never cut:** page checkpointing, citation boxes, the number check, refusals or the evaluation. Those are what the assignment is testing.

## Risks

| Risk | Early sign | Response |
|---|---|---|
| Borderless tables parse badly | Phase 2 check fails | Use the vision fallback; pick clearer filings |
| 10 requests per minute is too slow | Evaluation is slow | Cache; batch the support checks |
| Daily API limit reached | 429 that does not clear after a minute | Develop against cached responses |
| Provider outage | 5xx or "high demand" errors | Automatic fallback to the second provider |
| Private data sent to the LLM | - | Public filings only; both providers may keep and use free-tier content |
