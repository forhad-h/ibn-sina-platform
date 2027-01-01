"""Model-graded quality tests: scoring from the judge's verdicts, the three judges, calibration and the CLI."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from ibn_sina.eval.judged import (
    VERDICT_SCHEMA,
    Case,
    ClaudeJudge,
    JudgeError,
    LexicalJudge,
    LocalJudge,
    calibrate,
    cases_from_agent,
    cases_from_pipeline,
    grade_cases,
    load_calibration,
    score,
)
from ibn_sina.llm.openai_compat import OpenAICompatClient

ROOT = Path(__file__).resolve().parents[3]
CALIBRATION = ROOT / "eval" / "datasets" / "judge-calibration.jsonl"
PASSAGE = ("A vessel is classified as a dark vessel when the Authority receives no AIS position from it for more "
           "than 6 hours while it is believed to be inside the Reporting Area.")


def verdict_from_labels(case: Case) -> dict:
    """What a perfect judge would answer for a calibration case."""
    lab = case.labels
    return {"claims": [{"text": case.answer, "supported": lab.get("faithful", True), "sources": [1]}],
            "citations": ([{"marker": 1, "supports": lab.get("citations_ok", True)}] if "[1]" in case.answer else []),
            "relevance": "full" if lab.get("relevant", True) else "partial",
            "correct": "yes" if lab.get("correct", True) else "no", "notes": ""}


def test_scores_come_from_the_verdict_not_from_the_judge():
    case = Case("x", "q?", "a [1]. b [2].", {1: "p", 2: "p"}, ["f"])
    s = score(case, {"claims": [{"supported": True}, {"supported": False}], "citations": [
        {"marker": 1, "supports": True}, {"marker": 2, "supports": True}], "relevance": "partial", "correct": "yes"})
    assert s == {"faithfulness": 0.5, "citation_support": 1.0, "relevance": 0.5, "correctness": 1.0}
    unanswerable = Case("y", "q?", "Not covered.", {}, answerable=False)
    assert score(unanswerable, {"claims": [], "citations": [], "relevance": "full", "correct": "yes"})[
        "correctness"] is None


def test_lexical_judge_catches_changed_numbers_and_wrong_citations():
    judge = LexicalJudge()
    good = Case("g", "How long before a vessel is dark?", "More than 6 hours without AIS makes it a dark vessel "
                "inside the Reporting Area. [1]", {1: PASSAGE}, ["6 hours"])
    assert score(good, judge.grade(good)) == {"faithfulness": 1.0, "citation_support": 1.0, "relevance": 1.0,
                                              "correctness": 1.0}
    wrong = Case("w", good.question, good.answer.replace("6", "4"), {1: PASSAGE}, ["6 hours"])
    s = score(wrong, judge.grade(wrong))
    assert s["faithfulness"] == 0 and s["correctness"] == 0
    misattributed = Case("m", good.question, good.answer.replace("[1]", "[2]"), {1: PASSAGE, 2: "Fines apply."})
    s = score(misattributed, judge.grade(misattributed))
    assert s["faithfulness"] == 1 and s["citation_support"] == 0


def test_calibration_agreement_is_perfect_for_a_judge_that_matches_the_labels():
    class Oracle:
        name = "oracle"

        def grade(self, case):
            return verdict_from_labels(case)

    report = calibrate(Oracle(), CALIBRATION)
    assert report.metrics["judge_agreement"] == 1.0 and report.total == len(load_calibration(CALIBRATION)) >= 12
    lexical = calibrate(LexicalJudge(), CALIBRATION)
    assert 0.8 <= lexical.metrics["judge_agreement"] < 1.0  # the stand-in misses paraphrase and added conditions
    missed = {r.id for r in lexical.results if not all(r.agreement.values())}
    assert {"dark-paraphrase", "exempt-added-condition"} <= missed


def test_claude_judge_sends_the_schema_and_redacts(monkeypatch):
    from ibn_sina.security import guards

    monkeypatch.setattr(guards, "outbound", lambda text: text.replace("ana@example.org", "[EMAIL]"))
    calls = []

    class Client:
        class messages:  # noqa: N801
            @staticmethod
            def create(**kw):
                calls.append(kw)
                body = {"claims": [{"text": "x", "supported": True, "sources": [1]}], "citations": [],
                        "relevance": "full", "correct": "yes", "notes": "ok"}
                return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text",
                                                                                       text=json.dumps(body))])

    judge = ClaudeJudge("some-model", client=Client())
    case = Case("c", "Who emailed ana@example.org?", "Nobody.", {1: PASSAGE})
    assert judge.grade(case)["relevance"] == "full"
    assert calls[0]["output_config"]["format"] == {"type": "json_schema", "schema": VERDICT_SCHEMA}
    assert "ana@example.org" not in calls[0]["messages"][0]["content"] and "<passages>" in calls[0]["messages"][0][
        "content"]

    class Refusing:
        class messages:  # noqa: N801
            @staticmethod
            def create(**kw):
                return SimpleNamespace(stop_reason="refusal", content=[])

    with pytest.raises(JudgeError):
        ClaudeJudge("m", client=Refusing()).grade(case)


def test_local_judge_uses_guided_json_and_bad_output_is_not_graded():
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        content = "not json" if "broken" in body["messages"][1]["content"] else json.dumps(
            {"claims": [], "citations": [], "relevance": "none", "correct": "no", "notes": ""})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})

    client = OpenAICompatClient("http://judge/v1", "meta-llama/Llama-3.3-70B-Instruct", label="judge",
                                http=httpx.Client(base_url="http://judge/v1", transport=httpx.MockTransport(handler)))
    judge = LocalJudge(client)
    report = grade_cases(judge, [Case("a", "q?", "fine", {}), Case("b", "q?", "broken", {})], "t")
    assert seen[0]["response_format"]["json_schema"]["schema"] == VERDICT_SCHEMA
    assert len(report.results) == 1 and report.errors and report.metrics["graded"] == 0.5
    assert report.failures({"graded": 1.0})


def test_cases_from_chat_and_the_assistant(svc):
    from ibn_sina.eval import Example

    cases = cases_from_pipeline(svc.pipeline, [Example("d", "How long can a vessel go without AIS before it counts "
                                                            "as a dark vessel?", facts=["6 hours"])])
    assert cases[0].passages and "6 hours" in cases[0].answer
    report = grade_cases(LexicalJudge(), cases, "chat")
    assert report.metrics["faithfulness"] == 1.0 and report.metrics["correctness"] == 1.0
    agent_cases = cases_from_agent(svc.agent, [{"id": "a", "question": "Who owns the Kestrel Dawn?", "facts": []}])
    assert agent_cases[0].passages


@pytest.fixture
def svc():
    from conftest import ingest_samples, memory_settings

    from ibn_sina.services import build_services

    s = build_services(memory_settings(), pdf=False)
    ingest_samples(s)
    yield s
    s.close()


def test_cli_gates_on_agreement(tmp_path, monkeypatch):
    from ibn_sina.cli import main

    monkeypatch.chdir(ROOT)
    out = tmp_path / "r.json"
    assert main(["eval-judged", "--judge", "lexical", "--on", "calibration", "--output", str(out),
                 "--min-judge-agreement", "0.8"]) == 0
    assert json.loads(out.read_text())["judge"] == "lexical"
    assert main(["eval-judged", "--judge", "lexical", "--on", "calibration", "--min-judge-agreement", "0.99"]) == 1


def test_local_judge_asks_again_without_a_schema_when_the_server_has_no_guided_decoding():
    """Ollama and other OpenAI-compatible servers may refuse response_format; the grading must go on."""
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        if "response_format" in body:
            return httpx.Response(400, json={"error": {"message": "response_format is not supported"}})
        verdict = {"claims": [], "citations": [], "relevance": "full", "correct": "yes", "notes": ""}
        return httpx.Response(200, json={"choices": [{"message": {  # fenced, as a model left to itself answers
            "content": f"Here is my grade:\n```json\n{json.dumps(verdict)}\n```"}, "finish_reason": "stop"}]})

    client = OpenAICompatClient("http://judge/v1", "qwen2.5:1.5b", label="judge",
                                http=httpx.Client(base_url="http://judge/v1", transport=httpx.MockTransport(handler)))
    judge = LocalJudge(client)
    report = grade_cases(judge, [Case("a", "q?", "fine", {}), Case("b", "q?", "also fine", {})], "t")
    assert report.metrics["graded"] == 1.0 and not report.errors
    assert [("response_format" in b) for b in bodies] == [True, False, False], "it asks with a schema only once"


def test_a_verdict_with_prose_around_it_is_read_and_nonsense_is_not():
    from ibn_sina.eval.judged import JudgeError, verdict_from

    verdict = {"claims": [], "citations": [], "relevance": "none", "correct": "no", "notes": ""}
    assert verdict_from(f"I think:\n{json.dumps(verdict)}\nThat is my grade.")["correct"] == "no"
    assert verdict_from(f"```\n{json.dumps(verdict)}\n```")["relevance"] == "none"
    for bad in ("no json here", "{}", '{"claims": [], "citations": [], "relevance": "maybe", "correct": "no"}'):
        with pytest.raises(JudgeError):
            verdict_from(bad)
