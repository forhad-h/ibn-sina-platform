# Architecture decision records

Short records of decisions that shape Ibn Sina, so a later reader knows why it is built this way. Each has its
context, the decision and its consequences. A decision that is replaced gets a new record that says so.

| # | decision |
|---|---|
| [0001](0001-one-python-service-one-postgres.md) | One Python service and one Postgres database |
| [0002](0002-every-statement-cited-and-checked.md) | Every statement is cited, and citations are checked in code |
| [0003](0003-works-without-a-model.md) | Everything works without a model; models are pluggable |
| [0004](0004-shared-contracts-by-copy.md) | Share contracts with bayt-al-hikma by copying specs, not importing code |
| [0005](0005-security-in-the-service.md) | Sign-in, policy, clearance and audit live in the service |
| [0006](0006-browser-sign-in-with-pkce.md) | The web page signs in as a public client with PKCE |
| [0007](0007-nothing-classified-in-telemetry.md) | Nothing classified goes into telemetry |
