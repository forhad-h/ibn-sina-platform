# 0002: Every statement is cited, and citations are checked in code

**Context.** Analysts act on what the system says. A fluent answer with a wrong number or an invented source is
worse than no answer, and a model's promise to cite is not a guarantee.

**Decision.** Every answer, briefing section, assessment and course of action carries numbered citations to
passages, entity facts, relation evidence or position reports. Code then checks them: citations must point at real
sources (`rag/citations.py`), and in assistant answers, briefings and analyses the numbers in a sentence must
appear in what it cites (`agent/verify.py`, `briefing/claims.py`). Sentences that fail are dropped or flagged, and the workflow critic blocks
unsupported claims. When nothing supports an answer, the system says so.

**Consequences.** Answers are shorter and sometimes abstain. Evaluation suites (QA, agent, briefings, workflows,
red team) measure citation validity and abstention in CI. Single-digit numbers are not checked (too many false
alarms), which is a known gap.
