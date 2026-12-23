# 0004: Share contracts with bayt-al-hikma by copying specs, not importing code

**Context.** Five platforms share data formats and conventions through bayt-al-hikma, a TypeScript package. Ibn
Sina is Python and cannot import it.

**Decision.** Ibn Sina copies bayt-al-hikma's spec files (classification levels, position event schemas) pinned
to a release, and CI checks the copies match the pinned tag (`scripts/check_shared_spec.py`). Where the shared
piece is code, Ibn Sina ports its contract field for field: the telemetry settings and resource attributes, and
Keycloak claim names. General modules that other platforms could use belong in bayt-al-hikma; Ibn Sina proposes
them there (the audit record format in docs/phase-7.md) rather than growing its own copies.

**Consequences.** Contract drift is caught in CI for spec files; ported code has to be kept in step by hand when
bayt-al-hikma changes.
