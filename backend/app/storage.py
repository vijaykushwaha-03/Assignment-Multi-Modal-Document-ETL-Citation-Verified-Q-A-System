"""PDF files and rendered pages on disk, addressed by content hash.

Client filenames are never used as paths. PyMuPDF is not thread-safe, and FastAPI runs these
functions in a thread pool, so every PyMuPDF call holds one lock.
"""

import hashlib
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import pymupdf

RENDER_DPI = 144
MAX_RENDER_PX = 2400
_pdf_lock = threading.Lock()
log = logging.getLogger(__name__)


class RejectedFile(Exception):
    """The upload cannot be accepted. The message is shown to the user."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class StoredPdf:
    sha256: str
    size_bytes: int
    page_sizes: list[tuple[float, float]]
    page_hashes: list[str]

    @property
    def content_hash(self) -> str | None:
        return content_hash(self.page_hashes)


class Storage:
    def __init__(self, root: Path):
        self.root = root
        (root / "pdf").mkdir(parents=True, exist_ok=True)
        (root / "pages").mkdir(parents=True, exist_ok=True)

    def pdf_path(self, sha256: str) -> Path:
        return self.root / "pdf" / f"{sha256}.pdf"

    def save_pdf(self, source: BinaryIO, max_bytes: int, max_pages: int) -> StoredPdf:
        temp = self.root / "pdf" / f"{uuid.uuid4().hex}.tmp"
        digest, size = hashlib.sha256(), 0
        try:
            with temp.open("wb") as out:
                while block := source.read(1 << 20):
                    if size == 0 and b"%PDF-" not in block[:1024]:
                        raise RejectedFile("This file is not a PDF.", 415)
                    size += len(block)
                    if size > max_bytes:
                        raise RejectedFile(f"The file is larger than {max_bytes >> 20} MB.", 413)
                    digest.update(block)
                    out.write(block)
            if size == 0:
                raise RejectedFile("The file is empty.")
            page_sizes = _inspect(temp, max_pages)
            page_hashes = fingerprint(temp)
            sha256 = digest.hexdigest()
            with _pdf_lock:
                if not self.pdf_path(sha256).exists():
                    os.replace(temp, self.pdf_path(sha256))
            return StoredPdf(sha256, size, page_sizes, page_hashes)
        finally:
            temp.unlink(missing_ok=True)

    def discard_pdf(self, sha256: str) -> None:
        """Delete the PDF and its page images."""
        folder = self.root / "pages" / sha256
        with _pdf_lock:
            for path in [self.pdf_path(sha256), *folder.glob("*")]:
                _remove(path, path.unlink)
            try:
                _remove(folder, folder.rmdir)
            except OSError as exc:  # it is empty now, so nothing of the document is left
                log.warning("Empty folder %s could not be removed: %s", folder, exc)

    def page_image(self, sha256: str, page_no: int) -> Path:
        """Render a page once and reuse the PNG."""
        target = self.root / "pages" / sha256 / f"{page_no}@{RENDER_DPI}.png"
        if target.exists():
            return target
        with _pdf_lock:
            if not target.exists():
                data = self.pdf_path(sha256).read_bytes()
                target.parent.mkdir(exist_ok=True)
                with pymupdf.open(stream=data, filetype="pdf") as pdf:
                    page = pdf[page_no - 1]
                    zoom = min(RENDER_DPI / 72, MAX_RENDER_PX / max(page.rect.width, page.rect.height))
                    png = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False).tobytes("png")
                temp = target.with_suffix(".tmp")
                temp.write_bytes(png)
                os.replace(temp, target)
        return target


def _remove(path: Path, action) -> None:
    for attempt in range(20):
        try:
            return action()
        except FileNotFoundError:
            return
        except PermissionError:
            if attempt == 19:
                raise
            try:
                path.chmod(0o700)  # OneDrive marks folders read-only, and Windows then refuses to remove them
            except OSError:
                pass
            time.sleep(0.1 if attempt else 0)  # or a worker, a download or a sync is using it


def fingerprint(path: Path) -> list[str]:
    """One hash per page, of its text, its rendered picture and its web links.

    It survives a new file name, new metadata and re-compression. It must match exactly. A
    tolerance for small picture differences would be unsafe: one changed digit moves fewer
    pixels than the rounding noise of some PDF tools.
    """
    with _pdf_lock:
        pdf = pymupdf.open(stream=path.read_bytes(), filetype="pdf")
    try:
        hashes = []
        for n in range(pdf.page_count):
            with _pdf_lock:  # taken per page, so a long PDF does not block the page viewer
                try:
                    page = pdf[n]
                    zoom = min(1.0, 1600 / max(page.rect.width, page.rect.height, 1))
                    picture = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), colorspace=pymupdf.csGRAY, alpha=False)
                    digest = hashlib.sha256(" ".join(page.get_text().split()).encode("utf-8", "replace"))
                    digest.update(f"\0{picture.width}x{picture.height}\0".encode())
                    digest.update(picture.samples)
                    digest.update("\0".join(sorted(link.get("uri") or "" for link in page.get_links())).encode("utf-8", "replace"))
                    hashes.append(digest.hexdigest())
                except (pymupdf.mupdf.FzErrorBase, RuntimeError, ValueError) as exc:
                    log.warning("Page %s has no fingerprint: %s", n + 1, exc)
                    hashes.append("")
        return hashes
    finally:
        with _pdf_lock:
            pdf.close()


def content_hash(page_hashes: list[str]) -> str | None:
    """None if any page is unknown: then the document is never treated as a copy."""
    return hashlib.sha256("".join(page_hashes).encode()).hexdigest() if page_hashes and all(page_hashes) else None


def _inspect(path: Path, max_pages: int) -> list[tuple[float, float]]:
    # Read from memory, not from the path: after a failed open PyMuPDF can keep the file
    # handle, and Windows cannot delete an open file. The lock allows one copy at a time.
    with _pdf_lock:
        try:
            with pymupdf.open(stream=path.read_bytes(), filetype="pdf") as pdf:
                if pdf.needs_pass:
                    raise RejectedFile("The PDF is password-protected. Remove the password and upload it again.")
                if pdf.page_count == 0:
                    raise RejectedFile("The PDF has no readable pages.")
                if pdf.page_count > max_pages:
                    raise RejectedFile(f"The PDF has {pdf.page_count} pages. The limit is {max_pages}.")
                return [(page.rect.width, page.rect.height) for page in pdf]
        except (pymupdf.FileDataError, pymupdf.mupdf.FzErrorBase, RuntimeError, ValueError) as exc:
            log.warning("Rejected damaged PDF: %s", exc)
            raise RejectedFile("The PDF is damaged and can't be opened.") from exc
