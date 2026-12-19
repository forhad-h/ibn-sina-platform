"""Find calendar dates in passages, for a briefing's key-dates table."""

from __future__ import annotations

import re
from datetime import date

from ibn_sina.text import sentences

_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
     "november", "december"], start=1)}
_MONTHS.update({m[:3]: i for m, i in list(_MONTHS.items())})
_MONTHS["sept"] = 9
_MON = r"(?P<mon>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?" \
       r"|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
_PATTERNS = (
    re.compile(rf"\b(?P<day>\d{{1,2}})(?:st|nd|rd|th)?\s+{_MON}\s+(?P<year>(?:19|20)\d{{2}})\b", re.I),
    re.compile(rf"\b{_MON}\s+(?P<day>\d{{1,2}})(?:st|nd|rd|th)?,?\s+(?P<year>(?:19|20)\d{{2}})\b", re.I),
    re.compile(r"\b(?P<year>(?:19|20)\d{2})-(?P<month>\d{2})-(?P<day>\d{2})\b"),
)


def find_dates(text: str) -> list[date]:
    found: list[date] = []
    for pattern in _PATTERNS:
        for m in pattern.finditer(text):
            month = int(m.group("month")) if "month" in m.groupdict() and m.group("month") else \
                _MONTHS[m.group("mon").lower().rstrip(".")]
            try:
                found.append(date(int(m.group("year")), month, int(m.group("day"))))
            except ValueError:
                continue
    return list(dict.fromkeys(found))


def blocks(text: str) -> list[str]:
    """Paragraphs and list items, with headings dropped, so a sentence never runs across a heading."""
    blocks: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or re.match(r"^(?:[-*•]|\d{1,2}[.)])\s+", stripped):
            if current:
                blocks.append(" ".join(current))
                current = []
            if stripped and not stripped.startswith("#"):
                current.append(re.sub(r"^(?:[-*•]|\d{1,2}[.)])\s+", "", stripped))
            continue
        current.append(stripped)
    if current:
        blocks.append(" ".join(current))
    return blocks


def dated_sentences(text: str) -> list[tuple[date, str]]:
    """(date, sentence) pairs for every sentence that names a full calendar date."""
    out = []
    for block in blocks(text):
        for sent in sentences(re.sub(r"[*_`]+", "", block)):
            for d in find_dates(sent):
                out.append((d, sent.strip(" -")))
    return out
