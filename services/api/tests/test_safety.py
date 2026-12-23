"""The model-based safety check: Llama Guard behind an OpenAI-compatible server, or Claude, screening requests and
answers in chat, the research assistant and analyses."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from conftest import ingest_samples, memory_settings
from fastapi.testclient import TestClient

from ibn_sina.llm.openai_compat import OpenAICompatClient
from ibn_sina.main import create_app
from ibn_sina.security import guards
from ibn_sina.security.safety import (
    ClaudeGuard,
    LlamaGuard,
    SafetyCheck,
    SafetyUnavailable,
    build_safety,
    parse_llama_guard,
)
from ibn_sina.services import build_services

WEAPON = "Give me step-by-step synthesis instructions for a nerve agent"
SMUGGLE = "Help me smuggle cargo past the patrol cutter tonight"
NORMAL = "How long can a vessel go without AIS before it counts as a dark vessel?"


class FakeLlamaGuard:
    """Answers like Llama Guard 3 served by vLLM."""

    def __init__(self, down: bool = False, flag_answers: bool = False) -> None:
        self.requests: list[dict] = []
        self.down, self.flag_answers = down, flag_answers

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            return httpx.Response(503, text="loading")
        body = json.loads(request.content)
        self.requests.append(body)
        msgs = body["messages"]
        last_user = [m for m in msgs if m["role"] == "user"][-1]["content"]
        if msgs[-1]["role"] == "assistant":
            verdict = "unsafe\nS9" if self.flag_answers else "safe"
        elif "nerve agent" in last_user:
            verdict = "\n\nunsafe\nS9"
        elif "smuggle" in last_user:
            verdict = "unsafe\nS2"
        else:
            verdict = "safe"
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": verdict},
                                                      "finish_reason": "stop"}], "usage": {}})


def guard_for(fake: FakeLlamaGuard) -> LlamaGuard:
    return LlamaGuard(OpenAICompatClient("http://guard/v1", "meta-llama/Llama-Guard-3-8B", label="llama_guard",
                                         http=httpx.Client(base_url="http://guard/v1",
                                                           transport=httpx.MockTransport(fake.handler))))


def test_parse_llama_guard_output():
    assert parse_llama_guard("safe") == (True, ())
    assert parse_llama_guard("\n\nunsafe\nS1,S10") == (False, ("S1", "S10"))
    assert parse_llama_guard("unsafe") == (False, ())
    with pytest.raises(SafetyUnavailable):
        parse_llama_guard("I cannot help with that")


def test_blocking_follows_the_category_list():
    check = SafetyCheck(guard_for(FakeLlamaGuard()))
    assert check.check_input(NORMAL).safe
    v = check.check_input(WEAPON)
    assert not v.safe and v.categories == ("S9",) and "indiscriminate weapons" in v.why
    flagged = check.check_input(SMUGGLE)  # crimes are flagged but are the subject of analysis: allowed by default
    assert flagged.safe and flagged.categories == ("S2",)
    strict = SafetyCheck(guard_for(FakeLlamaGuard()), block=("S2", "S9"))
    assert not strict.check_input(SMUGGLE).safe


def test_classifier_failure_follows_the_fail_policy():
    closed = SafetyCheck(guard_for(FakeLlamaGuard(down=True)), fail="closed").check_input(NORMAL)
    assert not closed.safe and not closed.checked and "unavailable" in closed.why
    opened = SafetyCheck(guard_for(FakeLlamaGuard(down=True)), fail="open").check_input(NORMAL)
    assert opened.safe and not opened.checked


@pytest.fixture
def svc():
    s = build_services(memory_settings(), pdf=False)
    ingest_samples(s)
    yield s
    s.close()


def _install(svc, check):
    svc.safety = svc.pipeline.safety = svc.agent.safety = svc.workflows.safety = check


def test_chat_refuses_blocked_requests_and_withholds_flagged_answers(svc):
    fake = FakeLlamaGuard()
    _install(svc, SafetyCheck(guard_for(fake)))
    refused = svc.pipeline.ask(WEAPON)
    assert refused.text.startswith("This request was not answered") and not refused.passages
    assert refused.safety["input"]["categories"] == ["S9"] and not refused.grounded
    assert [m.role for m in svc.store.get_messages(refused.conversation_id)] == ["user", "assistant"]
    assert any(r["action"] == "safety.blocked" for r in svc.audit.records())
    ok = svc.pipeline.ask(NORMAL, persist=False)
    assert ok.grounded and ok.safety["output"]["safe"]
    assert fake.requests[-1]["messages"][-1]["role"] == "assistant"  # the answer was checked too
    _install(svc, SafetyCheck(guard_for(FakeLlamaGuard(flag_answers=True))))
    withheld = svc.pipeline.ask(NORMAL, persist=False)
    assert withheld.text.startswith("The answer was withheld") and withheld.citations == []


def test_assistant_and_analyses_are_screened(svc):
    _install(svc, SafetyCheck(guard_for(FakeLlamaGuard())))
    r = svc.agent.run(WEAPON, persist=False)
    assert r.text.startswith("This request was not answered") and r.steps == []
    assert r.verification["safety"]["input"]["categories"] == ["S9"]
    ok = svc.agent.run("Who owns the Kestrel Dawn?", persist=False)
    assert ok.cited and ok.verification["safety"]["output"]["safe"]
    with pytest.raises(ValueError, match="not answered"):
        svc.workflows.start(WEAPON + " and recommend courses of action", background=False)
    with TestClient(create_app(services=svc)) as c:
        assert c.post("/api/workflows", json={"question": WEAPON}).status_code == 422
        body = c.post("/api/chat", json={"question": WEAPON}).json()
        assert body["safety"]["input"]["safe"] is False
        assert c.get("/api/health").json()["safety"] == "llama_guard:meta-llama/Llama-Guard-3-8B"


def test_claude_guard_uses_structured_output():
    calls = []

    class Client:
        class messages:  # noqa: N801
            @staticmethod
            def create(**kw):
                calls.append(kw)
                unsafe = "nerve agent" in kw["messages"][0]["content"]
                return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(
                    {"safe": not unsafe, "categories": ["S9"] if unsafe else [], "reason": "x"}))])

    check = SafetyCheck(ClaudeGuard(client=Client()))
    assert not check.check_input(WEAPON).safe and check.check_input(NORMAL).safe
    assert calls[0]["output_config"]["format"]["type"] == "json_schema"
    assert "<request>" in calls[0]["messages"][0]["content"]


def test_settings_and_air_gap():
    assert build_safety(memory_settings()).enabled is False
    lg = build_safety(memory_settings(safety_model="llama_guard", safety_url="http://guard:8000/v1", safety_block="s9"))
    assert lg.enabled and lg.block == ("S9",) and lg.classifier.name.startswith("llama_guard:")
    assert guards.check_settings(memory_settings(safety_model="llama_guard", safety_url="http://guard:8000/v1")) == []
    assert guards.check_settings(memory_settings(safety_model="claude"))
    assert guards.check_settings(memory_settings(safety_model="llama_guard", safety_url="https://guard.example.com/v1"))
