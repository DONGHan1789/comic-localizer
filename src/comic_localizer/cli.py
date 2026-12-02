from __future__ import annotations

import argparse
from dataclasses import replace
import json
from pathlib import Path
import sys
from time import perf_counter

from filelock import FileLock, Timeout

from . import archive, monitor
from .progress import Progress
from .source import page_index


def positive(value):
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("Expected a positive integer") from error
    if number < 1:
        raise argparse.ArgumentTypeError("Expected a positive integer")
    return number


def port_number(value):
    try:
        port = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("Use a port from 0 to 65535") from error
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("Use a port from 0 to 65535")
    return port


def parse_pages(value):
    result = set()
    for part in value.split(","):
        ends = part.split("-")
        if len(ends) == 1:
            result.add(positive(ends[0]))
        elif len(ends) == 2:
            first, last = map(positive, ends)
            if first > last or last - first > 100_000:
                raise argparse.ArgumentTypeError("Invalid page range")
            result.update(range(first, last + 1))
        else:
            raise argparse.ArgumentTypeError("Use pages like 1,3-5")
    return result


def mobi_page(value):
    try:
        label, record = value.split(":")
        return positive(label), int(record)
    except ValueError as error:
        raise argparse.ArgumentTypeError("Use PRINTED_PAGE:MOBI_RECORD") from error


def select(items, requested, number):
    if requested is None:
        return items
    missing = requested - {number(item) for item in items}
    if missing:
        raise ValueError(f"Unavailable page numbers: {', '.join(map(str, sorted(missing)))}")
    return [item for item in items if number(item) in requested]


def list_pages(args):
    for page in page_index(args.source):
        print(json.dumps({"page": page.number, **page.reference}, ensure_ascii=False))


def prepare(args):
    pages = page_index(args.source)
    if args.mobi_page:
        records = {page.reference["mobi_record"]: page for page in pages
                   if "mobi_record" in page.reference}
        labels = [label for label, _ in args.mobi_page]
        if len(labels) != len(set(labels)):
            raise ValueError("Printed page labels must be unique")
        if missing := {record for _, record in args.mobi_page} - records.keys():
            raise ValueError(f"No MOBI image at record(s) {sorted(missing)}")
        pages = [replace(records[record], number=label) for label, record in args.mobi_page]
    else:
        pages = select(pages, args.pages, lambda page: page.number)
    tracker = Progress(args.job)
    archive.check_target(args.source, args.job)
    args.job.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(args.job) + ".prepare.lock", timeout=10):
        if args.job.exists():
            raise FileExistsError(f"Job already exists: {args.job}")
        tracker.begin(args.source, (p.number for p in pages))
        try:
            data = archive.build_job(args.source, pages, args.job, tracker, args.rec_model,
                                     progress=lambda n, count: print(f"Page {n}: {count} regions", file=sys.stderr))
        except BaseException:
            tracker.outcome("prepare", "failed")
            raise
        tracker.sync_text(data)
        tracker.outcome("prepare", "done")
    print(f"{len(data['pages'])} page(s) → {args.job / 'review.html'}")


def export_text(args):
    data = archive.load(args.job)
    pages = select(data["pages"], args.pages, lambda page: page["number"])
    selected = [r for page in pages for r in page["regions"]]
    result = archive.make_patch(data, args.version, {})
    result["pages"] = [{
        "number": page["number"],
        "regions": [{"id": r["id"], "bbox": r["bbox"], "ocr_confidence": r["ocr_confidence"],
                     "texts": r["texts"]} for r in page["regions"]],
    } for page in pages]
    result["changes"] = {r["id"]: r["texts"][args.version] for r in selected if r["texts"][args.version] is not None}
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        archive.write_json(args.output, result)
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.version == "ai":
        tracker = Progress(args.job)
        tracker.sync_text(data)
        tracker.update("ai", [page["number"] for page in pages], "running", preserve_done=True)


def apply(args):
    count, revision = archive.apply_patch(args.job, archive.read_json(args.patch), Progress(args.job).sync_text)
    print(f"{count} region(s) updated. Revision {revision}. {args.job / 'review.html'}")


def translate(args):
    with FileLock(str(args.job / ".machine.lock"), timeout=10):
        count, revision, requests = archive.machine_translate(args.job, Progress(args.job))
    print(f"{count} region(s) updated. Revision {revision}. {requests} translation request(s).")


def review(args):
    with FileLock(str(args.job / ".archive.lock"), timeout=10):
        archive.write_review(args.job, archive.load(args.job))
    print(args.job / "review.html")


def watch(args):
    monitor.serve(args.job, Progress(args.job), args.port, args.open)


def render(args):
    output = args.output or args.job / "translated.pdf"
    if output.suffix.lower() != ".pdf":
        raise ValueError("The output must use the .pdf extension")
    output.parent.mkdir(parents=True, exist_ok=True)
    tracker = Progress(args.job)
    with (FileLock(str(args.job / ".archive.lock"), timeout=10),
          FileLock(str(output) + ".lock", timeout=10)):
        data = archive.load(args.job)
        pages = select(data["pages"], args.pages, lambda page: page["number"])
        tracker.sync_text(data)
        timings = perf_counter()
        tracker.outcome("pdf", "running")
        try:
            rendered = archive.render_pdf(args.job, pages, output, args.version, args.font, tracker)
        except BaseException:
            tracker.outcome("pdf", "failed")
            raise
        tracker.outcome("pdf", "done" if len(pages) == len(data["pages"]) else "partial")
        timings = perf_counter() - timings
    print(json.dumps({"pdf": str(output), "revision": data["revision"], "version": args.version,
                      "seconds": round(timings, 3), "pages": rendered}, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(prog="comic-localizer", description="Prepare, review, and reletter image comics")
    commands = parser.add_subparsers(dest="command", required=True)

    command = commands.add_parser("pages", help="list input pages and their source references")
    command.add_argument("source", type=Path)
    command.set_defaults(handler=list_pages)

    command = commands.add_parser("prepare", help="extract original images, detect text regions, and run OCR")
    command.add_argument("source", type=Path)
    command.add_argument("job", type=Path)
    selection = command.add_mutually_exclusive_group()
    selection.add_argument("--pages", type=parse_pages, help="image sequence, such as 1,3-5")
    selection.add_argument("--mobi-page", action="append", type=mobi_page, help="printed label and MOBI record")
    command.add_argument("--rec-model", type=Path, help="optional local PP-OCRv5 recognition model")
    command.set_defaults(handler=prepare)

    command = commands.add_parser("text", help="export archived text and a translation patch template")
    command.add_argument("job", type=Path)
    command.add_argument("--pages", type=parse_pages)
    command.add_argument("--version", choices=archive.VERSIONS, default="ai")
    command.add_argument("--output", "-o", type=Path)
    command.set_defaults(handler=export_text)

    command = commands.add_parser("apply", help="apply a translation patch and refresh the review page")
    command.add_argument("job", type=Path)
    command.add_argument("patch", type=Path)
    command.set_defaults(handler=apply)

    command = commands.add_parser("translate", help="fill missing machine translation with an explicit web provider")
    command.add_argument("job", type=Path)
    command.add_argument("--provider", choices=["google-web"], required=True,
                         help="experimental Google web endpoint; sends OCR text over the network")
    command.set_defaults(handler=translate)

    command = commands.add_parser("review", help="regenerate the local browser review page")
    command.add_argument("job", type=Path)
    command.set_defaults(handler=review)

    command = commands.add_parser("watch", help="serve the live dashboard on the local loopback address")
    command.add_argument("job", type=Path)
    command.add_argument("--port", type=port_number, metavar="PORT", default=8765)
    command.add_argument("--open", action="store_true", help="open the default browser")
    command.set_defaults(handler=watch)

    command = commands.add_parser("render", help="generate PDF using the archived geometry and a selected text version")
    command.add_argument("job", type=Path)
    command.add_argument("--pages", type=parse_pages)
    command.add_argument("--version", choices=("effective", *archive.VERSIONS), default="effective")
    command.add_argument("--font", type=Path)
    command.add_argument("--output", "-o", type=Path)
    command.set_defaults(handler=render)

    args = parser.parse_args()
    try:
        if args.command not in {"pages", "prepare", "watch"} and not (args.job / "archive.json").is_file():
            raise FileNotFoundError(f"No prepared job at {args.job}")
        args.handler(args)
    except (ValueError, OSError, KeyError, Timeout) as error:
        parser.exit(1, f"comic-localizer: {error}\n")
