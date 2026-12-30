"""Download the public documents used for development and evaluation into data/corpus.

Five annual reports, plus one PDF assembled from real scanned pages of the DocVQA dataset.
"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

APPLE = "https://s2.q4cdn.com/470004039/files/doc_financials"
ARCHIVE = "https://www.annualreports.com/HostedData/AnnualReportArchive"
FILES = {
    "apple-10k-2021.pdf": f"{APPLE}/2021/q4/_10-K-2021-(As-Filed).pdf",
    "apple-10k-2022.pdf": f"{APPLE}/2022/q4/_10-K-2022-(As-Filed).pdf",
    "amd-annual-report-2022.pdf": f"{ARCHIVE}/a/NASDAQ_AMD_2022.pdf",
    "qualcomm-10k-2022.pdf": f"{ARCHIVE}/q/NASDAQ_QCOM_2022.pdf",
    "amazon-annual-report-2022.pdf": "https://s2.q4cdn.com/299287126/files/doc_financials/2023/ar/Amazon-2022-Annual-Report.pdf",
}
SCANS = "docvqa-scans.pdf"
SCAN_PAGES = 8
TARGET = Path(__file__).resolve().parents[1] / "data" / "corpus"


def fetch(item: tuple[str, str]) -> str:
    name, url = item
    path = TARGET / name
    if path.exists():
        return f"{name}: already downloaded"
    temp = path.with_suffix(".part")
    with httpx.stream("GET", url, timeout=30, follow_redirects=True) as r:
        r.raise_for_status()
        with temp.open("wb") as out:
            for block in r.iter_bytes():
                out.write(block)
    with temp.open("rb") as f:
        is_pdf = b"%PDF-" in f.read(1024)
    if not is_pdf:
        temp.unlink()
        raise RuntimeError(f"{name}: the server did not return a PDF")
    temp.replace(path)
    return f"{name}: {path.stat().st_size / 1e6:.1f} MB"


def build_scans() -> str:
    """One PDF page per distinct DocVQA document, image only, with no text layer."""
    path = TARGET / SCANS
    if path.exists():
        return f"{SCANS}: already downloaded"
    import pymupdf

    rows = httpx.get(
        "https://datasets-server.huggingface.co/rows", timeout=60,
        params={"dataset": "lmms-lab-encoder/DocVQA", "config": "DocVQA", "split": "validation", "offset": 0, "length": 100},
    ).raise_for_status().json()["rows"]
    images = {r["row"]["docId"]: r["row"]["image"]["src"] for r in reversed(rows)}
    with pymupdf.open() as pdf:
        for doc_id in sorted(images)[:SCAN_PAGES]:
            data = httpx.get(images[doc_id], timeout=60).raise_for_status().content
            image = pymupdf.Pixmap(data)
            width, height = 612, 612 * image.height / image.width
            pdf.new_page(width=width, height=height).insert_image((0, 0, width, height), stream=data)
        pdf.save(path, garbage=3)
    return f"{SCANS}: {SCAN_PAGES} pages"


if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
    import app  # noqa: F401  (sets the DLL path for pymupdf on Windows)

    TARGET.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(3) as pool:
        print("\n".join(pool.map(fetch, FILES.items())))
    print(build_scans())
