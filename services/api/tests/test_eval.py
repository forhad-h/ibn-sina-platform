from conftest import DATASET, SAMPLES

from ibn_sina.cli import main
from ibn_sina.eval import load_dataset, run_eval


def test_dataset_loads():
    examples = load_dataset(DATASET)
    assert len(examples) >= 20
    assert any(not e.answerable for e in examples)


def test_eval_on_samples_meets_baseline(loaded_services):
    report = run_eval(loaded_services.pipeline, loaded_services.store, load_dataset(DATASET))
    m = report.metrics
    assert m["retrieval_hit_rate"] >= 0.95
    assert m["abstention_accuracy"] == 1.0
    assert m["answer_accuracy"] >= 0.7


def test_cli_eval_gate(tmp_path, monkeypatch):
    monkeypatch.setenv("IBN_SINA_EMBEDDINGS_PROVIDER", "hash")
    monkeypatch.setenv("IBN_SINA_LLM_PROVIDER", "extractive")
    out = tmp_path / "report.json"
    args = ["eval", "--dataset", str(DATASET), "--corpus", str(SAMPLES), "--output", str(out)]
    assert main([*args, "--min-retrieval-hit-rate", "0.9"]) == 0
    assert out.exists()
    assert main([*args, "--min-answer-accuracy", "1.01"]) == 1
