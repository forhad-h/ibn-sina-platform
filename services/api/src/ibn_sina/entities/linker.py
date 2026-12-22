"""Optional entity linking to Wikidata (``IBN_SINA_ENTITY_LINKER=wikidata``).

Off by default: linking sends entity names to wikidata.org, which a classified or air-gapped deployment must
not do. When on, an entity is linked only when Wikidata has exactly one item whose label or alias is the
entity's name and whose description fits the entity's type; anything less certain stays unlinked.
"""

from __future__ import annotations

from typing import Any

import httpx

from ibn_sina.entities.models import LOCATION, ORGANIZATION, PERSON, VESSEL, Entity
from ibn_sina.entities.normalize import fold

TYPE_HINTS = {
    PERSON: ("politician", "businessperson", "officer", "person", "born", "admiral", "captain", "executive"),
    ORGANIZATION: ("company", "organization", "organisation", "agency", "authority", "ministry", "group",
                   "business", "enterprise", "corporation"),
    LOCATION: ("country", "city", "port", "strait", "island", "sea", "town", "region", "cape", "bay", "capital"),
    VESSEL: ("ship", "tanker", "vessel", "boat", "carrier"),
}


class WikidataLinker:
    def __init__(self, url: str = "https://www.wikidata.org/w/api.php", timeout: float = 5.0,
                 client: httpx.Client | None = None, user_agent: str = "ibn-sina-entity-linker/0.1") -> None:
        self.url = url
        self._client = client or httpx.Client(timeout=timeout, headers={"User-Agent": user_agent})
        self._cache: dict[tuple[str, str], str | None] = {}

    def link(self, entity: Entity) -> str | None:
        hints = TYPE_HINTS.get(entity.entity_type)
        if not hints:
            return None
        key = (entity.entity_type, fold(entity.canonical_name))
        if key in self._cache:
            return self._cache[key]
        resp = self._client.get(self.url, params={
            "action": "wbsearchentities", "search": entity.canonical_name, "language": "en", "format": "json",
            "limit": 5, "type": "item"})
        resp.raise_for_status()
        results: list[dict[str, Any]] = resp.json().get("search", [])
        exact = [r for r in results if fold(r.get("label", "")) == key[1]
                 or fold(r.get("match", {}).get("text", "")) == key[1]]
        fitting = [r for r in exact if any(h in (r.get("description") or "").lower() for h in hints)]
        qid = fitting[0]["id"] if len(fitting) == 1 else None
        self._cache[key] = qid
        return qid
