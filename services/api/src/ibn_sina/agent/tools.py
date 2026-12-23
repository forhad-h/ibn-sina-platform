"""Tools the research assistant can call, and the numbered sources their results add.

Every tool returns text for the model plus *sources*: passages, entity facts, relation evidence or position
fixes, numbered across the whole run so an answer can cite them as [n]. The same tools serve the Claude
tool-use loop and the offline planner.

The spec's data-lake tools (``query_postgis`` for spatial queries, ``query_timescale`` for telemetry) need
al-Idrisi's and Ibn Majid's stores; until then ``track_positions`` reads position events v1 that upstream
platforms push to Ibn Sina.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from ibn_sina.entities.models import ENTITY_TYPES, Entity
from ibn_sina.entities.service import EntityNotFound, EntityService
from ibn_sina.positions import Fix, PositionStore, asset_keys
from ibn_sina.retrieval import HybridRetriever
from ibn_sina.store.base import Store

DARK_GAP = timedelta(hours=6)  # the corpus's own definition of a dark vessel; reported gaps start at one hour
REPORT_GAP = timedelta(hours=1)


@dataclass
class Source:
    n: int
    kind: str  # 'passage' | 'fact' | 'relation' | 'position'
    title: str
    text: str
    chunk_id: str | None = None
    document_id: str | None = None
    page: int | None = None
    entity_id: str | None = None
    event_id: str | None = None
    feed_record_id: str | None = None
    guarded: bool = False  # instruction-like text was cut out of it by the injection guard

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


@dataclass
class ToolOutput:
    text: str
    sources: list[int] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    empty: bool = False


class ToolError(ValueError):
    pass


def _schema(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


TOOL_SPECS: list[dict[str, Any]] = [
    {"name": "search_documents",
     "description": "Search the indexed documents (reports, policies, news, watchlists) with hybrid retrieval. "
                    "Returns numbered passages to cite.",
     "input_schema": _schema({"query": {"type": "string", "minLength": 2, "maxLength": 500},
                              "top_k": {"type": "integer", "minimum": 1, "maximum": 10}}, ["query"])},
    {"name": "find_entities",
     "description": "Look up people, organizations, vessels, aircraft, places or events in the entity graph by "
                    "name, alias, acronym or identifier (IMO, MMSI). Returns entity names, types and ids.",
     "input_schema": _schema({"name": {"type": "string", "minLength": 1, "maxLength": 200},
                              "type": {"type": "string", "enum": list(ENTITY_TYPES)}}, ["name"])},
    {"name": "entity_profile",
     "description": "Everything the documents and feeds say about one entity: identifiers, attributes, "
                    "relations (owner, operator, master, flag, ...) and dated events, each as a numbered source.",
     "input_schema": _schema({"entity": {"type": "string", "minLength": 1, "maxLength": 200,
                                         "description": "Entity id or name"}}, ["entity"])},
    {"name": "entity_connection",
     "description": "How two entities are connected: the shortest chain of stated relations between them.",
     "input_schema": _schema({"from": {"type": "string", "minLength": 1, "maxLength": 200},
                              "to": {"type": "string", "minLength": 1, "maxLength": 200}}, ["from", "to"])},
    {"name": "track_positions",
     "description": "Position fixes (AIS or ADS-B tracks from the upstream platforms) for a vessel or aircraft, "
                    "newest first, with the last known position and any gaps in reporting.",
     "input_schema": _schema({"entity": {"type": "string", "maxLength": 200,
                                         "description": "Entity id or name of a vessel or aircraft"},
                              "external_id": {"type": "string", "maxLength": 128,
                                              "description": "MMSI or ICAO24 when no entity is known"},
                              "since": {"type": "string", "format": "date-time"},
                              "until": {"type": "string", "format": "date-time"},
                              "limit": {"type": "integer", "minimum": 1, "maximum": 500}}, [])},
    {"name": "find_reporting_gaps",
     "description": "Fleet-wide: vessels or aircraft that stopped reporting their position (went dark) for at least "
                    "min_hours, optionally within a time window and a bounding box, longest gaps first. With "
                    "'until' set, assets silent since before it are listed as still dark. The sample authority "
                    "calls a vessel dark after 6 hours without AIS.",
     "input_schema": _schema({"min_hours": {"type": "number", "minimum": 0.1, "maximum": 720},
                              "since": {"type": "string", "format": "date-time"},
                              "until": {"type": "string", "format": "date-time"},
                              "bbox": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
                                       "description": "[min_lon, min_lat, max_lon, max_lat]"},
                              "asset_type": {"type": "string", "enum": ["vessel", "aircraft", "vehicle", "other"]},
                              "limit": {"type": "integer", "minimum": 1, "maximum": 50}}, [])},
    {"name": "find_anomalies",
     "description": "Suspicious behaviour detected in position tracks: dark periods, impossible position jumps "
                    "(likely spoofing), assets going dark together near each other (possible ship-to-ship "
                    "transfer), and long slow meetings at sea. Each anomaly comes with an explanation and the "
                    "position reports behind it.",
     "input_schema": _schema({"types": {"type": "array", "items": {"type": "string", "enum": [
                                  "dark", "position_jump", "coordinated_dark", "encounter"]}},
                              "entity": {"type": "string", "maxLength": 200,
                                         "description": "Only anomalies involving this vessel or aircraft"},
                              "since": {"type": "string", "format": "date-time"},
                              "until": {"type": "string", "format": "date-time"},
                              "min_severity": {"type": "string", "enum": ["low", "medium", "high"]},
                              "limit": {"type": "integer", "minimum": 1, "maximum": 50}}, [])},
]
TOOL_NAMES = [t["name"] for t in TOOL_SPECS]


class Toolbox:
    """Runs tools for one question and keeps the numbered sources."""

    def __init__(self, store: Store, retriever: HybridRetriever, entities: EntityService,
                 positions: PositionStore, top_k: int = 6, anomalies: Any = None) -> None:
        self.store, self.retriever, self.entities, self.positions = store, retriever, entities, positions
        if anomalies is None:
            from ibn_sina.anomalies import AnomalyService, make_namer

            anomalies = AnomalyService(positions, make_namer(entities))
        self.anomalies = anomalies
        self.top_k = top_k
        self.sources: list[Source] = []
        self.passages: dict[str, Any] = {}  # chunk id -> the ScoredChunk as retrieved (layout intact)
        self._by_key: dict[tuple, int] = {}
        self._namer = None

    def _add(self, key: tuple, **kw) -> int:
        if key in self._by_key:
            return self._by_key[key]
        n = len(self.sources) + 1
        self.sources.append(Source(n=n, **kw))
        self._by_key[key] = n
        return n

    def run(self, name: str, args: dict[str, Any]) -> ToolOutput:
        fn = getattr(self, f"_t_{name}", None)
        if fn is None or name not in TOOL_NAMES:
            raise ToolError(f"unknown tool {name}")
        from ibn_sina.security import current

        if not current().can(f"tool:{name}"):
            raise ToolError(f"your roles do not allow the {name} tool")
        return fn(**args)

    def describe(self, name: str, args: dict[str, Any]) -> str:
        """A short human label for a call, with entity ids shown as names."""
        def nm(ref: Any) -> str:
            try:
                return self.entities.get(str(ref)).canonical_name
            except Exception:  # an unknown id or a plain name: show it as given
                return str(ref)

        if name == "entity_connection":
            return f"{nm(args.get('from'))} and {nm(args.get('to'))}"
        if name in ("entity_profile", "track_positions", "find_anomalies") and args.get("entity"):
            return nm(args["entity"])
        return str(args.get("query") or args.get("name") or args.get("external_id") or "")

    # --------------------------------------------------------------------------------------------------------
    def resolve_entity(self, ref: str) -> Entity:
        ref = (ref or "").strip()
        if not ref:
            raise ToolError("no entity given")
        try:
            return self.entities.get(ref)
        except (EntityNotFound, ValueError):
            pass
        exact = self.entities.lookup(ref)
        if exact:
            return exact
        items, _ = self.entities.search(ref, limit=1)
        if not items:
            raise ToolError(f"no entity matches {ref!r}")
        return items[0]

    def _t_search_documents(self, query: str, top_k: int | None = None) -> ToolOutput:
        passages = self.retriever.retrieve(query, top_k or self.top_k)
        if not passages:
            return ToolOutput("No passages matched.", empty=True)
        lines, ns = [], []
        for p in passages:
            self.passages[p.chunk.id] = p
            page = p.chunk.metadata.get("page")
            n = self._add(("chunk", p.chunk.id), kind="passage", title=p.document_title + (f", page {page}" if page
                                                                                             else ""),
                          text=_tidy(p.chunk.content), chunk_id=p.chunk.id,
                          guarded=bool(p.scores.get("injection_removed")),
                          document_id=p.chunk.document_id, page=page)
            ns.append(n)
            lines.append(f"[{n}] {self.sources[n - 1].title}\n{self.sources[n - 1].text}")
        return ToolOutput("\n\n".join(lines), ns, {"passages": len(ns)})

    def _t_find_entities(self, name: str, type: str | None = None) -> ToolOutput:
        items, total = self.entities.search(name, type, 8)
        if not items:
            return ToolOutput(f"No entity matches {name!r}.", empty=True)
        lines = []
        for e in items:
            ids = "; ".join(f"{k.upper()} {', '.join(v)}" for k, v in e.identifiers.items())
            aliases = f" (also {', '.join(e.aliases[:4])})" if e.aliases else ""
            lines.append(f"- {e.canonical_name}{aliases} [{e.entity_type}] id={e.id}{'; ' + ids if ids else ''}; "
                         f"{e.mention_count} mentions in {e.document_count} documents")
        return ToolOutput("\n".join(lines), [], {"entities": [e.to_dict() for e in items], "total": total})

    def _evidence_source(self, ev: dict[str, Any], kind: str, entity_id: str | None, key_extra: str) -> int:
        title = ev.get("document_title") or (ev.get("source", "").replace("feed:", "") + " feed record")
        if ev.get("page"):
            title += f", page {ev['page']}"
        return self._add((kind, ev.get("chunk_id") or ev.get("feed_record_id"), ev.get("sentence"), key_extra),
                         kind=kind, title=title, text=ev.get("sentence", ""), chunk_id=ev.get("chunk_id"),
                         document_id=ev.get("document_id"), page=ev.get("page"), entity_id=entity_id,
                         feed_record_id=ev.get("feed_record_id"))

    def _t_entity_profile(self, entity: str) -> ToolOutput:
        ent = self.resolve_entity(entity)
        d = self.entities.dossier(ent.id, summary=False)
        e = d["entity"]
        head = f"{e['name']} [{e['type']}]" + (f", also known as {', '.join(e['aliases'])}" if e["aliases"] else "")
        lines, ns, items = [head], [], []
        for f in d["facts"]:
            refs = [self._evidence_source(ev, "fact", ent.id, f["key"]) for ev in f["evidence"][:2]]
            ns += refs
            items.append({"kind": "fact", "label": f["label"], "value": f["value"], "refs": refs})
            lines.append(f"- {f['label']}: {f['value']} " + "".join(f"[{n}]" for n in refs))
        for r in d["relations"]:
            refs = [self._evidence_source(ev, "relation", ent.id, r["type"]) for ev in r["evidence"][:2]]
            ns += refs
            items.append({"kind": "relation", "label": r["label"], "type": r["type"], "value": r["entity"]["name"],
                          "entity_type": r["entity"]["type"], "refs": refs})
            lines.append(f"- {r['label']} {r['entity']['name']} ({r['entity']['type']}) " +
                         "".join(f"[{n}]" for n in refs))
        for t in d["timeline"][:8]:
            n = self._evidence_source(t, "fact", ent.id, "date")
            ns.append(n)
            lines.append(f"- {t['date']}: [{n}]")
        lines.append("Sources:")
        for n in dict.fromkeys(ns):
            s = self.sources[n - 1]
            lines.append(f"[{n}] {s.title}: {s.text}")
        return ToolOutput("\n".join(lines), list(dict.fromkeys(ns)),
                          {"entity": e, "relations": len(d["relations"]), "facts": len(d["facts"]), "items": items})

    def _t_entity_connection(self, **kw) -> ToolOutput:
        a, b = self.resolve_entity(kw["from"]), self.resolve_entity(kw["to"])
        steps = self.entities.path(a.id, b.id)
        if not steps:
            return ToolOutput(f"No chain of relations links {a.canonical_name} and {b.canonical_name}.", empty=True,
                              data={"from": a.canonical_name, "to": b.canonical_name})
        lines, ns, links = [f"{a.canonical_name} to {b.canonical_name}:"], [], []
        for s in steps:
            refs = [self._evidence_source(ev, "relation", None, s["type"]) for ev in s["evidence"][:1]]
            ns += refs
            links.append({"source": s["source_name"], "label": s["label"], "target": s["target_name"], "refs": refs})
            lines.append(f"- {s['source_name']} {s['label']} {s['target_name']} " + "".join(f"[{n}]" for n in refs))
        lines.append("Sources:")
        for n in dict.fromkeys(ns):
            src = self.sources[n - 1]
            lines.append(f"[{n}] {src.title}: {src.text}")
        return ToolOutput("\n".join(lines), list(dict.fromkeys(ns)), {"steps": len(steps), "links": links})

    def _t_track_positions(self, entity: str | None = None, external_id: str | None = None,
                           since: str | None = None, until: str | None = None, limit: int = 200) -> ToolOutput:
        if not entity and not external_id:
            raise ToolError("give an entity or an external_id")
        label, assets, imos = external_id or "", [], []
        if entity:
            ent = self.resolve_entity(entity)
            label = ent.canonical_name
            assets = asset_keys(ent)
            imos = ent.identifiers.get("imo", []) if ent.entity_type == "vessel" else []
            if not assets and not imos:
                return ToolOutput(f"{label} has no MMSI, IMO or aircraft identifier, so no track can be matched.",
                                  empty=True, data={"entity": label})
        if external_id:
            assets.append((None, external_id))
        t0 = _parse_time(since, "since")
        t1 = _parse_time(until, "until")
        fixes = self.positions.query(assets, t0, t1, None, limit, imos)
        if not fixes:
            return ToolOutput(f"No position fixes for {label} in the requested window.", empty=True,
                              data={"entity": label, "fixes": 0})
        last = fixes[0]
        ns = [self._fix_source(last, label)]
        lines = [f"{len(fixes)} fixes for {label}, newest first.",
                 f"Last known position: {_fmt_fix(last)} [{ns[0]}]"]
        gap_refs: list[int] = []
        oldest = fixes[-1]
        if len(fixes) > 1:
            n_old = self._fix_source(oldest, label)
            ns.append(n_old)
            lines.append(f"Earliest fix in this window: {_fmt_fix(oldest)} [{n_old}]")
        gaps = []
        for newer, older in zip(fixes, fixes[1:], strict=False):
            if newer.ts - older.ts >= REPORT_GAP:
                gaps.append((older, newer))
        for older, newer in gaps[:5]:
            a, b = self._fix_source(older, label), self._fix_source(newer, label)
            hours = (newer.ts - older.ts).total_seconds() / 3600
            dark = " (longer than 6 hours)" if newer.ts - older.ts > DARK_GAP else ""
            g = self._add(("gap", older.event_id, newer.event_id), kind="position",
                          title=f"Reporting gap for {label}, computed from the position reports either side",
                          text=f"No position report for {label} for {_fmt_hours(hours)} ({hours:.1f} hours), from "
                               f"{_fmt_time(older.ts)} to {_fmt_time(newer.ts)}", event_id=newer.event_id)
            ns += [a, b, g]
            gap_refs.append(g)
            lines.append(f"Gap in reporting: no fix for {_fmt_hours(hours)}{dark}, from {_fmt_time(older.ts)} to "
                         f"{_fmt_time(newer.ts)} [{g}]")
        lines.append("Sources:")
        for n in dict.fromkeys(ns):
            src = self.sources[n - 1]
            lines.append(f"[{n}] {src.title}: {src.text}")
        return ToolOutput("\n".join(lines), list(dict.fromkeys(ns)),
                          {"entity": label, "fixes": len(fixes), "last": last.to_dict(), "last_ref": ns[0],
                           "gap_refs": gap_refs,
                           "gaps": [{"from": _fmt_time(o.ts), "to": _fmt_time(n.ts),
                                     "hours": round((n.ts - o.ts).total_seconds() / 3600, 2)} for o, n in gaps]})

    def _t_find_reporting_gaps(self, min_hours: float = 1.0, since: str | None = None, until: str | None = None,
                               bbox: list[float] | None = None, asset_type: str | None = None,
                               limit: int = 20) -> ToolOutput:
        t0, t1 = _parse_time(since, "since"), _parse_time(until, "until")
        if bbox is not None and not (-90 <= bbox[1] <= bbox[3] <= 90 and all(-180 <= x <= 180 for x in bbox[::2])):
            raise ToolError("bbox must be [min_lon, min_lat, max_lon, max_lat]")
        gaps = self.positions.gaps(timedelta(hours=min_hours), t0, t1, tuple(bbox) if bbox else None, asset_type,
                                   limit)
        window = (f" between {_fmt_time(t0)} and {_fmt_time(t1)}" if t0 and t1 else f" after {_fmt_time(t0)}"
                  if t0 else f" up to {_fmt_time(t1)}" if t1 else "")
        span = f"{min_hours:g} hour{'' if min_hours == 1 else 's'} or more{window}"
        if not gaps and not self.positions.count(t0, t1):
            return ToolOutput(f"The position feed holds no reports{window or ' at all'}, so it cannot show which "
                              "assets went dark.", empty=True, data={"gaps": [], "no_data": True})
        if not gaps:
            return ToolOutput(f"No reporting gaps of {span} were found in the position data.", empty=True,
                              data={"gaps": []})
        lines, ns, items = [f"{len(gaps)} reporting gap(s) of {span}, longest first:"], [], []
        for g in gaps:
            who = self._asset_name(g.before)
            hours = g.duration(t1).total_seconds() / 3600
            end = f"to {_fmt_time(g.after.ts)}" if g.after else \
                f"with no report by {_fmt_time(g.as_of)}, the feed's latest data"

            dark = " (longer than 6 hours)" if hours > DARK_GAP.total_seconds() / 3600 else ""
            ref = self._add(("gap", g.before.event_id, g.after.event_id if g.after else str(t1)), kind="position",
                            title=f"Reporting gap for {who}, computed from its position reports",
                            text=f"No position report for {who} ({g.before.asset_type} {g.before.external_id}) for "
                                 f"{_fmt_hours(hours)} ({hours:.1f} hours), from {_fmt_time(g.before.ts)} {end}; "
                                 f"last fix before the gap at {_fmt_fix(g.before).split(' at ', 1)[1]}",
                            event_id=g.before.event_id)
            ns.append(ref)
            items.append({"asset": who, "external_id": g.before.external_id, "hours": round(hours, 2),
                          "from": _fmt_time(g.before.ts), "to": _fmt_time(g.after.ts) if g.after else None,
                          "as_of": _fmt_time(g.as_of) if g.as_of else None,
                          "ref": ref})
            lines.append(f"- {who}: silent for {_fmt_hours(hours)}{dark}, from {_fmt_time(g.before.ts)} {end} [{ref}]")
        lines.append("Sources:")
        for n in ns:
            lines.append(f"[{n}] {self.sources[n - 1].text}")
        return ToolOutput("\n".join(lines), ns, {"gaps": items})

    def _t_find_anomalies(self, types: list[str] | None = None, entity: str | None = None, since: str | None = None,
                          until: str | None = None, min_severity: str = "low", limit: int = 10) -> ToolOutput:
        t0, t1 = _parse_time(since, "since"), _parse_time(until, "until")
        asset_ids: list[str] = []
        label = ""
        if entity:
            # An exact entity (id, name, alias or identifier), else the name as the feed reports it (call sign or
            # vessel name): never a fuzzy guess, which could pin another vessel's anomalies on this one.
            ent = None
            try:
                ent = self.entities.get(entity)
            except Exception:  # not an id
                ent = self.entities.lookup(entity)
            if ent is not None:
                label = f" involving {ent.canonical_name}"
                asset_ids = [v for _, v in asset_keys(ent)] + (ent.identifiers.get("imo", []) if ent.entity_type ==
                                                               "vessel" else [])
                asset_ids.append(ent.canonical_name)
            else:
                label = f" involving {entity}"
                asset_ids = [entity]
        found = self.anomalies.detect(t0, t1, types, None, min_severity, None, 10_000)
        if entity:
            wanted = {a.lower() for a in asset_ids}
            found = [a for a in found if any(x["external_id"].lower() in wanted or x["name"].lower() in wanted
                                             for x in a.assets)]
        found = found[:limit]
        if not found:
            if not self.positions.count(t0, t1):
                return ToolOutput("The position feed holds no reports for that window, so no anomalies can be "
                                  "detected.", empty=True, data={"anomalies": [], "no_data": True})
            return ToolOutput(f"No anomalies{label} were detected in the position data.", empty=True,
                              data={"anomalies": []})
        noun = "anomaly" if len(found) == 1 else "anomalies"
        lines, ns, items = [f"{len(found)} {noun}{label}, most severe first:"], [], []
        for a in found:
            n = self._add(("anomaly", a.id), kind="position", title=f"Anomaly detected in position reports: "
                          f"{a.type.replace('_', ' ')} ({a.severity})", text=a.explanation, event_id=a.evidence[0])
            ns.append(n)
            items.append({"id": a.id, "type": a.type, "severity": a.severity, "assets": [x["name"] for x in a.assets],
                          "explanation": a.explanation, "ref": n, "verdict": a.verdict})
            verdict = f" Analyst verdict: {a.verdict}." if a.verdict else ""
            lines.append(f"- [{n}] {a.type} ({a.severity}): {a.explanation}{verdict}")
        return ToolOutput("\n".join(lines), ns, {"anomalies": items})

    def _asset_name(self, f: Fix) -> str:
        if self._namer is None:
            from ibn_sina.anomalies import make_namer

            self._namer = make_namer(self.entities)
        return self._namer(f)

    def _fix_source(self, f: Fix, label: str) -> int:
        return self._add(("fix", f.event_id), kind="position", title=f"{f.source} position report for {label}",
                         text=_fmt_fix(f), event_id=f.event_id)


def _parse_time(value: str | None, name: str) -> datetime | None:
    if not value:
        return None
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ToolError(f"{name} is not an ISO date-time") from exc
    if t.tzinfo is None:
        from datetime import UTC

        t = t.replace(tzinfo=UTC)
    return t


def _tidy(text: str) -> str:
    """Collapse spaces but keep line breaks, so headings stay apart from the sentences under them."""
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _fmt_hours(hours: float) -> str:
    h, m = divmod(round(hours * 60), 60)
    return f"{h} hours {m} minutes" if m else f"{h} hours"


def _fmt_time(t: datetime) -> str:
    return t.strftime("%Y-%m-%d %H:%M UTC")


def _fmt_fix(f: Fix) -> str:
    lat = f"{abs(f.lat):.4f}°{'N' if f.lat >= 0 else 'S'}"
    lon = f"{abs(f.lon):.4f}°{'E' if f.lon >= 0 else 'W'}"
    extra = []
    if f.speed_mps is not None:
        extra.append(f"{f.speed_mps * 1.943844:.1f} knots")
    if f.heading_deg is not None:
        extra.append(f"heading {f.heading_deg:.0f}°")
    who = f"{f.asset_type} {f.external_id}" + (f" ({f.callsign})" if f.callsign else "")
    return f"{who} at {lat}, {lon} on {_fmt_time(f.ts)}" + (f", {', '.join(extra)}" if extra else "")
