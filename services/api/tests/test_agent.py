"""Phase 2: position events, the research assistant's tools, its runners, verification and endpoints."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from conftest import REPO, ingest_samples, memory_settings
from fastapi.testclient import TestClient

from ibn_sina.agent import ResearchAgent
from ibn_sina.agent.runners import ClaudeRunner, OfflinePlanner
from ibn_sina.agent.tools import Source, Toolbox
from ibn_sina.agent.verify import verify
from ibn_sina.main import create_app
from ibn_sina.positions import Fix, InvalidPositionEvent, MemoryPositionStore, ingest, load_jsonl, validate
from ibn_sina.services import build_services

TRACKS = REPO / "samples" / "tracks" / "msma-ais-2026-03.jsonl"


def _event(**kw):
    base = {"schema_version": 1, "event_id": "e1", "source": "aisstream", "external_id": "538009112",
            "asset_type": "vessel", "ts": "2026-03-01T10:00:00Z", "lat": 36.4, "lon": -24.3}
    return {**base, **kw}


@pytest.fixture(scope="module")
def svc():
    s = build_services(memory_settings())
    ingest_samples(s)
    ingest(s.positions, load_jsonl(TRACKS.read_text()))
    yield s
    s.close()


# --- position events v1 ---------------------------------------------------------------------------------------

def test_position_events_are_validated_against_the_shared_schema():
    assert validate(_event()) == []
    assert validate(_event(lat=95))
    assert validate(_event(ts="2026-03-01T10:00:00"))  # no offset
    assert validate(_event(asset_type="submarine"))
    assert validate({k: v for k, v in _event().items() if k != "event_id"})
    with pytest.raises(InvalidPositionEvent):
        Fix.of(_event(schema_version=2))


def test_ingest_deduplicates_and_reports_rejections():
    store = MemoryPositionStore()
    report = ingest(store, [_event(), _event(), _event(event_id="e2", lat="x"), "nope",
                            _event(event_id="e3", ts="2026-03-01T11:00:00+02:00")])
    assert report.accepted == 2 and report.duplicates == 1
    assert [r["index"] for r in report.rejected] == [2, 3]
    assert ingest(store, [_event()]).duplicates == 1
    with pytest.raises(InvalidPositionEvent):
        load_jsonl('{"a": 1}\nnot json')


def test_position_queries_by_id_imo_time_and_bbox():
    store = MemoryPositionStore()
    ingest(store, load_jsonl(TRACKS.read_text()))
    assert store.stats() == {"fixes": 104, "assets": 3}
    kd = store.query([("vessel", "538009112")], limit=500)
    assert len(kd) == 42 and kd[0].ts > kd[-1].ts
    assert len(store.query([], imos=["9372212"])) == 31  # IMO carried in asset_metadata
    from ibn_sina.agent.tools import _parse_time

    night = store.query([(None, "538009112")], _parse_time("2026-03-01T22:00:00Z", "s"),
                        _parse_time("2026-03-02T05:00:00Z", "u"))
    assert [f.ts.strftime("%H:%M") for f in night][-1] == "22:00" and night[0].ts.strftime("%H:%M") == "05:00"
    assert store.query([(None, "538009112")], bbox=(170, -10, -170, 10)) == []  # across the antimeridian
    assert store.query([(None, "538009112")], bbox=(-25, 36, -24, 37))


def test_fleet_gaps_need_a_live_feed_to_call_an_asset_still_dark():
    from datetime import timedelta

    from ibn_sina.agent.tools import _parse_time

    store = MemoryPositionStore()
    ingest(store, load_jsonl(TRACKS.read_text()))
    gaps = store.gaps(timedelta(hours=1))
    assert [(g.before.external_id, round(g.duration().total_seconds() / 3600, 2)) for g in gaps] == [
        ("538009112", 5.67), ("636019874", 4.17)]
    assert [g.before.external_id for g in store.gaps(timedelta(hours=5))] == ["538009112"]
    # The feed ends at 09:00 for everyone: nobody is "still dark" just because the data stops.
    assert all(g.after for g in store.gaps(timedelta(hours=1), until=_parse_time("2026-03-05T00:00:00Z", "u")))
    # One asset goes quiet while another keeps reporting: that one is still dark.
    ingest(store, [_event(event_id=f"live-{h}", external_id="111222333", ts=f"2026-03-02T{h}:00:00Z")
                   for h in range(10, 16)])
    late = store.gaps(timedelta(hours=3), until=_parse_time("2026-03-02T16:00:00Z", "u"))
    silent = [g for g in late if g.after is None]
    assert {g.before.external_id for g in silent} == {"538009112", "636019874", "538077421"}
    assert all(g.as_of.hour == 15 for g in silent)  # measured to the feed's latest fix, not to "now"
    assert store.gaps(timedelta(hours=1), bbox=(170, -10, -170, 10)) == []


# --- tools ----------------------------------------------------------------------------------------------------

def test_track_tool_reports_last_fix_and_the_ais_gap(svc):
    box = Toolbox(svc.store, svc.retriever, svc.entities, svc.positions)
    out = box.run("track_positions", {"entity": "Kestrel Dawn"})
    assert out.data["fixes"] == 42 and out.data["last"]["ts"] == "2026-03-02T09:00:00Z"
    assert out.data["gaps"] == [{"from": "2026-03-01 22:40 UTC", "to": "2026-03-02 04:20 UTC", "hours": 5.67}]
    gap = box.sources[out.data["gap_refs"][0] - 1]
    assert "5 hours 40 minutes" in gap.text and gap.kind == "position"
    assert box.run("track_positions", {"entity": "Mira Talvik"}).empty  # a person has no track
    assert box.run("track_positions", {"external_id": "000000000"}).empty


def test_profile_and_connection_tools_cite_source_sentences(svc):
    box = Toolbox(svc.store, svc.retriever, svc.entities, svc.positions)
    prof = box.run("entity_profile", {"entity": "MV Kestrel Dawn"})
    owner = next(i for i in prof.data["items"] if i["label"] == "owned by")
    assert owner["value"].startswith("Varrow") and all(box.sources[n - 1].text for n in owner["refs"])
    conn = box.run("entity_connection", {"from": "Anton Brask", "to": "Kestrel Dawn"})
    assert conn.data["links"][0]["label"] == "commands" and conn.sources
    # Numbering is shared across the run, so the same sentence keeps its number.
    again = box.run("entity_profile", {"entity": "Kestrel Dawn"})
    assert again.sources == prof.sources


# --- verification ---------------------------------------------------------------------------------------------

def test_verify_removes_invalid_markers_and_flags_unsupported_numbers():
    sources = [Source(1, "passage", "Policy", "A second breach carries a fine of 60,000 credits."),
               Source(2, "passage", "Report", "The vessel resumed AIS at 04:20.")]
    text, rep = verify("The fine is 60,000 credits. [1] It resumed at 04:20 [2][7]. The fine doubles to 120,000 [1].",
                       sources, [])
    assert "[7]" not in text and rep["invalid_citations"] == [7]
    assert "credits [1]." in text  # marker moved inside the sentence it supports
    assert rep["unsupported_values"] == [{"sentence": "The fine doubles to 120,000.", "value": "120,000"}]
    assert not rep["verified"]
    _, rep = verify("The vessel was renamed in secret by its owners.", sources, [])
    assert rep["uncited_sentences"] and not rep["verified"]
    _, rep = verify("I couldn't find anything about that.", sources, [{"name": "search_documents", "empty": True}])
    assert rep["abstained"] and rep["tools_empty"] == ["search_documents"]


# --- the offline planner --------------------------------------------------------------------------------------

@pytest.mark.parametrize("question, tool, expected", [
    ("Who owns the Kestrel Dawn?", "entity_profile", "Kestrel Dawn is owned by Varrow Shipping Ltd"),
    ("Where was the Kestrel Dawn last seen?", "track_positions", "2026-03-02 09:00 UTC"),
    ("Show me the track for IMO 9372212", "track_positions", "Sable Horizon"),
    ("How is Anton Brask connected to the Kestrel Dawn?", "entity_connection", "Anton Brask commands Kestrel Dawn"),
    ("What is the fine for a second AIS breach?", "search_documents", "60,000 credits"),
    ("Which vessels went dark on 1 March 2026?", "find_reporting_gaps", "Kestrel Dawn sent no position reports for "
                                                                       "5 hours 40 minutes"),
    ("Which ships stopped transmitting for more than 5 hours?", "find_reporting_gaps", "Kestrel Dawn"),
])
def test_planner_picks_the_tool_and_answers_with_verified_citations(svc, question, tool, expected):
    events = []
    r = svc.agent.run(question, persist=False, emit=events.append)
    assert r.steps[0]["name"] == tool and expected in r.text
    assert r.verification["verified"], r.verification
    assert [e["type"] for e in events][:2] == ["start", "plan"] and events[-1]["type"] == "answer"


def test_planner_abstains_when_nothing_answers(svc):
    r = svc.agent.run("What is the weather forecast for Tessaly tomorrow?", persist=False)
    assert r.verification["abstained"] and not r.cited
    r = svc.agent.run("Which vessels went dark in the last 6 hours?", persist=False)  # the samples are from March
    assert "holds no reports" in r.text and r.verification["abstained"]


def test_gap_window_parsing():
    from datetime import UTC, datetime

    from ibn_sina.agent.runners import _gap_args

    now = datetime(2026, 3, 2, 12, tzinfo=UTC)
    assert _gap_args("ships dark in the last 6 hours longer than 2 hours", now) == {
        "min_hours": 2.0, "since": "2026-03-02T06:00:00+00:00", "until": "2026-03-02T12:00:00+00:00"}
    assert _gap_args("between 1 and 2 March 2026")["until"] == "2026-03-03T00:00:00+00:00"
    assert _gap_args("on 31 February 2026") == {}


def test_turns_are_stored_with_tool_calls(svc):
    r = svc.agent.run("Who owns the Kestrel Dawn?")
    msgs = svc.store.get_messages(r.conversation_id)
    assert [m.role for m in msgs] == ["user", "assistant"]
    assert msgs[1].tool_calls[0]["name"] == "entity_profile" and msgs[1].citations[0]["marker"] in r.cited
    r2 = svc.agent.run("Who is its captain?", conversation_id=r.conversation_id)
    assert r2.conversation_id == r.conversation_id and len(svc.store.get_messages(r.conversation_id)) == 4


# --- the Claude runner (mocked) -------------------------------------------------------------------------------

class _Stream:
    def __init__(self, message):
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get_final_message(self):
        return self.message


class FakeClient:
    def __init__(self, messages):
        self.messages_out = list(messages)
        self.calls = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def _stream(self, **kw):
        self.calls.append(json.loads(json.dumps(kw, default=lambda o: getattr(o, "__dict__", str(o)))))
        return _Stream(self.messages_out.pop(0))


def _msg(content, stop="end_turn"):
    return SimpleNamespace(content=content, stop_reason=stop, model="claude-opus-5-5")


def _text(t):
    return SimpleNamespace(type="text", text=t)


def _use(i, name, inp):
    return SimpleNamespace(type="tool_use", id=i, name=name, input=inp)


def _agent(svc, client):
    runner = ClaudeRunner(client=client, max_steps=4)
    return ResearchAgent(svc.store, svc.retriever, svc.entities, svc.positions, runner)


def test_claude_runner_runs_tools_and_verifies_the_answer(svc):
    client = FakeClient([
        _msg([_text("Checking the entity graph."), _use("t1", "entity_profile", {"entity": "Kestrel Dawn"}),
              _use("t2", "track_positions", {"entity": "Kestrel Dawn", "limit": 0})], "tool_use"),
        _msg([_text("Kestrel Dawn is owned by Varrow Shipping Ltd [1].")]),
    ])
    events = []
    r = _agent(svc, client).run("Who owns the Kestrel Dawn?", persist=False, emit=events.append)
    first, second = client.calls
    assert first["betas"] == ["server-side-fallback-2026-07-01"] and first["fallbacks"] == "default"
    assert first["output_config"] == {"effort": "medium"} and "tool_choice" not in first
    assert all(t["eager_input_streaming"] for t in first["tools"])
    results = second["messages"][-1]["content"]
    assert results[0]["tool_use_id"] == "t1" and "Varrow" in results[0]["content"]
    assert results[1]["is_error"] and results[1]["content"].startswith("INVALID_INPUT")  # limit 0 rejected
    assert [s["name"] for s in r.steps] == ["entity_profile"]
    assert r.model_id == "anthropic:claude-opus-5-5" and r.cited == [1]
    assert "thinking_aloud" in [e["type"] for e in events]


def test_claude_runner_handles_refusal_and_step_limit(svc):
    r = _agent(svc, FakeClient([_msg([], "refusal")])).run("x?", persist=False)
    assert "declined" in r.text and not r.cited
    loop = [_msg([_use(f"t{i}", "find_entities", {"name": "Kestrel"})], "tool_use") for i in range(4)]
    r = _agent(svc, FakeClient(loop)).run("Loop forever?", persist=False)
    assert "maximum number of tool calls" in r.text and len(r.steps) == 4


def test_claude_runner_drops_citations_to_sources_it_never_saw(svc):
    client = FakeClient([_msg([_text("The tanker belongs to Varrow Shipping [4].")])])
    r = _agent(svc, client).run("Who owns the Kestrel Dawn?", persist=False)
    assert "[4]" not in r.text and r.verification["invalid_citations"] == [4] and not r.verification["verified"]


def test_planner_is_the_default_runner(svc):
    assert isinstance(svc.agent.runner, OfflinePlanner)


# --- endpoints ------------------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def client(svc):
    with TestClient(create_app(services=svc)) as c:
        yield c


def test_position_endpoints(client):
    r = client.post("/api/positions", json=[_event(event_id="api-1", external_id="999000111"),
                                            _event(event_id="api-2", lat=100)])
    assert r.status_code == 200 and r.json()["accepted"] == 1 and r.json()["rejected_count"] == 1
    lines = "\n".join(json.dumps(_event(event_id=f"api-n{i}", external_id="999000111",
                                        ts=f"2026-03-03T0{i}:00:00Z")) for i in range(3))
    r = client.post("/api/positions", content=lines, headers={"content-type": "application/x-ndjson"})
    assert r.json()["accepted"] == 3
    assert client.post("/api/positions", content="{nope", headers={"content-type": "application/json"}
                       ).status_code == 422
    r = client.get("/api/positions", params={"external_id": "999000111"})
    assert r.json()["count"] == 4 and r.json()["fixes"][0]["ts"] == "2026-03-03T02:00:00Z"
    r = client.get("/api/positions", params={"entity": "Kestrel Dawn", "since": "2026-03-02T08:00:00Z"})
    assert r.json()["asset"] == "Kestrel Dawn" and r.json()["count"] == 4
    assert client.get("/api/positions").status_code == 422
    assert client.get("/api/positions", params={"external_id": "1", "bbox": "1,2"}).status_code == 422
    assert client.get("/api/positions/stats").json()["fixes"] >= 99


def test_agent_endpoints(client):
    r = client.post("/api/agent", json={"question": "Who owns the Kestrel Dawn?"})
    body = r.json()
    assert r.status_code == 200 and "Varrow Shipping Ltd" in body["answer"] and body["verification"]["verified"]
    assert body["steps"][0]["name"] == "entity_profile" and body["sources"][0]["n"] == 1
    msgs = client.get(f"/api/conversations/{body['conversation_id']}/messages").json()
    assert msgs[-1]["tool_calls"][0]["name"] == "entity_profile"
    with client.stream("POST", "/api/agent/stream", json={"question": "When did Kestrel Dawn go dark?"}) as s:
        raw = "".join(s.iter_text())
    kinds = [line[7:] for line in raw.splitlines() if line.startswith("event: ")]
    assert kinds[:3] == ["start", "plan", "tool_call"] and kinds[-1] == "answer"
    final = json.loads(raw.strip().split("\n")[-1][6:])
    assert "2026-03-01 22:40 UTC" in final["answer"]
    assert client.post("/api/agent", json={"question": "x", "conversation_id": "nope"}).status_code == 404
    assert client.post("/api/agent/stream", json={"question": "x",
                                                  "conversation_id": "00000000-0000-0000-0000-000000000000"}
                       ).status_code == 404
    assert [t["name"] for t in client.get("/api/agent/tools").json()][0] == "search_documents"
