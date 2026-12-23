"""The load-test tool itself, run in-process against the app."""

from __future__ import annotations

import asyncio

import httpx
from conftest import ingest_samples, memory_settings

from ibn_sina.loadtest import LoadTest, Sample, summarize
from ibn_sina.main import create_app
from ibn_sina.services import build_services


def test_analysts_hold_conversations_and_the_report_adds_up():
    svc = build_services(memory_settings(), pdf=False)
    ingest_samples(svc)
    app = create_app(services=svc)

    async def go():
        async with app.router.lifespan_context(app):
            test = LoadTest("http://test", users=6, duration=1.5, ramp=0.2, think=0.05, agent_share=0.5,
                            transport=httpx.ASGITransport(app=app))
            return await test.run()

    try:
        report = asyncio.run(go())
    finally:
        svc.close()
    d = report.to_dict()
    assert d["errors"] == 0 and d["requests"] > 20 and d["conversations"] >= 6
    assert {"chat:new", "chat:follow-up", "conversations", "messages"} <= set(d["by_kind"])
    assert sum(k["count"] for k in d["by_kind"].values()) == d["requests"]
    assert d["latency_ms"]["p50"] <= d["latency_ms"]["p95"] <= d["latency_ms"]["max"]
    assert report.failures(0.99, 60_000, 1) == []
    assert report.failures(1.01, None, None) and report.failures(None, 0.001, None)


def test_summary_counts_errors_and_percentiles():
    samples = [Sample("chat:new", i / 1000, i % 10 != 0, 200) for i in range(1, 101)]
    r = summarize(samples, users=10, elapsed=10, conversations=5, errors=["x"] * 10)
    assert r.requests == 100 and r.errors == 10 and r.success_rate == 0.9 and r.rps == 10
    assert r.latency_ms["p50"] in (50.0, 51.0) and r.latency_ms["p95"] == 95.0 and r.latency_ms["max"] == 100.0
