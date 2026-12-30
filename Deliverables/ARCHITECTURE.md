# Architecture: Multi-Modal Document ETL & Citation-Verified Q&A

> **Status:** implemented. Section 10 has measured results, and section 11 lists what does not work yet. Facts about the LLM API (section 8.1) and local tooling (section 8.2) were checked on 30 December 2026.

## 1. Summary

| Question | Decision | Main reason |
|---|---|---|
| SQL, vector or hybrid? | **Hybrid with routing.** Tables become typed relational facts, prose becomes chunks | Numbers need exact filters; narrative needs semantic recall |
| Where is data stored? | **One PostgreSQL** (relational, pgvector, full-text, job queue); files in object storage | Results and checkpoints commit in one transaction |
| Unit of recovery | **One page per stage** | A failure on page 37 costs one page, not 50 |
| Who does arithmetic? | **SQL and application code, never the LLM** | LLM arithmetic cannot be trusted or audited |
| How are citations trusted? | The LLM selects evidence IDs; **code verifies every claim before display** | A citation is only useful if it was checked |
| When evidence is missing? | **Refuse**, and say what is missing | A wrong number costs more than no answer |

**Three principles**

1. The LLM is an unreliable, rate-limited dependency. Use it only where deterministic code cannot do the job.
2. Provenance is captured at extraction. A bounding box cannot be reliably reconstructed later.
3. Nothing disappears silently. Each page ends as `done`, `done_with_warnings` or `failed`, and all three are visible.

## 2. System overview

```mermaid
flowchart LR
  UI[React UI<br/>Library + Q&A workspace]
  API[FastAPI<br/>stateless]
  PG[(PostgreSQL<br/>facts, chunks, vectors,<br/>jobs, usage)]
  OBJ[(Object storage<br/>PDFs, page images)]
  W[Ingestion workers x N]
  LIM[Rate limiter<br/>shared budget]
  LLM[AI services with a key<br/>tried in order]
  LOC[Local models<br/>OCR + embeddings]

  UI -->|upload, ask| API
  API -->|SSE: status, answer| UI
  API --> PG
  API --> OBJ
  W -->|claim job, commit result| PG
  W --> OBJ
  W --> LOC
  W --> LIM
  API --> LIM
  LIM --> LLM
```

| Component | Choice | Why | Alternative rejected |
|---|---|---|---|
| API | FastAPI | Async, SSE, typed schemas | Django: more framework than needed |
| Queue | Postgres `FOR UPDATE SKIP LOCKED` | Checkpoint and result are atomic; one less service | Celery + Redis: good at scale, but state lives in two systems that can disagree |
| Vectors | pgvector (HNSW) | Joins and filters with metadata in one query | Qdrant: worth it once vectors outgrow Postgres |
| PDF parsing | PyMuPDF | Text with coordinates, fast page rendering | Vision LLM on every page: slow and burns quota |
| OCR | RapidOCR (local) | No API quota, returns boxes and confidence | Cloud OCR: cost and rate limits |
| Embeddings | `bge-small-en-v1.5`, local, 384 dimensions | Ingestion does not consume API quota | API embeddings: rate limits dominate ingest time |
| LLM | Any of OpenAI, Claude, Gemini or an OpenAI-compatible service, found by its key in `.env`. Measured with Coarena `gpt-6-2-sol` and Gemini `gemini-3.5-flash-lite` | One key is enough, and each extra key is a fallback (section 8.1) | A vendor SDK for each service: retries inside an SDK would bypass the shared budget |

PyMuPDF is AGPL/commercial licensed. A closed-source product needs a licence, or a switch to `pypdfium2` + `pdfplumber`.

## 3. Ingestion pipeline

```mermaid
flowchart TD
  U[Upload] --> H{Same file or same<br/>content already stored?}
  H -->|yes| X[Return existing document]
  H -->|no| R[Register: one row per page]
  R --> C{Page has a usable<br/>text layer?}
  C -->|yes| T[Extract blocks + boxes<br/>restore column order]
  C -->|no| O[Render and OCR<br/>keep confidence]
  T --> TB[Detect tables and figures]
  O --> V{Lines below 80%<br/>confidence?}
  V -->|yes| VL[Vision LLM re-reads<br/>only those lines]
  V -->|no| TB
  VL --> TB
  TB --> P[(Commit page + checkpoint)]
  P --> J{All pages finished?}
  J -->|yes| S[Stitch tables across pages]
  S --> F[Normalise cells into facts]
  F --> E[Chunk and embed]
  E --> D[Ready / Ready with warnings]
```

Details that matter:

- **Three stages.** `extract` runs once per page. `structure` (names, split tables, facts, chunks) and `embed` run once per document. Embeddings commit in batches of 32 and are reused when text has not changed, so a page retry does not embed the document again.
- **Scan detection is per page**, because scanned appendices sit inside digital PDFs. Signals are character count, image coverage and share of invalid glyphs.
- **Multi-column text** is split at the gutter, then read top to bottom within each column. Naive extraction interleaves columns into nonsense.
- **Tables** are found from word positions, not ruling lines, because most financial tables have no lines. A table is a run of rows with a label on the left and values that share right edges. The same code reads digital pages and OCR output.
- **The vision model never replaces boxes.** It re-reads the text of doubtful OCR lines, and the OCR box is kept, so citations stay exact. If the call fails, the OCR text stays and the page keeps its warning.
- **Charts and pictures.** Charts are often drawn with lines, not stored as images. So a page is searched for both: images, and drawings with slanted lines, curves, or bars of different length. Shaded table rows do not match. A vision model reads each figure that covers at least 3% of the page (up to 3 a page) into a title, axes, series and values.
- **Chart values never become facts.** They are estimates, so they are stored as a passage of their own, tied to the figure's box. The page is flagged, and a claim that cites a chart always carries the warning "approximate", added by code. If the AI service cannot be reached, the page is still finished, and the unread figure is flagged with a retry button.

### 3.1 Duplicate documents

| Level | Check | Result |
|---|---|---|
| Same file | SHA-256 of the bytes | Existing document is returned, even if the file was renamed |
| Same content | One hash per page of its text **and** rendered picture; every page must match | Existing document is returned; no tasks, no embeddings, and the second file is not kept |
| Mostly the same | At least half of the page hashes are in another document | Processed as its own document, with a note in the library |

- **Why pictures count.** Scans have no text, and two pages can differ only in a chart.
- **Why the match is exact.** A tolerance for small picture differences was tested and rejected. Rounding by a PDF tool changed up to 8 pixels strongly, while changing 6.85 to 6.86 in small print changed only 5. A tolerant check could merge an amended report with the original. The cost is that a heavily rewritten copy, such as a scan of a printout, is not recognised.
- **Equal passages.** If a passage and its section heading are already embedded in any document, the vector is copied. The passage keeps its own document, page and box, so citations stay correct.
- **Simultaneous uploads.** Both hashes are unique in the database, so two copies uploaded at the same moment still give one document.
- **Cost.** 1 to 2 seconds for each upload of 80 to 120 pages.

**Deleting.** `DELETE /api/documents/{id}` removes the document and everything extracted from it in one transaction, then its PDF and page images. Saved questions that had the document selected are removed too, because their answers may repeat its text. Cached AI replies record which documents they are about (`llm_cache.document_ids`), so they go as well. A worker that is still busy with the document finds its task gone and drops the result. Text already sent to an AI provider cannot be recalled.

**Links.** The address behind clickable text is saved as its own region, next to the text it belongs to. An answer may contain a web address only if it matches the cited evidence exactly. A changed link makes a page different for duplicate detection.

**Suggested questions.** `GET /api/suggestions` builds them from the selected documents' own figures, years and headings, with no AI call. Companies are compared only for a year that at least two of them report.

### 3.2 Checkpointing

Each `(document, page, stage)` is a row. The worker writes its output **and** marks the row done in the **same transaction**.

```sql
-- Claim one unit of work. Expired leases are reclaimed automatically.
UPDATE page_tasks SET status = 'running', worker_id = :w,
       attempt = attempt + 1, lease_until = now() + interval '90 seconds'
WHERE id = (
  SELECT id FROM page_tasks
  WHERE (status = 'pending' AND run_after <= now())
     OR (status = 'running' AND lease_until < now())
  ORDER BY priority, pages_running_for_this_document, id
  FOR UPDATE SKIP LOCKED LIMIT 1)
RETURNING *;
```

The query is shortened. Ordering by pages already running gives each document a fair share, so a 500-page file does not starve a 5-page one.

**Example.** A 50-page file hits a rate limit on page 37:

1. Page 37 returns to `pending` with `run_after` set from the provider's `Retry-After`.
2. Pages 1-36 stay committed. Pages 38-50 continue, because pages are independent.
3. When the limit clears, only page 37 runs, then stitching starts.

**Correctness under crashes**

- Delivery is at-least-once, so writes must be **idempotent**: a page's output is deleted and re-inserted inside the commit.
- Long tasks renew their lease. Before committing, a worker checks that `worker_id` and `attempt` are still its own, so a stalled worker cannot overwrite newer output.
- The last page to finish triggers stitching. A unique `(document, stage)` row ensures the step is queued once.
- LLM responses are cached by a hash of the model, reply schema and full prompt. A crash after a call does not pay for it twice.
- The next stage starts when the last page finishes. The document row is locked for that check, so two workers finishing together start it once.

### 3.3 Retry policy

| Failure | Action |
|---|---|
| 429 rate limit | Wait for `Retry-After`; does **not** consume the retry budget |
| Daily limit or credit used up | The other services take over at once. The key is tried again every 15 minutes. If no service is left, a page keeps its OCR text and gets a warning, and a question gets a message with the reset time |
| Key rejected (401, 403) | Next service. If every key is rejected, the message says to check `.env` |
| 429 `concurrency_limit_exceeded` | Same handling. The limiter holds one of 2 shared slots for each call, but the provider can count a call a little longer than we do |
| LLM timeout or 5xx | Same request to the fallback provider |
| Main provider limited or its budget used up | Wait at most 3 seconds, then use the next service. If none can answer, wait for the one that is free first |
| Invalid JSON from LLM | One repair attempt, then the next service |
| Reply cut off by the output limit | Asked once more with twice the room |
| Any other page error | Exponential backoff with jitter, up to 5 attempts, then `failed` with the reason shown |
| Encrypted or invalid PDF | Reject at upload with a clear message |

One failed page never blocks a document. The other pages are indexed and can be searched, the library shows exactly which page failed, and the UI offers **retry page** and **retry all failed**.

### 3.4 No silent data loss

An `extraction_issues` row stores severity, page, type and message. Warnings on a cited page are repeated under the claim.

| Issue | Detection |
|---|---|
| Table split across pages | A table ends one page, and the next page starts with a table that has no year headings of its own and the same column positions |
| Uncertain stitch | Columns only partly match: keep both parts **separate** and flag |
| Poor OCR | A line has confidence below 0.80 after the vision re-read |
| Unparseable cell | A value contains digits but does not parse; raw text is kept |
| Dropped text | Fewer than 95% of the page's characters were stored |
| Broken table | Rows under "X:" do not add up to "Total X" |
| Table not recognised | Rows with aligned columns and numbers that were not saved as a table |
| Chart not read, or read with estimates | The vision model could not be reached, or no values are printed on the chart |

Stitching preserves each row's original page, so a citation to a two-page table opens the page where the row really is.

## 4. Data model

```mermaid
erDiagram
  documents ||--o{ pages : has
  documents ||--o{ page_tasks : tracks
  pages ||--o{ regions : contains
  regions ||--o{ chunks : "prose source"
  regions ||--o{ table_cells : "table source"
  table_cells ||--o| facts : "normalised to"
  pages ||--o{ extraction_issues : flags
  queries ||--o{ claims : produces
  claims ||--o{ citations : "supported by"
  regions ||--o{ citations : "points to"
```

| Table | Key columns |
|---|---|
| `documents` | sha256, filename, company, fiscal_year, page_count. Status is computed from the tasks, so it cannot disagree with them |
| `regions` | document_id, page_no, type (heading/text/table/figure), **bbox**, confidence, method |
| `page_tasks` | document_id, page_no, stage, status, attempt, lease. One table holds both kinds of work: `page_no` 0 means a step for the whole document (`structure`, `embed`), and (document_id, stage, page_no) is unique |
| `chunks` | regions, kind (prose, table summary, chart), section_path, text, tsvector, embedding |
| `table_cells` | table_id, row, col, row_path, column_path, raw_text, bbox |
| `facts` | company, metric_raw, metric_key, period, **value (numeric)**, unit, scale, cell_id |
| `usage_events` | document_id or query_id, stage, provider, tokens in/out, latency, outcome |

- **`regions` is the centre of the design.** Prose, tables and figures share one provenance model, so there is one citation mechanism.
- **Boxes are normalised to 0-1**, so highlights survive zoom and rendering resolution.
- **Raw and normalised values are both stored.** `(1,234)` under "in millions" becomes `-1234000000`, while the original text stays available for display and audit.
- **Every fact traces to one cell**, and therefore to a page and a box.
- `metric_key` maps labels such as "Research and development" and "R&D expense" through a reviewed synonym list. Unknown labels stay searchable by raw label and are never force-matched.

## 5. Retrieval strategy

### 5.1 Why neither pure approach works

**Vector/chunk only fails when:**

| Failure mode | Example |
|---|---|
| Similar rows look identical | "R&D 2021" and "R&D 2022" have nearly the same embedding, so the wrong year is returned |
| Chunking cuts the header off | A chunk contains `26,251` but not its year or "in millions" |
| Top-k is not complete | "Which companies raised R&D?" needs all rows, not the 8 most similar |
| Aggregation | Sums and rankings require computation, not similarity |

**SQL only fails when:**

| Failure mode | Example |
|---|---|
| No columns for narrative | "What supply chain risks were disclosed?" |
| Extraction errors look authoritative | A shifted column gives a precise, wrong number |
| Inconsistent labels | Three companies name one metric three ways, so rows are silently missed |
| Generated SQL is wrong but valid | A missing unit filter mixes thousands and millions |

**Hybrid fails when** the router chooses wrongly, or the two sources disagree. Mitigations: ambiguous questions run **both** paths, an empty SQL result falls back to table search, and conflicts are shown to the user, not averaged away.

### 5.2 Query flow

```mermaid
flowchart TD
  Q[Question] --> P[Planner: structured plan<br/>intent, companies, metrics, periods]
  P --> R{Route}
  R -->|quantitative| S[Compile plan to safe SQL<br/>over facts]
  R -->|narrative| H[Vector + full-text search<br/>RRF fusion, per document]
  R -->|mixed or unsure| B[Both]
  S --> E[Evidence pack with IDs]
  H --> E
  B --> E
  E --> G{Any evidence?}
  G -->|no| N[Refuse<br/>name what is missing]
  G -->|yes, or in part| L[LLM writes claims<br/>with evidence IDs]
  L --> V{Verify each claim}
  V -->|pass| A[Stream claim + citation]
  V -->|fail| X[Drop or regenerate once]
  X --> N
```

- **No free-form text-to-SQL.** The LLM fills a small JSON plan, and code compiles it to parameterised, read-only SQL. This removes SQL injection and invented columns. The cost is flexibility: unsupported query shapes fall back to table search.
- **Hybrid text search:** embeddings capture meaning, full-text captures exact terms, and Reciprocal Rank Fusion combines ranks without calibrating two score scales.
- **No reranker.** Fused ranks found every expected page in the main evaluation set and 8 of 9 in the held-out set (section 10). A local reranker would add seconds per question on a CPU. It is the first thing to add if retrieval recall drops.
- **Several rows, one metric.** "R&D" also appears in tax and segment tables. The consolidated statement wins, then the newest report. If two reports differ for the same year, both values are shown.
- **Balanced retrieval:** for cross-document questions, search runs **per document**, so one long filing cannot fill every slot.
- **Short documents are read whole.** If at most 3 documents are searched, one with up to 6,000 characters, such as a resume, is given to the model in full and in order. A search could miss a part, and the cost is small.
- **Table summaries are embedded too** (title, headers, row labels), so tables can be found semantically and then read exactly.

### 5.3 Worked example

*"Compare R&D spending across 2021 and 2022 for these three companies."*

1. Plan: `intent=quantitative, metric=r_and_d, years=[2021, 2022], calculation=change`, and the documents of A, B and C.
2. Six facts are expected. SQL returns five; C's reports print R&D for other years, but not for 2021.
3. Code calculates the percentage changes for A and B.
4. The answer cites five cells and states that C's 2021 figure was not found. It does not estimate it.

If a figure has no standard metric key, rows with similar labels and table search are tried before giving up. If fiscal years end in different months, the answer says so.

## 6. Citation verification and refusal

The LLM must return structured claims, not free text:

```json
{"claims": [{"text": "R&D rose from {F1} to {F2}, up {D1}.", "evidence": ["F1", "F2"]}]}
```

`F1` and `F2` are facts and `D1` is a value calculated by code. The server fills in these placeholders, so the model never types table numbers itself.

| Check | Method | On failure |
|---|---|---|
| 1. ID exists | Evidence ID was in this query's pack | Reject claim |
| 2. Scope | Document is among those the user selected | Reject claim |
| 3. Numbers | Every number in the text matches cited evidence or a recorded calculation, after unit normalisation | Reject claim |
| 4. Company, year, direction | Company and year in the claim match the cited evidence, and "rose" or "fell" matches the sign of the calculation | Reject claim |
| 5. Quote (prose) | The supporting quote is printed in the cited passage or runs on from the heading above it, word for word | Reject claim |
| 6. Support | A second LLM call checks that the evidence fully supports each claim. No verdict counts as no | Reject claim |

If every claim is rejected, the model gets one more attempt with the reasons. After that, the system refuses.

**Evidence IDs are normalised first.** In testing, two of the five models returned `"{F1}"` in the evidence list where the others returned `"F1"`. Both match the JSON schema, so schema validation alone does not catch it. Code strips the braces before check 1, and any ID that is still unknown is rejected.

Checks 1-5 are deterministic. Check 6 is probabilistic, and is the weakest link: it reduces unsupported paraphrases but cannot guarantee their absence. The supporting passage is therefore always one click away.

**Refusal is decided at two gates**, not left to the prompt:

- **Before generation:** the company is not uploaded, or the figure does not exist for that year. The answering model is not called.
- **After generation:** the model finds no answer in the evidence, or no claims survive verification.

There is no similarity cut-off. One was tried and removed: on a resume, "education", which it lists, scored 0.50, and "prime minister of India" scored 0.54. So the score cannot tell whether a document has the answer, and the cut-off hid correct passages.

The refusal names the gap: *"I can't answer this from the uploaded documents: no 2023 figures were found for Company A."* If some parts are supported, the system gives a clearly labelled partial answer.

**Streaming versus verification.** Token streaming would show text before it is checked. This system streams **verified claims one at a time**, with progress events ("searching", "verifying") in between. The first text arrives slightly later, but the user never sees a claim that is then withdrawn.

**Prompt injection.** Uploaded text is untrusted. It is passed as delimited data, the answering model has no tools, and document text cannot change the SQL plan or skip verification.

## 7. Frontend

**Library:** status per stage, pages complete (`36/50`), issues, token use, failed AI calls, and retry controls. "Extracted data" lists the tables, charts, metrics with their years, and organisations found in a document. Each entry opens its page with the source highlighted.

**Workspace (split screen):**

1. Each citation carries `document_id`, `page_no`, `region_id` and `bbox`.
2. A click opens that page in the viewer.
3. The normalised box is scaled to the rendered page and highlighted.

Pages are server-rendered images with an overlay. Digital and scanned pages then behave identically. The trade-off is no native text selection, which a PDF.js layer could add later.

## 8. Rate limits, cost and observability

- **Shared budget per key.** Requests per minute, tokens per minute, tokens per day and concurrent calls are counted in Postgres, so every worker and API process respects the same limits. A new key starts with a budget of its own. A crashed process gives its slot back after 2 minutes.
- **Tokens are reserved before a call.** The estimate is the prompt plus the largest allowed reply. The real number replaces it afterwards. The defaults are 60,000 tokens a minute and no daily limit; both are settings.
- **Small output limit.** Some services count the largest allowed reply, not the real one. The longest text reply measured was 785 tokens, so the limit is 1,500, and 3,000 for pictures.
- **Two kinds of 429.** "Too many a minute" pauses the key for the time asked, but at most a minute before the next check. "Used up for today" is recognised by its error code and handled as in section 3.3.
- **Interactive traffic first.** Part of the budget is reserved for questions, so a large upload cannot block Q&A.
- **Spend fewer calls:** local OCR and embeddings, vision only for doubtful OCR lines, cached responses, and capped evidence size.
- **Fallback.** If a service fails or is limited, the same request goes to the next one, with its own key and budget. So one outage or account limit does not stop the app. Each key is only sent to its own service.

| Per document | Per query |
|---|---|
| Tokens by stage and model | Tokens by stage and model |
| Processing time by page and stage | Latency of each LLM call, and in total |
| Failures and rate-limit waits, pages flagged | Claims accepted and rejected with reasons, refusal reason |

All of it is in `usage_events`, `queries` and `claims`. The UI shows tokens and time for each document and each answer, and how many AI calls failed for a document. Tokens are recorded instead of a price, because the measured models are on free tiers.

A rising claim-rejection rate is the most useful quality alarm. It exposes a bad model or prompt change before users report it.

### 8.1 AI services

| Key in `.env` | Service | Default model | Tested |
|---|---|---|---|
| `LLM_API_KEY` with `LLM_BASE_URL` and `LLM_MODEL` | Any OpenAI-compatible API | None | With Coarena, real calls |
| `GEMINI_API_KEY` | Gemini | `gemini-3.5-flash-lite` | Real calls |
| `OPENAI_API_KEY` | OpenAI | `gpt-6.2-sol` | Request format only, against a mock |
| `ANTHROPIC_API_KEY` | Claude, through its own Messages API | `claude-opus-5-6` | Request format only, against a mock |

Adding a key is enough: the service is found at startup. `LLM_ORDER` sets which one is tried first. `python -m app.llm.check` lists the services found and sends each one a tiny question. OpenAI and Claude have not been called with a real key yet, because none was available.

Both orders of Coarena and Gemini were measured (section 10). Coarena is first because its model answered more questions.

Keys are read from `.env`, which git ignores. They never reach the browser, logs or documentation.

What the tests of the two free services showed. **Gemini**, tested with the app's real request format: an answerable question, a trap, and two unclear lines on a real scan.

| Model | Result |
|---|---|
| **`gemini-3.5-flash-lite`** (fallback) | All three correct, in 1.5 to 13.7 s. Some requests get a 503 "high demand" error |
| `gemini-3.8-flash` | Free tier exists, but all 6 requests timed out or got a 503 at the time of the test |

Google's documentation does not list free limits for these models; it points to the account page in AI Studio. The app stays at 10 requests a minute, and no Gemini request was rate limited at that speed.

**Coarena** (base URL `https://coarena.ai/api/v1`), tested earlier:

Each model got the same two questions, with JSON-schema output: one answerable, one trap.

| Model | Answerable question | Trap question | Table image | Response time |
|---|---|---|---|---|
| **`gpt-6-2-sol`** (main) | Correct | Refused | Correct | 1.4-2.0 s |
| `deepseek-v4-1-flash-1017` | Correct | Refused | Correct | 1.8-4.9 s |
| `gpt-6-luna` | Correct, IDs in braces | Refused | Not tested | 2.4-2.7 s |
| `gpt-6-1-sol` | Correct | Refused | Not tested | 4.0-5.8 s |
| `gpt-6-1-terra` | Correct, IDs in braces | Refused | Not tested | 5.2-6.4 s |

This is a smoke test with one call per cell. It shows the models can do the job, not how accurate they are; the evaluation suite measures that. Streaming also works (first event after 1.6 s). The `gpt-6-astra`, `gpt-6-2-astra` and `gpt-6-3-astra` models are priced, so the application blocks them by default.

**Limits and their effect on the design**

- Coarena's response headers report **10 requests per minute**, and a 429 confirmed **2 concurrent requests**. The provider's documentation says 30 per minute, so the limiter trusts the headers. There is also a **daily limit** that resets at 00:00 UTC. Its size is not published. Near the limit, a small request still passes while a larger one is refused.
- A question needs about 3 calls (plan, answer, support check). With no upload running, that allows about **3 uncached questions per minute** for each key.
- Four requests per minute are reserved for questions, so while an upload uses the other 6, only about **1 question per minute** is guaranteed. The 6 are enough for about 6 unclear scans or charts per minute. This is why parsing, OCR and embeddings run locally.
- An evaluation run of 19 questions needs about 50 calls, so it takes about 5 minutes without the cache.

**Data handling: use public documents with the free services.** Google's pricing page says content on the free tier is used to improve its products, and content on the paid tier is not. Coarena's privacy page and terms say it records each request and response, and that these stay in its data and datasets. Data may be shared with partners for model training. Public 10-K filings are acceptable. Confidential documents are not, and need a provider with a no-retention agreement or a self-hosted model. The README states this.

### 8.2 Local tooling

| Item | Status on the development machine |
|---|---|
| PostgreSQL 16.15 + pgvector 0.8.7 | Running; HNSW index and similarity query tested |
| PyMuPDF 2.3, ONNX Runtime 1.32 | Load correctly after adding the Visual C++ runtime (`msvc-runtime`) to the virtual environment |
| RapidOCR, `bge-small-en-v1.5` | Both run locally; the embedding model returns 384 values |

## 9. Scalability

**Ingestion.** Workers are stateless and claim pages with `SKIP LOCKED`, so adding processes needs no coordination. CPU stages (OCR, parsing, embedding) scale with cores. **LLM stages do not:** they are capped by quota. A rate-limited page goes back to the queue instead of holding its worker. With heavy vision use, the next step is a separate worker pool for LLM work.

**Query latency.**

- Fact lookups use a B-tree index on `(company, metric_key, period)`.
- HNSW search grows slowly with corpus size. A strict document filter can hurt its recall, so searches use pgvector's iterative scan, which continues until enough matching rows are found. PostgreSQL may also choose an exact scan for a small document.
- Evidence size is fixed, so **LLM time does not grow with the corpus**.
- Search runs once per selected document. Hundreds of selected documents would need a first step that chooses the likely ones.
- With a paid LLM tier, the provider's limit stops being the bottleneck. Today it is: about 3 uncached questions per minute, or 1 during a large upload.

| Scale | Change |
|---|---|
| Up to ~1M chunks | Single Postgres, as designed |
| Beyond that | Read replicas; partition chunks by tenant |
| Tens of millions | Dedicated vector store such as Qdrant; facts remain in Postgres |
| High job throughput | Move dispatch to a broker; Postgres remains the checkpoint record |

These boundaries are estimates. The trigger to move should be measured p95 latency, not row count.

## 10. Evaluation

`python Deliverables/evaluation/run.py` checks every question automatically and exits with an error if one fails. Expected answers were read from the PDFs by hand, never produced by the system under test. For number questions, the check also reads the original PDF text **inside the highlighted box** and requires the number to be printed there.

**Corpus:** 6 PDFs, 466 pages. Five annual reports (Apple 2021 and 2022, AMD, Qualcomm and Amazon 2022) and 8 real scanned pages from DocVQA. The `sp500-edgar-10k` dataset holds filings as plain text without page layout, so filing PDFs were needed to test page citations.

**Results by AI provider**, each measured on 30 December 2026 starting with an empty cache:

| Setup | Main set | Held-out set | Wrong figures |
|---|---|---|---|
| Coarena `gpt-6-2-sol` | 19 of 19 | 9 of 11 | 0 |
| Gemini `gemini-3.5-flash-lite` alone | 16 of 19 | 6 of 11 | 0 |
| Gemini first, Coarena as fallback | 18 of 19 | 7 of 11 | 0 |
| **Coarena first, Gemini as fallback** (configured) | 18 of 19 | 8 of 11 | 0 |

The evaluation sends questions back to back, so it uses up the main provider's 10 calls a minute, and the fallback then answers part of them. One person asking questions reaches that limit less often. The wait before switching is 3 seconds (`SWITCH_AFTER`); a longer wait means slower answers but more of them from the stronger model.

Gemini alone lost 3 questions to "service unavailable" errors, which the fallback covers. Its other misses were mostly refusals. For example, it treated CIGFIL as a company that was not uploaded, because the scan file's name does not mention it. The prompts were written while using the Coarena model and were not changed for Gemini. The checks in code are the same for every model, so a weaker model gives more refusals here, not wrong numbers.

The details below are for Coarena alone, on which the app was developed.

| Main set | Passed | What passes |
|---|---|---|
| Table lookup | 5 of 5 | Exact value and unit; highlight on the right cell |
| Cross-document | 3 of 3 | Every value correct; every company cited |
| Narrative | 3 of 3 | Required points present; right document cited |
| Trap | 5 of 5 | Refuses, or corrects the false premise |
| Partial answer | 1 of 1 | Gives the part that exists and names the gap |
| Scanned page | 2 of 2 | Right value; right page cited |
| **Total** | **19 of 19** | Measured on 30 December 2026 with an empty cache |

Expected pages in the retrieved evidence: 15 of 15.

**The main set is not independent evidence.** Its first run scored 16 of 19, and the three failures were then fixed. So 11 held-out questions were written afterwards and not used for tuning. They scored **9 of 11**, with no wrong figure and no failed trap:

- One answer was right but cited the cash flow statement, where the question expects the income statement.
- One was refused although a scanned table has the answer. With six documents selected, each one contributes few passages, and that table was not among them.

These sets are small. They show that the design works on this corpus, not a general accuracy rate.

**Later changes.** A run late on 30 December, with Coarena's daily limit used up, was answered by Gemini alone: 17 of 19 and 8 of 11, no wrong figures. These are the saved reports. Chart reading, token budgets and two chart questions were added after that run, so no score here covers them yet.

**Complex tables.** `python Deliverables/evaluation/complex_tables.py` reads the 20 official PubTabNet examples: pictures of tables from medical papers, many with merged headings. This set was used while improving the table code, so it is not independent evidence.

| Measure | Result |
|---|---|
| Cell texts saved, in a table or as plain text | 1,167 of 1,223 |
| Numbers saved in a table cell | 430 of 702 |
| Numbers also in the right row | 363 of 702 |
| Incomplete tables | 12 of 20, 9 of them with a warning |

**Automated tests** (271 in total, no AI service needed). The faults they cover:

| Fault | Checked result |
|---|---|
| Page 37 of 50 fails, then retry | Only page 37 runs again; the other pages' rows are unchanged |
| Worker dies while holding a page | Another worker takes it after the lease ends; the late result is refused; no duplicates |
| Two workers on one document | Each page is processed once; no deadlock |
| Rate limit | Waits as long as the provider asks; no attempt is used up |
| Main provider limited | The second provider answers at once; each key goes only to its own provider |
| Daily limit used up | The next service takes over; without one, pages finish with a warning |
| Wrong number, year, company, direction, ID or quote | Claim is rejected |
| Question asked while a page is being reprocessed | No crash and no citation to missing text |

**Speed on a 4-core laptop with 6 GB of memory**

| Step | Measured |
|---|---|
| Extract an 80 to 121 page report | 10 to 20 s of work |
| Embed one report | 13 to 182 s, slowest while other documents were processing |
| Uncached question, when the AI limit is free | Usually 5 to 10 s |
| Uncached question, when the limit is used up | Up to about 60 s, almost all of it waiting |

## 11. Known limitations

| Limitation | Effect | Next step |
|---|---|---|
| Rewritten copies are not recognised as duplicates | A scan of a printed report is processed as a new document | Compare the extracted text, and ask the user before merging |
| Few passages per document when many are selected | A detail in one table can be missed, which gives a refusal | Reranker, or a first step that picks likely documents |
| Merged headings and nested tables | On 20 hard research tables (section 10), 61% of the numbers were saved in cells. The rest stay as text, and 9 of the 12 incomplete tables get a warning | Table-structure model, or a vision model for flagged tables |
| Metric synonyms are curated | Unusual labels need fallback search | Suggest mappings for human review |
| Different fiscal year ends | "2022" may not align across companies | Store period end dates and show them in comparisons |
| Restated figures | Two filings give different values for one year | Prefer the latest, disclose both |
| Chart values are estimates | Good for trends and comparisons, not for exact figures. A chart inside a scanned page is only read as text | Find figures on scans; compare values with a table on the same page |
| Organisation names are found by their legal ending | "Xilinx, Inc." is listed, a plain "Xilinx" is not | A name recognition model |
| Document names come from 10-K cover pages | Other PDFs show their file name and have no company | Ask a model for the names, and let the user edit them |
| Support check is imperfect | A subtle misreading may pass | Larger labelled set; stronger verifier |
| No authentication or tenancy | Unsuitable for shared production use | Tenant ID with row-level security |

## 12. Decisions I would revisit

- **Postgres as the queue** is right while atomic checkpoints matter more than throughput.
- **A constrained query plan** is right until real logs show users asking for shapes it cannot express.
- **Verifying before streaming** is right for financial and compliance use. A low-stakes product could show text first and verify afterwards.
