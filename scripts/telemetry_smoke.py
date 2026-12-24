#!/usr/bin/env python3
"""Checks that Ibn Sina's telemetry arrives through the shared OpenTelemetry Collector in OpenObserve.

The stack is bayt-al-hikma's ``infra/observability`` (first built in al-Idrisi Plan 07; ``scripts/fetch_bayt.sh``
and ``deploy/compose.observability.yml``): the Collector on :4318 forwards to OpenObserve on :5080. Start Ibn Sina with ``OTEL_EXPORTER_OTLP_ENDPOINT`` pointing at the Collector, then run
this. It uploads the sample documents, asks questions through chat and the research assistant, and then checks in
OpenObserve that:

1. traces from ``ibn-sina-api`` arrived, with the spans Ibn Sina emits (request, rag.ask, rag.retrieve, the model
   call, agent.run, execute_tool) and the shared resource attributes (``service.namespace=ibn-sina``);
2. the metrics arrived (request duration, answers, tool calls);
3. none of the words of the questions, the entity names in them, or the conversation ids are stored anywhere in
   the traces or logs;
4. the API's logs arrived as message templates, without the values filled into them.

    python scripts/telemetry_smoke.py --api http://localhost:8000 --openobserve http://localhost:5080

Exits non-zero with the reason if a check fails. Uses only the standard library.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

QUESTIONS = ["How long can a vessel go without AIS before it counts as a dark vessel?",
             "What position jump flags a vessel as a possible spoofing case?"]
AGENT_QUESTION = "Who owns the Kestrel Dawn?"
SECRET_WORDS = ["Kestrel", "spoofing case", "dark vessel", "Varrow"]
SPANS = ["POST /api/chat", "rag.ask", "rag.retrieve", "agent.run"]
METRICS = ["http_server_request_duration", "ibn_sina_answers", "ibn_sina_agent_tool_calls"]


def fail(msg: str) -> None:
    print(f"telemetry smoke: FAIL: {msg}", file=sys.stderr)
    sys.exit(1)


def ok(msg: str) -> None:
    print(f"telemetry smoke: ok: {msg}")


def request(url: str, data: bytes | None = None, headers: dict | None = None, method: str | None = None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=30) as r:
        body = r.read()
    return json.loads(body) if body else None


def upload(api: str, path: Path) -> None:
    boundary = uuid.uuid4().hex
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; filename=\"{path.name}\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n").encode() + path.read_bytes() + \
        f"\r\n--{boundary}--\r\n".encode()
    request(f"{api}/api/documents", body, {"Content-Type": f"multipart/form-data; boundary={boundary}"}, "POST")


STARTED_TEMPLATE = "Ibn Sina %s started: store %s, model %s, auth %s"
STARTED = "Ibn Sina %s started"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://localhost:8000")
    ap.add_argument("--openobserve", default="http://localhost:5080")
    ap.add_argument("--user", default=os.environ.get("OPENOBSERVE_USER", "admin@platform.local"))
    ap.add_argument("--password", default=os.environ.get("OPENOBSERVE_PASSWORD", "Platform-dev-2026!"))
    ap.add_argument("--org", default="default")
    ap.add_argument("--samples", default=str(Path(__file__).resolve().parent.parent / "samples"))
    ap.add_argument("--timeout", type=float, default=120)
    args = ap.parse_args()

    health = request(f"{args.api}/api/health")
    if health.get("telemetry") != "otlp":
        fail(f"the API is not exporting telemetry (health says {health.get('telemetry')!r})")
    for f in sorted(Path(args.samples).glob("*.md")):
        upload(args.api, f)
    ok("sample documents uploaded")
    ids = []
    for q in QUESTIONS:
        ids.append(request(f"{args.api}/api/chat", json.dumps({"question": q}).encode(),
                           {"Content-Type": "application/json"}, "POST")["conversation_id"])
    request(f"{args.api}/api/agent", json.dumps({"question": AGENT_QUESTION}).encode(),
            {"Content-Type": "application/json"}, "POST")
    ok("asked through chat and the research assistant")

    auth = "Basic " + base64.b64encode(f"{args.user}:{args.password}".encode()).decode()

    def search(sql: str, stream_type: str) -> list[dict]:
        end = int(time.time() * 1_000_000) + 60_000_000
        body = json.dumps({"query": {"sql": sql, "start_time": end - 3_600_000_000, "end_time": end,
                                     "from": 0, "size": 500}}).encode()
        try:
            res = request(f"{args.openobserve}/api/{args.org}/_search?type={stream_type}", body,
                          {"Authorization": auth, "Content-Type": "application/json"}, "POST")
        except urllib.error.HTTPError:
            return []
        return res.get("hits", []) if res else []

    deadline = time.time() + args.timeout
    hits: list[dict] = []
    while time.time() < deadline:
        hits = search("SELECT * FROM \"default\" WHERE service_name = 'ibn-sina-api'", "traces")
        names = {h.get("operation_name") for h in hits}
        if all(s in names for s in SPANS) and any(str(n).startswith("execute_tool") for n in names):
            break
        time.sleep(5)
    names = {h.get("operation_name") for h in hits}
    missing = [s for s in SPANS if s not in names]
    if missing or not any(str(n).startswith("execute_tool") for n in names):
        fail(f"spans missing in OpenObserve: {missing or ['execute_tool ...']} (found {sorted(map(str, names))})")
    ok(f"{len(hits)} spans from ibn-sina-api in OpenObserve, including {', '.join(SPANS)} and execute_tool")

    namespaces = {h.get("service_service_namespace") or h.get("service_namespace") for h in hits}
    if "ibn-sina" not in namespaces:
        fail(f"spans lack service.namespace=ibn-sina (found {namespaces})")
    ok("spans carry the shared resource attributes (service.namespace=ibn-sina)")

    blob = json.dumps(hits)
    leaks = [w for w in SECRET_WORDS + ids if w in blob]
    if leaks:
        fail(f"classified content reached the telemetry backend: {leaks}")
    ok("no question words, entity names or conversation ids in the stored spans")

    streams: set[str] = set()
    while time.time() < deadline:
        res = request(f"{args.openobserve}/api/{args.org}/streams?type=metrics", headers={"Authorization": auth})
        streams = {s.get("name") for s in (res or {}).get("list", [])}
        if all(any(m in s for s in streams) for m in METRICS):
            break
        time.sleep(5)
    missing = [m for m in METRICS if not any(m in s for s in streams)]
    if missing:
        fail(f"metrics missing in OpenObserve: {missing} (found {sorted(streams)})")
    ok(f"metrics in OpenObserve: {', '.join(METRICS)}")

    logs: list[dict] = []
    while time.time() < deadline:
        logs = search("SELECT * FROM \"default\" WHERE service_name = 'ibn-sina-api'", "logs")
        if any(STARTED in str(h.get("body")) for h in logs):
            break
        time.sleep(5)
    if not any(STARTED in str(h.get("body")) for h in logs):
        fail(f"the API's start-up log record is missing in OpenObserve ({len(logs)} log records found)")
    started = next(h for h in logs if STARTED in str(h.get("body")))
    if started.get("body") != STARTED_TEMPLATE:
        fail(f"a log record carried its values, not its template: {started.get('body')!r}")
    blob = json.dumps(logs)
    leaks = [w for w in SECRET_WORDS + ids if w in blob]
    if leaks:
        fail(f"classified content reached the logs: {leaks}")
    ok(f"{len(logs)} log records from ibn-sina-api in OpenObserve, as templates without values, none classified")


if __name__ == "__main__":
    main()
