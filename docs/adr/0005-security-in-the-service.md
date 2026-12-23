# 0005: Sign-in, policy, clearance and audit live in the service

**Context.** Documents carry classifications, people have clearances and roles, and every AI action must be
traceable. The spec suggests OPA or Cerbos for policy.

**Decision.** The service authenticates every request (API tokens or OIDC bearer tokens), maps each route and
each assistant tool to a permission, filters documents, entities, briefings and analyses by clearance in the
retriever and stores (so the model never sees what the user may not), and writes a hash-chained, append-only
audit log. Policy is an in-process table that a JSON file can replace; OPA or Cerbos can sit behind the same
`permission_for` call later.

**Consequences.** One place enforces access for the API, the assistant's tools and background work (the
principal travels into threads). Clearance filtering happens before retrieval results reach a model, which a
policy engine in front of the API alone could not guarantee.
