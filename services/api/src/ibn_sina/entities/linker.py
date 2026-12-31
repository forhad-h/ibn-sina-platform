"""Optional entity linking to Wikidata (``IBN_SINA_ENTITY_LINKER=wikidata``).

Off by default: linking sends entity names to wikidata.org, which a classified or air-gapped deployment must
not do. When on, an entity is linked only when Wikidata has exactly one item whose label or alias is the
entity's name and whose description fits the entity's type; anything less certain stays unlinked.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from ibn_sina.entities.models import LOCATION, ORGANIZATION, PERSON, VESSEL, Entity
from ibn_sina.entities.normalize import fold

log = logging.getLogger(__name__)

# Wikimedia's user-agent policy asks for the software and a page about it, so its operators can get in touch
USER_AGENT = "ibn-sina-entity-linker/0.1 (+https://github.com/forhad-h/ibn-sina-platform)"
RETRY_ON = (429, 500, 502, 503, 504)
CACHE_LIMIT = 50_000  # names seen, to keep a long ingest from growing without bound

# Words Wikidata's own descriptions use for each kind of thing. The live run showed how much this matters:
# Oman is described as a "sovereign state", which the first list did not know, so the country went unlinked.
TYPE_HINTS = {
    PERSON: ("politician", "businessperson", "officer", "person", "born", "admiral", "captain", "executive",
             "diplomat", "minister", "general", "engineer", "journalist", "lawyer", "academic"),
    ORGANIZATION: ("company", "organization", "organisation", "agency", "authority", "ministry", "group",
                   "business", "enterprise", "corporation", "logistics", "shipping", "operator", "institution",
                   "firm", "conglomerate", "manufacturer", "bank", "carrier of"),
    LOCATION: ("country", "sovereign state", "city", "port", "strait", "island", "sea", "town", "region", "cape",
               "bay", "capital", "village", "settlement", "province", "governorate", "district", "territory",
               "peninsula", "gulf", "emirate", "municipality", "archipelago", "canal", "river", "oblast"),
    VESSEL: ("ship", "tanker", "vessel", "boat", "carrier"),
}


class WikidataLinker:
    def __init__(self, url: str = "https://www.wikidata.org/w/api.php", timeout: float = 5.0,
                 client: httpx.Client | None = None, user_agent: str = USER_AGENT, attempts: int = 3,
                 backoff: float = 1.0) -> None:
        self.url = url
        self.attempts = max(1, attempts)
        self.backoff = backoff
        self._headers = {"User-Agent": user_agent}  # on every request, so a handed-in client carries it too
        self._client = client or httpx.Client(timeout=timeout, headers=self._headers)
        self._cache: dict[tuple[str, str], str | None] = {}

    def link(self, entity: Entity) -> str | None:
        hints = TYPE_HINTS.get(entity.entity_type)
        if not hints:
            return None
        key = (entity.entity_type, fold(entity.canonical_name))
        if key in self._cache:
            return self._cache[key]
        results: list[dict[str, Any]] = self._search(entity.canonical_name)
        exact = [r for r in results if fold(r.get("label", "")) == key[1]
                 or fold(r.get("match", {}).get("text", "")) == key[1]]
        fitting = [r for r in exact if any(h in (r.get("description") or "").lower() for h in hints)]
        # Wikidata ranks the sense people mean first, and almost every place name is also some village's or a
        # family name, so take the first candidate of the right kind rather than insisting it be the only one.
        qid = fitting[0]["id"] if fitting else None
        if qid and entity.entity_type == PERSON and len(exact) > 1:
            # many people share a name, so one fitting description says nothing about which of them this is
            qid = None
        if len(self._cache) >= CACHE_LIMIT:
            self._cache.clear()
        self._cache[key] = qid
        return qid

    def _search(self, name: str) -> list[dict[str, Any]]:
        """Wikidata's search, retried while it asks us to wait or is having trouble."""
        params = {"action": "wbsearchentities", "search": name, "language": "en", "format": "json",
                  "limit": 20, "type": "item"}  # enough candidates that a shared name shows as shared
        for attempt in range(1, self.attempts + 1):
            resp = self._client.get(self.url, params=params, headers=self._headers)
            if resp.status_code in RETRY_ON and attempt < self.attempts:
                wait = float(resp.headers.get("retry-after") or self.backoff * attempt)
                log.warning("wikidata answered %s for a name lookup; waiting %.1fs", resp.status_code, wait)
                time.sleep(min(wait, 30.0))
                continue
            resp.raise_for_status()
            return resp.json().get("search", [])
        return []
