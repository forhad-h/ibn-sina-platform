# Running on your own models (vLLM)

For classified or air-gapped work, Ibn Sina can run every model-backed part on a model served inside your
network: question answering, the research assistant's tool use, the course-of-action roles and briefing
writing. It talks to the model through the OpenAI-compatible chat-completions API, which vLLM serves; the same
setting works with llama.cpp's server, TGI, LM Studio or Ollama's `/v1` endpoint.

```
IBN_SINA_LLM_PROVIDER=vllm
IBN_SINA_VLLM_URL=http://vllm:8000/v1
IBN_SINA_VLLM_MODEL=meta-llama/Llama-3.3-70B-Instruct
IBN_SINA_VLLM_API_KEY=            # if vLLM runs with --api-key
IBN_SINA_VLLM_MAX_TOKENS=2048
```

With `llm_provider=vllm`, `agent_runner` and `workflow_roles` default to the local model too (`auto`). Set
`IBN_SINA_AGENT_RUNNER=planner` or `IBN_SINA_WORKFLOW_ROLES=rules` to keep the deterministic, model-free versions
for those parts. With Ollama as the provider, `IBN_SINA_AGENT_RUNNER=local` uses Ollama's OpenAI endpoint for
tool calls.

## What each part sends

| part | request | needs from the server |
|---|---|---|
| answers (`/api/chat`) | system prompt, numbered passages, the question; temperature 0 | chat completions |
| research assistant | the seven tools as OpenAI functions, `tool_choice: auto`, up to `agent_max_steps` rounds | tool calling: start vLLM with `--enable-auto-tool-choice --tool-call-parser llama3_json` (or the parser for your model) |
| course-of-action roles | each role's prompt and a JSON schema in `response_format` (strict) | structured output; vLLM's guided decoding keeps the output inside the schema |
| briefings | one request per section with its passages | chat completions |

Tool input from the model is validated against each tool's JSON schema before anything runs; invalid input goes
back to the model as `INVALID_INPUT` so it can correct itself. Every answer still goes through the same citation
check (`verify`) as Claude's, so a local model that invents a number or a source number is caught the same way.
If the server is down or overloaded, the assistant says the local model could not answer instead of failing.

## Air gap

`IBN_SINA_AIR_GAP=true` accepts `vllm` as long as `IBN_SINA_VLLM_URL` is on a private address (a container name,
`.local`/`.internal`/`.lan`, or a private IP), and blocks any connection to a public address at runtime. Load the
model weights before going offline (`HF_HUB_OFFLINE=1` afterwards).

## Sizing

Llama 3.3 70B Instruct in bf16 needs about 140 GB of GPU memory (two 80 GB GPUs, `--tensor-parallel-size 2`).
An FP8 or AWQ build fits on one 80 GB GPU. Smaller models (Llama 3.1 8B, Qwen 2.5 14B) work with the same settings
and are fine for development, but follow the citation rules less reliably; the citation check then drops more
sentences.

## What is tested

The client, the tool loop, the roles and the briefing writer are tested against a stand-in server that speaks
the OpenAI wire format (tool calls, `response_format`, errors).

CI's `local-models` job also runs a **real** small model on the CPU: Ollama serving Qwen2.5 1.5B, driven through
both clients (the native Ollama one and the OpenAI-compatible one used for vLLM) over the question set, and
through the briefing writer. It found two things worth knowing about small models:

* **They answer well but forget to cite.** Qwen2.5 1.5B got 96% of the key facts, with no citation markers at
  all, so every answer was withheld as ungrounded. Both clients now ask once more, with the citation rule as the
  last thing the model reads, and keep the second answer when it cites. A model that still doesn't cite is left
  as it is, so nothing is attributed to a passage the model didn't point at. An answer that says the passages
  don't cover the question is never pressed for a citation, and the reminder itself says to decline when the
  passages don't hold the answer. Without that, a wrong uncited answer came back wrong and cited, and abstention
  accuracy halved.
* **They loop.** Ollama stopped a looping generation with a 500 ("token repeat limit reached"), and that one
  section failed the whole briefing. A section whose model call fails is now quoted from its sources instead, and
  the briefing's model id says how many sections fell back.

A 1.5B model is far smaller than the 70B this path is meant for, so treat its scores as a floor. On real GPUs,
run the evaluation suites against your own server:

```
IBN_SINA_LLM_PROVIDER=vllm IBN_SINA_VLLM_URL=http://vllm:8000/v1 ibn-sina eval-agent
IBN_SINA_LLM_PROVIDER=vllm IBN_SINA_VLLM_URL=http://vllm:8000/v1 ibn-sina eval-workflows
IBN_SINA_LLM_PROVIDER=vllm IBN_SINA_VLLM_URL=http://vllm:8000/v1 ibn-sina eval
```

The job's scores with that model (27 questions, hash embeddings), which CI gates a little under:

| | citation precision | fact recall | answer accuracy | abstention accuracy |
|---|---|---|---|---|
| before the citation retry | 1.00 (of none) | 0.96 | 0.00 | 1.00 |
| with the retry | 0.70 to 0.75 | 0.84 to 0.96 | 0.24 to 0.52 | 1.00 |

`answer_accuracy` needs every key fact and every citation right at once, and it swung between 0.24 and 0.52 across
runs of this one model, so CI prints it but doesn't gate it. The gates are on `retrieval_hit_rate`,
`retrieval_mrr`, `citation_precision`, `fact_recall` and `abstention_accuracy`, which hold steady and catch the
same faults: citations disappearing, answers drifting off their sources, or the model being pressed into answering
what it should decline.

Retrieval scores 1.00 whatever the model. The briefing run is gated only on `citation_coverage`: every sentence kept in a
briefing cites a source, whoever wrote it, and a section that falls back to quoting its sources must still meet
that. How much of the template a 1.5B model covers (section coverage around 0.28, source precision 0.46 to 0.60)
varies run to run and is printed, not gated, which is expected at that size.
