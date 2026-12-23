# Phase 6: multi-agent course-of-action analysis

Ask "Analyse the Kestrel Dawn situation and recommend courses of action". A small team of roles researches it,
writes a situation assessment, proposes courses of action and challenges them. The run then stops for an
analyst, who approves, edits or rejects each option. Only then does the Brief Writer publish a signed
briefing. Every step streams to the *Analysis* tab as it happens.

## The run

```
Planner   plan      request -> 3 to 6 research questions (entities from the graph; vessels the feeds know)
Researcher research  each question -> the Phase 2 research assistant (documents, entities, tracks, anomalies)
Planner   reflect   follow-up questions the first findings call for (rules, penalties, owners), then research
Analyst   assess    situation statements, each citing the run's numbered sources
Analyst   propose   courses of action: actions, a cited rationale, risks (judgements)
Critic    critique  deterministic checks + judgement checks
Editor    revise    drop blocked statements, attach warnings as caveats, grade confidence
          review    awaiting_review: the analyst approves / edits / rejects each option (human checkpoint)
Brief Writer        publish the approved options as a signed briefing (Phase 4 renderer and signer)
```

Sources are numbered across the whole run. The same sentence keeps one number however many research questions
find it, and every statement cites those numbers. The run's state is one JSON document (`workflow_runs`), and
its steps are an event log (`workflow_events`). So an analyst can review a run hours later, and the UI can
replay it.

## Roles: rules or Claude

`IBN_SINA_WORKFLOW_ROLES=auto` uses Claude when `IBN_SINA_LLM_PROVIDER=anthropic` and rules otherwise.

* **Rules** (`rules-v1`, the default, and what CI evaluates).
  * The planner asks about a named vessel's owners, anomalies and last position, or about any vessel behaviour
    when none is named.
  * Reflection adds questions about the dark-vessel threshold, penalties and the watch officer's duties when a
    gap or dark period was found, how spoofing is handled when a jump was found, and whether an owner is on the
    watchlist.
  * The Analyst picks cited sentences from the findings (near-duplicates merged).
  * It offers options from four templates, and only when the evidence calls for them:
    * monitor and collect: always;
    * verify the position data: only after a position jump;
    * enforce the reporting rules: only after a gap or dark period;
    * escalate and share: when watchlist or referral evidence exists.

    Each option's rationale is the source sentences that matched it, with the ones naming the subject first.
* **Claude** (`ClaudeRoles`) makes one structured call per role (plan, reflect, assess, propose, critique),
  using a JSON schema output format, the effort setting and the server-side fallback beta. If the planning call
  fails, the run falls back to the rule-based plan and says so.

## The Critic

These checks always run, whoever wrote the analysis, and they **block**:

* a factual statement with no citation;
* a citation to a source the run never returned;
* a number that isn't in the cited sources;
* an option with no cited evidence;
* an option when nothing in the research is about the request's subject. For example, an unknown "Orion
  Star": every option rests on general rules and other ships' activity, so all of them are marked unsupported.

These checks give a **warning**:

* an option that rests on a single source;
* a threshold that cuts against an option. On the sample data, the longest gap is 5.7 hours and the policy
  calls a vessel dark after more than 6 hours, so enforcement is caveated: the case rests on the duty to
  transmit continuously, not on the dark-vessel procedure.

Research questions with no answer are listed as notes.

The Editor removes blocked statements, attaches warnings to their options as caveats, and grades confidence:

* high: two or more sources and no caveats;
* medium: some cited evidence, but caveats or only one source;
* unsupported: an option the Critic blocked.

The UI leaves unsupported options unticked.

## The checkpoint

`POST /api/workflows/{id}/review` takes:

* `decisions`: `approve` or `reject` for each option (a missing option counts as rejected);
* optional `edits` to an option's title, summary or actions (the original is kept);
* a `note` and a `reviewer`;
* an `action`, either `finalize` (at least one option must be approved) or `reject`.

Finalizing publishes a briefing with these sections:

* Situation;
* Recommended courses of action (approved options only, with their cited rationale, risks marked as
  assessment, and caveats);
* Gaps and caveats;
* Analyst's note.

The briefing is rendered, signed and verifiable like any Phase 4 briefing, and says it was reviewed and approved
by the named reviewer. A run that is not awaiting review can't be reviewed again (409).

## Interfaces

* `POST /api/workflows` `{"question"}` returns 202 and the run. It runs in the background.
* `GET /api/workflows/{id}/stream`: server-sent `step` events, then one `status` event at the checkpoint or end.
* `GET /api/workflows[/{id}[/events?after=]]`, `POST /api/workflows/{id}/review`.
* CLI: `ibn-sina analyze "request"`, then `ibn-sina analyze --run ID --approve COA-1 [--note ...]`, and
  `ibn-sina eval-workflows`.
* UI: the *Analysis* tab shows a live log of each role, option cards with approve boxes, editable titles and
  summaries, Critic caveats, cited rationale (click a number to see the source), a note, and *Approve and
  publish*, which links to the signed briefing.

## Evaluation

`eval/datasets/msma-workflows.jsonl` holds five situations:

* three used while building the roles: the Kestrel Dawn, a spoofed vessel, and an unknown vessel;
* two written afterwards and run once before any change: a meeting at sea, and the Sable Horizon. Both passed on
  their first run.

Metrics:

* completion;
* grounding (every factual statement passes the Critic's checks after revision);
* option recall;
* restraint (no forbidden option, such as enforcement without a gap, or any option left supported for an unknown
  subject);
* fact recall;
* critic recall (it must raise the threshold caveat and the unknown-subject block);
* publish (approved options publish a briefing whose citations all resolve).

All seven are 1.0, and CI gates them. The tests also feed the Critic made-up claims through a deliberately
sloppy Analyst and through a mocked Claude Analyst: a wrong fine, an uncited claim, a citation to a source that
doesn't exist, and an option with no evidence. The Critic blocks every one, and the Editor removes them. This is
one small fictional corpus, and the rule-based options come from templates: a real deployment would use the
Claude roles, which these tests only cover with mocks.

## Deferred

* **LangGraph.** The run is a short, linear state machine with one human checkpoint, and its state is already
  persisted, so plain Python keeps it readable. Branching plans would justify a graph library.
* **Reworking a run from the checkpoint** ("propose again with this note"). Today the analyst edits, approves
  some options, or rejects the run.
* **Parallel research.** The research questions run one after another.
* **The Claude roles against the real API.** They are tested with a mocked client only; there is no key here.
