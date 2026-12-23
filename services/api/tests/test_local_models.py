"""Local models through an OpenAI-compatible server (vLLM): answers, the research assistant's tool loop, the
workflow roles and briefings, against a scripted stand-in server that speaks the same wire format."""

from __future__ import annotations

import json
import re

import httpx
import pytest
from conftest import ingest_samples, memory_settings

from ibn_sina.agent import ResearchAgent, build_runner
from ibn_sina.agent.runners import LocalToolRunner
from ibn_sina.llm import build_llm
from ibn_sina.llm.openai_compat import LocalLLM, ModelCallError, OpenAICompatClient
from ibn_sina.security import guards
from ibn_sina.services import build_services
from ibn_sina.workflows import WorkflowService, build_roles
from ibn_sina.workflows.roles import LocalRoles
from ibn_sina.workflows.store import MemoryWorkflowStore


class FakeVLLM:
    """Answers like a model behind vLLM would: tool calls first, then an answer citing what the tools returned;
    JSON that fits the requested schema for the workflow roles."""

    def __init__(self, bad_first_call: bool = False) -> None:
        self.requests: list[dict] = []
        self.bad_first_call = bad_first_call

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/chat/completions")
        body = json.loads(request.content)
        self.requests.append(body)
        msgs = body["messages"]
        if body.get("response_format"):
            return self._json(body["response_format"]["json_schema"]["name"], msgs)
        if body.get("tools"):
            tool_msgs = [m for m in msgs if m["role"] == "tool"]
            question = [m for m in msgs if m["role"] == "user"][-1]["content"]
            if self.bad_first_call and not tool_msgs:
                return self._call("search_documents", {"top_k": 3})  # missing the required query
            if not [m for m in tool_msgs if not m["content"].startswith("INVALID_INPUT")]:
                return self._call("search_documents", {"query": question, "top_k": 3})
            n = re.search(r"\[(\d+)\]", tool_msgs[-1]["content"])
            return self._text(f"According to the documents, this is covered by the reporting policy [{n.group(1)}].")
        n = re.search(r"\[(\d+)\]", msgs[-1]["content"])
        return self._text(f"Vessels must report as the policy sets out [{n.group(1) if n else 1}].")

    def _reply(self, message: dict, reason: str = "stop") -> httpx.Response:
        return httpx.Response(200, json={"model": "llama-3.3-70b", "choices": [{"message": message,
                                                                              "finish_reason": reason}],
                                         "usage": {"prompt_tokens": 100, "completion_tokens": 20}})

    def _text(self, text: str) -> httpx.Response:
        return self._reply({"role": "assistant", "content": text})

    def _call(self, name: str, args: dict) -> httpx.Response:
        return self._reply({"role": "assistant", "content": None, "tool_calls": [
            {"id": f"call_{len(self.requests)}", "type": "function",
             "function": {"name": name, "arguments": json.dumps(args)}}]}, "tool_calls")

    def _json(self, schema: str, msgs: list[dict]) -> httpx.Response:
        payload = json.loads(msgs[-1]["content"])
        first = (payload.get("sources") or [{"n": 1}])[0]["n"]
        out = {
            "plan": {"questions": ["Who owns the Kestrel Dawn?", "Did the Kestrel Dawn go dark?"]},
            "assess": {"statements": [{"text": "The Kestrel Dawn is a crude oil tanker.", "citations": [first],
                                       "kind": "fact"}]},
            "propose": {"coas": [{"title": "Monitor the tanker", "summary": "Keep watching its tracks.",
                                  "actions": ["Watch AIS"], "rationale": [
                                      {"text": "The Kestrel Dawn is a crude oil tanker.", "citations": [first],
                                       "kind": "fact"}], "risks": []}]},
            "critique": {"issues": []},
        }[schema]
        return self._text(json.dumps(out))


def client_for(fake: FakeVLLM) -> OpenAICompatClient:
    return OpenAICompatClient("http://vllm:8001/v1", "llama-3.3-70b",
                              http=httpx.Client(base_url="http://vllm:8001/v1", transport=httpx.MockTransport(
                                  fake.handler)))


@pytest.fixture(scope="module")
def svc():
    s = build_services(memory_settings(), pdf=False)
    ingest_samples(s)
    yield s
    s.close()


def test_settings_pick_the_local_model_everywhere():
    st = memory_settings(llm_provider="vllm", vllm_url="http://vllm:8001/v1")
    assert isinstance(build_llm(st), LocalLLM) and build_llm(st).name.startswith("vllm:")
    assert isinstance(build_runner(st, None), LocalToolRunner)
    assert isinstance(build_roles(st, None), LocalRoles)
    ollama = memory_settings(llm_provider="ollama", agent_runner="local")
    assert build_runner(ollama, None).client._http.base_url.path.endswith("/v1/")  # Ollama's OpenAI endpoint
    # Air-gap mode accepts a private model server and refuses a public one.
    assert guards.check_settings(st) == []
    assert guards.check_settings(memory_settings(llm_provider="vllm", vllm_url="https://api.example.com/v1"))


def test_answers_cite_passages(svc):
    fake = FakeVLLM()
    a = svc.pipeline.__class__(svc.store, svc.retriever, LocalLLM(client_for(fake))).ask(
        "How often must vessels report?", persist=False)
    assert a.citations and a.grounded and a.model_id == "vllm:llama-3.3-70b"
    assert fake.requests[0]["temperature"] == 0 and fake.requests[0]["messages"][0]["role"] == "system"


def test_research_assistant_tool_loop_validates_input(svc):
    fake = FakeVLLM(bad_first_call=True)
    agent = ResearchAgent(svc.store, svc.retriever, svc.entities, svc.positions,
                          LocalToolRunner(client_for(fake), max_steps=4))
    r = agent.run("What does the vessel reporting policy require?", persist=False)
    assert r.cited and r.verification["verified"], r.verification
    tool_msgs = [m for m in fake.requests[-1]["messages"] if m["role"] == "tool"]
    assert tool_msgs[0]["content"].startswith("INVALID_INPUT") and "query" in tool_msgs[0]["content"]
    ran = [s for s in r.steps if s.get("type") == "tool_call" or "name" in s]
    assert [s["name"] for s in ran] == ["search_documents"], r.steps  # the invalid call never ran
    assert fake.requests[0]["tools"][0]["type"] == "function" and fake.requests[0]["tool_choice"] == "auto"


def test_workflow_roles_use_guided_json(svc):
    fake = FakeVLLM()
    wf = WorkflowService(MemoryWorkflowStore(), svc.agent, LocalRoles(svc.entities, client_for(fake)),
                         svc.briefings, svc.store)
    run = wf.start("Analyse the Kestrel Dawn situation and recommend courses of action", background=False)
    assert run["status"] == "awaiting_review"
    assert run["state"]["plan"] == ["Who owns the Kestrel Dawn?", "Did the Kestrel Dawn go dark?"]
    assert run["state"]["coas"][0]["title"] == "Monitor the tanker"
    rf = [r["response_format"] for r in fake.requests if r.get("response_format")]
    assert rf and rf[0]["type"] == "json_schema" and rf[0]["json_schema"]["strict"] is True


def test_briefings_write_with_the_local_model(svc):
    from ibn_sina.briefing.writers import ChatWriter, writer_for

    llm = LocalLLM(client_for(FakeVLLM()))
    assert isinstance(writer_for(llm), ChatWriter)


def test_server_errors_are_reported_not_raised(svc):
    def down(request):
        return httpx.Response(503, text="model loading")

    c = OpenAICompatClient("http://vllm/v1", "m", http=httpx.Client(base_url="http://vllm/v1",
                                                                     transport=httpx.MockTransport(down)))
    with pytest.raises(ModelCallError, match="503"):
        c.chat([{"role": "user", "content": "hi"}])
    agent = ResearchAgent(svc.store, svc.retriever, svc.entities, svc.positions, LocalToolRunner(c))
    r = agent.run("What does the policy say?", persist=False)
    assert "local model could not answer" in r.text
