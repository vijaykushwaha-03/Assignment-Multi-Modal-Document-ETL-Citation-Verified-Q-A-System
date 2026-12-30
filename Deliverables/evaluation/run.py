"""Automated evaluation. Exits with an error code if any question fails.

    python Deliverables/evaluation/run.py                 all questions
    python Deliverables/evaluation/run.py trap scan       only ids that contain one of these words
    python Deliverables/evaluation/run.py --fresh         ignore cached AI replies
    python Deliverables/evaluation/run.py --holdout       questions that were never used for tuning

Answers and retrieval are scored separately, so a failure can be traced to the right part.
With an empty cache, the free limit of 10 AI calls a minute makes a full run take about 5 minutes.
"""

import json
import logging
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

import app  # noqa: E402,F401  (sets the DLL path before pymupdf loads)
import pymupdf  # noqa: E402
import yaml  # noqa: E402
from app import db  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.llm.client import LLM  # noqa: E402
from app.qa.answer import ask  # noqa: E402
from app.qa.planner import Plan, scope  # noqa: E402
from app.qa.retrieve import collect  # noqa: E402
from app.storage import Storage  # noqa: E402


def has(pattern: str, text: str) -> bool:
    """Plain values match literally as whole values; patterns with regex syntax match as regex."""
    if re.search(r"[|\\]", pattern):
        return re.search(pattern, text, re.I) is not None
    return re.search(rf"(?<![\d.,]){re.escape(pattern)}(?![\d])", text, re.I) is not None


def judge(q: dict, events: list[dict], docs: dict, storage: Storage) -> list[str]:
    """Reasons this answer fails. An empty list is a pass."""
    problems = []
    claims = [e["claim"] for e in events if e["type"] == "claim"]
    answer = " ".join(c["text"] for c in claims)
    refused = any(e["type"] == "refusal" for e in events)
    if any(e["type"] == "error" for e in events):
        return ["error: " + next(e["text"] for e in events if e["type"] == "error")]
    if any(not c["citations"] for c in claims):
        problems.append("a claim has no citation")

    if q.get("refuse"):
        return problems + ([] if refused and not claims else [f"should refuse, but answered: {answer[:200]}"])
    problems += [f"must not say /{p}/" for p in q.get("forbid", []) if re.search(p, answer, re.I)]
    if "refuse_or" in q:
        if not refused and not any(has(p, answer) for p in q["refuse_or"]):
            problems.append(f"neither refused nor corrected the question: {answer[:200]}")
        return problems

    if refused:
        return problems + ["refused, but the documents contain the answer"]
    problems += [f"answer lacks {v}" for v in q.get("values", []) if not has(v, answer)]
    gaps = " ".join(e["text"] for e in events if e["type"] == "missing")
    problems += [f"gap about {m} not reported" for m in q.get("missing", []) if m not in gaps]

    cited = [(docs[c["docId"]]["name"], c["page"], c["box"], c["docId"]) for claim in claims for c in claim["citations"]]
    for want in q.get("cells", []):
        boxes = [(doc_id, box) for name, page, box, doc_id in cited if (name, page) == (want["file"], want["page"])]
        if not boxes:
            problems.append(f"{want['file']} page {want['page']} not cited")
        elif not any(want["text"] in printed(storage, docs[i]["sha256"], want["page"], box) for i, box in boxes):
            problems.append(f"no highlight on {want['file']} page {want['page']} covers {want['text']}")
    for want in q.get("pages", []):
        if (want["file"], want["page"]) not in {c[:2] for c in cited}:
            problems.append(f"{want['file']} page {want['page']} not cited")
    for name in q.get("files", []):
        if name not in {c[0] for c in cited}:
            problems.append(f"{name} not cited")
    return problems


def printed(storage: Storage, sha256: str, page_no: int, box: list[float]) -> str:
    """Text the PDF itself prints inside a highlight box, independent of our extraction."""
    with pymupdf.open(storage.pdf_path(sha256)) as pdf:
        page = pdf[page_no - 1]
        x, y, w, h = box
        rect = pymupdf.Rect(x * page.rect.width, y * page.rect.height, (x + w) * page.rect.width, (y + h) * page.rect.height)
        return page.get_text(clip=rect + (-1, -1, 1, 1))


def retrieval(pool, q: dict, ids: list, names: dict) -> tuple[int, int]:
    """How many expected pages were in the evidence, using the plan saved with the question."""
    want = {(c["file"], c["page"]) for c in q.get("cells", []) + q.get("pages", [])}
    if not want:
        return 0, 0
    with pool.connection() as conn:
        row = conn.execute("SELECT plan FROM queries WHERE question = %s AND plan IS NOT NULL ORDER BY created_at DESC LIMIT 1", (q["question"],)).fetchone()
        if not row:
            return 0, len(want)
        pack = collect(conn, Plan.model_validate(row["plan"]), scope(conn, ids))
    got = {(names[str(s.document_id)]["name"], s.page) for e in pack.items for s in [*e.sources, *(s for _, s in e.regions)]}
    return len(want & got), len(want)


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.ERROR)
    words = [a for a in sys.argv[1:] if not a.startswith("--")]
    holdout = "--holdout" in sys.argv
    questions = yaml.safe_load((Path(__file__).parent / ("holdout.yaml" if holdout else "questions.yaml")).read_text(encoding="utf-8"))
    questions = [q for q in questions if not words or any(w in q["id"] for w in words)]
    settings = get_settings()
    storage = Storage(settings.storage_dir)

    with db.create_pool(settings.database_url) as pool:
        needed = {c["file"] for q in questions for c in q.get("cells", []) + q.get("pages", [])}
        with pool.connection() as conn:
            rows = conn.execute("SELECT id, sha256, regexp_replace(filename, '\\.pdf$', '') AS name FROM documents").fetchall()
            busy = conn.execute("SELECT count(*) AS n FROM page_tasks WHERE status IN ('pending', 'running')").fetchone()["n"]
            if "--fresh" in sys.argv:
                conn.execute("DELETE FROM llm_cache")
        docs = {str(r["id"]): r for r in rows}
        if lacking := needed - {r["name"] for r in rows}:
            print("Upload these documents first:", ", ".join(sorted(lacking)))
            return 2
        if busy:
            print(f"Documents are still being processed ({busy} steps left). Run this again when they are ready.")
            return 2
            begin = conn.execute("SELECT clock_timestamp() AS t").fetchone()["t"]
        ids = [r["id"] for r in rows]
        llm = LLM(settings, pool)

        def one(q):
            started = time.monotonic()
            events = list(ask(pool, llm, q["question"], ids))
            if any(e["type"] == "error" for e in events):  # one more try, for example after a rate limit
                time.sleep(15)
                events = list(ask(pool, llm, q["question"], ids))
            return q, events, judge(q, events, docs, storage), retrieval(pool, q, ids, docs), time.monotonic() - started

        with ThreadPoolExecutor(2) as threads:  # the provider allows two calls at once
            results = list(threads.map(one, questions))
        with pool.connection() as conn:  # which model really answered: a limited one is replaced by the next
            calls = {r["model"]: r["n"] for r in conn.execute(
                "SELECT model, count(*) AS n FROM usage_events WHERE created_at >= %s AND query_id IS NOT NULL AND outcome IN ('ok', 'cached')"
                " GROUP BY model ORDER BY n DESC", (begin,))}

    failed = found = expected = 0
    report = []
    for q, events, problems, (hit, total), seconds in results:
        failed += bool(problems)
        found, expected = found + hit, expected + total
        print(f"{'FAIL' if problems else 'PASS'}  {q['type']:<15} {q['id']}  ({seconds:.0f} s)")
        for p in problems:
            print(f"        {p}")
        shown = [e["claim"]["text"] if e["type"] == "claim" else e["text"] for e in events if e["type"] in ("claim", "refusal", "missing", "error")]
        if problems:
            print("        answer:", " | ".join(shown)[:500])
        report.append(dict(id=q["id"], type=q["type"], question=q["question"], passed=not problems, problems=problems, answer=shown,
                           retrieval=[hit, total], seconds=round(seconds, 1)))
    print(f"\nAnswers:   {len(results) - failed} of {len(results)} passed")
    print(f"Retrieval: {found} of {expected} expected pages were in the evidence")
    print("AI replies: " + ", ".join(f"{n} from {model}" for model, n in calls.items()))
    if not words:
        out = Path(__file__).parent / ("holdout-report.json" if holdout else "report.json")
        out.write_text(json.dumps(dict(run_at=datetime.now().isoformat(timespec="seconds"), ai_replies=calls, passed=len(results) - failed,
                                       total=len(results), retrieval=[found, expected], results=report), indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Saved {out.relative_to(ROOT)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
