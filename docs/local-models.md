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
the OpenAI wire format (tool calls, `response_format`, errors). **No real model has been run**: the sandbox this
was built in has no GPU and cannot download model weights. Before relying on it, run the evaluation suites
against your server:

```
IBN_SINA_LLM_PROVIDER=vllm IBN_SINA_VLLM_URL=http://vllm:8000/v1 ibn-sina eval-agent
IBN_SINA_LLM_PROVIDER=vllm IBN_SINA_VLLM_URL=http://vllm:8000/v1 ibn-sina eval-workflows
IBN_SINA_LLM_PROVIDER=vllm IBN_SINA_VLLM_URL=http://vllm:8000/v1 ibn-sina eval
```
