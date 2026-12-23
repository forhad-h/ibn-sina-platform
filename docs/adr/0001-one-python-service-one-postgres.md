# 0001: One Python service and one Postgres database

**Context.** The design spec lists many components (vector store, graph database, workflow engine, object store,
message queue). The first users are small analysis teams, often on isolated networks, where every extra server
is something to approve, patch and back up.

**Decision.** One FastAPI service holds the RAG pipeline, research assistant, briefings, entity graph, anomaly
detection, workflows and security. One Postgres database with pgvector holds all state: documents, embeddings,
full-text indexes, conversations, the entity graph (as tables with source sentences), tracks, workflow runs, the
audit log and revocations. A memory store with the same interface serves tests, demos and evaluations.

**Consequences.** Deployment is two containers plus a proxy, and one `pg_dump` backs up everything. Neo4j is
supported as an export target (Cypher, loaded in CI), not as a dependency. Workflows run in background threads
with their state in Postgres instead of Temporal; a run interrupted by a restart has to be started again. If
scale demands it, the stores sit behind interfaces that a dedicated database can implement.
