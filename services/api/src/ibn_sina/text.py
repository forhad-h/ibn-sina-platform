"""Small text utilities shared by the lexical retriever, the hash embedder and the extractive answerer."""

from __future__ import annotations

import re

_TOKEN = re.compile(r"[a-z0-9]+(?:['-][a-z0-9]+)*")

# A compact English stop-word list; enough to keep BM25 and keyword overlap focused on content words.
STOPWORDS = frozenset(
    """a about above after again against all am an and any are as at be because been before being below
    between both but by can could did do does doing down during each few for from further had has have
    having he her here hers herself him himself his how i if in into is it its itself just me more most
    my myself no nor not now of off on once only or other our ours ourselves out over own same she
    should so some such than that the their theirs them themselves then there these they this those
    through to too under until up very was we were what when where which while who whom why will with
    would you your yours yourself yourselves us also may must shall per""".split()  # noqa: SIM905
)


def tokenize(text: str) -> list[str]:
    return _TOKEN.findall(text.lower())


def stem(token: str) -> str:
    """A light suffix stripper so 'reports', 'reported' and 'reporting' meet in the middle."""
    for suffix in ("ingly", "edly", "ing", "ies", "ied", "ed", "es", "s"):
        if len(token) > len(suffix) + 2 and token.endswith(suffix):
            base = token[: -len(suffix)]
            if suffix in ("ies", "ied"):
                return base + "y"
            return base
    return token


def terms(text: str) -> list[str]:
    """Content terms: lower-cased, stop words removed, lightly stemmed."""
    return [stem(t) for t in tokenize(text) if t not in STOPWORDS]


_SENT = re.compile(r"(?<=[.!?])\s+")


def sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT.split(text.replace("\n", " ")) if s.strip()]
