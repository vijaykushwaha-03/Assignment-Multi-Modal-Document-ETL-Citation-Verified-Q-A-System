# Document Q&A

Upload financial reports and other PDFs, watch them being processed page by page, and ask questions across them. Every claim in an answer links to a highlighted place on a page. If the documents don't contain the answer, the system says so.

- [Deliverables](Deliverables/README.md): where to find each item the assignment asks for
- [ARCHITECTURE.md](Deliverables/ARCHITECTURE.md): design, trade-offs, scaling and measured results
- [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md): the build in steps, with what is done
- [Evaluation questions](Deliverables/evaluation/questions.yaml): with hand-checked answers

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

The Python environment is kept outside the project so that OneDrive does not sync it. On PowerShell setups where scripts are blocked, use `npm.cmd` instead of `npm`.

The other commands on this page use this environment through `$py`. Set it once in each new terminal. Nothing needs to be activated, so it also works where Windows blocks scripts:

```powershell
$py = "$env:LOCALAPPDATA\docetl\venv\Scripts\python.exe"
```

**3. Settings**

```powershell
Copy-Item .env.example .env
```

Add at least one AI key to `.env`. Each key you add is found at startup, and the next service takes over when one is limited or down:

| Service | Line in `.env` | Optional |
|---|---|---|
| OpenAI | `OPENAI_API_KEY=...` | `OPENAI_MODEL` |
| Claude | `ANTHROPIC_API_KEY=...` | `ANTHROPIC_MODEL` |
| Gemini | `GEMINI_API_KEY=...` | `GEMINI_MODEL` |
| Any OpenAI-compatible service, such as Coarena | `LLM_BASE_URL`, `LLM_API_KEY` and `LLM_MODEL` | The same three with `LLM_FALLBACK_` for a second one |

They are tried in this order: the `LLM_` service, its fallback, OpenAI, Claude, Gemini. To change it, add for example `LLM_ORDER=claude,openai`. The default OpenAI and Claude models are paid; a cheaper model can be set in the optional line.

After changing a key, check it, then restart the backend and the workers:

```powershell
cd backend; & $py -m app.llm.check
```

The database password is read from `%APPDATA%\postgresql\pgpass.conf`; or put it in `DATABASE_URL`, as `postgresql://postgres:password@localhost:5432/docetl`.

> **Use public documents with the free services.** They may keep requests and replies. See section 8.1 of the architecture.

## Run

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start.ps1
```

This starts the API, two workers and the interface, then prints the address: http://localhost:5173. Press Ctrl+C to stop. Logs are in `data\logs`.

To start the parts yourself, use one terminal for each:

```powershell
cd backend;  & $py -m uvicorn app.main:create_app --factory --port 8000 --timeout-graceful-shutdown 2
cd backend;  & $py -m app.ingest.worker      # start as many as you like
cd frontend; npm run dev
```

Add `?demo` to the address to see the interface with sample data and no backend.

## Sample documents

```powershell
& $py scripts\fetch_corpus.py
```

This downloads the reports used by the evaluation into `data\corpus`. Upload them in the Library. You can select several at once. A PDF that is already there, even a re-saved copy, is recognised and not processed again. An 80 to 120 page report takes about 1 to 3 minutes on a 4-core laptop, most of it for the local embedding model.

**Delete** in the Library removes a document, its files, and the saved questions, answers and AI replies that included it. The Ask page suggests questions based on the selected documents.

**Extracted data** in the Library lists the tables, charts, metrics and organisations found in a document. Charts are read by the AI service, so their values are marked approximate.

Web links behind clickable text, such as "Portfolio" in a resume, are saved and can be asked for. Documents uploaded before chart reading was added need to be read once more. Do that, or repeat it after changing the extraction code, with `& $py -m app.ingest.worker --read-again NAME --until-idle` (in `backend`; NAME is part of the file name).

## Test and evaluate

```powershell
cd backend; & $py -m pytest     # uses a separate database, docetl_test, rebuilt on each run
cd ..;      & $py Deliverables\evaluation\run.py   # needs the sample documents, exits with an error if a question fails
```

The tests cover failure and recovery: a page that fails, a crashed worker, two workers on one document, rate limits, and claims that must be rejected. They need no network or API key use.

A first evaluation run takes about 5 to 7 minutes, because the app keeps to 10 AI calls a minute for each provider. Later runs use cached replies; add `--fresh` to ignore them, or `--holdout` for the questions never used for tuning. The last results are in `Deliverables\evaluation`.

## Demo in five minutes

1. Upload a PDF and watch the page strip fill.
2. Ask "Compare R&D spending in 2021 and 2022 for these companies" and click a citation.
3. Ask "What was Apple's revenue in 2030?" to see a refusal.
4. Stop a worker during an upload and start it again. Finished pages are not repeated.
5. Run `& $py Deliverables\evaluation\run.py`.

## Project layout

| Folder | Contents |
|---|---|
| `backend/app/ingest` | Page extraction, tables, OCR, facts, search index, job queue, worker |
| `backend/app/qa` | Question planning, retrieval, claim checks, answer stream |
| `backend/app/llm` | The only code that calls the AI service, and the shared rate limiter |
| `backend/migrations` | Database schema. Applied at startup |
| `frontend/src` | React interface. `httpApi.ts` talks to the backend |
| `Deliverables` | Architecture document, and the evaluation questions, runner and last results |

Known limitations are listed in [ARCHITECTURE.md, section 11](Deliverables/ARCHITECTURE.md#11-known-limitations).
