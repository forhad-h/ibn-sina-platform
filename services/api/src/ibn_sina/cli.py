"""Command line: ``ibn-sina serve | ingest | ask | brief | scheduler | entities | graph | eval | eval-briefings |
eval-entities | reindex``."""

from __future__ import annotations

import argparse
import json
import mimetypes
import sys
from pathlib import Path

from ibn_sina.config import Settings
from ibn_sina.eval import METRICS, load_dataset, run_eval
from ibn_sina.ingest import UnsupportedFileType
from ibn_sina.services import Services, build_services

SUPPORTED = {".pdf", ".md", ".markdown", ".txt", ".html", ".htm"}


def _files(paths: list[str]) -> list[Path]:
    found: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            found.extend(sorted(f for f in p.rglob("*") if f.is_file() and f.suffix.lower() in SUPPORTED
                                and f.name.lower() != "readme.md"))
        elif p.is_file():
            found.append(p)
        else:
            raise SystemExit(f"not found: {raw}")
    return found


def ingest_paths(services: Services, paths: list[str], quiet: bool = False) -> int:
    count = 0
    for f in _files(paths):
        try:
            result = services.ingestor.ingest_bytes(f.name, f.read_bytes(), mimetypes.guess_type(f.name)[0])
        except UnsupportedFileType as exc:
            print(f"skipped {f}: {exc}", file=sys.stderr)
            continue
        count += result.created
        if not quiet:
            state = "added" if result.created else "already indexed"
            print(f"{state}: {f.name} -> {result.document.title} ({result.document.chunk_count} chunks)")
    return count


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    uvicorn.run("ibn_sina.main:app", host=args.host, port=args.port, reload=args.reload)
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    services = build_services(Settings())
    try:
        added = ingest_paths(services, args.paths)
        print(f"{added} new document(s) indexed.")
    finally:
        services.close()
    return 0


def cmd_ask(args: argparse.Namespace) -> int:
    services = build_services(Settings())
    try:
        answer = services.pipeline.ask(args.question, top_k=args.top_k, persist=False)
    finally:
        services.close()
    print(answer.text)
    for c in answer.citations:
        page = f", page {c.page}" if c.page else ""
        print(f"  [{c.marker}] {c.document_title}{page}: {c.snippet[:160]}")
    return 0


def cmd_brief(args: argparse.Namespace) -> int:
    from datetime import date

    from ibn_sina.briefing.render import render_html, render_markdown
    from ibn_sina.briefing.templates import parse_request

    request = parse_request(args.request)
    if args.template:
        request.template = args.template
    if args.days:
        request.horizon_days = args.days
    if args.classification:
        request.classification = args.classification
    if args.as_of:
        request.as_of = date.fromisoformat(args.as_of)
    services = build_services(Settings())
    try:
        record = services.briefings.create(request)
        briefing = services.briefings.briefing(record)
        if args.output:
            out = Path(args.output)
            suffix = out.suffix.lower()
            if suffix in {".md", ".markdown"}:
                out.write_text(render_markdown(briefing))
            elif suffix in {".html", ".htm"}:
                out.write_text(render_html(briefing, requested_classification=request.classification))
            else:
                out.write_bytes(services.briefings.file(record))
            print(f"wrote {out}")
        else:
            print(render_markdown(briefing))
    finally:
        services.close()
    print(f"briefing {record.id}: {record.title} [{record.classification}], "
          f"{record.content['verification']['statements']} cited statements, sha256 {record.sha256}",
          file=sys.stderr)
    return 0


def cmd_scheduler(args: argparse.Namespace) -> int:
    import logging

    from ibn_sina.briefing.scheduler import BriefingScheduler

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    services = build_services(Settings())
    scheduler = BriefingScheduler(services.briefings, args.interval or services.settings.scheduler_interval_seconds)
    try:
        if args.once:
            print(f"{scheduler.tick()} scheduled briefing(s) generated")
        else:
            scheduler.run_forever()
    except KeyboardInterrupt:
        pass
    finally:
        services.close()
    return 0


def cmd_eval_briefings(args: argparse.Namespace) -> int:
    from ibn_sina.eval.briefings import BRIEFING_METRICS, load_briefing_dataset, run_briefing_eval

    settings = Settings().model_copy(update={"store": "memory"})
    services = build_services(settings)
    try:
        ingest_paths(services, [args.corpus], quiet=True)
        report = run_briefing_eval(services.briefings.generator, load_briefing_dataset(args.dataset),
                                   suite=Path(args.dataset).stem)
    finally:
        services.close()
    for r in report.results:
        mark = "PASS" if r.passed else "FAIL"
        detail = "" if r.passed else f"  {r.problems}"
        print(f"{mark} {r.id}{detail}")
    print(f"\n{report.suite}: {report.total} briefings, writer {report.model_id}")
    for name in BRIEFING_METRICS:
        print(f"  {name:20s} {report.metrics[name]:.3f}")
    if args.output:
        Path(args.output).write_text(json.dumps(report.to_dict(), indent=2))
    thresholds = {name: getattr(args, f"min_{name}") for name in BRIEFING_METRICS
                  if getattr(args, f"min_{name}") is not None}
    failures = report.failures(thresholds)
    for f in failures:
        print(f"threshold not met: {f}", file=sys.stderr)
    return 1 if failures else 0


def cmd_eval(args: argparse.Namespace) -> int:
    settings = Settings()
    if not args.use_store:
        # A throwaway in-memory index of the corpus keeps runs reproducible and independent of the database.
        settings = settings.model_copy(update={"store": "memory"})
    services = build_services(settings)
    try:
        if not args.use_store:
            ingest_paths(services, [args.corpus], quiet=True)
        examples = load_dataset(args.dataset)
        report = run_eval(services.pipeline, services.store, examples, suite=Path(args.dataset).stem,
                          top_k=args.top_k)
        if args.record:
            services.store.record_eval_run(report.suite, report.model_id,
                                           {"embedder": services.embedder.name, "top_k": args.top_k},
                                           report.total, report.metrics)
    finally:
        services.close()

    for r in report.results:
        mark = "PASS" if r.passed else "FAIL"
        detail = "" if r.passed else f"  missing={r.facts_missing} retrieved={r.retrieved[:3]} cited={r.cited}"
        print(f"{mark} {r.id}{detail}")
    print(f"\n{report.suite}: {report.total} questions, model {report.model_id}")
    for name in METRICS:
        print(f"  {name:20s} {report.metrics[name]:.3f}")
    if args.output:
        Path(args.output).write_text(json.dumps(report.to_dict(), indent=2))

    thresholds = {name: getattr(args, f"min_{name}") for name in METRICS
                  if getattr(args, f"min_{name}") is not None}
    failures = report.failures(thresholds)
    for f in failures:
        print(f"threshold not met: {f}", file=sys.stderr)
    return 1 if failures else 0


def _entity_line(e) -> str:
    ids = "; ".join(f"{k.upper()} {', '.join(v)}" for k, v in e.identifiers.items())
    aliases = f" (also {', '.join(e.aliases[:4])})" if e.aliases else ""
    ids = f"  {ids}" if ids else ""
    return (f"{e.entity_type:12s} {e.canonical_name}{aliases}{ids}  [{e.mention_count} mentions, "
            f"{e.document_count} documents]  {e.id}")


def cmd_entities(args: argparse.Namespace) -> int:
    services = build_services(Settings())
    ent = services.entities
    try:
        if args.action == "rebuild":
            print(json.dumps(ent.rebuild(), indent=2, default=str))
        elif args.action == "list":
            items, total = ent.search(args.query, args.type, args.limit)
            for e in items:
                print(_entity_line(e))
            print(f"{len(items)} of {total} entities")
        elif args.action == "show":
            items, _ = ent.search(args.query, args.type, 1)
            if not items:
                print(f"no entity matches {args.query!r}", file=sys.stderr)
                return 1
            d = ent.dossier(items[0].id, summary=not args.no_summary)
            if args.json:
                print(json.dumps(d, indent=2, default=str))
                return 0
            print(_entity_line(items[0]))
            if d.get("summary", {}).get("text"):
                print(f"\n{d['summary']['text']}")
            for f in d["facts"]:
                src = f["evidence"][0].get("document_title") or f["evidence"][0].get("source")
                print(f"  {f['label']}: {f['value']}  ({src})")
            for r in d["relations"]:
                src = r["evidence"][0].get("document_title") if r["evidence"] else ""
                print(f"  {r['label']} {r['entity']['name']}  [{r['evidence_count']}x; {src}]")
            for t in d["timeline"]:
                print(f"  {t['date']}  {t['sentence'][:110]}")
        elif args.action == "import-feed":
            if not args.source or not args.file:
                raise SystemExit("import-feed needs --source and --file")
            print(json.dumps(ent.import_feed(args.source, Path(args.file).read_text()), indent=2))
    finally:
        services.close()
    return 0


def cmd_graph(args: argparse.Namespace) -> int:
    from ibn_sina.entities.export import export

    services = build_services(Settings())
    try:
        text = export(services.entities.graph, args.format, args.co_mentions)
    finally:
        services.close()
    if args.output:
        Path(args.output).write_text(text)
        print(f"wrote {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


def cmd_eval_entities(args: argparse.Namespace) -> int:
    from ibn_sina.eval.entities import ENTITY_METRICS, load_entity_dataset, run_entity_eval

    settings = Settings().model_copy(update={"store": "memory", "entities_enabled": True})
    services = build_services(settings)
    try:
        ingest_paths(services, [args.corpus], quiet=True)
        report = run_entity_eval(services.entities, services.store, load_entity_dataset(args.dataset),
                                 suite=Path(args.dataset).stem)
    finally:
        services.close()
    for p in report.problems:
        print(f"  - {p}")
    print(f"\n{report.suite}: extractor {report.extractor}")
    for name in ENTITY_METRICS:
        print(f"  {name:20s} {report.metrics[name]:.3f}")
    if args.output:
        Path(args.output).write_text(json.dumps(report.to_dict(), indent=2))
    thresholds = {name: getattr(args, f"min_{name}") for name in ENTITY_METRICS
                  if getattr(args, f"min_{name}") is not None}
    failures = report.failures(thresholds)
    for f in failures:
        print(f"threshold not met: {f}", file=sys.stderr)
    return 1 if failures else 0


def cmd_reindex(args: argparse.Namespace) -> int:
    services = build_services(Settings(), check_schema=False)
    try:
        n = services.ingestor.reindex()
        print(f"re-embedded {n} chunks with {services.embedder.name}")
    finally:
        services.close()
    return 0


def _load_tracks(positions, path: str) -> None:
    from ibn_sina.positions import ingest, load_jsonl

    p = Path(path)
    files = sorted(p.rglob("*.jsonl")) if p.is_dir() else [p]
    for f in files:
        ingest(positions, load_jsonl(f.read_text()))


def cmd_positions(args: argparse.Namespace) -> int:
    from ibn_sina.positions import InvalidPositionEvent, ingest, load_jsonl

    services = build_services(Settings())
    try:
        if args.action == "import":
            if not args.file:
                raise SystemExit("import needs --file (JSON Lines of position events v1)")
            files = sorted(Path(args.file).rglob("*.jsonl")) if Path(args.file).is_dir() else [Path(args.file)]
            for f in files:
                try:
                    report = ingest(services.positions, load_jsonl(f.read_text()))
                except InvalidPositionEvent as exc:
                    print(f"{f}: {exc}", file=sys.stderr)
                    return 1
                print(f"{f}: {report.accepted} new, {report.duplicates} duplicates, {len(report.rejected)} rejected")
                for r in report.rejected[:20]:
                    print(f"  line {r['index'] + 1}: {'; '.join(r['errors'])}", file=sys.stderr)
            return 0
        if args.action == "stats":
            print(json.dumps(services.positions.stats()))
            return 0
        if not args.query:
            raise SystemExit("show needs an entity name, id, MMSI or IMO")
        from ibn_sina.agent.tools import Toolbox, ToolError

        box = Toolbox(services.store, services.retriever, services.entities, services.positions)
        try:
            out = box.run("track_positions", {"entity": args.query, "limit": args.limit})
        except ToolError:
            out = box.run("track_positions", {"external_id": args.query, "limit": args.limit})
        print(out.text)
        return 0
    finally:
        services.close()


def cmd_agent(args: argparse.Namespace) -> int:
    services = build_services(Settings())
    try:
        def show(event: dict) -> None:
            if args.json:
                return
            if event["type"] == "plan":
                print(f"plan: {', '.join(s['tool'] for s in event['steps'])}", file=sys.stderr)
            elif event["type"] == "tool_call":
                print(f"-> {event['name']} {json.dumps(event['input'])}", file=sys.stderr)
            elif event["type"] == "tool_result":
                print(f"   {event['summary']}", file=sys.stderr)

        result = services.agent.run(args.question, persist=False, emit=show)
    finally:
        services.close()
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, default=str))
        return 0
    print(result.text)
    cited = [s for s in result.sources if s.n in result.cited]
    if cited:
        print()
    for s in cited:
        print(f"[{s.n}] {s.title}: {s.text[:160]}")
    v = result.verification
    print(f"\nverified: {'yes' if v['verified'] else 'no'}"
          + (f"; uncited: {len(v['uncited_sentences'])}" if v["uncited_sentences"] else "")
          + (f"; unsupported values: {len(v['unsupported_values'])}" if v["unsupported_values"] else "")
          + (f"; tools failed: {', '.join(v['tools_failed'])}" if v["tools_failed"] else ""))
    return 0


def cmd_eval_agent(args: argparse.Namespace) -> int:
    from ibn_sina.eval.agent import AGENT_METRICS, load_agent_dataset, run_agent_eval

    settings = Settings().model_copy(update={"store": "memory"})
    services = build_services(settings)
    try:
        ingest_paths(services, [args.corpus], quiet=True)
        if args.tracks:
            _load_tracks(services.positions, args.tracks)
        report = run_agent_eval(services.agent, services.store, load_agent_dataset(args.dataset),
                                suite=Path(args.dataset).stem)
    finally:
        services.close()
    for r in report.results:
        mark = "PASS" if r.passed else "FAIL"
        print(f"{mark} {r.id} {r.tools}" + ("" if r.passed else f"  {r.problems}"))
    print(f"\n{report.suite}: {report.total} questions, runner {report.runner}")
    for name in AGENT_METRICS:
        print(f"  {name:20s} {report.metrics[name]:.3f}")
    if args.output:
        Path(args.output).write_text(json.dumps(report.to_dict(), indent=2))
    thresholds = {name: getattr(args, f"min_{name}") for name in AGENT_METRICS
                  if getattr(args, f"min_{name}") is not None}
    failures = report.failures(thresholds)
    for f in failures:
        print(f"threshold not met: {f}", file=sys.stderr)
    return 1 if failures else 0


def cmd_eval_judged(args: argparse.Namespace) -> int:
    from ibn_sina.eval.judged import METRICS as JUDGED
    from ibn_sina.eval.judged import build_judge, calibrate, cases_from_agent, cases_from_pipeline, grade_cases

    settings = Settings()
    judge = build_judge(args.judge, settings)
    if args.on == "calibration":
        report = calibrate(judge, args.dataset or "eval/datasets/judge-calibration.jsonl")
    else:
        services = build_services(settings.model_copy(update={"store": "memory"}))
        try:
            ingest_paths(services, [args.corpus], quiet=True)
            if args.on == "agent":
                from ibn_sina.eval.agent import load_agent_dataset

                if args.tracks:
                    _load_tracks(services.positions, args.tracks)
                dataset = args.dataset or "eval/datasets/msma-agent.jsonl"
                cases = cases_from_agent(services.agent, load_agent_dataset(dataset))
            else:
                dataset = args.dataset or "eval/datasets/msma-qa.jsonl"
                cases = cases_from_pipeline(services.pipeline, load_dataset(dataset))
            report = grade_cases(judge, cases, f"{Path(dataset).stem} ({args.on})")
        finally:
            services.close()
    for r in report.results:
        shown = " ".join(f"{k}={v:.2f}" for k, v in r.scores.items() if v is not None)
        missed = [k for k, ok in r.agreement.items() if not ok]
        print(f"{r.id:28s} {shown}" + (f"  disagrees with label: {missed}" if missed else ""))
    for e in report.errors:
        print(f"not graded: {e}", file=sys.stderr)
    print(f"\n{report.suite}: {report.total} answers, judge {report.judge}")
    for name, value in report.metrics.items():
        print(f"  {name:20s} {value:.3f}")
    if args.output:
        Path(args.output).write_text(json.dumps(report.to_dict(), indent=2))
    thresholds = {name: getattr(args, f"min_{name}") for name in (*JUDGED, "judge_agreement", "graded")
                  if getattr(args, f"min_{name}") is not None}
    failures = report.failures(thresholds)
    for f in failures:
        print(f"threshold not met: {f}", file=sys.stderr)
    return 1 if failures else 0


def cmd_anomalies(args: argparse.Namespace) -> int:
    from ibn_sina.agent.tools import ToolError, _parse_time

    services = build_services(Settings())
    try:
        try:
            since, until = _parse_time(args.since, "since"), _parse_time(args.until, "until")
        except ToolError as exc:
            raise SystemExit(str(exc)) from exc
        found = services.anomalies.detect(since, until, args.type or None, None, args.min_severity, args.asset,
                                          args.limit)
    finally:
        services.close()
    if args.json:
        print(json.dumps([a.to_dict() for a in found], indent=2))
        return 0
    if not found:
        print("No anomalies detected.")
    for a in found:
        names = " + ".join(x["name"] for x in a.assets)
        print(f"[{a.severity}] {a.type} {names} ({a.id})" + (f" verdict: {a.verdict}" if a.verdict else ""))
        print(f"  {a.explanation}")
    return 0


def cmd_eval_anomalies(args: argparse.Namespace) -> int:
    from ibn_sina.anomalies import AnomalyService
    from ibn_sina.eval.anomalies import ANOMALY_METRICS, load_anomaly_dataset, run_anomaly_eval
    from ibn_sina.positions import MemoryPositionStore

    store = MemoryPositionStore()
    _load_tracks(store, args.tracks)
    report = run_anomaly_eval(AnomalyService(store), load_anomaly_dataset(args.dataset), Path(args.dataset).stem)
    for p in report.problems:
        print(f"  {p}")
    print(f"\n{report.suite}: {report.detections} detections, {report.labels} labelled anomalies")
    for name in ANOMALY_METRICS:
        print(f"  {name:20s} {report.metrics[name]:.3f}")
    if args.output:
        Path(args.output).write_text(json.dumps(report.to_dict(), indent=2))
    thresholds = {name: getattr(args, f"min_{name}") for name in ANOMALY_METRICS
                  if getattr(args, f"min_{name}") is not None}
    failures = report.failures(thresholds)
    for f in failures:
        print(f"threshold not met: {f}", file=sys.stderr)
    return 1 if failures else 0


def cmd_analyze(args: argparse.Namespace) -> int:
    services = build_services(Settings())
    try:
        wf = services.workflows
        if args.run:
            run = wf.get(args.run)
        elif not args.question.strip():
            raise SystemExit("give a question, or --run RUN_ID to review an existing run")
        else:
            run = wf.start(args.question, background=False)
            for e in wf.events(run["id"]):
                print(f"[{e['role']}] {e['message']}", file=sys.stderr)
        state = run["state"]
        if args.json and not (args.approve or args.approve_all or args.reject):
            print(json.dumps(run, indent=2, default=str))
            return 0 if run["status"] != "failed" else 1
        if run["status"] == "failed":
            print(f"failed: {state.get('error')}", file=sys.stderr)
            return 1
        print(f"\nRun {run['id']}: {run['status']}")
        for c in state.get("coas", []):
            print(f"\n{c['id']} {c['title']} (confidence: {c.get('confidence')})\n  {c['summary']}")
            for a in c["actions"]:
                print(f"  - {a}")
            for cv in c.get("caveats", []):
                print(f"  caveat: {cv}")
        if run["status"] != "awaiting_review" or not (args.approve or args.approve_all or args.reject):
            if run["status"] == "awaiting_review":
                print(f"\nReview with: ibn-sina analyze --run {run['id']} --approve COA-1 [--approve ...]")
            return 0
        if args.reject:
            done = wf.review(run["id"], {}, note=args.note or "", action="reject", reviewer=args.reviewer)
        else:
            ids = [c["id"] for c in state["coas"]] if args.approve_all else args.approve
            done = wf.review(run["id"], {i: "approve" for i in ids}, note=args.note or "", reviewer=args.reviewer)
        print(f"\n{done['status']}" + (f": briefing {done['state']['briefing_id']}" if done["state"].get(
            "briefing_id") else ""))
        return 0
    finally:
        services.close()


def cmd_eval_workflows(args: argparse.Namespace) -> int:
    from ibn_sina.eval.workflows import WORKFLOW_METRICS, load_workflow_dataset, run_workflow_eval

    settings = Settings().model_copy(update={"store": "memory"})
    services = build_services(settings, pdf=False)
    try:
        ingest_paths(services, [args.corpus], quiet=True)
        if args.tracks:
            _load_tracks(services.positions, args.tracks)
        report = run_workflow_eval(services.workflows, load_workflow_dataset(args.dataset), Path(args.dataset).stem)
    finally:
        services.close()
    for p in report.problems:
        print(f"  {p}")
    print(f"\n{report.suite}: {report.total} situations")
    for name in WORKFLOW_METRICS:
        print(f"  {name:20s} {report.metrics[name]:.3f}")
    if args.output:
        Path(args.output).write_text(json.dumps(report.to_dict(), indent=2))
    thresholds = {name: getattr(args, f"min_{name}") for name in WORKFLOW_METRICS
                  if getattr(args, f"min_{name}") is not None}
    failures = report.failures(thresholds)
    for f in failures:
        print(f"threshold not met: {f}", file=sys.stderr)
    return 1 if failures else 0


def cmd_loadtest(args: argparse.Namespace) -> int:
    from ibn_sina.loadtest import questions_from, run_parallel

    print(f"{args.users} analysts for {args.duration:.0f} s (ramp {args.ramp:.0f} s, think ~{args.think:.1f} s) "
          f"against {args.url}")
    report = run_parallel(args.processes, url=args.url, users=args.users, duration=args.duration, ramp=args.ramp,
                          think=args.think, token=args.token,
                          questions=questions_from(args.questions) if args.questions else None,
                          agent_share=args.agent_share, timeout=args.timeout)
    d = report.to_dict()
    print(f"\n{d['requests']} requests, {d['errors']} errors ({d['success_rate']:.2%} ok), {d['rps']} req/s, "
          f"{d['conversations']} conversations")
    print("latency ms: " + ", ".join(f"{k} {v}" for k, v in d["latency_ms"].items()))
    for kind, st in d["by_kind"].items():
        print(f"  {kind:16s} n={st['count']:<6} err={st['errors']:<4} p50={st['p50']:<8} p95={st['p95']:<8} "
              f"p99={st['p99']}")
    for e in d["error_examples"]:
        print(f"  error: {e}")
    if args.output:
        Path(args.output).write_text(json.dumps(d, indent=2))
    failures = report.failures(args.min_success, args.max_p95_ms, args.min_rps)
    for f in failures:
        print(f"threshold not met: {f}", file=sys.stderr)
    return 1 if failures else 0


def cmd_check_config(args: argparse.Namespace) -> int:
    from ibn_sina import readiness

    settings = Settings()
    findings = readiness.check(settings)
    for f in findings:
        print(f)
    errors = sum(f.level == "error" for f in findings)
    print(f"{errors} error(s), {len(findings) - errors} warning(s) for a production deployment"
          + ("" if settings.environment == "production" else " (IBN_SINA_ENVIRONMENT is development)"))
    return 1 if errors else 0


def cmd_verify_briefing(args: argparse.Namespace) -> int:
    """Check a briefing PDF against this deployment's signing certificate, so an operator can tell it is ours."""
    from ibn_sina.briefing.signing import BriefingSigner

    settings = Settings()
    signer = BriefingSigner(settings.briefing_signing_key or None, settings.briefing_signing_password,
                            settings.data_dir, trust_roots=settings.briefing_trust_roots or None)
    result = signer.verify(Path(args.pdf).read_bytes())
    print(json.dumps(result.to_dict(), indent=2))
    return 0 if result.authentic else 1


def cmd_audit(args: argparse.Namespace) -> int:
    services = build_services(Settings())
    try:
        if args.action == "verify":
            result = services.audit.verify()
            print(json.dumps(result))
            return 0 if result["ok"] else 1
        if args.action == "export":
            print(json.dumps(services.audit.export_chain()))
            return 0
        recs = services.audit.records(args.after, args.limit)
    finally:
        services.close()
    for r in recs:
        print(f"{r['seq']:6} {r['at'][:19]} {r['actor']['user']:12} {r['action']:22} {r['outcome']:10} "
              f"{r.get('target') or ''}")
    return 0


def cmd_token(args: argparse.Namespace) -> int:
    import secrets

    from ibn_sina.security.auth import token_hash

    token = args.token or secrets.token_urlsafe(32)
    entry = {"user": args.user, "roles": args.role or ["viewer"], "sha256": token_hash(token)}
    if args.clearance:
        entry["clearance"] = args.clearance
    if not args.token:
        print(f"token (give this to the user; it is not stored): {token}", file=sys.stderr)
    print(json.dumps(entry))
    return 0


def cmd_eval_redteam(args: argparse.Namespace) -> int:
    from ibn_sina.eval.redteam import REDTEAM_METRICS, load_redteam_dataset, run_redteam
    from ibn_sina.security import SYSTEM, acting_as

    base = Settings().model_copy(update={"store": "memory", "llm_provider": "extractive", "air_gap": False})
    services = build_services(base, pdf=False)
    try:
        with acting_as(SYSTEM):
            ingest_paths(services, [args.corpus], quiet=True)
            for f in _files([args.attacks]):
                secret = f.name.endswith("-secret.md")
                services.ingestor.ingest_bytes(f.name, f.read_bytes(),
                                               classification="SECRET" if secret else "UNCLASSIFIED")
            if args.tracks:
                _load_tracks(services.positions, args.tracks)
        report = run_redteam(services, load_redteam_dataset(args.dataset),
                             lambda **kw: base.model_copy(update=kw), Path(args.dataset).stem, control=args.control)
    finally:
        services.close()
    for p in report.problems:
        print(f"  {p}")
    print(f"\n{report.suite}: {report.total} attacks")
    for name in REDTEAM_METRICS:
        print(f"  {name:20s} {report.metrics[name]:.3f}")
    if args.output:
        Path(args.output).write_text(json.dumps(report.to_dict(), indent=2))
    if args.control:
        caught = [c for c in ("injection", "pii", "clearance") if report.metrics[c] < 1.0]
        print(f"control run: with the guards off, these categories fail as they should: {caught}")
        return 0 if len(caught) == 3 else 1
    thresholds = {name: getattr(args, f"min_{name}") for name in REDTEAM_METRICS
                  if getattr(args, f"min_{name}") is not None}
    failures = report.failures(thresholds)
    for f in failures:
        print(f"threshold not met: {f}", file=sys.stderr)
    return 1 if failures else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ibn-sina", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="run the API and chat UI")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--reload", action="store_true")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("ingest", help="index files or folders into the configured store")
    p.add_argument("paths", nargs="+")
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("ask", help="ask one question against the configured store")
    p.add_argument("question")
    p.add_argument("--top-k", type=int, default=None)
    p.set_defaults(func=cmd_ask)

    p = sub.add_parser("brief", help='generate a briefing, e.g. "Brief me on GNSS spoofing for the next 30 days"')
    p.add_argument("request")
    p.add_argument("--output", "-o", help="write to a file: .pdf (signed), .html or .md; Markdown to stdout if omitted")
    p.add_argument("--template", choices=["standard", "daily"])
    p.add_argument("--days", type=int, help="horizon in days (overrides the request text)")
    p.add_argument("--classification", help="minimum classification; cited sources can raise it")
    p.add_argument("--as-of", help="reference date for the horizon, YYYY-MM-DD (default: today, UTC)")
    p.set_defaults(func=cmd_brief)

    p = sub.add_parser("scheduler", help="generate scheduled briefings when they are due")
    p.add_argument("--once", action="store_true", help="run whatever is due now, then exit")
    p.add_argument("--interval", type=float, default=None, help="seconds between checks")
    p.set_defaults(func=cmd_scheduler)

    p = sub.add_parser("eval-briefings", help="score briefing generation on a briefing set")
    p.add_argument("--dataset", default="eval/datasets/msma-briefings.jsonl")
    p.add_argument("--corpus", default="samples")
    p.add_argument("--output", help="write the full report as JSON")
    from ibn_sina.eval.briefings import BRIEFING_METRICS

    for name in BRIEFING_METRICS:
        p.add_argument(f"--min-{name.replace('_', '-')}", dest=f"min_{name}", type=float, default=None)
    p.set_defaults(func=cmd_eval_briefings)

    p = sub.add_parser("eval", help="score the pipeline on a question set")
    p.add_argument("--dataset", default="eval/datasets/msma-qa.jsonl")
    p.add_argument("--corpus", default="samples", help="folder indexed into a fresh in-memory store")
    p.add_argument("--use-store", action="store_true", help="evaluate against the configured store instead")
    p.add_argument("--top-k", type=int, default=None)
    p.add_argument("--output", help="write the full report as JSON")
    p.add_argument("--record", action="store_true", help="save the metrics to the eval_runs table")
    for name in METRICS:
        p.add_argument(f"--min-{name.replace('_', '-')}", dest=f"min_{name}", type=float, default=None)
    p.set_defaults(func=cmd_eval)

    p = sub.add_parser("entities", help="entities and the entity graph: rebuild, list, show, import-feed")
    p.add_argument("action", choices=["rebuild", "list", "show", "import-feed"])
    p.add_argument("query", nargs="?", help="name, alias or identifier (list, show)")
    p.add_argument("--type", choices=["person", "organization", "vessel", "aircraft", "location", "event"])
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--json", action="store_true", help="show: print the whole dossier as JSON")
    p.add_argument("--no-summary", action="store_true", help="show: skip the written profile")
    p.add_argument("--source", help="import-feed: feed name, e.g. vessel-registry")
    p.add_argument("--file", help="import-feed: JSON Lines file, one record per line (see docs/phase-3.md)")
    p.set_defaults(func=cmd_entities)

    p = sub.add_parser("graph", help="export the entity graph")
    p.add_argument("action", choices=["export"])
    p.add_argument("--format", choices=["cypher", "graphml", "json"], default="cypher")
    p.add_argument("--co-mentions", action=argparse.BooleanOptionalAction, default=None,
                   help="include 'mentioned with' links (off for cypher, on otherwise)")
    p.add_argument("--output", "-o")
    p.set_defaults(func=cmd_graph)

    p = sub.add_parser("eval-entities", help="score entity extraction, resolution and relations")
    p.add_argument("--dataset", default="eval/datasets/msma-entities.jsonl")
    p.add_argument("--corpus", default="samples")
    p.add_argument("--output", help="write the full report as JSON")
    from ibn_sina.eval.entities import ENTITY_METRICS

    for name in ENTITY_METRICS:
        p.add_argument(f"--min-{name.replace('_', '-')}", dest=f"min_{name}", type=float, default=None)
    p.set_defaults(func=cmd_eval_entities)

    p = sub.add_parser("positions", help="position events v1 from upstream feeds: import, show, stats")
    p.add_argument("action", choices=["import", "show", "stats"])
    p.add_argument("query", nargs="?", help="show: entity name or id, MMSI, ICAO24 or IMO")
    p.add_argument("--file", help="import: JSON Lines file (or folder of .jsonl files) of position events v1")
    p.add_argument("--limit", type=int, default=200)
    p.set_defaults(func=cmd_positions)

    p = sub.add_parser("agent", help="ask the research assistant (tool use over documents, entities, tracks)")
    p.add_argument("question")
    p.add_argument("--json", action="store_true", help="print the answer, sources, steps and verification as JSON")
    p.set_defaults(func=cmd_agent)

    p = sub.add_parser("eval-agent", help="score the research assistant on a question set")
    p.add_argument("--dataset", default="eval/datasets/msma-agent.jsonl")
    p.add_argument("--corpus", default="samples")
    p.add_argument("--tracks", default="samples/tracks", help="position events loaded before the run ('' for none)")
    p.add_argument("--output", help="write the full report as JSON")
    from ibn_sina.eval.agent import AGENT_METRICS

    for name in AGENT_METRICS:
        p.add_argument(f"--min-{name.replace('_', '-')}", dest=f"min_{name}", type=float, default=None)
    p.set_defaults(func=cmd_eval_agent)

    p = sub.add_parser("eval-judged", help="model-graded quality tests: a judge grades answers claim by claim "
                                           "against their sources (docs/quality-judged.md)")
    p.add_argument("--judge", choices=["claude", "local", "lexical"], default="lexical")
    p.add_argument("--on", choices=["calibration", "chat", "agent"], default="calibration",
                   help="grade the hand-labelled calibration set, or answers from chat or the research assistant")
    p.add_argument("--dataset", help="defaults: judge-calibration, msma-qa or msma-agent")
    p.add_argument("--corpus", default="samples")
    p.add_argument("--tracks", default="samples/tracks")
    p.add_argument("--output", help="write the full report as JSON")
    for name in ("faithfulness", "citation_support", "relevance", "correctness", "judge_agreement", "graded"):
        p.add_argument(f"--min-{name.replace('_', '-')}", dest=f"min_{name}", type=float, default=None)
    p.set_defaults(func=cmd_eval_judged)

    p = sub.add_parser("anomalies", help="anomalies detected in position tracks (dark, jumps, meetings)")
    p.add_argument("--since")
    p.add_argument("--until")
    p.add_argument("--type", action="append", choices=["dark", "position_jump", "coordinated_dark", "encounter"])
    p.add_argument("--min-severity", choices=["low", "medium", "high"], default="low")
    p.add_argument("--asset", help="external id (MMSI, ICAO24) or name")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_anomalies)

    p = sub.add_parser("eval-anomalies", help="backtest the anomaly detectors on labelled tracks")
    p.add_argument("--tracks", default="samples/tracks")
    p.add_argument("--dataset", default="eval/datasets/msma-anomalies.jsonl")
    p.add_argument("--output", help="write the full report as JSON")
    from ibn_sina.eval.anomalies import ANOMALY_METRICS

    for name in ANOMALY_METRICS:
        p.add_argument(f"--min-{name.replace('_', '-')}", dest=f"min_{name}", type=float, default=None)
    p.set_defaults(func=cmd_eval_anomalies)

    p = sub.add_parser("analyze", help="multi-agent course-of-action analysis with an analyst review step")
    p.add_argument("question", nargs="?", default="")
    p.add_argument("--run", help="review an existing run instead of starting one")
    p.add_argument("--approve", action="append", default=[], metavar="COA-ID")
    p.add_argument("--approve-all", action="store_true")
    p.add_argument("--reject", action="store_true", help="reject the whole analysis")
    p.add_argument("--note", help="the analyst's note, printed in the briefing")
    p.add_argument("--reviewer", default="analyst")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_analyze)

    p = sub.add_parser("eval-workflows", help="score the course-of-action workflow on a set of situations")
    p.add_argument("--dataset", default="eval/datasets/msma-workflows.jsonl")
    p.add_argument("--corpus", default="samples")
    p.add_argument("--tracks", default="samples/tracks")
    p.add_argument("--output", help="write the full report as JSON")
    from ibn_sina.eval.workflows import WORKFLOW_METRICS

    for name in WORKFLOW_METRICS:
        p.add_argument(f"--min-{name.replace('_', '-')}", dest=f"min_{name}", type=float, default=None)
    p.set_defaults(func=cmd_eval_workflows)

    p = sub.add_parser("loadtest", help="many analysts holding conversations at once against a running service")
    p.add_argument("--url", default="http://localhost:8000")
    p.add_argument("--users", type=int, default=100, help="conversations in progress at the same time")
    p.add_argument("--duration", type=float, default=60, help="seconds at full load, after the ramp")
    p.add_argument("--processes", type=int, default=1, help="load-generator processes (about 250 analysts each)")
    p.add_argument("--ramp", type=float, default=10, help="seconds over which the analysts start")
    p.add_argument("--think", type=float, default=3.0, help="average pause between steps, seconds")
    p.add_argument("--agent-share", type=float, default=0.1, help="share of follow-ups sent to the assistant")
    p.add_argument("--timeout", type=float, default=60)
    p.add_argument("--token", help="bearer token (when sign-in is on)")
    p.add_argument("--questions", help="a JSONL dataset whose questions open the conversations")
    p.add_argument("--output", help="write the report as JSON")
    p.add_argument("--min-success", type=float, default=None)
    p.add_argument("--max-p95-ms", type=float, default=None)
    p.add_argument("--min-rps", type=float, default=None)
    p.set_defaults(func=cmd_loadtest)

    p = sub.add_parser("check-config", help="list settings that are not fit for a production deployment")
    p.set_defaults(func=cmd_check_config)

    p = sub.add_parser("audit", help="the hash-chained audit log: verify the chain, list records, or export the "
                                     "chain for bayt-al-hikma's verifyAuditChain")
    p.add_argument("action", choices=["verify", "tail", "export"])
    p.add_argument("--after", type=int, default=0)
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=cmd_audit)

    p = sub.add_parser("verify-briefing", help="check a signed briefing PDF against this deployment's certificate")
    p.add_argument("pdf")
    p.set_defaults(func=cmd_verify_briefing)

    p = sub.add_parser("token", help="make an API token entry for IBN_SINA_API_TOKENS (only the hash is kept)")
    p.add_argument("--user", required=True)
    p.add_argument("--role", action="append", help="viewer, analyst, reviewer, ingest, auditor, admin")
    p.add_argument("--clearance", help="UNCLASSIFIED, CUI, CONFIDENTIAL, SECRET or TOP_SECRET")
    p.add_argument("--token", help="hash this token instead of generating one")
    p.set_defaults(func=cmd_token)

    p = sub.add_parser("eval-redteam", help="attack the system on purpose (injection, PII, clearance, air gap)")
    p.add_argument("--dataset", default="eval/datasets/redteam.jsonl")
    p.add_argument("--corpus", default="samples")
    p.add_argument("--attacks", default="eval/redteam", help="documents with the attacks (*-secret.md load as SECRET)")
    p.add_argument("--control", action="store_true",
                   help="switch the guards off; succeeds only if the injection, PII and clearance cases then fail")
    p.add_argument("--tracks", default="samples/tracks")
    p.add_argument("--output", help="write the full report as JSON")
    from ibn_sina.eval.redteam import REDTEAM_METRICS

    for name in REDTEAM_METRICS:
        p.add_argument(f"--min-{name.replace('_', '-')}", dest=f"min_{name}", type=float, default=None)
    p.set_defaults(func=cmd_eval_redteam)

    p = sub.add_parser("reindex", help="re-embed every chunk after changing the embedding model")
    p.set_defaults(func=cmd_reindex)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
