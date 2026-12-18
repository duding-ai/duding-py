"""Tests for the weekly report patch, using a seeded throwaway SQLite database.

Safety: no network. Email sending is replaced with a stub in every test.
"""
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

_TMP = tempfile.mkdtemp(prefix="duding-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP}/test.db"
for _k in ("RESEND_API_KEY", "STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET",
           "DISCORD_BOT_TOKEN", "DISCORD_CHANNEL_ID", "WEEKLY_REPORT_ENABLED"):
    os.environ.pop(_k, None)

import pytest
from fastapi.testclient import TestClient

import app as app_module
from models.lead import Lead
from models.lead_event import LeadEvent
from services import weekly_report as wr

if not str(app_module.engine.url).startswith("sqlite"):
    pytest.skip("refusing to run against a non-SQLite database", allow_module_level=True)

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


def ago(**kw):
    return NOW - timedelta(**kw)


@pytest.fixture()
def db():
    session = app_module.SessionLocal()
    session.query(LeadEvent).delete()
    session.query(Lead).delete()
    session.commit()
    yield session
    session.close()


def add_lead(db, name, tier, score, created, business="Biz", run_count=0, last_run=None):
    created_text = created if isinstance(created, str) else created.isoformat()
    lead = Lead(created_at=created_text, name=name, email=f"{name.lower().replace(' ', '')}@example.com",
                business=business, tier=tier, score=score, status="new",
                run_count=run_count, last_run=last_run)
    db.add(lead)
    db.commit()
    return lead


def add_event(db, lead, event_type, at):
    db.add(LeadEvent(lead_id=lead.id, event_type=event_type, message="x", created_at=at))
    db.commit()


@pytest.fixture()
def seeded(db):
    a = add_lead(db, "Alice A", "hot", 90, ago(days=1), "Alpha Roofing")
    add_event(db, a, "quote_sent", ago(days=1) + timedelta(hours=2))
    b = add_lead(db, "Bob B", "warm", 60, ago(days=3), "Bravo HVAC")
    add_event(db, b, "quote_sent", ago(days=3) + timedelta(hours=4))
    add_event(db, b, "quote_sent", ago(days=3) + timedelta(hours=30))      # later one must be ignored
    add_lead(db, "Cara C", "cold", 20, ago(days=5), "Charlie Electric")     # no follow-up
    add_lead(db, "Dan D", "hot", 80, ago(days=2), "Delta Plumbing", run_count=1)  # followed up via Automation
    add_lead(db, "Old Eve", "hot", 99, ago(days=10), "Echo")                # outside window
    add_lead(db, "Fay F", "warm", 70, ago(hours=6), "Foxtrot HVAC")         # no follow-up, newest
    add_lead(db, "Gus G", "cold", 10, ago(days=4).strftime("%Y-%m-%dT%H:%M:%SZ"), "Golf")  # 'Z' timestamp, no follow-up
    add_lead(db, "Bad Date", "hot", 50, "not-a-date", "Hotel")             # unreadable date: ignored
    add_event(db, db.query(Lead).filter(Lead.name == "Old Eve").one(), "quote_sent", ago(days=9))
    return db


# ------------------------------------------------------------------ the numbers
def test_counts_and_tiers(seeded):
    r = wr.build_weekly_report(seeded, now=NOW)
    assert r.new_leads == 6                      # Alice, Bob, Cara, Dan, Fay, Gus
    assert (r.hot, r.warm, r.cold) == (2, 2, 2)


def test_average_response_time_uses_first_email_only(seeded):
    r = wr.build_weekly_report(seeded, now=NOW)
    assert r.response_sample_size == 2
    assert r.avg_response_seconds == pytest.approx(3 * 3600)   # (2h + 4h) / 2


def test_no_followup_list(seeded):
    r = wr.build_weekly_report(seeded, now=NOW)
    names = [l.name for l in r.no_followup]
    assert names == ["Fay F", "Cara C", "Gus G"]   # highest score first
    assert "Dan D" not in names                    # ran through Automation
    assert "Alice A" not in names                  # got an email
    assert "Old Eve" not in names                  # outside the 7 days
    fay = r.no_followup[0]
    assert fay.business == "Foxtrot HVAC" and fay.tier == "warm" and fay.score == 70
    assert fay.age_hours == pytest.approx(6)


def test_response_time_not_tracked_when_no_email_events(db):
    add_lead(db, "Solo S", "hot", 80, ago(days=1))
    r = wr.build_weekly_report(db, now=NOW)
    assert r.avg_response_seconds is None
    assert "not tracked" in wr.render_text(r).lower()
    assert "not tracked" in wr.render_html(r).lower()


def test_no_leads(db):
    r = wr.build_weekly_report(db, now=NOW)
    assert r.new_leads == 0
    assert "none this week" in wr.render_text(r)
    assert "No new leads this week" in wr.render_html(r)


def test_leads_exactly_all_followed_up(db):
    lead = add_lead(db, "Done D", "warm", 60, ago(days=1))
    add_event(db, lead, "quote_sent", ago(days=1) + timedelta(minutes=30))
    text = wr.render_text(wr.build_weekly_report(db, now=NOW))
    assert "no follow-up: none" in text.lower()
    assert "30 minutes" in text


# ------------------------------------------------------------------ the wording
def test_text_report_is_plain_english(seeded):
    text = wr.render_text(wr.build_weekly_report(seeded, now=NOW))
    assert "New leads: 6" in text
    assert "Hot: 2   Warm: 2   Cold: 2" in text
    assert "Average time to first email: 3 hours" in text
    assert "based on 2 leads" in text
    assert "Leads with no follow-up: 3" in text
    assert "Fay F (Foxtrot HVAC): warm, score 70, came in 6 hours ago" in text


def test_html_report_has_the_same_facts_and_escapes_input(db):
    add_lead(db, "<script>alert(1)</script>", "hot", 80, ago(hours=2), "A & B <b>Plumbing</b>")
    html = wr.render_html(wr.build_weekly_report(db, now=NOW))
    assert html.lstrip().lower().startswith("<!doctype html>")
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "A &amp; B &lt;b&gt;Plumbing" in html
    assert "<strong>1</strong> new lead" in html


@pytest.mark.parametrize("seconds,expected", [
    (5, "under a minute"), (60, "1 minute"), (90 * 60, "1 hour 30 minutes"),
    (2 * 3600, "2 hours"), (50 * 3600, "2 days 2 hours"),
])
def test_format_duration(seconds, expected):
    assert wr.format_duration(seconds) == expected


def test_long_lists_are_capped(db):
    for i in range(30):
        add_lead(db, f"Lead {i:02d}", "cold", i, ago(hours=1 + i))
    text = wr.render_text(wr.build_weekly_report(db, now=NOW))
    assert "Leads with no follow-up: 30" in text
    assert "...and 5 more." in text


# ------------------------------------------------------------------ email guard
def test_email_is_off_by_default(seeded):
    calls = []
    assert wr.send_weekly_report(seeded, now=NOW, sender=lambda *a: calls.append(a) or True) is False
    assert calls == []


def test_email_sends_when_enabled(seeded, monkeypatch):
    monkeypatch.setenv("WEEKLY_REPORT_ENABLED", "1")
    monkeypatch.setenv("ADMIN_NOTIFY_EMAIL", "owner@example.com")
    calls = []
    assert wr.send_weekly_report(seeded, now=NOW, sender=lambda *a: calls.append(a) or True) is True
    to, subject, text, html = calls[0]
    assert to == "owner@example.com"
    assert "6 new leads" in subject
    assert "New leads: 6" in text and "<html" in html


@pytest.mark.parametrize("value", ["", "0", "true", "yes"])
def test_only_exactly_1_enables_email(seeded, monkeypatch, value):
    monkeypatch.setenv("WEEKLY_REPORT_ENABLED", value)
    assert wr.email_enabled() is False


def test_email_failure_does_not_raise(seeded, monkeypatch):
    monkeypatch.setenv("WEEKLY_REPORT_ENABLED", "1")

    def boom(*a):
        raise RuntimeError("resend is down")

    assert wr.send_weekly_report(seeded, now=NOW, sender=boom) is False


# ------------------------------------------------------------------ CLI
def test_cli_function_text_and_html(seeded):
    assert "Duding weekly report" in wr.run_weekly_report(fmt="text", db=seeded, now=NOW)
    assert wr.run_weekly_report(fmt="html", db=seeded, now=NOW).startswith("<!DOCTYPE html>")


def test_cli_main_prints_and_warns_when_send_disabled(seeded, capsys, monkeypatch):
    sent = []
    monkeypatch.setattr(wr, "send_html_email", lambda *a: sent.append(a) or True)
    assert wr.main(["--send"]) == 0
    captured = capsys.readouterr()
    assert "Duding weekly report" in captured.out
    assert "WEEKLY_REPORT_ENABLED" in captured.err
    assert sent == []


def test_cli_real_command_line(seeded):
    env = {k: v for k, v in os.environ.items() if k != "RESEND_API_KEY"}
    # use the database this test session is actually connected to (it may have been set by another test file)
    env["DATABASE_URL"] = app_module.engine.url.render_as_string(hide_password=False)
    out = subprocess.run([sys.executable, "-m", "services.weekly_report", "--format", "text"],
                         cwd=_ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert "Duding weekly report" in out.stdout


# ------------------------------------------------------------------ the admin route
def _login(client):
    r = client.post("/login", data={"email": app_module.ADMIN_EMAIL,
                                    "password": app_module.ADMIN_PASSWORD}, follow_redirects=False)
    assert r.status_code == 303


def test_route_requires_admin(db):
    client = TestClient(app_module.app)
    for method, path in (("get", "/dashboard/weekly-report"),
                         ("get", "/dashboard/weekly-report?format=text"),
                         ("post", "/dashboard/weekly-report/send")):
        r = getattr(client, method)(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"


def test_route_renders_html_and_text_for_admin(db):
    add_lead(db, "Route R", "hot", 88, datetime.now(timezone.utc) - timedelta(hours=3), "Route Roofing")
    client = TestClient(app_module.app)
    _login(client)
    r = client.get("/dashboard/weekly-report")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert "Duding weekly report" in r.text and "Route R" in r.text
    t = client.get("/dashboard/weekly-report?format=text")
    assert t.status_code == 200 and t.headers["content-type"].startswith("text/plain")
    assert "New leads: 1" in t.text and "Route R (Route Roofing)" in t.text


def test_send_route_is_guarded_by_env(db, monkeypatch):
    sent = []
    monkeypatch.setattr(wr, "send_html_email", lambda *a: sent.append(a) or True)
    client = TestClient(app_module.app)
    _login(client)

    off = client.post("/dashboard/weekly-report/send")
    assert off.json()["sent"] is False and sent == []

    monkeypatch.setenv("WEEKLY_REPORT_ENABLED", "1")
    monkeypatch.setenv("ADMIN_NOTIFY_EMAIL", "owner@example.com")
    on = client.post("/dashboard/weekly-report/send")
    assert on.json() == {"sent": True}
    assert len(sent) == 1 and sent[0][0] == "owner@example.com"
