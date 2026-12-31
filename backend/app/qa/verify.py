"""Checks that run in code on every claim before the user sees it."""

import re
from dataclasses import dataclass

from .evidence import Evidence, Source, normalise, numbers

_PLACEHOLDER = re.compile(r"\{([FD]\d+)\}")
_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
_URL = re.compile(r"https?://[^\s<>\"“”|]+")
_UP = re.compile(r"\b(rose|risen|rise|increas\w+|grew|grow\w*|up|higher|gain\w*|climb\w*)\b", re.I)
_DOWN = re.compile(r"\b(fell|fall\w*|declin\w+|decreas\w+|drop\w*|down|lower|reduc\w+|shrank|cut)\b", re.I)


class Rejected(Exception):
    """Why a claim must not be shown."""


@dataclass
class Verified:
    text: str
    sources: list[Source]
    evidence: list[Evidence]


def clean_id(raw: str) -> str:
    """Some models return "{F1}" or "[F1]" where the schema asked for "F1"."""
    return raw.strip().strip("{}[]() ").upper()


def verify(text: str, evidence_ids: list[str], quote: str, pack: dict[str, Evidence], companies: list[str], allowed_documents: set) -> Verified:
    ids = list(dict.fromkeys([clean_id(i) for i in evidence_ids] + _PLACEHOLDER.findall(text)))
    if not ids:
        raise Rejected("no evidence was cited")
    unknown = [i for i in ids if i not in pack]
    if unknown:
        raise Rejected(f"cites evidence that does not exist: {', '.join(unknown)}")
    cited = [pack[i] for i in ids]
    if any(e.document_id not in allowed_documents for e in cited):
        raise Rejected("cites a document that was not selected")

    figures = [e for e in cited if e.kind in ("fact", "derived")]
    passages = [e for e in cited if e.kind == "passage"]
    quoted: list[Source] = []
    if passages:
        # Only passages that contain the quote count. So a claim about two reports needs a
        # quote that both of them print.
        quoted, passages = _find_quote(quote, passages)
        cited = [e for e in cited if e.kind != "passage" or e in passages]
    tables = [e for e in cited if e.kind == "table"]
    written = _PLACEHOLDER.sub(" ", text)
    links = _check_urls(written, passages, tables)
    written = _URL.sub(" ", written)  # digits inside an address are not figures

    _check_years(written, cited, passages, tables)
    _check_companies(text, cited, companies)
    _check_direction(text, pack)
    sources = links + [s for e in figures for s in e.sources]
    sources += _check_numbers(written, passages, tables)
    sources += quoted
    if not passages and tables and not any(s.region_id in {t.sources[0].region_id for t in tables} for s in sources):
        sources += [t.sources[0] for t in tables]

    final = _PLACEHOLDER.sub(lambda m: pack[m[1]].display, text)
    if "{" in final or "}" in final:
        raise Rejected("contains an unfilled placeholder")
    final = re.sub(r"\s*\[(?:[FDPT]\d+(?:,\s*)?)+\]|\s*\((?:[FDPT]\d+(?:,\s*)?)+\)", "", final).strip()
    return Verified(final, list(dict.fromkeys(sources)), cited)


def urls(text: str) -> list[str]:
    return [u.rstrip(".,;:!?)]'’") for u in _URL.findall(text)]


def _check_urls(written, passages, tables) -> list[Source]:
    """An address must be copied exactly: one wrong character leads somewhere else."""
    sources = []
    for url in urls(written):
        if not any(url in urls(e.text) for e in passages + tables):
            raise Rejected("contains a web address that is not in the cited evidence")
        sources += [s for p in passages for t, s in p.regions if url in urls(t)][:1]
    return sources


def _check_years(written, cited, passages, tables) -> None:
    allowed = {str(y) for e in cited for y in e.years} | {y for e in passages + tables for y in _YEAR.findall(e.text)}
    wrong = set(_YEAR.findall(written)) - allowed
    if wrong:
        raise Rejected(f"mentions {', '.join(sorted(wrong))}, which the cited evidence does not cover")


def _check_companies(text, cited, companies) -> None:
    """A company named in the claim must be one whose evidence is cited."""
    present = {e.company for e in cited}
    for company in companies:
        if company in present:
            continue
        core = re.sub(r",?\s+(?:inc|incorporated|corp|corporation|ltd|limited|llc|plc|gmbh|ag)\.?$", "", company.strip(), flags=re.I)
        short = company.split()[0].strip(",.")
        named = (len(core) > 2 and re.search(rf"\b{re.escape(core)}\b", text, re.I)) or (
            len(short) > 2 and re.search(rf"\b{re.escape(short)}\b", text)
        )
        if named and not any(re.search(rf"\b{re.escape(short)}\b", e.text, re.I) for e in cited):
            raise Rejected(f"names {company} without citing its documents")


def _check_direction(text, pack) -> None:
    used = [pack[i] for i in _PLACEHOLDER.findall(text) if i in pack and "from" in pack[i].text and pack[i].kind == "derived"]
    changes = [e for e in used if re.search(r"(increase|decrease) of", e.text)]
    if len(changes) != 1:
        return  # several changes in one sentence are left to the support check
    up, down = bool(_UP.search(text)), bool(_DOWN.search(text))
    if up != down and (changes[0].value > 0) != up:
        raise Rejected("says the figure moved in the wrong direction")


def _check_numbers(written, passages, tables) -> list[Source]:
    """A number typed by the model must be printed in a cited passage or table cell."""
    text = re.sub(r"\b10-[KQ]\b|\bItem \d+\w?|\bNote \d+|\bForm \S+", " ", written)
    typed = numbers(_YEAR.sub(" ", text))
    in_text = set().union(*(numbers(p.text) for p in passages)) if passages else set()
    sources, wrong = [], []
    for n in typed:
        cells = [s for t in tables for raw, _, s in t.cells if numbers(raw) == {n}]
        if cells:
            sources += cells[:1]
        elif n not in in_text:
            wrong.append(n)
    if wrong:
        raise Rejected(f"contains a number that is not in the cited evidence: {', '.join(sorted(wrong))}")
    return sources


def _find_quote(quote, passages) -> tuple[list[Source], list[Evidence]]:
    """The paragraphs that contain the quote, and the passages they belong to."""
    wanted = normalise(quote)
    if len(wanted) < 12:
        raise Rejected("has no supporting quote")
    sources, holding = [], []
    for p in passages:
        found = [s for t, s in p.regions if wanted in normalise(t)][:1]
        if not found and wanted in normalise(" ".join(t for t, _ in p.regions)):  # runs over two paragraphs
            found = [s for t, s in p.regions if normalise(t)[-30:] in wanted or wanted[:30] in normalise(t)] or [p.sources[0]]
        if not found and "\n" in p.text:  # starts with the heading that is printed above the passage
            above, body = p.text.split("\n", 1)
            heading, first = normalise(re.split(r" \| | > ", above)[-1]), normalise(body)
            at = f"{heading} {first}".find(wanted)
            if 0 <= at and at + len(wanted) > len(heading) + 1:  # a heading alone proves nothing
                found = [p.sources[0]]
        if found:
            sources += found
            holding.append(p)
    if not holding:
        raise Rejected("quotes text that is not in the cited passage")
    return sources, holding
