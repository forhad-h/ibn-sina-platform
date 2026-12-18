"""Classification levels, banners and portion marks.

A briefing is classified at the highest level of any document it cites, or higher if the requester asks
for it; it is never classified lower than its sources. Each paragraph carries a portion mark for the
highest level among the sources it cites. Labels that are not recognised rank above every known level,
so an unfamiliar caveat errs on the side of protection and is shown verbatim.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Level:
    rank: int
    banner: str  # text for the page banners
    portion: str  # portion mark, e.g. (U)
    color: str  # banner colour, following common US marking conventions


_LEVELS = {
    "UNCLASS": Level(0, "UNCLASSIFIED", "U", "#007a33"),
    "CUI": Level(1, "CUI", "CUI", "#502b85"),
    "CONFIDENTIAL": Level(2, "CONFIDENTIAL", "C", "#0033a0"),
    "SECRET": Level(3, "SECRET", "S", "#c8102e"),
    "TOP SECRET": Level(4, "TOP SECRET", "TS", "#ff8c00"),
}
_ALIASES = {
    "U": "UNCLASS", "UNCLASSIFIED": "UNCLASS", "UNCLAS": "UNCLASS", "OFFICIAL": "UNCLASS",
    "C": "CONFIDENTIAL", "S": "SECRET", "TS": "TOP SECRET", "TOP_SECRET": "TOP SECRET", "TOPSECRET": "TOP SECRET",
}
LEVEL_NAMES = tuple(_LEVELS)


def normalize(label: str | None) -> str:
    """Canonical label: one of LEVEL_NAMES, or the upper-cased label itself when it is not recognised."""
    key = " ".join((label or "UNCLASS").upper().replace("-", " ").split())
    key = _ALIASES.get(key, key)
    return key or "UNCLASS"


def level(label: str | None) -> Level:
    key = normalize(label)
    known = _LEVELS.get(key)
    if known:
        return known
    # Unknown labels outrank every known level and are displayed as given.
    return Level(len(_LEVELS), key, key, "#5b2c06")


def highest(labels) -> str:
    """The most restrictive of the labels (UNCLASS when there are none)."""
    best = "UNCLASS"
    for label in labels:
        if level(label).rank > level(best).rank:
            best = normalize(label)
    return best


def banner(label: str | None) -> str:
    return level(label).banner


def portion_mark(label: str | None) -> str:
    return f"({level(label).portion})"
