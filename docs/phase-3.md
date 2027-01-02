# Phase 3: entity extraction, entity resolution and the entity graph

Phase 3 finds the people, organisations, vessels, aircraft, places and named events in the indexed documents,
works out which mentions refer to the same thing, links them with the relations the documents state, and
serves the result as dossiers, a graph and an extra retriever for chat. Type "MV Kestrel Dawn" (or
"IMO 9481738", or its former name "Northern Gale") and you get one vessel with its owner, master, flag,
watchlist status, the ships it met, a dated timeline and the four documents behind it, every line tied to the
sentence that says so.

The spec assumes upstream feeds from the sister platforms (al-Idrisi AIS and OSINT, sanctions lists). They
don't exist yet, so Phase 3 stands alone on uploaded documents and has a small, documented plug-in for
structured feed records that resolve into the same graph.

## Flow

```
document uploaded ─► chunks ─► extractor (rules | GLiNER | spaCy | Claude)
                                  │  mentions: type, name, sentence, offsets, identifiers (IMO, MMSI), attributes
                                  │  relation evidence: subject mention, relation, object mention, sentence
                                  ▼
                     names new to the corpus are looked for again in earlier documents (backfill)
                                  ▼
          resolution (union-find, strongest evidence first, conflict checks, analyst overrides)
                                  ▼
          entities (stable IDs) ◄── entity_relations view = evidence grouped by resolved entities
                                  ▼
   dossier · subgraph · path · search · graph retrieval in chat · Cypher / GraphML / JSON export
```

## Two layers, so every link keeps its source

What extraction found is stored as **mentions** and **relation evidence**, each tied to the chunk (or feed
record) it came from. What resolution made of it is stored as **entities**. Entity-level edges are never
stored on their own: the `entity_relations` view groups the evidence by the entities its two mentions resolved
to. So an edge can always show the sentences that support it, re-resolution never orphans evidence, and
deleting a document removes exactly what came from it (cascading deletes), after which entities left without
mentions disappear.

## Components

| Concern | Implementation | Notes |
|---|---|---|
| Data model | `entities/models.py`, `store/schema.sql` | `entities` (the spec's columns plus identifiers and counts), `entity_mentions` (the spec's columns plus type, name, sentence, identifiers, attributes, source), `entity_relation_evidence`, `entity_overrides`, `entity_feed_records`, and the `entity_relations` view. |
| Rule-based extraction (default) | `entities/rules.py` | Capitalised name spans, typed by context: vessel prefixes (MV, M/V, FV…) and ship words before a name ("the tanker Kestrel Dawn"), an IMO/MMSI number in brackets after it, person titles and roles ("Captain", "Mira Talvik, chief executive of"), organisation and place suffixes, "flies the flag of", a built-in country list, incident IDs, aircraft registrations, defined acronyms ("… Authority (MSMA)"). IMO numbers are checked against their check digit; a failed check is kept as an attribute, not as an identifier. Sentence-initial words ("The", "Coastal") and possessives are trimmed. Names learned anywhere in the corpus (the gazetteer) are found again wherever they recur, including lower-case multi-word place names. |
| Relations | `entities/rules.py` | Short cue phrases between two names in one sentence or list item: owned by, operated/chartered by, flag state (including "registered in" for ships), commands ("'s master, Captain …", "Her master is …", resolving the pronoun to the last vessel named), leads, works for, located in, visited (arrived at, sailed for/from, towed into…), transferred cargo to, alongside, and an address in a list item. Two names in one sentence with no cue become *mentioned with*, the weakest link, kept apart from typed relations everywhere. Vessel class, watchlist status and date, roles and former names ("formerly named NORTHERN GALE", "the GREY PETREL is now the Silver Wake") become attributes. |
| Model extractors (optional) | `entities/extract.py` | `gliner` (zero-shot NER) and `spacy` find names; the rules still add prefixes, identifiers, attributes and relation cues. A name the rules or the corpus already typed keeps that type (a model calling "the Kestrel Dawn" a person doesn't override "MV Kestrel Dawn" earlier), and model spans that are identifiers, lower-case phrases or one generic word ("Vessels", "AIS") are dropped. Both run with their real models in CI (see *Model extractors on the labelled sets*). `anthropic` asks Claude for entities and relations as structured JSON (`output_config.format`, server-side refusal fallbacks); a relation is kept only if the sentence Claude quotes as evidence is in the chunk and both names occur inside it, so a link the passage doesn't state never reaches the graph. Claude is tested with stand-ins only (see *Not tested here*). |
| Resolution | `entities/resolve.py` | Union-find, strongest evidence first: analyst "same" overrides; shared identifiers (IMO, MMSI, registration, Wikidata, a feed record's identity, a former-name link); the same normalised name and type ("MV KESTREL DAWN" = "Kestrel Dawn", "Varrow Shipping Ltd" = "Varrow Shipping Limited"); acronyms (defined, or matching the initials with at most one word skipped); a surname or title + surname joined to the one full name it can mean, in the same document first, then the corpus (titles must agree, so "Ms Brask" can't join a "Mr Brask"); initials ("R. Okafor"); then Jaro-Winkler near-duplicates within a type. Every merge is checked for conflicts first: different IMO/MMSI numbers, an analyst "different" decision, or different first names ("Anton Brask", "Anna Brask") keep clusters apart. Each entity records which rules joined it. |
| Stable IDs | `Resolver._build` | A cluster keeps the ID most of its mentions had; mentions extracted again (rebuild, re-indexed document) find their entity through their name key, so dossier links survive rebuilds. |
| Analyst feedback | `EntityService.merge/split`, `entity_overrides` | Merge two entities or split names off one; decisions are stored as name-key pairs, survive re-extraction and rebuilds, and can be deleted to undo. |
| Storage | `entities/store.py` (memory), `entities/pgstore.py` (Postgres) | The `GraphStore` protocol is the seam for a Neo4j-backed or shared graph service. Resolution runs under an advisory lock. |
| Dossier | `EntityService.dossier` | Names, identifiers and attributes, each with up to three citing passages; typed relations with evidence; who else is named alongside; a timeline of dated sentences; the documents and the highest classification among them; how the entity was resolved; and a cited profile written by the configured answer model (extractive, Claude or Ollama) from the passages that mention it. |
| Graph exploration | `EntityService.subgraph/path` | Neighbourhood up to three hops (typed relations ranked before co-mentions), the most connected part of the whole graph, and the shortest chain between two entities (typed relations preferred), each step with its evidence. |
| Graph retrieval | `entities/retrieval.py` | A third ranked list in hybrid retrieval: entities named in the question (by name, alias, acronym or identifier) bring in the passages that mention them, whatever words those passages use, fused by RRF. Names found in more than half the documents are ignored, so the corpus's own authority doesn't steer every question. On by default (`IBN_SINA_GRAPH_RETRIEVAL`). |
| Feeds (plug-in) | `entities/feeds.py` | `PUT /api/entity-feeds/{source}` or `ibn-sina entities import-feed` takes records (`id`, `type`, `name`, `aliases`, `identifiers`, `attributes`, `relations`, `observed_at`); each becomes mentions and relation evidence whose citation is the record. A registry record with an IMO number joins the tanker described in the documents. This is a thin importer on purpose: real feed adapters belong in the shared package (see below). |
| Linking (optional) | `entities/linker.py` | Wikidata, off by default because it sends entity names to wikidata.org. Among the items whose label or alias is the entity's name, it links the best-ranked one whose description fits the type, because Wikidata ranks the sense people mean first and nearly every place name is also some village's or a family name. A person's name has to be distinctive: when two items carry it, the entity stays unlinked, since one recognisable description says nothing about which person this is. So a name two well-known places share links to the better known of them. An analyst can put a link right: `POST /api/entities/{id}/wikidata` sets the item (or `null` for "none of them"), the decision is kept by name key so it survives re-extraction and rebuilds, the linker never looks that name up again, and deleting the correction (`DELETE /api/entity-links/{id}`) takes the link off and lets the linker look again. Each name is looked up once (the cache clears at 50,000 names), and a lookup is retried while Wikidata asks us to wait or is having trouble; a lookup that still fails leaves the entity unlinked, because resolution never waits on the linker. Every request says which software is asking, as Wikimedia's policy asks (`IBN_SINA_WIKIDATA_USER_AGENT` to change it). CI's `entity-linker` job checks it against the real API: real places and organisations link, a name that could mean many people and names Wikidata has never heard of stay unlinked, and a country is not linked to something the corpus calls a vessel. |
| Export | `entities/export.py` | Cypher (re-runnable MERGE statements with `:Vessel`, `:Person`… labels, relationship types in capitals, evidence counts and sentences) for the spec's Neo4j, GraphML for Gephi/yEd, and JSON. CI loads the Cypher into Neo4j 5 twice and queries it. |
| Classification | `briefing/classification.py`, `spec/classification-levels.json` | Shared with the other platforms through bayt-al-hikma v0.1.0 (pinned copy; CI checks it still matches the tag). Codes are `UNCLASSIFIED`, `CUI`, `CONFIDENTIAL`, `SECRET`, `TOP_SECRET`; older spellings (`UNCLASS`, `TOP SECRET`, `TS`) still read correctly. A dossier is marked at the highest classification of its documents. |

## Interfaces

| Interface | What it does |
|---|---|
| UI, *Entities* tab | Search by name, alias or identifier, filter by type; dossier with facts, relations, timeline and documents, each with a button that shows the supporting passages in the right-hand panel; a force-directed graph around the entity (solid lines for stated relations, dashed for co-mentions; click a line for its evidence, a node for its dossier). The dossier shows the entity's Wikidata item and, for an analyst, *Fix link*, *No item* and *Undo correction* beside it, with the reason the API gives shown where the id was typed. An analyst can also join two entities (*Same as another entity*, which searches that type by name) and separate names that belong to different ones (*Not the same entity*), and an *Analyst decisions* panel lists every merge, split and link correction with *Undo*, which puts the entity back the way the documents and the linker left it. |
| `GET /api/entities?q=&type=` | Search. A name written with a title or prefix finds its entity first. |
| `GET /api/entities/{id}`, `/dossier`, `/mentions`, `/graph?depth=`, `/relations/{other_id}` | One entity, its dossier, its mentions, its neighbourhood, the sentences linking it to another entity. |
| `GET /api/graph`, `/api/graph/path?from=&to=`, `/api/graph/export?format=cypher|graphml|json` | Whole-graph overview, shortest connection, export. |
| `POST /api/entities/{id}/merge`, `/split`, `/wikidata`; `DELETE /api/entities/{id}/wikidata`; `GET/DELETE /api/entity-overrides`, `/api/entity-links` | Analyst decisions: same entity, different entities, and which Wikidata item an entity is. Each one is written to the audit log by name (`entity.merge`, `entity.split`, `entity.link`, `entity.link_cleared`, `entity.decision_undone`), with the reason the analyst gave. |
| `PUT/DELETE /api/entity-feeds/{source}`, `GET /api/entity-feeds`, `/api/entity-feeds/records/{id}` | Feed records. |
| `POST /api/entities/rebuild`, `GET /api/entities/stats` | Re-extract everything; counts. |
| `ibn-sina entities rebuild|list|show|import-feed`, `ibn-sina graph export`, `ibn-sina eval-entities` | The same from the command line. |

## Evaluation

`ibn-sina eval-entities` indexes a corpus into a fresh in-memory store and scores it against a hand-labelled
set: every entity in the scoped documents with all the names it appears under, pairs that must stay apart,
the relations the documents state, and name lookups. Metrics: entity recall and precision, merge accuracy
(all names of an entity resolved together), distinct accuracy, typed relation recall and precision, evidence
coverage (every typed edge has evidence pointing at an existing passage or record) and lookup accuracy.

Two sets, and the difference between them matters:

- **`msma-entities`** covers the four sample documents the rules were developed against. It scores 1.0 on
  everything, which says the rules do what they were built to do and guards against regressions; it says
  nothing about other documents. CI gates it at 0.9 to 1.0.
- **`holdout-entities`** covers two documents in `eval/holdout/` written after the rules were finished. On the
  first run, untouched, the rules scored entity recall 0.72, precision 0.81, merge accuracy 0.72, distinct
  accuracy 1.0, relation recall **0.0**, lookup accuracy 0.75. The misses were general gaps, not quirks of
  those documents: "M/V" and initials ("R. Okafor") broke name spans, a role before a name ("its operations
  director, Selma Ruud,") wasn't read, "registered in" for a ship wasn't a flag, "The ship is …" and
  "Its master, …" didn't refer back, "sailed from" wasn't a visit, "Kettering Point" wasn't a place, an aircraft
  registration after a comma was missed, and renames ("X is now the Y") weren't joined. After fixing those in
  general form the held-out set scores recall 1.0, precision 0.95, merge 1.0, relation recall 0.83, lookup 1.0;
  the remaining misses are a vessel named with its operator's acronym ("OCGS Harrier" operated by OCGS) and an
  organisation's district read as a place. Because the fixes were made after seeing these documents, the
  held-out set is no longer blind: the next real measure needs new documents (or an LLM-judged eval). CI gates
  it at lower thresholds (0.7 to 0.85) so a regression on unfamiliar wording still fails the build.

Graph retrieval is measured in the Q&A eval: four entity questions joined `msma-qa.jsonl` ("Which company
operates the Sable Horizon?", "Who is the chief executive of Varrow Shipping?"…). With graph retrieval the
Phase 1 metrics are unchanged or better (MRR 0.973, citation precision 0.964, answer accuracy 0.80), and on a
set of entity questions MRR rose from 0.92 to 1.0, mostly for questions that use a former name or an IMO
number. The Phase 4 briefing eval is unchanged apart from the dark-vessel briefing now also citing the new
incident report and news story, which were added to its expected documents.

## Shared package

The reuse guide in [bayt-al-hikma](https://github.com/forhad-h/bayt-al-hikma/blob/main/docs/reuse-guide.md)
says the entity graph is built once, in Ibn Sina, and other platforms (Nizam Plan 10) query it through this
API. Ibn Sina is Python and bayt-al-hikma is TypeScript, so Ibn Sina takes the language-neutral contracts in
its `spec/` folder (pinned, copied, checked in CI). Pieces here that another platform may need later are kept
in separate modules so they can move into the shared package as contracts or ports: the entity and relation
vocabulary (`entities/models.py`), name normalisation (IMO check digit, vessel prefixes, legal suffixes,
acronyms, Jaro-Winkler; `entities/normalize.py`), and the feed record format (`entities/feeds.py`).

## Deferred until upstream data or infrastructure exists

| Spec item | Status | Extension point |
|---|---|---|
| Neo4j as the live graph store | Postgres is the system of record; Neo4j is populated from the Cypher export (tested in CI). | Implement `GraphStore` over Neo4j, or keep exporting. |
| "Recent news, sanctions status, AIS history" in the dossier | From documents only today; sanctions status comes from watchlist documents. | Feed records from al-Idrisi (AIS, OSINT) and sanctions lists through the feed importer, ideally with adapters in bayt-al-hikma. |
| Wikidata / OpenAlex linking at scale | Wikidata linker exists, off by default; the sample entities are fictional. | `IBN_SINA_ENTITY_LINKER=wikidata`; an offline reference list for air-gapped use. |
| Incremental resolution for large corpora | Resolution re-clusters all mentions on each change (fine for thousands of mentions). | Re-cluster only the blocks (type + name prefix, identifiers) touched by new mentions. |
| Relation extraction with REBEL | Rules and Claude. | Another `EntityExtractor`; the quote check applies to any model. |

## Model extractors on the labelled sets

CI's `ner-models` job installs spaCy `en_core_web_sm` and GLiNER `gliner_multi-v2.1` (CPU) and scores them on the
same hand-labelled sets as the rules, with gates a little under these scores:

| Extractor | Set | Entity recall | Entity precision | Relation recall | Relation precision |
|---|---|---|---|---|---|
| rules | main | 1.00 | 1.00 | 1.00 | 1.00 |
| spaCy | main | 1.00 | 0.89 | 1.00 | 1.00 |
| spaCy | held-out | 1.00 | 0.86 | 0.83 | 1.00 |
| GLiNER | main | 1.00 | 0.92 | 1.00 | 1.00 |
| GLiNER | held-out | 1.00 | 0.90 | 0.83 | 0.83 |

Merging, keeping apart, evidence and lookups score 1.00 for both. The models find nothing the rules miss on these
documents and add some names the labels don't count, mostly document headings ("Maritime Watchlist"). They're worth
turning on for documents unlike the sample corpus, where the rules' cues are rarer. Before the type and noise fixes
above, the first real run had entity precision 0.70 to 0.82, and GLiNER linked one held-out relation in six,
because it called ships people.

## Not tested here

- The Claude extractor is tested with stand-ins only (no API key in CI). GLiNER and spaCy run with their real
  models in CI's `ner-models` job, and the Wikidata linker against the real wikidata.org in `entity-linker`.
- A name that two prominent places share links to whichever Wikidata ranks first; an analyst puts that right in
  the dossier.
- On a phone (390x844, WebKit with touch, and Firefox at that size) an analyst opens a dossier, fixes the
  Wikidata link and takes the correction back, and every form the controls open fits the screen
  (e2e/test_phone.py).
- The Entities tab is driven in Chromium, Firefox and WebKit in CI (search, dossier, evidence panel, and the
  graph: clicking a circle opens its dossier, clicking a relation line shows its evidence, and both work from the
  keyboard with Enter or Space; e2e/test_browser.py). No two lines lie on top of each other: a pair with a typed
  relation leaves out its weaker "mentioned with" line, and a pair with several typed relations draws them side by
  side. Both were found in CI, where the covered line could not be clicked (WebKit, then Firefox).
