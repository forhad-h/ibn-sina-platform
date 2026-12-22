"""Rule-based entity and relation extraction: no model, deterministic, the default and the CI baseline.

It finds capitalised name spans, decides their type from what surrounds them (vessel prefixes and words such
as "tanker", person titles, organisation and place suffixes, "flies the flag of", an IMO number in brackets,
a defined acronym), and reads relations from short cue phrases between two names in one sentence ("owned by",
"operated by", "'s master,", "chief executive of", "arrived at"). Two names in one sentence with no cue
between them are recorded as *mentioned with*, the weakest kind of link. Names learned anywhere in the corpus
(the gazetteer) are found again wherever they recur, including "the Kestrel Dawn" with no cue at all.

Model-based detectors (GLiNER, spaCy, Claude) reuse this module's sentence splitting, identifier parsing and
relation rules, so a model only has to find names.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ibn_sina.entities.gazetteer_data import COUNTRY_NAMES
from ibn_sina.entities.models import (
    AIRCRAFT,
    CO_MENTION,
    EVENT,
    LOCATION,
    ORGANIZATION,
    PERSON,
    VESSEL,
)
from ibn_sina.entities.normalize import PERSON_TITLES, acronym_matches, fold, imo_valid, normalize_name
from ibn_sina.text import STOPWORDS

# --------------------------------------------------------------------------------------------------------------
# Units: sentences, list items and headings, with offsets into the chunk.

_ABBREV = {"mr", "ms", "mrs", "dr", "capt", "cdr", "lt", "gen", "st", "no", "inc", "ltd", "co", "corp", "jr", "sr",
           "vs", "adm", "col", "maj", "sgt", "prof", "fig", "approx", "e.g", "i.e", "u.s", "u.k", "sa", "bros"}
_SENT_END = re.compile(r"[.!?][\"”’)\]]?\s+(?=[\"“(\[]?[A-Z0-9])")
_LIST_ITEM = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")


@dataclass
class Unit:
    start: int
    end: int
    kind: str  # 'sentence' | 'item' | 'heading'

    def text(self, content: str) -> str:
        return content[self.start:self.end]


def units(content: str) -> list[Unit]:
    out: list[Unit] = []
    para: list[tuple[int, int]] = []

    def flush() -> None:
        if not para:
            return
        start, end = para[0][0], para[-1][1]
        out.extend(_split_sentences(content, start, end))
        para.clear()

    pos = 0
    for line in content.split("\n"):
        s, e = pos, pos + len(line)
        pos = e + 1
        stripped = line.strip()
        if not stripped:
            flush()
            continue
        lead = len(line) - len(line.lstrip())
        if stripped.startswith("#"):
            flush()
            hs = s + lead + (len(stripped) - len(stripped.lstrip("#").lstrip()))
            out.append(Unit(hs, e, "heading"))
        elif m := _LIST_ITEM.match(line):
            flush()
            out.append(Unit(s + m.end(), e, "item"))
        else:
            if not para:
                para.append((s + lead, e))
            else:
                para.append((s, e))
    flush()
    # Emphasis markers around a whole line (*...*) are noise.
    cleaned = []
    for u in out:
        st, en = u.start, u.end
        while st < en and content[st] in "*_ ":
            st += 1
        while en > st and content[en - 1] in "*_ ":
            en -= 1
        if en > st:
            cleaned.append(Unit(st, en, u.kind))
    return cleaned


def _split_sentences(content: str, start: int, end: int) -> list[Unit]:
    text = content[start:end]
    out: list[Unit] = []
    cur = 0
    for m in _SENT_END.finditer(text):
        before = text[cur:m.start() + 1]
        word = re.findall(r"([A-Za-z.]+)\.$", before)
        if word and (word[0].lower().rstrip(".") in _ABBREV or re.fullmatch(r"[A-Z]", word[0].rstrip("."))):
            continue  # an abbreviation or an initial ("Captain R. Okafor"), not the end of a sentence
        out.append(Unit(start + cur, start + m.start() + 1, "sentence"))
        cur = m.end()
    if cur < len(text):
        out.append(Unit(start + cur, end, "sentence"))
    return out


# --------------------------------------------------------------------------------------------------------------
# Candidate names.

_TOKEN = r"(?:[A-Z]/[A-Z](?![A-Za-z])|[A-Z]\.(?=\s+[A-Z])|[A-Z][A-Za-z0-9'’\-]*|[A-Z]{2,}[0-9]*)"
_CONNECT = r"(?:\s+(?:of|and|&|de|du|da|al|bin|van|von|der|la|del|y)\s+|\s+|-)"
_SPAN = re.compile(rf"(?<![\w'’]){_TOKEN}(?:{_CONNECT}{_TOKEN})*")
_EVENT_ID = re.compile(r"\b[A-Z]{2,5}-\d{4}-\d{2,5}\b")
_AIRCRAFT = re.compile(
    r"\b(?:aircraft|helicopter|drone|UAV|jet|plane|airliner)\b(?:[^.;]{0,40}?\bregistration|\s+registered)?\s*:?\s*"
    r"([A-Z]{1,2}-[A-Z0-9]{3,5}|N\d{1,5}[A-Z]{0,2})\b")
_ACRONYM_DEF = re.compile(r"^\s*\(([A-Z][A-Z&]{1,7})\)")
_PARENS = re.compile(r"^\s*\(([^()]{1,80})\)")
_IMO = re.compile(r"\bIMO(?:\s+(?:No\.?|number))?\s*:?\s*(\d{7})\b")
_MMSI = re.compile(r"\bMMSI\s*:?\s*(\d{9})\b")
_CALLSIGN = re.compile(r"\bcall\s*sign\s*:?\s*([A-Z0-9]{3,7})\b", re.I)

VESSEL_PREFIX_TOKENS = {"MV", "M/V", "MT", "M/T", "FV", "F/V", "SS", "RV", "HMS", "USNS", "USS", "MY"}
VESSEL_CUES = re.compile(
    r"(?:\b(?:crude\s+oil\s+|product\s+|chemical\s+|lng\s+|gas\s+)?(?:tanker|trawler|vessel|ship|cutter|freighter|"
    r"carrier|ferry|tug|tugboat|yacht|dhow|boat|frigate|corvette|destroyer|submarine|barge|coaster|"
    r"bulker|containership|dredger|supply\s+ship)|\bformerly(?:\s+(?:named|known\s+as|called))?|"
    r"\bex-|\brenamed(?:\s+(?:from|as|to))?|\bpreviously\s+named|\bis\s+now(?:\s+(?:named|called))?(?:\s+the)?)\s*$",
    re.I)
VESSEL_CLASS = re.compile(
    r"\b(crude\s+oil\s+tanker|product\s+tanker|chemical\s+tanker|lng\s+carrier|bulk\s+carrier|container\s+ship|"
    r"fishing\s+vessel|patrol\s+cutter|patrol\s+boat|cargo\s+ship|tanker|trawler|cutter|ferry|tug|yacht|frigate)\b",
    re.I)
FORMER_NAME_CUE = re.compile(r"\b(?:formerly(?:\s+(?:named|known\s+as|called))?|ex-|renamed\s+from|previously\s+"
                             r"named)\s*$", re.I)

RENAMED_TO_CUE = re.compile(r"\b(?:is\s+now(?:\s+(?:named|called))?|renamed\s+(?:as|to)|now\s+sails\s+as)\s+(?:the\s+)?$",
                            re.I)
ORG_SUFFIX = {
    "ltd", "limited", "llc", "inc", "corp", "corporation", "plc", "sa", "gmbh", "ag", "bv", "nv", "company",
    "group", "holdings", "shipping", "marine", "maritime", "lines", "logistics", "authority", "agency", "board",
    "directorate", "ministry", "department", "council", "commission", "bureau", "service", "services", "navy",
    "guard", "gazette", "times", "news", "bank", "university", "institute", "association", "union", "committee",
    "office", "police", "forces", "army", "command", "organisation", "organization", "federation", "trust",
    "partners", "tankers", "navigation", "petroleum", "energy", "trading", "exchange", "court", "parliament",
}
ORG_PREFIX = {"ministry", "department", "bureau", "office", "university", "bank", "court"}
LOC_PREFIX = {"port", "cape", "mount", "lake", "fort", "point", "isle", "strait", "gulf", "bay", "sea"}
LOC_SUFFIX = {
    "strait", "straits", "bay", "sea", "ocean", "gulf", "island", "islands", "harbour", "harbor", "peninsula",
    "river", "channel", "reef", "anchorage", "street", "road", "avenue", "quay", "canal", "coast", "province",
    "region", "district", "city", "port", "approach", "shoal", "terminal", "point", "airfield", "airport",
}
LOCATION_CUES = re.compile(
    r"(?:\bflag\s+of|\bflagged\s+(?:in|to)|\bbased\s+(?:in|at)|\bheadquartered\s+in|\bregistered\s+in|"
    r"\barrived\s+(?:at|in)|\bcalled\s+at|\bsailed\s+(?:for|from)|\bdocked\s+(?:at|in)|\btowed\s+into|"
    r"\breturned\s+to|\bnear|\boff(?:\s+the\s+coast\s+of)?)\s+(?:the\s+)?$", re.I)
ROLE_AFTER = re.compile(
    r"^,\s+(?:the\s+|a\s+|an\s+|its\s+|their\s+)?(?:[a-z]+\s+){0,2}(?:chief\s+executive|ceo|chair(?:man|woman)?|"
    r"president|director|spokes(?:person|man|woman)|founder|owner|master|captain|head|manager|minister|analyst|"
    r"officer|commander|lawyer|official|adviser|advisor|representative|employee|engineer|agent)\b", re.I)
ROLE_BEFORE = re.compile(
    r"\b(?:director|chief\s+executive|ceo|spokes(?:person|man|woman)|chair(?:man|woman|person)?|president|manager|"
    r"officer|head|founder|owner|analyst|minister|official|representative)\s*,\s*$", re.I)
TITLE_WORDS = {w for t in PERSON_TITLES for w in t.split()}
_COUNTRY_INDEX = {fold(c): c for c in COUNTRY_NAMES}
# Capitalised words that start sentences or headings but are not names; dropped from the front of a span.
LEADING_NOISE = set(STOPWORDS) | {
    "separately", "nobody", "however", "meanwhile", "status", "registered", "operator", "owner", "listed",
    "entries", "summary", "response", "assessment", "vessels", "companies", "effect", "tankers", "other",
    "fictional", "published", "issued", "reporting", "port records", "coastal", "according", "although",
    "despite", "following", "under", "within", "without", "masters", "around", "most", "none", "her", "his",
    "its", "their", "our", "said", "yesterday", "today", "tomorrow", "monday", "tuesday", "wednesday",
    "thursday", "friday", "saturday", "sunday",
}
MONTHS = {"january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december"}


@dataclass
class Candidate:
    start: int  # chunk offsets
    end: int
    entity_type: str
    text: str
    confidence: float
    method: str = "rules"
    identifiers: dict[str, str] = field(default_factory=dict)
    attributes: dict[str, Any] = field(default_factory=dict)
    unit: int = -1

    @property
    def name(self) -> str:
        return display_name(self.text, self.entity_type)


def display_name(text: str, entity_type: str) -> str:
    """The name without vessel prefixes, person titles, a leading 'the' or a possessive."""
    t = re.sub(r"(?:'s|’s)$", "", text.strip())
    t = re.sub(r"^(?:the|The)\s+", "", t)
    words = t.split()
    if entity_type == VESSEL:
        while len(words) > 1 and words[0].upper().rstrip(".") in VESSEL_PREFIX_TOKENS:
            words = words[1:]
    elif entity_type == PERSON:
        while len(words) > 1 and words[0].lower().rstrip(".") in TITLE_WORDS:
            words = words[1:]
    return " ".join(words)


def _trim_span(content: str, s: int, e: int) -> tuple[int, int]:
    """Drop leading sentence-start words ("The", "Coastal", "On") and a trailing possessive."""
    text = content[s:e]
    # "the Authority's Watchlist Board": a possessive inside a span ends the owner's name; keep what follows.
    poss = list(re.finditer(r"\w(?:'s|’s)\s+(?=[A-Z])", text))
    if poss:
        s = s + poss[-1].end()
        text = content[s:e]
    words = list(re.finditer(r"\S+", text))
    i = 0
    while i < len(words) - 1 and words[i].group().lower().strip(",.;:") in LEADING_NOISE:
        i += 1
    if i and i < len(words):
        s = s + words[i].start()
    elif len(words) == 1 and words[0].group().lower() in LEADING_NOISE:
        return s, s
    text = content[s:e]
    m = re.search(r"(?:'s|’s)$", text)
    if m:
        e = s + m.start()
    return s, e


def _classify(content: str, s: int, e: int, unit: Unit) -> Candidate | None:
    text = content[s:e]
    words = text.split()
    lw = [w.lower().rstrip(".,") for w in words]
    left = content[unit.start:s]
    right = content[e:unit.end]
    if not words or (len(words) == 1 and lw[0] in MONTHS | LEADING_NOISE):
        return None

    # Vessels: a prefix (MV, FV), a ship word before the name, or an IMO number in brackets after it.
    if words[0].upper().rstrip(".") in VESSEL_PREFIX_TOKENS and len(words) > 1:
        return Candidate(s, e, VESSEL, text, 0.95)
    if re.match(r"^\s*\((?:IMO|MMSI)\b", right) or re.match(r"^\s*,\s*IMO\s+\d", right):
        return Candidate(s, e, VESSEL, text, 0.9)
    if VESSEL_CUES.search(left) and not (lw[-1] in ORG_SUFFIX or lw[0] in LOC_PREFIX):
        return Candidate(s, e, VESSEL, text, 0.8)

    # "the GREY PETREL is now the Silver Wake", in a sentence about ships.
    if re.match(r"^\s+(?:is|was)\s+now(?:\s+(?:named|called))?\s+(?:the\s+)?[A-Z]", right) and \
            re.search(r"\b(?:vessel|ship|tanker|carrier|trawler|freighter)s?\b", unit.text(content), re.I):
        return Candidate(s, e, VESSEL, text, 0.6)

    # People: a title followed by a name, or a name followed by ", chief executive of" and the like.
    title_len = 0
    for t in sorted(PERSON_TITLES, key=lambda x: -len(x.split())):
        tw = t.split()
        if [w.rstrip(".") for w in lw[: len(tw)]] == tw:
            title_len = len(tw)
            break
    if title_len and len(words) > title_len:
        rest = lw[title_len:]
        if (len(rest) <= 3 and not any(w in TITLE_WORDS or w in ORG_SUFFIX or w in LOC_SUFFIX for w in rest)
                and all(w[:1].isupper() for w in words[title_len:])):
            return Candidate(s, e, PERSON, text, 0.9, attributes={"title": " ".join(words[:title_len])})

    # Organisations by their last (or first) word; a defined acronym follows the name.
    if lw[-1] in ORG_SUFFIX and len(words) >= 2:
        return Candidate(s, e, ORGANIZATION, text, 0.85)
    if lw[0] in ORG_PREFIX and len(words) >= 3 and lw[1] in {"of", "for"}:
        return Candidate(s, e, ORGANIZATION, text, 0.85)

    # Places. "Port Selwyn Arrivals" is a place followed by other words: keep "Port Selwyn".
    if lw[-1] in LOC_SUFFIX and len(words) >= 2:
        return Candidate(s, e, LOCATION, text, 0.8)
    # A longer span starting with Port/Cape ("Port State Control", "Port Selwyn Arrivals") is left to the
    # gazetteer, which finds the place inside it if the place is known.
    if lw[0] in LOC_PREFIX and (len(words) == 2 or (len(words) == 3 and lw[1] in {"of", "de", "la"})) \
            and lw[1] not in {"state", "authority", "control", "call", "side"}:
        return Candidate(s, e, LOCATION, text, 0.8)
    if fold(text) in _COUNTRY_INDEX:
        return Candidate(s, e, LOCATION, text, 0.75)
    if LOCATION_CUES.search(left) and len(words) <= 3 and not text.isupper():
        return Candidate(s, e, LOCATION, text, 0.6)

    # Two or three capitalised words followed or preceded by a role ("Mira Talvik, chief executive of ...",
    # "its operations director, Selma Ruud, said").
    if 2 <= len(words) <= 3 and all(w[:1].isupper() and not w.isupper() for w in words) and (
            ROLE_AFTER.match(right) or (ROLE_BEFORE.search(left) and re.match(r"^\s*[,;.]", right))):
        return Candidate(s, e, PERSON, text, 0.75)

    return None


def _parenthetical_identifiers(right: str) -> dict[str, str]:
    m = _PARENS.match(right)
    if not m:
        m2 = re.match(r"^\s*,\s*(IMO\s+\d{7}(?:\s*,\s*MMSI\s+\d{9})?)", right)
        if not m2:
            return {}
        inner = m2.group(1)
    else:
        inner = m.group(1)
    ids: dict[str, str] = {}
    if i := _IMO.search(inner):
        ids["imo"] = i.group(1)
    if i := _MMSI.search(inner):
        ids["mmsi"] = i.group(1)
    if i := _CALLSIGN.search(inner):
        ids["call_sign"] = i.group(1).upper()
    return ids


# --------------------------------------------------------------------------------------------------------------
# Relation cues. Each cue is matched at the very end of the text between a subject and an object mention,
# so "X is owned by Y and flies the flag of Z" gives owned_by(X, Y) and flag_state(X, Z).

S = frozenset
RELATION_CUES: list[tuple[re.Pattern[str], frozenset, frozenset, str, bool]] = [
    (re.compile(r"\b(?:is\s+|was\s+|are\s+|were\s+)?(?:owned|controlled)\s+by\s+(?:the\s+)?$", re.I),
     S({VESSEL, ORGANIZATION, AIRCRAFT}), S({ORGANIZATION, PERSON}), "owned_by", False),
    (re.compile(r"\b(?:registered\s+|beneficial\s+)?owners?\s*(?::|\bis\b|\bwas\b|\bas\b)\s*(?:the\s+)?$", re.I),
     S({VESSEL, AIRCRAFT}), S({ORGANIZATION, PERSON}), "owned_by", False),
    (re.compile(r"\b(?:that|which|who)\s+owns\s+(?:the\s+)?(?:[a-z]+\s+){0,3}$", re.I),
     S({ORGANIZATION, PERSON}), S({VESSEL, AIRCRAFT}), "owned_by", True),
    (re.compile(r"\b(?:is\s+|was\s+)?(?:operated|managed|chartered)\s+by\s+(?:the\s+)?$", re.I),
     S({VESSEL, AIRCRAFT}), S({ORGANIZATION}), "operated_by", False),
    (re.compile(r"\b(?:ship\s+)?(?:operator|manager)\s*(?::|\bis\b|\bwas\b)\s*(?:the\s+)?$", re.I),
     S({VESSEL, AIRCRAFT}), S({ORGANIZATION}), "operated_by", False),
    (re.compile(r"^\s+(?:[a-z]+\s+){0,2}(?:cutter|patrol\s+boat|patrol\s+vessel|vessel|ship|aircraft|helicopter|"
                r"frigate|corvette|drone)\s+$", re.I),
     S({ORGANIZATION}), S({VESSEL, AIRCRAFT}), "operated_by", True),
    (re.compile(r"(?:\b(?:flies|flying|fly|flew)\s+the\s+flag\s+of|\bflagged\s+(?:in|to)|\bunder\s+the\s+flag\s+of|"
                r"\bflag(?:\s+state)?\s*:|\bregistered\s+(?:in|under))\s*(?:the\s+)?$", re.I),
     S({VESSEL}), S({LOCATION}), "flag_state", False),
    (re.compile(r"^(?:'s|’s)\s+master,?\s+(?:is\s+|was\s+)?$", re.I), S({VESSEL}), S({PERSON}), "commands", True),
    (re.compile(r"\bmaster(?:,\s*|\s+(?:is|was|has\s+been)\s+)$", re.I), S({VESSEL}), S({PERSON}), "commands", True),
    (re.compile(r",\s+(?:the\s+)?(?:master|captain|skipper)\s+of\s+(?:the\s+)?(?:[a-z]+\s+){0,3}$", re.I),
     S({PERSON}), S({VESSEL}), "commands", False),
    (re.compile(r"\b(?:commands|commanded|captains|captained|skippers|skippered)\s+(?:the\s+)?(?:[a-z]+\s+){0,3}$",
                re.I), S({PERSON}), S({VESSEL}), "commands", False),
    (re.compile(r"^,\s+(?:the\s+|a\s+|an\s+|its\s+)?(?:chief\s+executive|ceo|chair(?:man|woman|person)?|president|"
                r"managing\s+director|director(?:\s+general)?|head|founder|owner|commander|chief)(?:\s+officer)?"
                r"\s+(?:of|at)\s+(?:the\s+)?$", re.I),
     S({PERSON}), S({ORGANIZATION}), "leads", False),
    (re.compile(r"^,\s+(?:the\s+|a\s+|an\s+|its\s+)?(?:[a-z]+\s+){0,2}(?:spokes(?:person|man|woman)|officer|analyst|"
                r"employee|manager|engineer|lawyer|adviser|advisor|official|agent|representative|member)\s+"
                r"(?:of|for|at|with)\s+(?:the\s+)?$", re.I),
     S({PERSON}), S({ORGANIZATION}), "works_for", False),
    (re.compile(r"\b(?:headquartered|based|located|incorporated|registered)\s+(?:in|at)\s+(?:the\s+)?$", re.I),
     S({ORGANIZATION, PERSON}), S({LOCATION}), "located_in", False),
    (re.compile(r"\b(?:based|located|homeported|home-ported)\s+(?:in|at)\s+(?:the\s+)?$", re.I),
     S({VESSEL, AIRCRAFT}), S({LOCATION}), "located_in", False),
    (re.compile(r"^(?:'s|’s)\s+(?:[a-z]+\s+){0,2}(?:chief\s+executive|ceo|chair(?:man|woman|person)?|president|"
                r"director|head|founder|owner)\s*,\s*$", re.I),
     S({ORGANIZATION}), S({PERSON}), "leads", True),
    (re.compile(r"^(?:'s|’s)\s+(?:[a-z]+\s+){0,2}(?:spokes(?:person|man|woman)|officer|analyst|manager|engineer|lawyer|"
                r"adviser|advisor|official|agent|representative)\s*,\s*$", re.I),
     S({ORGANIZATION}), S({PERSON}), "works_for", True),
    (re.compile(r"^\s+(?:of|from)\s+(?:the\s+)?$", re.I), S({PERSON}), S({ORGANIZATION}), "works_for", False),
    (re.compile(r"\b(?:arrived|called|docked|berthed|anchored|moored)\s+(?:at|in)\s+(?:the\s+)?$|"
                r"\b(?:sailed|departed|left)\s+(?:for|from)\s+(?:the\s+)?$|\b(?:at\s+anchor|anchored)\s+off\s+(?:the\s+)?$|"
                r"\b(?:towed|escorted|brought)\s+into\s+(?:the\s+)?$|"
                r"\breturned\s+to\s+(?:the\s+)?$|\breached\s+(?:the\s+)?$|\bentered\s+(?:the\s+)?$", re.I),
     S({VESSEL, AIRCRAFT}), S({LOCATION}), "visited", False),
    (re.compile(r"\btransferred\s+(?:cargo|oil|fuel|crude|goods|its\s+cargo)\s+(?:to|into)\s+(?:the\s+)?"
                r"(?:[a-z]+\s+){0,2}$|\bship-to-ship\s+transfer\s+(?:with|to)\s+(?:the\s+)?(?:[a-z]+\s+){0,2}$",
                re.I),
     S({VESSEL}), S({VESSEL}), "transferred_cargo_to", False),
    (re.compile(r"\balongside\s+(?:the\s+)?(?:[a-z]+\s+){0,3}$", re.I), S({VESSEL}), S({VESSEL}), "alongside", False),
]
# In list items and headings an organisation followed by places is its address: "VARROW SHIPPING LTD, Quay Street,
# Port Selwyn".
ADDRESS_GAP = re.compile(r"^\s*,\s*(?:[^,.;]{0,40},\s*)?$")
PRONOUN_SUBJECT = re.compile(
    r"^(?:Her|Its|The\s+(?:vessel|ship|tanker|trawler|carrier)(?:'s|’s)|The\s+(?:vessel|ship|tanker|trawler|carrier)"
    r"(?=\s+(?:is|was|has|had|then|also)\b))")
STATUS = re.compile(
    r"\bStatus:\s*(listed|under\s+review|delisted|removed|sanctioned|designated|cleared)"
    r"(?:\s+(?:on|since|from)\s+(\d{1,2}\s+[A-Z][a-z]+\s+\d{4}))?", re.I)
MAX_GAP = 160


@dataclass
class UnitRelation:
    subject: int  # index into the candidate list
    object: int
    relation_type: str
    confidence: float
    unit: int = -1  # the sentence the relation was read from


def extract_candidates(content: str, gazetteer: dict[str, str] | None = None) -> tuple[list[Unit], list[Candidate]]:
    """Names in a chunk, typed, without overlaps. ``gazetteer`` maps folded names to types."""
    unit_list = units(content)
    found: list[Candidate] = []
    for ui, unit in enumerate(unit_list):
        utext = unit.text(content)
        for m in _SPAN.finditer(utext):
            s, e = _trim_span(content, unit.start + m.start(), unit.start + m.end())
            if e <= s:
                continue
            cand = _classify(content, s, e, unit)
            if cand is None:
                continue
            cand.unit = ui
            found.append(cand)
            # A defined acronym right after the full name.
            am = _ACRONYM_DEF.match(content[e:unit.end])
            if cand.entity_type == ORGANIZATION and am and \
                    acronym_matches(am.group(1), normalize_name(cand.text, ORGANIZATION)):
                a_s = e + am.start(1)
                found.append(Candidate(a_s, a_s + len(am.group(1)), ORGANIZATION, am.group(1), 0.85,
                                       attributes={"acronym_of": cand.name}, unit=ui))
        for m in _EVENT_ID.finditer(utext):
            found.append(Candidate(unit.start + m.start(), unit.start + m.end(), EVENT, m.group(), 0.85, unit=ui))
        for m in _AIRCRAFT.finditer(utext):
            s = unit.start + m.start(1)
            found.append(Candidate(s, s + len(m.group(1)), AIRCRAFT, m.group(1), 0.8,
                                   identifiers={"registration": m.group(1)}, unit=ui))
    found = _drop_overlaps(found)
    if gazetteer:
        found = _drop_overlaps(found + _gazetteer_hits(content, unit_list, gazetteer, found))
    for c in found:
        right = content[c.end:unit_list[c.unit].end]
        if c.entity_type in (VESSEL, AIRCRAFT):
            ids = _parenthetical_identifiers(right)
            if "imo" in ids and not imo_valid(ids["imo"]):
                c.attributes["imo_check_failed"] = ids["imo"]
                ids.pop("imo")
            c.identifiers.update(ids)
    return unit_list, sorted(found, key=lambda c: c.start)


def _gazetteer_hits(content: str, unit_list: list[Unit], gazetteer: dict[str, str],
                    existing: list[Candidate]) -> list[Candidate]:
    names = sorted((n for n in gazetteer if len(n) >= 3), key=len, reverse=True)
    if not names:
        return []
    hits: list[Candidate] = []
    # Search in batches so one huge alternation never builds.
    for i in range(0, len(names), 400):
        part = names[i:i + 400]
        pattern = re.compile(r"(?<![\w-])(?:" + "|".join(_fold_pattern(n) for n in part) + r")(?![\w-])", re.I)
        for ui, unit in enumerate(unit_list):
            for m in pattern.finditer(content, unit.start, unit.end):
                text = m.group()
                key = fold(text)
                etype = gazetteer.get(key)
                if etype is None:
                    continue
                # Lower-case text only matches multi-word names ("the eastern anchorage" after "Eastern Anchorage").
                if not text[:1].isupper() and len(key.split()) < 2:
                    continue
                if any(c.start < m.end() and m.start() < c.end for c in existing):
                    continue
                hits.append(Candidate(m.start(), m.end(), etype, text, 0.7 if text[:1].isupper() else 0.55,
                                      method="gazetteer", unit=ui))
    return hits


def _fold_pattern(folded: str) -> str:
    # The gazetteer key is folded ("varrow shipping"); match any punctuation or spacing between its words.
    return r"[\s\W]+".join(re.escape(w) for w in folded.split())


def _drop_overlaps(cands: list[Candidate]) -> list[Candidate]:
    order = sorted(cands, key=lambda c: (-(c.end - c.start), -c.confidence, c.start))
    kept: list[Candidate] = []
    for c in order:
        if any(k.start < c.end and c.start < k.end for k in kept):
            continue
        kept.append(c)
    return sorted(kept, key=lambda c: c.start)


def attach_attributes(content: str, unit_list: list[Unit], cands: list[Candidate]) -> None:
    """Vessel class, former names, watchlist status and roles, read from the words around each name."""
    by_unit: dict[int, list[int]] = {}
    for i, c in enumerate(cands):
        by_unit.setdefault(c.unit, []).append(i)
    for ui, idxs in by_unit.items():
        unit = unit_list[ui]
        head = cands[idxs[0]]
        for i in idxs:
            c = cands[i]
            left = content[max(unit.start, c.start - 40):c.start]
            right = content[c.end:min(unit.end, c.end + 60)]
            if c.entity_type == VESSEL:
                m = VESSEL_CLASS.search(left[-30:]) or re.match(r"^(?:\s*\([^)]*\))?,\s+([a-z ]+?),", right)
                if m:
                    cls = m.group(1).lower().strip()
                    if VESSEL_CLASS.fullmatch(cls):
                        c.attributes.setdefault("vessel_class", cls)
                if FORMER_NAME_CUE.search(content[unit.start:c.start]) and head is not c and \
                        head.entity_type == VESSEL:
                    # "KESTREL DAWN (IMO 9481738), formerly named NORTHERN GALE": the former name inherits the
                    # identifiers of the vessel it belonged to, and both carry a link that resolution joins on.
                    c.attributes["former_name_of"] = head.name
                    for k, v in head.identifiers.items():
                        c.identifiers.setdefault(k, v)
                    link = fold(head.name)
                    head.identifiers.setdefault("same_as", link)
                    c.identifiers["same_as"] = link
                prev = [cands[j] for j in idxs if j < i and cands[j].entity_type == VESSEL]
                if prev and RENAMED_TO_CUE.search(content[prev[-1].end:c.start]):
                    # "the GREY PETREL is now the Silver Wake"
                    old = prev[-1]
                    old.attributes["former_name_of"] = c.name
                    link = fold(c.name)
                    old.identifiers["same_as"] = link
                    c.identifiers.setdefault("same_as", link)
            if c.entity_type == PERSON:
                rm = ROLE_AFTER.match(content[c.end:unit.end])
                if rm:
                    role = re.sub(r"^,\s+(?:the\s+|a\s+|an\s+|its\s+|their\s+)?", "", rm.group(0), flags=re.I)
                    c.attributes.setdefault("role", role.strip())
        sm = STATUS.search(unit.text(content))
        if sm and head.entity_type in (VESSEL, ORGANIZATION, PERSON, AIRCRAFT):
            head.attributes["watchlist_status"] = re.sub(r"\s+", " ", sm.group(1).lower())
            if sm.group(2):
                head.attributes["status_date"] = sm.group(2)


def extract_relations(content: str, unit_list: list[Unit], cands: list[Candidate],
                      co_mentions: bool = True) -> list[UnitRelation]:
    rels: list[UnitRelation] = []
    by_unit: dict[int, list[int]] = {}
    for i, c in enumerate(cands):
        by_unit.setdefault(c.unit, []).append(i)
    last_vessel: int | None = None
    for ui, unit in enumerate(unit_list):
        idxs = by_unit.get(ui, [])
        utext = unit.text(content)
        typed_pairs: set[tuple[int, int]] = set()
        # "Her master is Captain Anton Brask": the pronoun stands for the last vessel named before this sentence.
        pm = PRONOUN_SUBJECT.match(utext)
        virtual: list[tuple[int, int]] = []  # (candidate index, end offset used for the gap)
        if pm and last_vessel is not None:
            virtual.append((last_vessel, unit.start + pm.end()))
        for oi in idxs:
            obj = cands[oi]
            subjects = [(si, cands[si].end) for si in idxs if cands[si].end <= obj.start] + \
                       [(v, end) for v, end in virtual if end <= obj.start]
            subjects.sort(key=lambda t: -t[1])  # nearest first
            for cue, s_types, o_types, rtype, invert in RELATION_CUES:
                if obj.entity_type not in o_types:
                    continue
                for si, s_end in subjects:
                    subj = cands[si]
                    if subj.entity_type not in s_types or si == oi:
                        continue
                    gap = content[s_end:obj.start]
                    if len(gap) > MAX_GAP:
                        break
                    if cue.search(gap):
                        a, b = (oi, si) if invert else (si, oi)
                        rels.append(UnitRelation(a, b, rtype, 0.8 if subj.method != "gazetteer" else 0.7, ui))
                        typed_pairs.add((min(si, oi), max(si, oi)))
                        break
                    # Only the nearest subject of a fitting type is tried for each cue.
                    break
            if unit.kind in ("item", "heading") and obj.entity_type == LOCATION:
                for si in idxs:
                    subj = cands[si]
                    if subj.entity_type == ORGANIZATION and subj.end <= obj.start and \
                            ADDRESS_GAP.match(content[subj.end:obj.start]):
                        rels.append(UnitRelation(si, oi, "located_in", 0.6, ui))
                        typed_pairs.add((min(si, oi), max(si, oi)))
                        break
        if co_mentions and 2 <= len(idxs) <= 6:
            for x in range(len(idxs)):
                for y in range(x + 1, len(idxs)):
                    a, b = idxs[x], idxs[y]
                    if (a, b) in typed_pairs or fold(cands[a].name) == fold(cands[b].name):
                        continue
                    rels.append(UnitRelation(a, b, CO_MENTION, 0.3, ui))
        for i in idxs:
            if cands[i].entity_type == VESSEL:
                last_vessel = i
    return rels


def learn_names(cands: list[Candidate]) -> dict[str, str]:
    """Names worth finding again elsewhere: confidently typed spans and defined acronyms."""
    out: dict[str, str] = {}
    for c in cands:
        if c.confidence < 0.75 or c.method == "gazetteer":
            continue
        name = c.name
        if len(name) < 3:
            continue
        if c.entity_type == PERSON and len(name.split()) < 2:
            continue  # bare surnames are too ambiguous to search for
        out[fold(name)] = c.entity_type
    return out
