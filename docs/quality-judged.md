# Model-graded quality tests

The judge-free evals (`ibn-sina eval`, `eval-agent`, `eval-briefings`) check that the right documents come back
and that key facts appear in answers. They can't tell whether every sentence of a written answer is backed by
its sources, or whether a citation supports the sentence it sits on. `ibn-sina eval-judged` asks a judge model
for that, claim by claim (`ibn_sina/eval/judged.py`).

## What is measured

The judge returns a structured verdict for each answer (a JSON schema; it never picks a score itself): the
answer's factual claims and whether the passages support each, whether each `[n]` citation supports its
sentence, whether the answer addresses the question, and whether it states the reference facts. The scores are
computed from that:

| Metric | Meaning |
|---|---|
| `faithfulness` | share of claims the passages support (RAGAS faithfulness) |
| `citation_support` | share of `[n]` citations whose passage supports their sentence |
| `relevance` | the answer addresses the question: full 1, partial 0.5, none 0 |
| `correctness` | states the reference facts: yes 1, partial 0.5, no 0 (answerable questions only) |
| `judge_agreement` | calibration only: how often the judge's verdicts match the human labels |
| `graded` | share of answers the judge returned a valid verdict for |

A claim that adds a number, name, date or condition the passages don't give counts as unsupported, however
plausible it sounds. Passages, questions and answers go through the same PII redaction as every outbound call.

## Judges

* `--judge claude`: Claude with the grading policy and the verdict schema (structured output). Model:
  `IBN_SINA_JUDGE_MODEL`, default `IBN_SINA_ANTHROPIC_MODEL`.
* `--judge local`: a model on your own server behind an OpenAI-compatible API (vLLM serving Llama 3.3 70B, for
  example), kept inside the schema by guided decoding where the server has it. A server that refuses a JSON
  schema is asked again without one and its answer is read leniently (fences and a sentence around the verdict
  are fine), so Ollama and the like can serve the judge too. `IBN_SINA_JUDGE_URL` / `IBN_SINA_JUDGE_MODEL`, defaulting to
  the vLLM settings. This is the air-gapped option.
* `--judge lexical`: a deterministic stand-in with no model. A claim counts as supported when a passage holds its
  numbers and most of its words. It misses paraphrase and conditions added in the passage's own words, and it
  judges relevance crudely; it exists so CI exercises the harness, the scoring and the gates on every change.

## Calibrating a judge before trusting it

`eval/datasets/judge-calibration.jsonl` holds 16 hand-labelled answers to questions about the vessel-reporting
policy: correct ones, a paraphrase, and answers broken in one known way each (a changed number, a citation on the
wrong passage, an added condition, an off-topic answer, a partial answer, a half-wrong two-sentence answer, a
correct refusal). `--on calibration` grades them and reports `judge_agreement` against the labels, so a judge
(or a new judge model, or a new policy) is measured before its scores are used.

The lexical stand-in agrees on 88.5% of the labels; it misses the paraphrase (marks it unsupported) and the added
condition (marks it supported), as expected. CI requires at least 85% from it and 90% from Claude.

## Running it

```sh
ibn-sina eval-judged --judge lexical --on calibration                 # agreement with the labels
ibn-sina eval-judged --judge claude --on chat --output judged.json    # chat answers on eval/datasets/msma-qa
ibn-sina eval-judged --judge local --on agent                         # the research assistant's answers
```

`--on chat` and `--on agent` index `samples/` in memory, answer each question in the dataset and grade the answer
against the passages it cited (or everything retrieved, when it cited nothing). Every metric has a gate:
`--min-faithfulness 0.9`, `--min-judge-agreement 0.9`, and so on; the command exits non-zero when one fails.

## In CI

* Every change: the lexical stand-in grades the calibration set (agreement ≥ 0.85), chat answers (faithfulness
  ≥ 0.85, citation support ≥ 0.95, correctness ≥ 0.8) and the research assistant's answers.
* Every change, in the `local-models` job: Qwen2.5 1.5B on the CPU grades the calibration set, and at least 90%
  of the answers must come back with a usable verdict (`--min-graded 0.9`), which is what proves the judge path
  works against a real model. Its agreement with the labels is printed, not gated: a 1.5B model is not a judge
  to trust. Measured on CI's processor: all 16 answers came back with a usable verdict, and it agreed with
  0.689 of the labels, below the lexical stand-in's 0.885. So the path works and the model does not; a judge
  is worth trusting at 0.9, which is what the gate asks of Claude.
* When the repository has an `ANTHROPIC_API_KEY` secret: Claude grades the calibration set (agreement ≥ 0.9) and
  chat answers (faithfulness ≥ 0.9, citation support ≥ 0.9, relevance ≥ 0.85). The step is skipped without it.

Baseline with the lexical stand-in on the offline setup (hash embeddings, extractive answers): chat
faithfulness 0.889, citation support 1.0, relevance 0.870, correctness 0.840; research assistant faithfulness
0.773, citation support 0.903, correctness 0.955.

## Not tested yet

No real judge model has graded anything: there is no API key in CI and no GPU here. The Claude and local judges
are tested with stand-in clients that check the request (schema, guided decoding, redaction) and the handling of
refusals and malformed verdicts. The 90% agreement gate for Claude is a starting point to revisit once it runs;
16 labelled answers is a small set, and a production judge should be calibrated on a few hundred answers labelled
by analysts.
