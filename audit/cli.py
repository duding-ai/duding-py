"""Command line for the response-time audit.  Run:  python -m audit --help

This tool only records and reports. It never sends an inquiry and never
visits a website: you send the inquiries yourself and type in the times.
"""
import argparse
import os
import sys
from typing import List, Optional

from audit.report import build_report_html
from audit.store import DATA_DIR, AuditError, AuditStore, format_hours, format_local, slugify

DEFAULT_REPORTS_DIR = os.path.join(DATA_DIR, "reports")


def _fmt_row(b) -> str:
    hours = b.hours_to_reply
    when = format_hours(hours) if hours is not None else ""
    return f"{b.id:<32} {b.status:<9} {when:<14} {b.reply_channel or b.sent_channel}"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m audit",
                                description="Record how fast businesses reply to a new inquiry, "
                                            "and make a one-page report for each.")
    p.add_argument("--data", help="data file (default: audit/data/audit_data.json, or env AUDIT_DATA)")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("import-targets", help="load businesses from a CSV (name, website, contact_form_url)")
    s.add_argument("csv_file")

    s = sub.add_parser("mark-sent", help="record that you sent an inquiry")
    s.add_argument("business", help="id or exact name")
    s.add_argument("--at", help='when, e.g. "2026-12-16 14:30" (your local time). Default: now')
    s.add_argument("--channel", default="", help='how you sent it (default: "contact form")')
    s.add_argument("--force", action="store_true", help="replace an existing sent time")

    s = sub.add_parser("mark-reply", help="record that the first reply arrived")
    s.add_argument("business", help="id or exact name")
    s.add_argument("--at", help='when, e.g. "2026-12-17 09:05" (your local time). Default: now')
    s.add_argument("--channel", default="", help="how they replied: email, phone, text...")
    s.add_argument("--force", action="store_true", help="replace an existing reply time")

    sub.add_parser("list", help="show every business with its status and reply time")

    s = sub.add_parser("report", help="write the one-page HTML report for one business (or --all)")
    s.add_argument("business", nargs="?", help="id or exact name")
    s.add_argument("--all", action="store_true", help="one report for every business that was sent an inquiry")
    s.add_argument("--out", help="output file (single report) or folder (--all). Default: audit/data/reports/")
    s.add_argument("--prepared-by", default="Duding", help='name shown in "Prepared by" (default: Duding)')

    s = sub.add_parser("export", help="write everything to a CSV you can open in a spreadsheet")
    s.add_argument("csv_file")
    return p


def main(argv: Optional[List[str]] = None, out=None, err=None) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    args = build_parser().parse_args(argv)
    try:
        store = AuditStore(args.data)
        if args.command == "import-targets":
            result = store.import_targets(args.csv_file)
            print(f"Added {len(result.added)} business(es).", file=out)
            for row, reason in result.skipped:
                print(f"  Skipped row {row}: {reason}", file=out)
        elif args.command == "mark-sent":
            b = store.mark_sent(args.business, args.at, args.channel, args.force)
            print(f"Recorded: inquiry to {b.name} sent {format_local(b.sent_dt)} via {b.sent_channel}.", file=out)
        elif args.command == "mark-reply":
            b = store.mark_reply(args.business, args.at, args.channel, args.force)
            print(f"Recorded: {b.name} replied {format_local(b.reply_dt)} via {b.reply_channel}. "
                  f"Time to reply: {format_hours(b.hours_to_reply)}.", file=out)
        elif args.command == "list":
            if not store.businesses:
                print("No businesses yet. Start with: python -m audit import-targets targets.csv", file=out)
            for b in store.businesses:
                print(_fmt_row(b), file=out)
            median = store.median_hours()
            if median is not None:
                print(f"\nMedian time to reply ({len(store.reply_hours())} replied): {format_hours(median)}", file=out)
        elif args.command == "report":
            _report(store, args, out)
        elif args.command == "export":
            n = store.export_csv(args.csv_file)
            print(f"Wrote {n} row(s) to {args.csv_file}.", file=out)
        return 0
    except AuditError as exc:
        print(f"Error: {exc}", file=err)
        return 1


def _report(store: AuditStore, args, out) -> None:
    if args.all == bool(args.business):
        raise AuditError("Give one business (id or name), or use --all.")
    if args.all:
        folder = args.out or DEFAULT_REPORTS_DIR
        count = 0
        for b in store.businesses:
            if not b.sent_at:
                continue
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, f"report-{slugify(b.id)}.html")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(build_report_html(store, b.id, args.prepared_by))
            print(f"Wrote {path}", file=out)
            count += 1
        if not count:
            raise AuditError("No inquiries have been recorded yet, so there are no reports to make.")
        return
    biz = store.get(args.business)
    filename = f"report-{slugify(biz.id)}.html"
    if not args.out:
        path = os.path.join(DEFAULT_REPORTS_DIR, filename)
    elif os.path.isdir(args.out):
        path = os.path.join(args.out, filename)
    else:
        path = args.out
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(build_report_html(store, biz.id, args.prepared_by))
    print(f"Wrote {path}", file=out)
