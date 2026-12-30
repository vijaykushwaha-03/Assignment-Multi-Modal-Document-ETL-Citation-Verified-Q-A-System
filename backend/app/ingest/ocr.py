"""Local OCR. Doubtful lines can be re-read by a vision model; their boxes stay the same."""

import logging
from functools import lru_cache

import numpy as np
import pymupdf

from .tables import Word

log = logging.getLogger(__name__)
OCR_DPI = 200


@lru_cache
def _engine():
    from rapidocr import RapidOCR

    logging.getLogger("RapidOCR").setLevel(logging.WARNING)
    return RapidOCR(params={"EngineConfig.onnxruntime.intra_op_num_threads": 2})


def read_page(page: pymupdf.Page, min_confidence: float, correct=None) -> tuple[list[Word], list[dict]]:
    scale = min(OCR_DPI / 72, 2600 / max(page.rect.width, page.rect.height))
    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
    image = np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.w, 3)
    result = _engine()(image)
    if result.txts is None or not len(result.txts):
        return [], []
    texts, scores = list(result.txts), [float(s) for s in result.scores]
    methods = ["ocr"] * len(texts)

    doubtful = [i for i, s in enumerate(scores) if s < min_confidence]
    fixed: dict[int, str] = {}
    if doubtful and correct:
        fixed = correct(pix.tobytes("png"), {i: texts[i] for i in doubtful})
        for i, text in fixed.items():
            if i in doubtful and text.strip():
                texts[i], methods[i] = text.strip(), "vision"

    words = []
    for box, text, score, method in zip(result.boxes, texts, scores, methods):
        xs, ys = [p[0] / scale for p in box], [p[1] / scale for p in box]
        words += _split(text, min(xs), min(ys), max(xs), max(ys), score, method)

    issues = []
    left = [i for i in doubtful if i not in fixed]
    if left:
        sample = "; ".join(texts[i] for i in left[:3])[:160]
        issues.append(dict(type="low_ocr", title="Some of this scan is hard to read", retryable=True,
                           detail=f"{len(left)} of {len(texts)} lines are below {min_confidence:.0%} confidence, for example: {sample}"))
    if fixed:
        issues.append(dict(type="vision_read", title="Unclear text was read by the AI vision model",
                           detail=f"{len(fixed)} of {len(texts)} lines. Check them against the page if you rely on them."))
    return words, issues


def _split(text: str, x0: float, y0: float, x1: float, y1: float, conf: float, method: str) -> list[Word]:
    """OCR returns whole lines. Share the width between words by character count."""
    unit = (x1 - x0) / max(len(text), 1)
    words, pos = [], 0
    for part in text.split():
        pos = text.index(part, pos)
        words.append(Word(part, x0 + pos * unit, y0, x0 + (pos + len(part)) * unit, y1, (y1 - y0) * 0.8, False, conf, method))
        pos += len(part)
    return words
