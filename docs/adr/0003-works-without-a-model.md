# 0003: Everything works without a model; models are pluggable

**Context.** Classified deployments may not reach the Anthropic API, may not have GPUs yet, and CI needs
deterministic results without API keys.

**Decision.** Each model-backed part has a model-free default: extractive answers, a rule-based planner for the
research assistant, rule-based workflow roles and entity extraction, hash embeddings. Claude, a local model
through vLLM (or Ollama), and local embedding and NER models plug in through settings. CI evaluates the
model-free paths; the model paths are tested with stand-ins.

**Consequences.** The system is usable on day one on an isolated network, and CI gates are stable. The model
paths have not been run against real models in this repository (no key, no GPU), so their quality must be
measured with the evaluation suites before use.
