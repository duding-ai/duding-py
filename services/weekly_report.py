"""
services/weekly_report.py — plain-English summary of the last 7 days of leads.

What it reports:
  * how many new leads came in, and how many were hot / warm / cold
  * average time from "lead created" to the first logged email we sent them
    (or "not tracked yet" when nothing in the database records that)
  * leads that never got a follow-up

What counts as an email we sent: a LeadEvent whose event_type is in
OUTBOUND_EMAIL_EVENT_TYPES (today the app logs "quote_sent"). The instant
auto-reply from /lead is NOT logged anywhere yet, so until it is, the response
time line honestly says "not tracked" unless quotes were sent.

What counts as a follow-up: a logged outbound email event, OR the lead has been
run through Automation (run_count > 0 / last_run set).

Ways to use it:
  * Web (admin only):   GET /dashboard/weekly-report          (HTML)
                        GET /dashboard/weekly-report?format=text
  * Command line:       python -m services.weekly_report [--format text|html] [--send]
  * From code:          build_weekly_report(db), render_text(r), render_html(r)

Emailing the report is OFF unless env WEEKLY_REPORT_ENABLED=1. It goes to
ADMIN_NOTIFY_EMAIL (falls back to ADMIN_EMAIL).
"""
import argparse
import html as _html
import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, List, Optional

from sqlalchemy.orm import Session

from services.email import send_html_email

logger = logging.getLogger("duding.weekly_report")

# LeadEvent.event_type values that mean "we emailed this lead".
OUTBOUND_EMAIL_EVENT_TYPES = (
    "quote_sent",
    "email_sent",
    "outbound_email",
    "auto_reply_sent",
    "followup_sent",
)

MAX_LISTED_LEADS = 25


# --------------------------------------------------------------------------
# data
# --------------------------------------------------------------------------
@dataclass
class LeadLine:
    id: int
    name: str
    business: str
    tier: str
    score: int
    created_at: datetime
    age_hours: float


@dataclass
class WeeklyReport:
    period_start: datetime
    period_end: datetime
    new_leads: int = 0
    hot: int = 0
    warm: int = 0
    cold: int = 0
    avg_response_seconds: Optional[float] = None   # None = not tracked
    response_sample_size: int = 0                   # leads that had a logged first email
    no_followup: List[LeadLine] = field(default_factory=list)


def _to_utc(value) -> Optional[datetime]:
    """Lead.created_at is ISO text; LeadEvent.created_at is a datetime (naive on SQLite)."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def build_weekly_report(db: Session, now: Optional[datetime] = None, days: int = 7) -> WeeklyReport:
    from models.lead import Lead
    from models.lead_event import LeadEvent

    now = _to_utc(now) if now else datetime.now(timezone.utc)
    start = now - timedelta(days=days)
    report = WeeklyReport(period_start=start, period_end=now)

    in_window = []
    for lead in db.query(Lead).all():
        created = _to_utc(lead.created_at)
        if created is not None and start <= created <= now:
            in_window.append((lead, created))
    in_window.sort(key=lambda pair: pair[1])
    report.new_leads = len(in_window)
    if not in_window:
        return report

    # first logged outbound email per lead
    ids = [lead.id for lead, _ in in_window]
    first_email = {}
    events = (
        db.query(LeadEvent)
        .filter(LeadEvent.lead_id.in_(ids), LeadEvent.event_type.in_(OUTBOUND_EMAIL_EVENT_TYPES))
        .all()
    )
    for ev in events:
        ts = _to_utc(ev.created_at)
        if ts is None:
            continue
        if ev.lead_id not in first_email or ts < first_email[ev.lead_id]:
            first_email[ev.lead_id] = ts

    response_seconds = []
    for lead, created in in_window:
        tier = (lead.tier or "cold").lower()
        if tier == "hot":
            report.hot += 1
        elif tier == "warm":
            report.warm += 1
        else:
            report.cold += 1

        sent_at = first_email.get(lead.id)
        if sent_at is not None and sent_at >= created:
            response_seconds.append((sent_at - created).total_seconds())

        followed_up = lead.id in first_email or (lead.run_count or 0) > 0 or bool(lead.last_run)
        if not followed_up:
            report.no_followup.append(
                LeadLine(
                    id=lead.id,
                    name=(lead.name or "").strip() or "Unknown name",
                    business=(lead.business or "").strip(),
                    tier=tier if tier in ("hot", "warm") else "cold",
                    score=int(lead.score or 0),
                    created_at=created,
                    age_hours=max(0.0, (now - created).total_seconds() / 3600),
                )
            )

    if response_seconds:
        report.avg_response_seconds = sum(response_seconds) / len(response_seconds)
        report.response_sample_size = len(response_seconds)

    # best leads first, then the ones waiting longest
    report.no_followup.sort(key=lambda l: (-l.score, l.created_at))
    return report


# --------------------------------------------------------------------------
# wording
# --------------------------------------------------------------------------
def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def format_duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    if seconds < 60:
        return "under a minute"
    minutes = seconds // 60
    if minutes < 60:
        return _plural(minutes, "minute")
    hours, rem_min = divmod(minutes, 60)
    if hours < 48:
        return _plural(hours, "hour") + (f" {_plural(rem_min, 'minute')}" if rem_min else "")
    days, rem_hours = divmod(hours, 24)
    return _plural(days, "day") + (f" {_plural(rem_hours, 'hour')}" if rem_hours else "")


def _age_text(hours: float) -> str:
    if hours < 1:
        return "less than an hour ago"
    if hours < 48:
        return f"{_plural(int(hours), 'hour')} ago"
    return f"{_plural(int(hours // 24), 'day')} ago"


def _lead_label(line: LeadLine) -> str:
    return f"{line.name} ({line.business})" if line.business else line.name


def _response_sentence(report: WeeklyReport) -> str:
    if report.avg_response_seconds is None:
        return ("Average time to first email: not tracked yet. The system does not "
                "log when emails go out to leads, so there is no response time to report.")
    return (
        f"Average time to first email: {format_duration(report.avg_response_seconds)} "
        f"(based on {_plural(report.response_sample_size, 'lead')} with a logged email)."
    )


def _period_text(report: WeeklyReport) -> str:
    return f"{report.period_start:%b %d} to {report.period_end:%b %d, %Y} (last 7 days)"


def render_text(report: WeeklyReport) -> str:
    lines = ["Duding weekly report", _period_text(report), ""]
    if report.new_leads == 0:
        lines.append("New leads: none this week.")
        return "\n".join(lines) + "\n"
    lines.append(f"New leads: {report.new_leads}")
    lines.append(f"  Hot: {report.hot}   Warm: {report.warm}   Cold: {report.cold}")
    lines.append("")
    lines.append(_response_sentence(report))
    lines.append("")
    if not report.no_followup:
        lines.append("Leads with no follow-up: none. Every lead this week got a follow-up.")
    else:
        lines.append(f"Leads with no follow-up: {len(report.no_followup)}")
        for lead in report.no_followup[:MAX_LISTED_LEADS]:
            lines.append(
                f"  - {_lead_label(lead)}: {lead.tier}, score {lead.score}, came in {_age_text(lead.age_hours)}"
            )
        extra = len(report.no_followup) - MAX_LISTED_LEADS
        if extra > 0:
            lines.append(f"  ...and {extra} more.")
    return "\n".join(lines) + "\n"


def render_html(report: WeeklyReport) -> str:
    e = _html.escape
    parts = [
        "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">",
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">",
        "<title>Duding weekly report</title></head>",
        "<body style=\"margin:0;padding:24px;background:#f4f4f5;font-family:Arial,Helvetica,sans-serif;color:#111827;\">",
        "<div style=\"max-width:600px;margin:0 auto;background:#ffffff;border-radius:12px;padding:24px;\">",
        "<h1 style=\"margin:0 0 4px;font-size:22px;\">Duding weekly report</h1>",
        f"<p style=\"margin:0 0 20px;color:#6b7280;\">{e(_period_text(report))}</p>",
    ]
    if report.new_leads == 0:
        parts.append("<p>No new leads this week.</p>")
    else:
        parts.append(f"<p style=\"font-size:18px;margin:0 0 6px;\"><strong>{report.new_leads}</strong> new "
                     f"{'lead' if report.new_leads == 1 else 'leads'}</p>")
        parts.append(f"<p style=\"margin:0 0 20px;\">Hot: <strong>{report.hot}</strong> &nbsp; "
                     f"Warm: <strong>{report.warm}</strong> &nbsp; Cold: <strong>{report.cold}</strong></p>")
        parts.append(f"<p>{e(_response_sentence(report))}</p>")
        if not report.no_followup:
            parts.append("<p><strong>Leads with no follow-up:</strong> none. Every lead this week got a follow-up.</p>")
        else:
            parts.append(f"<p><strong>Leads with no follow-up:</strong> {len(report.no_followup)}</p><ul>")
            for lead in report.no_followup[:MAX_LISTED_LEADS]:
                parts.append(
                    f"<li>{e(_lead_label(lead))}: {e(lead.tier)}, score {lead.score}, "
                    f"came in {e(_age_text(lead.age_hours))}</li>"
                )
            extra = len(report.no_followup) - MAX_LISTED_LEADS
            if extra > 0:
                parts.append(f"<li>...and {extra} more.</li>")
            parts.append("</ul>")
    parts.append("</div></body></html>")
    return "".join(parts)


# --------------------------------------------------------------------------
# email (OFF unless WEEKLY_REPORT_ENABLED=1)
# --------------------------------------------------------------------------
def email_enabled() -> bool:
    return os.getenv("WEEKLY_REPORT_ENABLED", "").strip() == "1"


def _recipient() -> str:
    return (
        os.getenv("ADMIN_NOTIFY_EMAIL", "").strip()
        or os.getenv("ADMIN_EMAIL", "").strip()
        or "duding@duding.ai"
    )


def send_weekly_report(db: Session, now: Optional[datetime] = None,
                       sender: Optional[Callable[..., bool]] = None) -> bool:
    """Email the report to the owner. Does nothing unless WEEKLY_REPORT_ENABLED=1."""
    if not email_enabled():
        logger.info("weekly report email skipped: WEEKLY_REPORT_ENABLED is not 1")
        return False
    report = build_weekly_report(db, now=now)
    send = sender or send_html_email
    subject = f"Duding weekly report: {report.new_leads} new {'lead' if report.new_leads == 1 else 'leads'}"
    try:
        return bool(send(_recipient(), subject, render_text(report), render_html(report)))
    except Exception as exc:  # noqa: BLE001
        logger.warning("weekly report email failed: %s", type(exc).__name__)
        return False


# --------------------------------------------------------------------------
# command line
# --------------------------------------------------------------------------
def run_weekly_report(fmt: str = "text", send: bool = False, db: Optional[Session] = None,
                      now: Optional[datetime] = None) -> str:
    """CLI-callable entry point. Returns the report text (or HTML) and optionally emails it."""
    owns_session = db is None
    if owns_session:
        from db import SessionLocal
        db = SessionLocal()
    try:
        report = build_weekly_report(db, now=now)
        if send:
            send_weekly_report(db, now=now)
        return render_html(report) if fmt == "html" else render_text(report)
    finally:
        if owns_session:
            db.close()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Duding weekly lead report (last 7 days).")
    parser.add_argument("--format", choices=("text", "html"), default="text")
    parser.add_argument("--send", action="store_true",
                        help="also email it to the owner (only works if WEEKLY_REPORT_ENABLED=1)")
    args = parser.parse_args(argv)
    if args.send and not email_enabled():
        print("Not emailing: WEEKLY_REPORT_ENABLED is not set to 1.", file=sys.stderr)
    print(run_weekly_report(fmt=args.format, send=args.send))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
