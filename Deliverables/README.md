# Deliverables: Assignment 3, Multi-Modal Document ETL & Citation-Verified Q&A

| Asked for | Where it is |
|---|---|
| 1. Working application | [`frontend`](../frontend), [`backend`](../backend) (API, background worker, database schema) and [`scripts`](../scripts), in the main folder |
| 2. Architecture and trade-off document | [ARCHITECTURE.md](ARCHITECTURE.md) |
| 3. Evaluation suite | [evaluation](evaluation) |

## 1. Working application

It runs locally: a React interface, a FastAPI backend, PostgreSQL with pgvector, and background workers. After the one-time [setup](../README.md#setup-windows-powershell-from-the-project-folder), one command in the main folder starts everything:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start.ps1
```

Then open http://localhost:5173.

There is no live deployment, which the assignment lists as optional. OCR and embeddings run in long-lived local workers, and free hosting plans usually limit memory and background run time.

## 2. Architecture and trade-offs

| The assignment asks for | Section |
|---|---|
| Storage and retrieval choice: SQL, vector or hybrid, with failure modes of each | [5.1](ARCHITECTURE.md#51-why-neither-pure-approach-works) |
| Checkpointing | [3.2](ARCHITECTURE.md#32-checkpointing) |
| Retry | [3.3](ARCHITECTURE.md#33-retry-policy) |
| Citation verification and refusal | [6](ARCHITECTURE.md#6-citation-verification-and-refusal) |

## 3. Evaluation suite

32 questions with automated pass or fail checks. Expected answers were read from the PDFs by hand.

| File | Contents |
|---|---|
| [questions.yaml](evaluation/questions.yaml) | 21 questions: table lookups, cross-document comparisons, narrative, scanned pages, charts, a partial answer and 5 unanswerable "trap" questions |
| [holdout.yaml](evaluation/holdout.yaml) | 11 more, never used for tuning |
| [run.py](evaluation/run.py) | Asks each question and checks the answer, the cited page and the number inside the highlighted box |
| [complex_tables.py](evaluation/complex_tables.py) | Measures how well 20 complex tables from medical papers (PubTabNet) are read. No AI service needed |
| [report.json](evaluation/report.json), [holdout-report.json](evaluation/holdout-report.json) | The last results |

**Last saved results** (30 December 2026)

| Set | Answers passed | Expected pages found |
|---|---|---|
| Main | 17 of 19 | 15 of 15 |
| Held-out | 8 of 11 | 8 of 9 |

- Gemini answered all of these, because the daily limit of the main service (Coarena) was used up. With Coarena alone, the scores were 19 of 19 and 9 of 11.
- No answer contained a wrong figure. The misses were refusals, a service limit, an answer without amounts, and one that cited a different page than expected.
- This run was made before chart reading was added, so the 2 chart questions are not in it yet.

[Section 10](ARCHITECTURE.md#10-evaluation) compares the AI services and explains the limits of these numbers.

To run it, load the [sample documents](../README.md#sample-documents), then in the main folder:

```powershell
$py = "$env:LOCALAPPDATA\docetl\venv\Scripts\python.exe"
& $py Deliverables\evaluation\run.py
& $py Deliverables\evaluation\run.py --holdout
```

The exit code is not 0 if a question fails.