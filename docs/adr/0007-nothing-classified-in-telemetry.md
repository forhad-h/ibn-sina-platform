# 0007: Nothing classified goes into telemetry

**Context.** Traces and metrics usually go to a monitoring system that more people can read than the documents,
and often to another network.

**Decision.** Spans and metrics carry only sizes, counts, model and tool names, outcomes and timings: never
question text, answers, document content, entity names, conversation ids or user ids. Requests are named by their
route template. A test sends real questions about named vessels through chat and the assistant and checks none
of their words appear in telemetry. The audit log, inside the database and access-controlled, is the record of
who asked what.

**Consequences.** Debugging a single bad answer needs the audit log or the conversation, not the trace. In
exchange, telemetry can go to a shared Collector without becoming a leak.
