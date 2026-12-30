# Document Q&A

Upload financial reports and other PDFs, watch them being processed page by page, and ask questions across them. Every claim in an answer links to a highlighted place on a page. If the documents don't contain the answer, the system says so.

- [ARCHITECTURE.md](ARCHITECTURE.md): design, trade-offs, scaling and measured results
- [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md): the build in steps, with what is done
- [eval/questions.yaml](eval/questions.yaml): evaluation questions with hand-checked answers

## Setup (Windows PowerShell, from the project folder)

You need Python 3.13, Node.js 22 or later, and PostgreSQL 16 with the pgvector extension.

**1. Database.** Create it once, as a PostgreSQL superuser:

```sql
CREATE DATABASE docetl;
\c docetl
CREATE EXTENSION vector;
```

**2. Backend and frontend packages**

```powershell
python -m venv "$env:LOCALAPPDATA\docetl\venv"
& "$env:LOCALAPPDATA\docetl\venv\Scripts\python.exe" -m pip install -r backend\requirements.txt
cd frontend; npm ci; cd ..
```

The Python environment is kept outside the project so that OneDrive does not sync it.

The other commands on this page that start with `python` need this environment. Activate it once in each new terminal:

```powershell
& "$env:LOCALAPPDATA\docetl\venv\Scripts\Activate.ps1"
```

**3. Settings**

```powershell
Copy-Item .env.example .env
```

Fill in `LLM_API_KEY` (Coarena) and `LLM_FALLBACK_API_KEY` (Gemini, optional: remove the three fallback lines to do without it). The database password is read from `%APPDATA%\postgresql\pgpass.conf`; or put it in `DATABASE_URL`, as `postgresql://postgres:password@localhost:5432/docetl`. Any OpenAI-compatible service with JSON-schema output works.

> **Use public documents only.** The configured AI service keeps requests and replies. See section 8.1 of the architecture.

## Run

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start.ps1
```

This starts the API, two workers and the interface, then prints the address: http://localhost:5173. Press Ctrl+C to stop. Logs are in `data\logs`.

To start the parts yourself, use one terminal for each:

```powershell
cd backend;  python -m uvicorn app.main:create_app --factory --port 8000
cd backend;  python -m app.ingest.worker      # start as many as you like
cd frontend; npm run dev
```

Add `?demo` to the address to see the interface with sample data and no backend.

## Sample documents

```powershell
python scripts\fetch_corpus.py
```

This downloads the reports used by the evaluation into `data\corpus`. Upload them in the Library. You can select several at once. A PDF that is already there, even a re-saved copy, is recognised and not processed again. An 80 to 120 page report takes about 1 to 3 minutes on a 4-core laptop, most of it for the local embedding model.

## Test and evaluate

```powershell
cd backend; python -m pytest     # uses a separate database, docetl_test, rebuilt on each run
cd ..;      python eval\run.py   # needs the sample documents, exits with an error if a question fails
```

The tests cover failure and recovery: a page that fails, a crashed worker, two workers on one document, rate limits, and claims that must be rejected. They need no network or API key use.

A first evaluation run takes about 5 to 7 minutes, because the app keeps to 10 AI calls a minute for each provider. Later runs use cached replies; add `--fresh` to ignore them, or `--holdout` for the questions never used for tuning. The last results are in `eval\report.json` and `eval\holdout-report.json`.

## Demo in five minutes

1. Upload a PDF and watch the page strip fill.
2. Ask "Compare R&D spending in 2021 and 2022 for these companies" and click a citation.
3. Ask "What was Apple's revenue in 2030?" to see a refusal.
4. Stop a worker during an upload and start it again. Finished pages are not repeated.
5. Run `python eval\run.py`.

## Project layout

| Folder | Contents |
|---|---|
| `backend/app/ingest` | Page extraction, tables, OCR, facts, search index, job queue, worker |
| `backend/app/qa` | Question planning, retrieval, claim checks, answer stream |
| `backend/app/llm` | The only code that calls the AI service, and the shared rate limiter |
| `backend/migrations` | Database schema. Applied at startup |
| `frontend/src` | React interface. `httpApi.ts` talks to the backend |
| `eval` | Questions, runner and the last report |

Known limitations are listed in [ARCHITECTURE.md, section 11](ARCHITECTURE.md#11-known-limitations).
