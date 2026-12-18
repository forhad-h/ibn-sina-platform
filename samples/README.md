# Sample corpus

A small, **entirely fictional** document set about the made-up *Meridian Strait Maritime Security
Authority* (MSMA). Every organisation, place, figure and rule in it is invented for testing; none of it
describes a real agency or real events.

It exists so the platform can be demonstrated and evaluated without downloading anything:

- `make demo` (or `ibn-sina ingest samples/`) loads it into a running stack;
- `eval/datasets/msma-qa.jsonl` holds questions with known answers over it, which the eval harness
  (`ibn-sina eval`) scores in CI.

| File | Format | Covers |
|---|---|---|
| `msma-vessel-reporting-policy.md` | Markdown | AIS duties, dark-vessel rules, penalties |
| `msma-cyber-incident-response-plan.md` | Markdown | Severity levels, notification deadlines, roles |
| `msma-information-handling-handbook.md` | Markdown | Classification markings, retention, sharing |
| `msma-annual-threat-assessment-2026.md` | Markdown | Threat trends and figures for 2025 |
| `msma-travel-and-procurement-rules.html` | HTML | Approval thresholds, per diem, purchasing |
| `msma-port-access-procedures.pdf` | PDF (2 pages) | Port access passes and escort rules |

Drop your own public documents (CRS, GAO, CISA advisories, arXiv papers) next to these to try the
platform on real material; only the files above are covered by the eval set.
