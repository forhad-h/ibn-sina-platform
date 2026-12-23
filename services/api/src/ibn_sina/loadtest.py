"""Load test: many analysts holding conversations at once, against a running Ibn Sina.

Each virtual analyst opens a conversation with a question, asks follow-ups in it, sometimes asks the research
assistant, lists their conversations and reads one back, pausing between steps like a person reading the answer.
Users start over a ramp-up period and keep going until the test ends, so ``users`` is the number of conversations
in progress at the same time.

The report gives requests per second, the error rate and latency percentiles overall and per kind of request,
and fails against thresholds, so it can gate CI. It measures the platform (retrieval, storage, sign-in,
citations), not a model: point it at a deployment that uses the model you care about to include model time.

    ibn-sina loadtest --url http://localhost:8000 --users 1000 --duration 120 --ramp 60
"""

from __future__ import annotations

import asyncio
import json
import random
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

DEFAULT_QUESTIONS = [
    "How long can a vessel go without AIS before it counts as a dark vessel?",
    "What position jump flags a vessel as a possible spoofing case?",
    "How often must a vessel under way transmit its AIS position?",
    "How many visitors can one escort accompany?",
]
FOLLOW_UPS = ["What is the penalty for that?", "Who has to be told?", "Does that apply at anchor too?",
              "Which document says so?"]
AGENT_QUESTIONS = ["Who owns the Kestrel Dawn?", "Where was the Kestrel Dawn last seen?",
                   "Which vessels went dark in March 2026?"]


@dataclass
class Sample:
    kind: str
    seconds: float
    ok: bool
    status: int


@dataclass
class LoadReport:
    users: int
    duration_s: float
    requests: int
    errors: int
    conversations: int
    rps: float
    latency_ms: dict[str, float]
    by_kind: dict[str, dict[str, float]]
    error_examples: list[str] = field(default_factory=list)

    @property
    def success_rate(self) -> float:
        return 1 - self.errors / self.requests if self.requests else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {"users": self.users, "duration_s": round(self.duration_s, 1), "requests": self.requests,
                "errors": self.errors, "success_rate": round(self.success_rate, 4),
                "conversations": self.conversations, "rps": round(self.rps, 1), "latency_ms": self.latency_ms,
                "by_kind": self.by_kind, "error_examples": self.error_examples}

    def failures(self, min_success: float | None, max_p95_ms: float | None, min_rps: float | None) -> list[str]:
        out = []
        if min_success is not None and self.success_rate < min_success:
            out.append(f"success rate {self.success_rate:.4f} < {min_success}")
        if max_p95_ms is not None and self.latency_ms.get("p95", 0) > max_p95_ms:
            out.append(f"p95 latency {self.latency_ms['p95']:.0f} ms > {max_p95_ms:.0f} ms")
        if min_rps is not None and self.rps < min_rps:
            out.append(f"throughput {self.rps:.1f} req/s < {min_rps}")
        return out


def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = min(len(s) - 1, max(0, round(p / 100 * (len(s) - 1))))
    return round(s[k] * 1000, 1)


def summarize(samples: list[Sample], users: int, elapsed: float, conversations: int,
              errors: list[str]) -> LoadReport:
    def stats(xs: list[Sample]) -> dict[str, float]:
        secs = [s.seconds for s in xs]
        return {"count": len(xs), "errors": sum(not s.ok for s in xs), "p50": _pct(secs, 50), "p95": _pct(secs, 95),
                "p99": _pct(secs, 99), "max": _pct(secs, 100),
                "mean": round(statistics.fmean(secs) * 1000, 1) if secs else 0.0}

    overall = stats(samples)
    kinds = sorted({s.kind for s in samples})
    return LoadReport(users, elapsed, len(samples), overall["errors"], conversations,
                      len(samples) / elapsed if elapsed else 0.0,
                      {k: overall[k] for k in ("p50", "p95", "p99", "max", "mean")},
                      {k: stats([s for s in samples if s.kind == k]) for k in kinds}, errors[:10])


class LoadTest:
    def __init__(self, url: str, users: int, duration: float, ramp: float = 0.0, think: float = 3.0,
                 token: str | None = None, questions: list[str] | None = None, agent_share: float = 0.1,
                 timeout: float = 60.0, seed: int = 7, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.url, self.users, self.duration, self.ramp, self.think = url.rstrip("/"), users, duration, ramp, think
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.questions = questions or DEFAULT_QUESTIONS
        self.agent_share, self.timeout, self.transport = agent_share, timeout, transport
        self.random = random.Random(seed)
        self.samples: list[Sample] = []
        self.errors: list[str] = []
        self.conversations = 0
        self.offset = 0  # this process's first analyst number, so ramp-up and choices differ across processes

    async def _call(self, client: httpx.AsyncClient, kind: str, method: str, path: str, **kw) -> Any:
        started = time.perf_counter()
        try:
            r = await client.request(method, path, **kw)
            ok = r.status_code < 400
            self.samples.append(Sample(kind, time.perf_counter() - started, ok, r.status_code))
            if not ok:
                self.errors.append(f"{kind}: HTTP {r.status_code} {r.text[:120]}")
                return None
            return r.json()
        except (httpx.HTTPError, ValueError) as exc:
            self.samples.append(Sample(kind, time.perf_counter() - started, False, 0))
            self.errors.append(f"{kind}: {type(exc).__name__}: {str(exc)[:120]}")
            return None

    async def _pause(self) -> None:
        if self.think:
            await asyncio.sleep(self.random.uniform(0.5, 1.5) * self.think)

    async def _analyst(self, client: httpx.AsyncClient, n: int, stop_at: float) -> None:
        if self.ramp and self.users > 1:
            await asyncio.sleep(self.ramp * self.random.random())
        rnd = random.Random(self.offset + n)
        while time.monotonic() < stop_at:
            first = await self._call(client, "chat:new", "POST", "/api/chat",
                                     json={"question": rnd.choice(self.questions)})
            if not first:
                await self._pause()
                continue
            self.conversations += 1
            cid = first.get("conversation_id")
            for _ in range(rnd.randint(1, 3)):
                if time.monotonic() >= stop_at:
                    return
                await self._pause()
                if rnd.random() < self.agent_share:
                    await self._call(client, "agent", "POST", "/api/agent",
                                     json={"question": rnd.choice(AGENT_QUESTIONS), "conversation_id": cid})
                else:
                    await self._call(client, "chat:follow-up", "POST", "/api/chat",
                                     json={"question": rnd.choice(FOLLOW_UPS), "conversation_id": cid})
            await self._pause()
            await self._call(client, "conversations", "GET", "/api/conversations", params={"limit": 20})
            await self._call(client, "messages", "GET", f"/api/conversations/{cid}/messages")
            await self._pause()

    async def run(self) -> LoadReport:
        limits = httpx.Limits(max_connections=self.users + 10, max_keepalive_connections=self.users + 10)
        async with httpx.AsyncClient(base_url=self.url, headers=self.headers, timeout=self.timeout, limits=limits,
                                     transport=self.transport) as client:
            health = await client.get("/api/health")
            health.raise_for_status()
            started = time.monotonic()
            stop_at = started + self.duration + self.ramp
            await asyncio.gather(*(self._analyst(client, n, stop_at) for n in range(self.users)))
            elapsed = time.monotonic() - started
        return summarize(self.samples, self.users, elapsed, self.conversations, self.errors)


def _worker(kwargs: dict[str, Any], offset: int, users: int) -> tuple[list[tuple], int, list[str], float]:
    test = LoadTest(**{**kwargs, "users": users})
    test.offset = offset
    started = time.monotonic()
    asyncio.run(test.run())
    return ([(s.kind, s.seconds, s.ok, s.status) for s in test.samples], test.conversations, test.errors,
            time.monotonic() - started)


def run_parallel(processes: int, **kwargs) -> LoadReport:
    """Split the analysts over several processes: one Python process can drive a few hundred analysts before
    the load generator, not the service, becomes the bottleneck."""
    if processes <= 1:
        return asyncio.run(LoadTest(**kwargs).run())
    from concurrent.futures import ProcessPoolExecutor

    users = kwargs["users"]
    shares = [users // processes + (1 if i < users % processes else 0) for i in range(processes)]
    offsets = [sum(shares[:i]) for i in range(processes)]
    with ProcessPoolExecutor(processes) as pool:
        parts = list(pool.map(_worker, [kwargs] * processes, offsets, shares))
    samples = [Sample(*t) for part in parts for t in part[0]]
    return summarize(samples, users, max(p[3] for p in parts), sum(p[1] for p in parts),
                     [e for p in parts for e in p[2]])


def questions_from(path: str | Path) -> list[str]:
    return [json.loads(line)["question"] for line in Path(path).read_text().splitlines()
            if line.strip() and not json.loads(line).get("unanswerable")]
