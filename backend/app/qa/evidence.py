"""Evidence the answer may use. Every item knows the page and box it came from."""

import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID


@dataclass(frozen=True)
class Source:
    document_id: UUID
    page: int
    region_id: int | None
    box: tuple[float, ...]
    label: str


@dataclass
class Evidence:
    id: str
    kind: str  # fact, derived, passage, table
    company: str
    text: str  # what the model reads
    document_id: UUID
    years: set[int] = field(default_factory=set)
    display: str = ""  # what replaces the {F1} placeholder
    sources: list[Source] = field(default_factory=list)
    value: Decimal | None = None
    regions: list[tuple[str, Source]] = field(default_factory=list)  # passage: (region text, source)
    cells: list[tuple[str, str, Source]] = field(default_factory=list)  # table: (raw text, row label, source)
    parents: tuple[str, ...] = ()
    metric_key: str | None = None


def round_to(value: Decimal, places: int) -> Decimal:
    return value.quantize(Decimal(1).scaleb(-places), ROUND_HALF_UP)


def _plain(value: Decimal, places: int) -> str:
    text = f"{round_to(value, places):,}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def show_value(value: Decimal, unit: str) -> str:
    sign, size = ("-" if value < 0 else ""), abs(value)
    if unit == "percent":
        return f"{sign}{_plain(size, 2)}%"
    if unit == "USD/share":
        return f"{sign}${size:,.2f}"
    dollar = "$" if unit == "USD" else ""
    if size >= 1_000_000:
        text = f"{sign}{dollar}{_plain(size / 1_000_000, 1)} million"
    else:
        text = f"{sign}{dollar}{_plain(size, 2)}"
    return f"{text} shares" if unit == "shares" else text


def normalise(text: str) -> str:
    """For comparing quotes: ignores case, spacing, punctuation and typographic variants."""
    return " ".join(re.sub(r"[^a-z0-9%$.]+", " ", text.lower().replace("’", "").replace("'", "")).replace(". ", " ").strip(" .").split())


def numbers(text: str) -> set[str]:
    """Numbers in a comparable form: no commas, no trailing zeros."""
    out = set()
    for raw in re.findall(r"\d[\d,]*(?:\.\d+)?", text):
        n = raw.replace(",", "")
        out.add((n.rstrip("0").rstrip(".") if "." in n else n).lstrip("0") or "0")
    return out
