"""Command line: ``ibn-sina serve | ingest | ask | brief | scheduler | eval | eval-briefings | reindex``."""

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


def cmd_reindex(args: argparse.Namespace) -> int:
    services = build_services(Settings(), check_schema=False)
    try:
        n = services.ingestor.reindex()
        print(f"re-embedded {n} chunks with {services.embedder.name}")
    finally:
        services.close()
    return 0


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

    p = sub.add_parser("reindex", help="re-embed every chunk after changing the embedding model")
    p.set_defaults(func=cmd_reindex)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
