"""Classification levels, banners and portion marks.

The vocabulary is the one every platform shares: ``spec/classification-levels.json`` from bayt-al-hikma
(codes UNCLASSIFIED, CUI, CONFIDENTIAL, SECRET, TOP_SECRET, with aliases such as UNCLASS, U, TS and
"TOP SECRET"). Labels are matched case-insensitively with spaces, hyphens and underscores treated alike.

A briefing is classified at the highest level of any document it cites, or higher if the requester asks
for it; it is never classified lower than its sources. Each paragraph carries a portion mark for the
highest level among the sources it cites. Labels that are not recognised rank above every known level,
so an unfamiliar caveat errs on the side of protection and is shown verbatim.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from importlib import resources


@dataclass(frozen=True)
class Level:
    rank: int
    banner: str  # text for the page banners
    portion: str  # portion mark, e.g. (U)
    color: str  # banner colour, following common US marking conventions


_SPEC = json.loads(resources.files("ibn_sina.spec").joinpath("classification-levels.json").read_text())


def _key(label: str) -> str:
    return re.sub(r"[\s_-]+", " ", label.strip().upper())


_LEVELS = {lv["code"]: Level(lv["rank"], lv["banner"], lv["portion"], lv["color"]) for lv in _SPEC["levels"]}
_BY_KEY = {_key(code): code for code in _LEVELS}
_BY_KEY.update({_key(alias): code for alias, code in _SPEC["aliases"].items()})
_UNKNOWN_COLOR = _SPEC["unknown"]["color"]
LEVEL_NAMES = tuple(_LEVELS)
DEFAULT = "UNCLASSIFIED"


def normalize(label: str | None) -> str:
    """Canonical code (one of LEVEL_NAMES), or the label itself, upper-cased, when it is not recognised."""
    key = _key(label or "")
    if not key:
        return DEFAULT
    return _BY_KEY.get(key, key)


def level(label: str | None) -> Level:
    code = normalize(label)
    known = _LEVELS.get(code)
    if known:
        return known
    # Unknown labels outrank every known level and are displayed as given.
    return Level(len(_LEVELS), code, code, _UNKNOWN_COLOR)


def highest(labels) -> str:
    """The most restrictive of the labels (UNCLASSIFIED when there are none)."""
    best = DEFAULT
    for label in labels:
        if level(label).rank > level(best).rank:
            best = normalize(label)
    return best


def banner(label: str | None) -> str:
    return level(label).banner


def portion_mark(label: str | None) -> str:
    return f"({level(label).portion})"
