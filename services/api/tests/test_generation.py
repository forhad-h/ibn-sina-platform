from types import SimpleNamespace as NS

import httpx

from ibn_sina.llm.anthropic_llm import AnthropicLLM, to_generation
from ibn_sina.llm.extractive import NOT_FOUND, ExtractiveLLM
from ibn_sina.llm.ollama import OllamaLLM
from ibn_sina.models import ChatTurn, Chunk, ScoredChunk
from ibn_sina.rag.citations import resolve


def _passages(*texts: str) -> list[ScoredChunk]:
    return [ScoredChunk(Chunk(f"c{i}", f"d{i}", i, t, 10, {"page": i + 1}), f"Doc {i}", 1.0 / (i + 1))
            for i, t in enumerate(texts)]


def test_resolve_keeps_valid_markers_and_drops_invalid_ones():
    p = _passages("alpha text", "beta text")
    text, cites = resolve("Alpha [1]. Beta [2, 7]. Ghost [9] .", p)
    assert text == "Alpha [1]. Beta [2]. Ghost."
    assert [c.marker for c in cites] == [1, 2]
    assert cites[1].document_title == "Doc 1" and cites[1].page == 2


def test_extractive_answers_with_citation_and_abstains():
    p = _passages("The per diem for domestic travel is 185 credits. Hotels need invoices.",
                  "Escorts may accompany at most 4 visitors.")
    llm = ExtractiveLLM()
    gen = llm.answer("What is the domestic per diem?", p, [])
    assert "185 credits" in gen.text and "[1]" in gen.text
    assert llm.answer("Who won the football final?", p, []).text == NOT_FOUND


def test_anthropic_messages_use_document_blocks_with_citations():
    llm = AnthropicLLM(client=object())
    msgs = llm.build_messages("Q?", _passages("one", "two"), [ChatTurn("user", "hi"), ChatTurn("assistant", "yo")])
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    docs = msgs[-1]["content"]
    assert docs[0]["type"] == "document" and docs[0]["citations"] == {"enabled": True}
    assert docs[-1] == {"type": "text", "text": "Q?"}


def test_anthropic_citations_become_markers():
    message = NS(
        model="claude-opus-5-5", stop_reason="end_turn", usage=NS(input_tokens=10, output_tokens=5),
        content=[
            NS(type="thinking", thinking=""),
            NS(type="text", text="The fine is 25,000 credits", citations=[NS(document_index=1), NS(document_index=1)]),
            NS(type="text", text=".", citations=None),
        ],
    )
    gen = to_generation(message, "anthropic:x")
    assert gen.text == "The fine is 25,000 credits[2]."
    assert gen.model_id == "anthropic:claude-opus-5-5" and gen.usage["output_tokens"] == 5


def test_anthropic_refusal_is_flagged():
    gen = to_generation(NS(model="m", stop_reason="refusal", usage=None, content=[]), "anthropic:m")
    assert gen.refused


def test_anthropic_stream_call_uses_fallbacks():
    seen = {}
    final = NS(model="m", stop_reason="end_turn", usage=None, content=[NS(type="text", text="ok", citations=None)])

    class Stream:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get_final_message(self):
            return final

    def stream(**kwargs):
        seen.update(kwargs)
        return Stream()

    client = NS(beta=NS(messages=NS(stream=stream)))
    gen = AnthropicLLM(client=client).answer("Q?", _passages("one"), [])
    assert gen.text == "ok"
    assert seen["fallbacks"] == "default" and seen["output_config"] == {"effort": "medium"}


def test_ollama_chat_request():
    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read().decode()
        assert '"stream":false' in body.replace(" ", "")
        return httpx.Response(200, json={"message": {"content": " Answer [1] "}, "eval_count": 3})

    client = httpx.Client(base_url="http://ollama", transport=httpx.MockTransport(handler))
    gen = OllamaLLM("http://ollama", "llama3.2", client=client).answer("Q?", _passages("one"), [])
    assert gen.text == "Answer [1]" and gen.model_id == "ollama:llama3.2"


def test_a_local_model_that_forgets_citations_is_asked_once_more():
    """Smaller local models answer well but drop the [n] markers, and an uncited answer is withheld."""
    import json

    from ibn_sina.llm.openai_compat import LocalLLM, OpenAICompatClient

    passages = _passages("Reports go in 24 hours.")
    sent: list[list[dict]] = []

    def ollama(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.read())["messages"])
        text = "Reports go in 24 hours [1]." if len(sent) > 1 else "Reports go in 24 hours."
        return httpx.Response(200, json={"message": {"content": text}, "prompt_eval_count": 10, "eval_count": 5})

    client = httpx.Client(base_url="http://ollama", transport=httpx.MockTransport(ollama))
    gen = OllamaLLM("http://ollama", "qwen2.5:1.5b", client=client).answer("When?", passages, [])
    assert gen.text == "Reports go in 24 hours [1]." and len(sent) == 2
    assert sent[1][-2]["role"] == "assistant" and "no citations" in sent[1][-1]["content"]
    assert gen.usage == {"input_tokens": 20, "output_tokens": 10}  # both calls counted

    calls: list[str] = []

    def openai(request: httpx.Request) -> httpx.Response:
        calls.append("x")
        text = "Reports go in 24 hours [1]." if len(calls) > 1 else "Reports go in 24 hours."
        return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 5}})

    http = httpx.Client(base_url="http://vllm/v1", transport=httpx.MockTransport(openai))
    llm = LocalLLM(OpenAICompatClient("http://vllm/v1", "qwen2.5:1.5b", http=http))
    assert llm.answer("When?", passages, []).text == "Reports go in 24 hours [1]." and len(calls) == 2


def test_a_model_that_never_cites_is_left_alone_so_the_answer_stays_ungrounded():
    from ibn_sina.llm.openai_compat import LocalLLM, OpenAICompatClient

    calls: list[str] = []

    def never(request: httpx.Request) -> httpx.Response:
        calls.append("x")
        return httpx.Response(200, json={"choices": [{"message": {"content": "No markers at all."},
                                                      "finish_reason": "stop"}], "usage": {}})

    http = httpx.Client(base_url="http://vllm/v1", transport=httpx.MockTransport(never))
    llm = LocalLLM(OpenAICompatClient("http://vllm/v1", "m", http=http))
    gen = llm.answer("When?", _passages("one"), [])
    assert gen.text == "No markers at all." and len(calls) == 2  # asked twice, then left as it is
    assert resolve(gen.text, _passages("one"))[1] == []


def test_an_answer_that_says_the_documents_do_not_cover_it_is_not_asked_to_cite():
    """Asking again for a citation would push the model into answering a question it rightly declined."""
    from ibn_sina.llm.extractive import NOT_FOUND
    from ibn_sina.llm.openai_compat import LocalLLM, OpenAICompatClient
    from ibn_sina.rag.prompt import declines

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append("x")
        return httpx.Response(200, json={"choices": [{"message": {"content": NOT_FOUND}, "finish_reason": "stop"}],
                                         "usage": {}})

    http = httpx.Client(base_url="http://vllm/v1", transport=httpx.MockTransport(handler))
    gen = LocalLLM(OpenAICompatClient("http://vllm/v1", "m", http=http)).answer("When?", _passages("one"), [])
    assert gen.text == NOT_FOUND and len(calls) == 1  # asked once, not pressed for a citation
    assert all(declines(t) for t in (NOT_FOUND, "The passages do not mention this.",
                                     "There is no information about that in the documents.",
                                     "This question cannot be answered from the sources."))
    assert not declines("Reports are filed within 24 hours.")


def test_a_second_answer_that_declines_is_kept():
    """The reminder leaves room to decline: a model that put it right that way is taken at its word."""
    from ibn_sina.llm.openai_compat import LocalLLM, OpenAICompatClient

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append("x")
        text = ("The documents do not cover the Director General's salary." if len(calls) > 1
                else "The Director General earns a competitive salary.")
        return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                                         "usage": {}})

    http = httpx.Client(base_url="http://vllm/v1", transport=httpx.MockTransport(handler))
    gen = LocalLLM(OpenAICompatClient("http://vllm/v1", "m", http=http)).answer("Salary?", _passages("one"), [])
    assert gen.text.startswith("The documents do not cover") and len(calls) == 2
    assert resolve(gen.text, _passages("one"))[1] == []  # withheld as ungrounded, which is right here
