"""Name normalisation and string similarity for entity resolution."""

from __future__ import annotations

import re
import unicodedata

VESSEL_PREFIXES = ("m/v", "m/t", "f/v", "mv", "mt", "fv", "ss", "rv", "hms", "usns", "uss", "lng", "mys")
PERSON_TITLES = (
    "lieutenant commander", "lt cdr", "lt commander", "rear admiral", "vice admiral", "chief executive",
    "captain", "capt", "master", "mr", "ms", "mrs", "miss", "dr", "admiral", "adm", "commander", "cdr",
    "lieutenant", "lt", "colonel", "col", "general", "gen", "major", "maj", "director", "minister",
    "ambassador", "professor", "prof", "sir", "dame", "senator", "president", "chairman", "chairwoman",
    "sergeant", "sgt", "inspector", "officer", "commodore",
)
# Legal-form suffixes dropped from organisation keys: "Varrow Shipping Ltd" = "Varrow Shipping Limited".
LEGAL_SUFFIXES = (
    "ltd", "limited", "llc", "inc", "incorporated", "corp", "corporation", "plc", "sa", "s a", "ag", "gmbh",
    "bv", "nv", "srl", "spa", "pte", "pty", "co", "company", "lp", "llp", "oy", "ab", "as", "jsc", "ojsc", "fze",
)
ACRONYM_STOP = {"of", "the", "and", "for", "&", "de", "du", "la", "le", "des", "on", "in", "at"}


def fold(text: str) -> str:
    """Lower-case, strip accents, turn punctuation into spaces and collapse whitespace."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.lower().replace("&", " and ").replace("'s ", " ").replace("’s ", " ")
    text = re.sub(r"[^a-z0-9/]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _strip_leading(words: list[str], phrases: tuple[str, ...]) -> list[str]:
    changed = True
    while changed and words:
        changed = False
        for p in phrases:
            pw = p.split()
            if len(words) > len(pw) and words[: len(pw)] == pw:
                words = words[len(pw):]
                changed = True
                break
    return words


def normalize_name(name: str, entity_type: str) -> str:
    """The comparable form of a name: 'MV KESTREL DAWN' -> 'kestrel dawn', 'Varrow Shipping Ltd.' ->
    'varrow shipping', 'Captain Anton Brask' -> 'anton brask'."""
    words = fold(name).replace("/", " / ").split()
    words = [w for w in words if w != "/"]
    if words and words[0] == "the":
        words = words[1:]
    if entity_type == "vessel":
        words = _strip_leading(words, tuple(p.replace("/", " ") for p in VESSEL_PREFIXES))
        words = [w for w in words if w != "/"]
    elif entity_type == "person":
        words = _strip_leading(words, PERSON_TITLES)
    elif entity_type == "organization":
        while len(words) > 1 and words[-1] in LEGAL_SUFFIXES:
            words = words[:-1]
        if len(words) > 2 and " ".join(words[-2:]) == "s a":
            words = words[:-2]
    return " ".join(words)


def name_key(name: str, entity_type: str) -> str:
    return f"{entity_type}:{normalize_name(name, entity_type)}"


def initials(normalized: str) -> str:
    return "".join(w[0] for w in normalized.split() if w not in ACRONYM_STOP and w)


def acronym_matches(acronym: str, normalized: str) -> bool:
    """True when ``acronym`` abbreviates the name: its letters are the initials of the name's words, in order,
    starting with the first word, with at most one word skipped ("MSMA" for "Meridian Strait Maritime Security
    Authority" skips "Strait")."""
    a = acronym.lower().replace(".", "").replace("&", "")
    ini = initials(normalized)
    if len(a) < 2 or not ini or a[0] != ini[0] or len(ini) - len(a) > 1 or len(a) > len(ini):
        return False
    it = iter(ini)
    return all(ch in it for ch in a)


def is_acronym(text: str) -> bool:
    t = text.strip().replace(".", "")
    return 2 <= len(t) <= 8 and t.isupper() and t.isalpha()


def imo_valid(number: str) -> bool:
    """IMO ship numbers carry a check digit: the weighted sum of the first six digits (weights 7..2) mod 10."""
    if not re.fullmatch(r"\d{7}", number):
        return False
    total = sum(int(d) * w for d, w in zip(number[:6], range(7, 1, -1), strict=True))
    return total % 10 == int(number[6])


def jaro_winkler(a: str, b: str, prefix_scale: float = 0.1) -> float:
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    window = max(len(a), len(b)) // 2 - 1
    a_match = [False] * len(a)
    b_match = [False] * len(b)
    matches = 0
    for i, ca in enumerate(a):
        lo, hi = max(0, i - window), min(len(b), i + window + 1)
        for j in range(lo, hi):
            if not b_match[j] and b[j] == ca:
                a_match[i] = b_match[j] = True
                matches += 1
                break
    if not matches:
        return 0.0
    transpositions, k = 0, 0
    for i, ca in enumerate(a):
        if a_match[i]:
            while not b_match[k]:
                k += 1
            if ca != b[k]:
                transpositions += 1
            k += 1
    m = float(matches)
    jaro = (m / len(a) + m / len(b) + (m - transpositions / 2) / m) / 3
    prefix = 0
    for ca, cb in zip(a[:4], b[:4], strict=False):
        if ca != cb:
            break
        prefix += 1
    return jaro + prefix * prefix_scale * (1 - jaro)


def surname(normalized_person: str) -> str:
    parts = normalized_person.split()
    return parts[-1] if parts else ""


def given_names(normalized_person: str) -> list[str]:
    return normalized_person.split()[:-1]
