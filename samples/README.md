# Sample corpus

A small, **entirely fictional** document set about the made-up *Meridian Strait Maritime Security
Authority* (MSMA). Every organisation, place, figure and rule in it is invented for testing; none of it
describes a real agency or real events.

It exists so the platform can be demonstrated and evaluated without downloading anything:

- `make demo` (or `ibn-sina ingest samples/`) loads it into a running stack;
- `eval/datasets/msma-qa.jsonl` holds questions with known answers over it, which the eval harness
  (`ibn-sina eval`) scores in CI; `msma-briefings.jsonl` and `msma-entities.jsonl` do the same for briefings
  and for the entity graph.

The last four documents describe the same tanker under different names (MV Kestrel Dawn, KESTREL DAWN,
Northern Gale) with its IMO number, owner and master, plus near-namesakes (the trawler FV Kestrel, Anna and
Anton Brask) that must stay apart. They exist to exercise entity resolution. IMO numbers carry valid check
digits.

| File | Format | Covers |
|---|---|---|
| `msma-vessel-reporting-policy.md` | Markdown | AIS duties, dark-vessel rules, penalties |
| `msma-cyber-incident-response-plan.md` | Markdown | Severity levels, notification deadlines, roles |
| `msma-information-handling-handbook.md` | Markdown | Classification markings, retention, sharing |
| `msma-annual-threat-assessment-2026.md` | Markdown | Threat trends and figures for 2025 |
| `msma-travel-and-procurement-rules.html` | HTML | Approval thresholds, per diem, purchasing |
| `msma-port-access-procedures.pdf` | PDF (2 pages) | Port access passes and escort rules |
| `msma-incident-report-ir-2026-017.md` | Markdown | A tanker's AIS gap and suspected ship-to-ship transfer |
| `selwyn-harbour-gazette-2026-03-12.md` | Markdown | A news story about the same tanker, its owner and master |
| `msma-maritime-watchlist-2026-q1.md` | Markdown | Listed vessels and companies, with IMO numbers and former names |
| `port-selwyn-arrivals-february-2026.html` | HTML | Port arrivals, naming the tanker by its former name |

Drop your own public documents (CRS, GAO, CISA advisories, arXiv papers) next to these to try the
platform on real material; only the files above are covered by the eval set.
