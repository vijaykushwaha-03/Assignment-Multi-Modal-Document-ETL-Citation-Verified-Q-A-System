"""How well are complex tables read? Measured on the 20 official PubTabNet examples.

    python Deliverables/evaluation/complex_tables.py

These are pictures of tables from medical papers, with merged headings, "1.2 ± 0.3" and "12 (34%)".
The pictures are downloaded once into data/pubtabnet. No AI service is used. Takes 1 to 2 minutes.
Every number in the correct answer counts: is it in a table cell, and in the row it belongs to?
"""

import json
import re
import sys
import urllib.request
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

import app  # noqa: E402,F401
import pymupdf  # noqa: E402
from app.ingest.extract import extract_page  # noqa: E402

FOLDER = ROOT / "data" / "pubtabnet"
SOURCE = "https://raw.githubusercontent.com/ibm-aur-nlp/PubTabNet/master/examples/"
LABELS = "PubTabNet_Examples.jsonl"


def fetch(name: str) -> Path:
    path = FOLDER / name
    if not path.exists():
        FOLDER.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(SOURCE + name, timeout=60) as reply:
            path.write_bytes(reply.read())
    return path


def plain(text: str) -> str:
    return re.sub(r"[^a-z0-9.%]", "", re.sub(r"<[^>]+>", "", text).lower())


def expected(html: dict) -> dict[tuple[int, int], str]:
    """The labelled table as {(row, column): text}. A merged cell takes up all its places but is listed once."""
    cells, taken, out = iter(html["cells"]), set(), {}
    row, col, spans = -1, 0, None
    for token in html["structure"]["tokens"]:
        if token == "<tr>":
            row, col = row + 1, 0
        elif token in ("<td>", "<td"):
            spans = {"row": 1, "col": 1}
        elif spans and (m := re.search(r'(row|col)span="(\d+)"', token)):
            spans[m[1]] = int(m[2])
        if spans and token in ("<td>", ">"):
            while (row, col) in taken:
                col += 1
            taken |= {(row + a, col + b) for a in range(spans["row"]) for b in range(spans["col"])}
            out[row, col] = plain("".join(next(cells)["tokens"]))
            col, spans = col + spans["col"], None
    return out


def measure(sample: dict) -> dict:
    image = str(FOLDER / sample["filename"])
    with pymupdf.open(image) as picture, pymupdf.open() as pdf:
        size = picture[0].rect
        page = pdf.new_page(width=size.width * 0.75, height=size.height * 0.75)
        page.insert_image(page.rect, filename=image)
        content = extract_page(page)
    want = expected(sample["html"])
    texts = [t for t in want.values() if t]
    saved = plain(" ".join(r.text for r in content.regions))
    cells: dict[str, list] = {}
    for region in content.regions:
        for cell in region.table.cells if region.table else []:
            cells.setdefault(plain(cell.text), []).append(cell)
    numbers = [(place, t) for place, t in want.items() if place[1] > 0 and re.match(r"\d", t)]
    in_row = 0
    for (row, col), text in numbers:
        label = next((want[row, c] for c in range(col) if want.get((row, c))), "")
        in_row += any(label and label in plain(" ".join(c.row_path)) for c in cells.get(text, []))
    return dict(name=sample["filename"], texts=len(texts), saved=sum(t in saved for t in texts), numbers=len(numbers),
                in_cell=sum(t in cells for _, t in numbers), in_row=in_row, flagged=bool(content.issues))


def main() -> None:
    samples = [json.loads(line) for line in fetch(LABELS).read_text(encoding="utf-8").splitlines()]
    for s in samples:
        fetch(s["filename"])
    with ProcessPoolExecutor(2) as processes:
        results = []
        for r in processes.map(measure, samples):
            results.append(r)
            print(f"{r['name']:24} text saved {r['saved']:3}/{r['texts']:<3}  numbers in a cell {r['in_cell']:3}/{r['numbers']:<3}"
                  f"  in the right row {r['in_row']:3}  {'flagged' if r['flagged'] else ''}", flush=True)
    total = {k: sum(r[k] for r in results) for k in ("texts", "saved", "numbers", "in_cell", "in_row")}
    unread = [r for r in results if r["in_cell"] < 0.9 * r["numbers"]]
    print(f"\nText saved:             {total['saved']} of {total['texts']}")
    print(f"Numbers in a cell:      {total['in_cell']} of {total['numbers']}")
    print(f"In the right row too:   {total['in_row']} of {total['numbers']}")
    print(f"Incomplete tables:      {len(unread)} of {len(results)}, of which {sum(r['flagged'] for r in unread)} have a warning")


if __name__ == "__main__":
    main()