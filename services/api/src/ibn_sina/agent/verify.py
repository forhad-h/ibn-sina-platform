"""Query verification: check an answer against the sources its tools returned before it is shown.

* every [n] must name a source a tool actually returned (others are removed and counted);
* every sentence that states something should cite a source; uncited ones are listed;
* every number, date or identifier in a cited sentence must appear in the sources it cites, so a figure the
  model made up (or misread) is flagged rather than passed on;
* tools that failed or found nothing are reported, so "no AIS data" is visible as a gap, not hidden.
"""

from __future__ import annotations

import re
from typing import Any

from ibn_sina.agent.tools import Source
from ibn_sina.text import sentences

_MARKERS = re.compile(r"\[(\s*\d+\s*(?:[,;]\s*\d+\s*)*)\]")
_NUMBER = re.compile(r"(?<![\w.])\d[\d,.:]*\d|(?<![\w.])\d(?![\w])")
NOT_FOUND_HINTS = ("couldn't find", "could not find", "do not cover", "don't cover", "no information",
                   "not found", "no position", "no fixes", "no entity", "do not appear", "no chain", "no track",
                   "no reports", "no reporting gaps", "no anomalies")


def _norm_number(s: str) -> str:
    return s.replace(",", "").rstrip(".")


def verify(text: str, sources: list[Source], tool_log: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
    """Return the answer with invalid markers removed and a verification report."""
    invalid: list[int] = []

    def fix(m: re.Match) -> str:
        nums = [int(n) for n in re.split(r"[,;]", m.group(1))]
        ok = [n for n in nums if 1 <= n <= len(sources)]
        invalid.extend(n for n in nums if n not in ok)
        return "".join(f"[{n}]" for n in dict.fromkeys(ok))

    cleaned = _MARKERS.sub(fix, text)
    # "...port of call. [1]" -> "...port of call [1]." so a marker stays with the sentence it supports.
    cleaned = re.sub(r"([.!?])((?:[ \t]*\[\d+\])+)", lambda m: " " + m.group(2).strip() + m.group(1), cleaned)
    cleaned = re.sub(r"[ \t]+([.,;:])", r"\1", cleaned).strip()

    uncited, unsupported = [], []
    cited: list[int] = []
    for sent in sentences(cleaned):
        refs = [int(n) for g in _MARKERS.findall(sent) for n in re.split(r"[,;]", g)]
        body = re.sub(r"\s+([.,;:!?])", r"\1", _MARKERS.sub("", sent)).strip()
        if not refs:
            if len(body.split()) >= 4 and not any(h in body.lower() for h in NOT_FOUND_HINTS):
                uncited.append(body)
            continue
        cited += refs
        support = " ".join(sources[n - 1].text + " " + sources[n - 1].title for n in refs)
        support_nums = {_norm_number(x) for x in _NUMBER.findall(support)}
        support_flat = support.replace(",", "")
        for num in _NUMBER.findall(body):
            k = _norm_number(num)
            if len(k) < 2 or k in support_nums or k in support_flat:
                continue
            unsupported.append({"sentence": body, "value": num})
    failed = [t["name"] for t in tool_log if t.get("error")]
    empty = [t["name"] for t in tool_log if t.get("empty")]
    used = list(dict.fromkeys(cited))
    abstained = not used and any(h in cleaned.lower() for h in NOT_FOUND_HINTS)
    report = {
        "verified": bool(used) and not invalid and not unsupported and not uncited,
        "abstained": abstained,
        "citations": len(used),
        "cited": used,
        "invalid_citations": invalid,
        "uncited_sentences": uncited,
        "unsupported_values": unsupported,
        "tools_failed": failed,
        "tools_empty": empty,
    }
    return cleaned, report
