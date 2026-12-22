"""Entity resolution: group mentions that name the same real-world thing.

Mentions are clustered with union-find, strongest evidence first:

1. analyst overrides that say two names are the same entity;
2. shared identifiers (IMO and MMSI numbers, aircraft registrations, Wikidata IDs);
3. the same normalised name and type ("MV KESTREL DAWN" = "Kestrel Dawn", "Varrow Shipping Ltd" = "Varrow
   Shipping Limited");
4. a defined acronym ("MSMA" for "Meridian Strait Maritime Security Authority");
5. a person's surname or title + surname ("Ms Talvik") joined to the one full name it can mean, in the same
   document first and then across the corpus;
6. fuzzy name similarity (Jaro-Winkler) within the same type for remaining near-duplicates.

Every merge is checked against conflicts first: two clusters with different IMO (or MMSI, registration,
Wikidata) numbers are never merged, an analyst's "different" decision always holds, and two people with
different first names ("Anton Brask", "Anna Brask") stay apart. Each entity records which rules joined it, so
an analyst can see why two names were treated as one.

Entity IDs are kept stable across re-resolution: a cluster keeps the ID most of its mentions had before.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

from ibn_sina.entities.models import ORGANIZATION, PERSON, Entity, Mention, Override, utcnow
from ibn_sina.entities.normalize import (
    acronym_matches,
    fold,
    is_acronym,
    jaro_winkler,
    normalize_name,
)
from ibn_sina.models import new_id

STRONG_IDS = ("imo", "mmsi", "registration", "call_sign", "wikidata", "feed_entity", "same_as")
RULE_CONFIDENCE = {
    "override": 1.0, "identifier": 0.99, "name": 0.95, "acronym": 0.9, "surname_in_document": 0.85,
    "surname_in_corpus": 0.7, "fuzzy": 0.8, "initial": 0.75,
}
FEMALE_TITLES = {"ms", "mrs", "miss", "dame"}
MALE_TITLES = {"mr", "sir"}


@dataclass
class _Cluster:
    entity_type: str
    keys: set[str] = field(default_factory=set)
    ids: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    given: set[str] = field(default_factory=set)  # first given names seen (people)
    reasons: list[dict[str, Any]] = field(default_factory=list)


class Resolver:
    def __init__(self, fuzzy_threshold: float = 0.94) -> None:
        self.fuzzy_threshold = fuzzy_threshold

    def resolve(self, mentions: list[Mention], overrides: list[Override] = (),
                existing: dict[str, Entity] | None = None) -> tuple[list[Entity], dict[str, str]]:
        """Cluster ``mentions`` into entities. Returns the entities and a mention-id -> entity-id map."""
        existing = existing or {}
        self._parent = list(range(len(mentions)))
        self._clusters: dict[int, _Cluster] = {}
        self._mentions = mentions
        norm = [normalize_name(m.name, m.entity_type) for m in mentions]
        self._norm = norm
        for i, m in enumerate(mentions):
            c = _Cluster(m.entity_type, {f"{m.entity_type}:{norm[i]}"})
            for k, v in m.identifiers.items():
                if k in STRONG_IDS and v:
                    c.ids[k].add(str(v).strip().upper())
            if m.entity_type == PERSON and len(norm[i].split()) >= 2:
                c.given.add(norm[i].split()[0])
            self._clusters[i] = c
        self._different = {frozenset((o.key_a, o.key_b)) for o in overrides if o.decision == "different"}

        # 1. Analyst decisions.
        by_key: dict[str, list[int]] = defaultdict(list)
        for i, m in enumerate(mentions):
            by_key[f"{m.entity_type}:{norm[i]}"].append(i)
        for o in overrides:
            if o.decision != "same":
                continue
            a, b = by_key.get(o.key_a, []), by_key.get(o.key_b, [])
            if a and b:
                for j in a[1:] + b:
                    self._union(a[0], j, "override", f"{o.key_a} = {o.key_b}", force=True)

        # 2. Shared identifiers.
        by_id: dict[tuple[str, str], list[int]] = defaultdict(list)
        for i, m in enumerate(mentions):
            for k, v in m.identifiers.items():
                if k in STRONG_IDS and v:
                    by_id[(k, str(v).strip().upper())].append(i)
        for (k, v), idx in sorted(by_id.items()):
            for j in idx[1:]:
                self._union(idx[0], j, "identifier", f"{k.upper()} {v}")

        # 3. Same normalised name (people need at least a first name and a surname).
        for key, idx in by_key.items():
            etype, name = key.split(":", 1)
            if not name or (etype == PERSON and len(name.split()) < 2):
                continue
            for j in idx[1:]:
                self._union(idx[0], j, "name", name)

        # 4. Acronyms.
        orgs = [i for i, m in enumerate(mentions) if m.entity_type == ORGANIZATION]
        long_orgs = [i for i in orgs if len(norm[i].split()) >= 2]
        for i in orgs:
            m = mentions[i]
            full = m.attributes.get("acronym_of")
            if full:
                targets = by_key.get(f"{ORGANIZATION}:{normalize_name(full, ORGANIZATION)}", [])
                for j in targets[:1]:
                    self._union(j, i, "acronym", f"{m.name} defined as {full}")
        for i in orgs:
            m = mentions[i]
            if not is_acronym(m.name) or any(len(k.split(":", 1)[1].split()) > 1 for k in self._cluster(i).keys):
                continue  # not an acronym, or already joined to its full name
            roots = {self._find(j) for j in long_orgs if acronym_matches(m.name, norm[j])}
            if len(roots) == 1:
                self._union(roots.pop(), i, "acronym", f"{m.name} matches the initials")

        # 5. Surnames ("Ms Talvik", "Brask") joined to the one full name they can mean.
        people = [i for i, m in enumerate(mentions) if m.entity_type == PERSON]
        full_people = [i for i in people if len(norm[i].split()) >= 2]
        for i in people:
            parts = norm[i].split()
            if len(parts) != 1:
                continue
            title = str(mentions[i].attributes.get("title", "")).lower().rstrip(".")
            cands = [j for j in full_people if norm[j].split()[-1] == parts[0] and _title_ok(title, mentions[j])]
            same_doc = {self._find(j) for j in cands if mentions[j].document_id == mentions[i].document_id
                        and mentions[i].document_id}
            if len(same_doc) > 1 and title:
                titled = {self._find(j) for j in cands if mentions[j].document_id == mentions[i].document_id
                          and str(mentions[j].attributes.get("title", "")).lower().rstrip(".") == title}
                same_doc = titled or same_doc
            if len(same_doc) == 1:
                self._union(same_doc.pop(), i, "surname_in_document", mentions[i].text)
                continue
            corpus = {self._find(j) for j in cands}
            if len(corpus) == 1:
                self._union(corpus.pop(), i, "surname_in_corpus", mentions[i].text)
            elif len(corpus) > 1:
                self._cluster(i).reasons.append({"rule": "ambiguous", "detail": f"{mentions[i].text} could be "
                                                 f"any of {len(corpus)} people", "confidence": 0.4})
        # Initials: "A. Brask" -> "Anton Brask" when exactly one full name fits.
        for i in full_people:
            parts = norm[i].split()
            if len(parts[0]) != 1:
                continue
            cands = {self._find(j) for j in full_people if j != i and len(norm[j].split()[0]) > 1
                     and norm[j].split()[-1] == parts[-1] and norm[j].split()[0][0] == parts[0]}
            if len(cands) == 1:
                self._union(cands.pop(), i, "initial", mentions[i].text)

        # 6. Fuzzy near-duplicates within a type, blocked on the first three letters.
        roots = sorted({self._find(i) for i in range(len(mentions))})
        blocks: dict[tuple[str, str], list[int]] = defaultdict(list)
        for r in roots:
            name = self._rep_norm(r)
            if name:
                blocks[(self._clusters[r].entity_type, name[:3])].append(r)
        for (etype, _), members in blocks.items():
            for x in range(len(members)):
                for y in range(x + 1, len(members)):
                    a, b = self._find(members[x]), self._find(members[y])
                    if a == b:
                        continue
                    na, nb = self._rep_norm(a), self._rep_norm(b)
                    if len(na.split()) != len(nb.split()) or min(len(na), len(nb)) < 5:
                        continue
                    if etype == PERSON and na.split()[-1] != nb.split()[-1]:
                        continue
                    score = jaro_winkler(na, nb)
                    if score >= self.fuzzy_threshold:
                        self._union(a, b, "fuzzy", f"{na} ~ {nb} ({score:.2f})")

        return self._build(existing)

    # ------------------------------------------------------------------------------------------------------
    def _find(self, i: int) -> int:
        while self._parent[i] != i:
            self._parent[i] = self._parent[self._parent[i]]
            i = self._parent[i]
        return i

    def _cluster(self, i: int) -> _Cluster:
        return self._clusters[self._find(i)]

    def _rep_norm(self, root: int) -> str:
        keys = sorted(self._clusters[root].keys, key=lambda k: (-len(k), k))
        return keys[0].split(":", 1)[1] if keys else ""

    def _conflict(self, a: _Cluster, b: _Cluster) -> bool:
        if a.entity_type != b.entity_type:
            return True
        for k in STRONG_IDS:
            if a.ids.get(k) and b.ids.get(k) and not (a.ids[k] & b.ids[k]):
                return True
        if self._different:
            for ka in a.keys:
                for kb in b.keys:
                    if frozenset((ka, kb)) in self._different:
                        return True
        return bool(a.entity_type == PERSON and a.given and b.given and not _given_compatible(a.given, b.given))

    def _union(self, i: int, j: int, rule: str, detail: str, force: bool = False) -> bool:
        ri, rj = self._find(i), self._find(j)
        if ri == rj:
            return True
        a, b = self._clusters[ri], self._clusters[rj]
        if not force and self._conflict(a, b):
            return False
        if a.entity_type != b.entity_type:
            return False
        if len(b.keys) > len(a.keys):
            ri, rj, a, b = rj, ri, b, a
        self._parent[rj] = ri
        a.keys |= b.keys
        for k, v in b.ids.items():
            a.ids[k] |= v
        a.given |= b.given
        a.reasons.extend(b.reasons)
        if not (rule == "name" and detail in {r["detail"] for r in a.reasons if r["rule"] == "name"}):
            a.reasons.append({"rule": rule, "detail": detail, "confidence": RULE_CONFIDENCE.get(rule, 0.5)})
        del self._clusters[rj]
        return True

    def _build(self, existing: dict[str, Entity]) -> tuple[list[Entity], dict[str, str]]:
        groups: dict[int, list[int]] = defaultdict(list)
        for i in range(len(self._mentions)):
            groups[self._find(i)].append(i)
        # Stable IDs: biggest clusters choose first among the IDs their mentions had. A mention extracted again
        # (rebuild, a re-indexed document) has no ID yet, so its name key points at the entity that held it.
        key_owner: dict[str, str] = {}
        for ent in existing.values():
            for k in ent.metadata.get("keys", []):
                key_owner.setdefault(k, ent.id)
        taken: set[str] = set()
        ordered = sorted(groups.items(), key=lambda kv: -len(kv[1]))
        entities: list[Entity] = []
        assignment: dict[str, str] = {}
        now = utcnow()
        for root, idx in ordered:
            ms = [self._mentions[i] for i in idx]
            prior = Counter(pid for m, i in zip(ms, idx, strict=True)
                            if (pid := m.entity_id or key_owner.get(f"{m.entity_type}:{self._norm[i]}"))
                            and pid not in taken)
            eid = prior.most_common(1)[0][0] if prior else new_id()
            taken.add(eid)
            cluster = self._clusters[root]
            canonical, aliases = _names(ms)
            identifiers = {k: sorted(v) for k, v in cluster.ids.items() if v}
            reasons = _dedupe_reasons(cluster.reasons)
            conf = min((r["confidence"] for r in reasons if r["rule"] != "ambiguous"), default=0.95)
            mean_mention = sum(m.confidence for m in ms) / len(ms)
            old = existing.get(eid)
            ent = Entity(
                id=eid, canonical_name=canonical, entity_type=cluster.entity_type, aliases=aliases,
                identifiers={k: v for k, v in identifiers.items() if k not in ("feed_entity", "same_as")},
                wikidata_id=(identifiers.get("wikidata") or [None])[0] or (old.wikidata_id if old else None),
                mention_count=len(ms),
                document_count=len({m.document_id for m in ms if m.document_id}),
                metadata={"resolution": reasons, "confidence": round(min(conf, max(mean_mention, 0.3)), 3),
                          "keys": sorted(cluster.keys),
                          "sources": sorted({m.source for m in ms})},
                created_at=old.created_at if old else now, updated_at=now,
            )
            entities.append(ent)
            for m in ms:
                assignment[m.id] = eid
        return entities, assignment


def _title_ok(title: str, full: Mention) -> bool:
    other = str(full.attributes.get("title", "")).lower().rstrip(".")
    if not title or not other:
        return True
    return not (title in FEMALE_TITLES and other in MALE_TITLES or title in MALE_TITLES and other in FEMALE_TITLES)


def _given_compatible(a: set[str], b: set[str]) -> bool:
    for x in a:
        for y in b:
            if x == y or (len(x) == 1 and y.startswith(x)) or (len(y) == 1 and x.startswith(y)):
                return True
            if len(x) > 3 and len(y) > 3 and jaro_winkler(x, y) >= 0.93:
                return True
    return False


def _names(ms: list[Mention]) -> tuple[str, list[str]]:
    """Pick the canonical name (current, full, mixed-case, most frequent) and list the other names."""
    forms: dict[str, list[str]] = defaultdict(list)
    for m in ms:
        forms[fold(m.name)].append(m.name)
    score: dict[str, float] = {}
    for key, variants in forms.items():
        sample = [m for m in ms if fold(m.name) == key]
        former = sum(1 for m in sample if m.attributes.get("former_name_of"))
        short = 1 if (sample[0].entity_type == PERSON and len(key.split()) < 2) or is_acronym(variants[0]) else 0
        score[key] = len(variants) - 2 * former - 3 * short + 0.01 * len(key)
    best_key = max(score, key=lambda k: (score[k], k))
    canonical = _best_variant(forms[best_key])
    aliases = sorted({_best_variant(v) for k, v in forms.items() if k != best_key})
    return canonical, aliases


def _best_variant(variants: list[str]) -> str:
    """Prefer a mixed-case spelling ("Kestrel Dawn") to an all-caps one ("KESTREL DAWN")."""
    counts = Counter(variants)
    return max(counts, key=lambda v: (not v.isupper() or len(v) <= 5, v[:1].isupper(), counts[v], v))


def _dedupe_reasons(reasons: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen, out = set(), []
    for r in reasons:
        key = (r["rule"], r["detail"])
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out[:20]
