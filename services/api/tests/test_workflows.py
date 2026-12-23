"""Phase 6: the course-of-action workflow, its checkpoint, the Critic's checks, the Claude roles and the API."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest
from conftest import REPO, ingest_samples, memory_settings
from fastapi.testclient import TestClient

from ibn_sina.main import create_app
from ibn_sina.positions import ingest, load_jsonl
from ibn_sina.services import build_services
from ibn_sina.workflows import WorkflowService, WorkflowStateError
from ibn_sina.workflows.roles import ClaudeRoles, OfflineRoles, statement
from ibn_sina.workflows.store import MemoryWorkflowStore, WorkflowNotFound

TRACKS = REPO / "samples" / "tracks" / "msma-ais-2026-03.jsonl"
KESTREL = "Analyse the Kestrel Dawn situation and recommend courses of action"


@pytest.fixture(scope="module")
def svc():
    s = build_services(memory_settings(), pdf=False)
    ingest_samples(s)
    ingest(s.positions, load_jsonl(TRACKS.read_text()))
    yield s
    s.close()


def _service(svc, roles) -> WorkflowService:
    return WorkflowService(MemoryWorkflowStore(), svc.agent, roles, svc.briefings, svc.store)


def test_run_reaches_the_checkpoint_with_cited_findings_and_options(svc):
    run = svc.workflows.start(KESTREL, background=False)
    assert run["status"] == "awaiting_review"
    events = svc.workflows.events(run["id"])
    roles = [e["role"] for e in events]
    for role in ("Planner", "Researcher", "Analyst", "Critic", "Editor"):
        assert role in roles
    assert roles.index("Planner") < roles.index("Researcher") < roles.index("Analyst") < roles.index("Critic")
    assert events[-1]["type"] == "checkpoint" and [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert svc.workflows.events(run["id"], after=len(events) - 1) == events[-1:]
    st = run["state"]
    assert any(e["step"] == "reflect" and e["type"] == "result" and e.get("data") for e in events)
    assert {c["key"] for c in st["coas"]} == {"monitor", "enforce", "escalate"}
    for c in st["coas"]:
        for s in c["rationale"]:
            assert s["citations"] and all(1 <= n <= len(st["sources"]) for n in s["citations"])
    enforce = next(c for c in st["coas"] if c["key"] == "enforce")
    assert any("6-hour dark-vessel threshold" in cv for cv in enforce["caveats"])


def test_review_validation_reject_and_finalize(svc):
    run = svc.workflows.start(KESTREL, background=False)
    rid = run["id"]
    with pytest.raises(WorkflowStateError):
        svc.workflows.review(rid, {"COA-9": "approve"})
    with pytest.raises(WorkflowStateError):
        svc.workflows.review(rid, {"COA-1": "maybe"})
    with pytest.raises(WorkflowStateError):
        svc.workflows.review(rid, {"COA-1": "reject"})  # nothing approved and not a rejection
    done = svc.workflows.review(rid, {"COA-1": "approve", "COA-3": "approve"},
                                edits={"COA-1": {"title": "Monitor first", "actions": ["Task the cutter"]}},
                                note="Patrol before enforcement.", reviewer="Lt Marrow")
    assert done["status"] == "finalized"
    coa1 = done["state"]["coas"][0]
    assert coa1["title"] == "Monitor first" and coa1["original"]["title"] == "Monitor and collect"
    assert coa1["actions"] == ["Task the cutter"] and done["state"]["coas"][1]["decision"] == "reject"
    rec = svc.briefings.get(done["state"]["briefing_id"])
    md = svc.briefings.markdown(rec)
    assert "Monitor first" in md and "Enforce the reporting rules" not in md
    assert "reviewed and approved by Lt Marrow" in md and "Patrol before enforcement." in md
    b = svc.briefings.briefing(rec)
    cites = {n for sec in b.sections for s in sec.statements for n in s.citations}
    assert cites and max(cites) == len(b.sources)
    with pytest.raises(WorkflowStateError):
        svc.workflows.review(rid, {"COA-1": "approve"})  # already finalized
    other = svc.workflows.start(KESTREL, background=False)
    assert svc.workflows.review(other["id"], {}, action="reject")["status"] == "rejected"


def test_critic_blocks_made_up_claims_whoever_writes_them(svc):
    class Sloppy(OfflineRoles):
        def propose(self, question, findings, sources, context):
            coas = super().propose(question, findings, sources, context)
            coas[0]["rationale"] += [statement("The fine is 900,000 credits.", [1]),
                                     statement("The owner has three other dark tankers.", []),
                                     statement("The master was arrested.", [999])]
            coas.append({"id": "COA-9", "key": "model", "title": "Board it", "summary": "Board the tanker.",
                         "actions": ["Board"], "rationale": [statement("Boarding is lawful.", [], "judgement")],
                         "risks": []})
            return coas

    run = _service(svc, Sloppy(svc.entities)).start(KESTREL, background=False)
    st = run["state"]
    blocking = [i["text"] for i in st["issues"] if i["severity"] == "blocking"]
    assert any("900,000" in t for t in blocking)
    assert any("without a source" in t for t in blocking)
    assert any("don't exist" in t for t in blocking)
    assert any("Board it rests on no cited evidence" in t for t in blocking)
    kept = [s["text"] for s in st["coas"][0]["rationale"]]
    assert not any(t.startswith(("The fine is 900", "The owner has", "The master was")) for t in kept)
    assert next(c for c in st["coas"] if c["id"] == "COA-9")["confidence"] == "unsupported"


def test_unknown_subject_marks_every_option_unsupported(svc):
    run = svc.workflows.start("Recommend a course of action on the Orion Star cargo dispute", background=False)
    assert run["state"]["coas"] and all(c["confidence"] == "unsupported" for c in run["state"]["coas"])
    assert not {"enforce", "verify"} & {c["key"] for c in run["state"]["coas"]}


def test_a_failing_role_fails_the_run_visibly(svc):
    class Broken(OfflineRoles):
        def propose(self, *a, **k):
            raise RuntimeError("model unavailable")

    run = _service(svc, Broken(svc.entities)).start(KESTREL, background=False)
    assert run["status"] == "failed" and "model unavailable" in run["state"]["error"]


def test_store_not_found():
    with pytest.raises(WorkflowNotFound):
        MemoryWorkflowStore().get("nope")


# --- Claude roles (mocked) ------------------------------------------------------------------------------------

class _Stream:
    def __init__(self, m):
        self.m = m

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get_final_message(self):
        return self.m


class FakeClient:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def _stream(self, **kw):
        self.calls.append(kw)
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return _Stream(SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text",
                                                                                         text=json.dumps(r))]))


def test_claude_roles_use_structured_output_and_still_face_the_critic(svc):
    client = FakeClient([
        {"questions": ["Who owns the Kestrel Dawn?", "Did the Kestrel Dawn do anything unusual?"]},
        {"questions": []},
        {"statements": [{"text": "Kestrel Dawn is owned by Varrow Shipping Ltd.", "citations": [1], "kind": "fact"}]},
        {"coas": [{"title": "Inspect at next port", "summary": "Inspect the tanker.", "actions": ["Inspect"],
                   "rationale": [{"text": "The tanker went dark for 19 hours.", "citations": [1], "kind": "fact"}],
                   "risks": [{"text": "The owner may contest it.", "citations": [], "kind": "judgement"}]}]},
        {"issues": [{"target": "COA-1", "severity": "warning", "text": "Check the gap length."},
                    {"target": "nowhere", "severity": "note", "text": "ignored"}]},
    ])
    roles = ClaudeRoles(svc.entities, client=client)
    run = _service(svc, roles).start(KESTREL, background=False)
    st = run["state"]
    assert run["status"] == "awaiting_review" and st["plan"] == ["Who owns the Kestrel Dawn?",
                                                                "Did the Kestrel Dawn do anything unusual?"]
    first = client.calls[0]
    assert first["output_config"]["format"]["type"] == "json_schema" and first["fallbacks"] == "default"
    assert first["betas"] == ["server-side-fallback-2026-07-01"]
    texts = [i["text"] for i in st["issues"]]
    assert "Check the gap length." in texts and "ignored" not in texts
    # The model's "19 hours" is not in the source it cites: blocked and removed by the Editor.
    assert any("not in the sources it cites" in t for t in texts)
    assert st["coas"][0]["confidence"] == "unsupported"


def test_claude_planner_failure_falls_back_to_rules(svc):
    roles = ClaudeRoles(svc.entities, client=FakeClient([RuntimeError("overloaded")]))
    subs, ctx = roles.plan(KESTREL)
    assert subs[0].startswith("Who owns") and "overloaded" in ctx["planner_fallback"]


# --- API --------------------------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def client(svc):
    with TestClient(create_app(services=svc)) as c:
        yield c


def test_workflow_endpoints(client):
    r = client.post("/api/workflows", json={"question": KESTREL})
    assert r.status_code == 202
    rid = r.json()["id"]
    with client.stream("GET", f"/api/workflows/{rid}/stream") as s:
        raw = "".join(s.iter_text())
    assert "event: step" in raw and raw.rstrip().endswith('{"status": "awaiting_review"}')
    for _ in range(50):
        run = client.get(f"/api/workflows/{rid}").json()
        if run["status"] != "running":
            break
        time.sleep(0.1)
    assert run["status"] == "awaiting_review"
    assert client.get(f"/api/workflows/{rid}/events", params={"after": 1}).json()[0]["seq"] == 2
    assert any(x["id"] == rid for x in client.get("/api/workflows").json())
    assert client.post(f"/api/workflows/{rid}/review", json={"decisions": {"COA-7": "approve"}}).status_code == 409
    assert client.post(f"/api/workflows/{rid}/review", json={"action": "publish"}).status_code == 422
    ok = client.post(f"/api/workflows/{rid}/review", json={"decisions": {"COA-1": "approve"}, "reviewer": "duty"})
    assert ok.status_code == 200 and ok.json()["status"] == "finalized"
    bid = ok.json()["state"]["briefing_id"]
    assert client.get(f"/api/briefings/{bid}").status_code == 200
    assert client.get("/api/workflows/00000000-0000-0000-0000-000000000000").status_code == 404
    assert client.post("/api/workflows", json={"question": ""}).status_code == 422
