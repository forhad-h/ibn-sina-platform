"""Export the entity graph: Cypher for Neo4j / Memgraph, GraphML for Gephi and yEd, or JSON.

Postgres is the graph's system of record in this phase. The spec's Neo4j (shared with Nizam al-Mulk) is
populated from the Cypher export (`ibn-sina graph export --format cypher | cypher-shell`), which uses MERGE
throughout so it can be re-run as the graph changes.
"""

from __future__ import annotations

import json
from typing import Any
from xml.sax.saxutils import escape, quoteattr

from ibn_sina.entities.models import CO_MENTION, Edge, Entity
from ibn_sina.entities.store import GraphStore

LABELS = {"person": "Person", "organization": "Organization", "vessel": "Vessel", "aircraft": "Aircraft",
          "location": "Location", "event": "Event"}
FORMATS = ("cypher", "graphml", "json")


def _graph(store: GraphStore, include_co_mentions: bool) -> tuple[list[Entity], list[Edge]]:
    ents, _ = store.list_entities(limit=10_000_000)
    edges = store.edges(None, include_co_mentions, limit=10_000_000)
    return ents, edges


def _evidence(store: GraphStore, e: Edge, n: int = 3) -> list[str]:
    return [ev.sentence for ev, _, _ in store.evidence(e.source_id, e.target_id, e.relation_type, n)]


def _s(value: Any) -> str:
    return json.dumps(value)  # JSON string and list literals are valid Cypher literals


def to_cypher(store: GraphStore, include_co_mentions: bool = False) -> str:
    ents, edges = _graph(store, include_co_mentions)
    lines = ["// Ibn Sina entity graph. Re-runnable: nodes and relationships are MERGEd by id.",
             "CREATE CONSTRAINT ibn_sina_entity_id IF NOT EXISTS FOR (e:Entity) REQUIRE e.id IS UNIQUE;"]
    for e in ents:
        props = {"name": e.canonical_name, "type": e.entity_type, "aliases": e.aliases,
                 "mention_count": e.mention_count, "document_count": e.document_count}
        for k, v in e.identifiers.items():
            props[k] = v
        if e.wikidata_id:
            props["wikidata_id"] = e.wikidata_id
        sets = ", ".join(f"e.{k} = {_s(v)}" for k, v in props.items())
        lines.append(f"MERGE (e:Entity {{id: {_s(e.id)}}}) SET e:{LABELS.get(e.entity_type, 'Thing')}, {sets};")
    for edge in edges:
        rel = edge.relation_type.upper()
        props = {"evidence_count": edge.evidence_count, "confidence": round(edge.confidence, 4),
                 "documents": len(edge.document_ids), "evidence": _evidence(store, edge)}
        sets = ", ".join(f"r.{k} = {_s(v)}" for k, v in props.items())
        lines.append(f"MATCH (a:Entity {{id: {_s(edge.source_id)}}}), (b:Entity {{id: {_s(edge.target_id)}}}) "
                     f"MERGE (a)-[r:{rel}]->(b) SET {sets};")
    return "\n".join(lines) + "\n"


def to_graphml(store: GraphStore, include_co_mentions: bool = True) -> str:
    ents, edges = _graph(store, include_co_mentions)
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<graphml xmlns="http://graphml.graphdrawing.org/xmlns">',
           '  <key id="name" for="node" attr.name="name" attr.type="string"/>',
           '  <key id="type" for="node" attr.name="type" attr.type="string"/>',
           '  <key id="mentions" for="node" attr.name="mentions" attr.type="int"/>',
           '  <key id="relation" for="edge" attr.name="relation" attr.type="string"/>',
           '  <key id="evidence" for="edge" attr.name="evidence_count" attr.type="int"/>',
           '  <key id="confidence" for="edge" attr.name="confidence" attr.type="double"/>',
           '  <graph id="ibn-sina" edgedefault="directed">']
    for e in ents:
        out.append(f"    <node id={quoteattr(e.id)}><data key=\"name\">{escape(e.canonical_name)}</data>"
                   f"<data key=\"type\">{e.entity_type}</data><data key=\"mentions\">{e.mention_count}</data></node>")
    for i, edge in enumerate(edges):
        out.append(f"    <edge id=\"e{i}\" source={quoteattr(edge.source_id)} target={quoteattr(edge.target_id)}>"
                   f"<data key=\"relation\">{edge.relation_type}</data>"
                   f"<data key=\"evidence\">{edge.evidence_count}</data>"
                   f"<data key=\"confidence\">{edge.confidence:.4f}</data></edge>")
    out += ["  </graph>", "</graphml>"]
    return "\n".join(out) + "\n"


def to_json(store: GraphStore, include_co_mentions: bool = True) -> str:
    ents, edges = _graph(store, include_co_mentions)
    data = {"nodes": [e.to_dict() for e in ents],
            "edges": [{**e.to_dict(), "evidence": _evidence(store, e) if e.relation_type != CO_MENTION else []}
                      for e in edges]}
    return json.dumps(data, indent=2, default=str)


def export(store: GraphStore, fmt: str, include_co_mentions: bool | None = None) -> str:
    if fmt == "cypher":
        return to_cypher(store, bool(include_co_mentions))
    if fmt == "graphml":
        return to_graphml(store, include_co_mentions is not False)
    if fmt == "json":
        return to_json(store, include_co_mentions is not False)
    raise ValueError(f"format must be one of {', '.join(FORMATS)}")
