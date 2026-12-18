"""Tests for the standalone response-time audit module (audit/).

It never touches the live site, a database, or the network. Every test runs in
a temporary folder, and sockets are blocked so any accidental network use fails.
"""
import ast
import csv
import io
import os
import socket
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

from audit import cli, report
from audit.store import AuditError, AuditStore, format_hours, parse_when, slugify

UTC = timezone.utc


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def blocked(*a, **k):
        raise AssertionError("the audit module must never use the network")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setenv("AUDIT_TZ", "America/New_York")
    monkeypatch.delenv("AUDIT_DATA", raising=False)


@pytest.fixture()
def store(tmp_path):
    return AuditStore(str(tmp_path / "audit.json"))


def write_csv(tmp_path, text, name="targets.csv"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return str(p)


TARGETS = (
    "name,website,contact_form_url\n"
    "Alpha Roofing,alpharoofing.example,https://alpharoofing.example/contact\n"
    "Bravo HVAC,https://bravohvac.example,https://bravohvac.example/quote\n"
    "Charlie Electric,https://charlie.example,\n"
    "Delta Plumbing,https://delta.example,https://delta.example/contact\n"
    "Echo Painting,https://echo.example,https://echo.example/contact\n"
)


@pytest.fixture()
def loaded(tmp_path, store):
    store.import_targets(write_csv(tmp_path, TARGETS))
    return store


def record(store, ref, sent, hours=None, channel="email"):
    store.mark_sent(ref, sent)
    if hours is not None:
        sent_dt = parse_when(sent)
        store.mark_reply(ref, (sent_dt + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ"), channel)


# ------------------------------------------------------------------ import
def test_import_adds_businesses_and_normalizes_urls(loaded):
    assert [b.id for b in loaded.businesses] == [
        "alpha-roofing", "bravo-hvac", "charlie-electric", "delta-plumbing", "echo-painting"]
    assert loaded.get("alpha-roofing").website == "https://alpharoofing.example"
    assert loaded.get("Charlie Electric").contact_form_url == ""


def test_import_handles_bom_header_case_and_extra_columns(tmp_path, store):
    path = write_csv(tmp_path, "\ufeffName,Website,Contact_Form_URL,Notes\nZulu Co,zulu.example,,hi\n")
    result = store.import_targets(path)
    assert result.added == ["zulu-co"] and result.skipped == []


def test_import_skips_bad_and_duplicate_rows_with_reasons(tmp_path, loaded):
    path = write_csv(tmp_path, (
        "name,website,contact_form_url\n"
        "alpha roofing,other.example,\n"                 # same name (any case)
        "Totally New,www.bravohvac.example,\n"          # same website host as Bravo
        ",nobody.example,\n"                             # no name
        "Bad Url Inc,not a url,\n"                       # junk url
        "Good One,good.example,\n"
    ), "more.csv")
    result = loaded.import_targets(path)
    assert result.added == ["good-one"]
    reasons = dict(result.skipped)
    assert "already in the list" in reasons[2]
    assert "already in the list" in reasons[3]
    assert "no business name" in reasons[4]
    assert "not a valid web address" in reasons[5]


def test_import_same_slug_different_business_gets_unique_id(tmp_path, store):
    path = write_csv(tmp_path, "name,website,contact_form_url\nAce!,ace1.example,\nAce?,ace2.example,\n")
    store.import_targets(path)
    assert [b.id for b in store.businesses] == ["ace", "ace-2"]


def test_import_requires_the_three_columns(tmp_path, store):
    with pytest.raises(AuditError, match="missing column"):
        store.import_targets(write_csv(tmp_path, "name,site\nA,a.example\n"))


def test_import_missing_file(tmp_path, store):
    with pytest.raises(AuditError, match="Could not open"):
        store.import_targets(str(tmp_path / "nope.csv"))


def test_data_survives_a_reload(tmp_path, loaded):
    loaded.mark_sent("alpha-roofing", "2026-12-16 09:00", "web form")
    again = AuditStore(loaded.path)
    assert again.get("alpha-roofing").sent_channel == "web form"
    assert len(again.businesses) == 5


# ------------------------------------------------------------------ recording times
def test_local_time_is_stored_as_utc(loaded):
    b = loaded.mark_sent("alpha-roofing", "2026-12-16 14:30")     # New York winter = UTC-5
    assert b.sent_at == "2026-12-16T19:30:00Z"
    assert b.sent_channel == "contact form"


def test_explicit_utc_time(loaded):
    assert loaded.mark_sent("bravo-hvac", "2026-12-16T14:30:00Z").sent_at == "2026-12-16T14:30:00Z"


def test_default_time_is_now(loaded):
    before = datetime.now(UTC) - timedelta(seconds=2)
    b = loaded.mark_sent("alpha-roofing")
    assert before <= b.sent_dt <= datetime.now(UTC) + timedelta(seconds=2)


def test_hours_to_reply_and_channel(loaded):
    record(loaded, "alpha-roofing", "2026-12-16T14:00:00Z", hours=26.5, channel="phone")
    b = loaded.get("alpha-roofing")
    assert b.hours_to_reply == pytest.approx(26.5)
    assert b.reply_channel == "phone" and b.status == "replied"


def test_bad_inputs_are_rejected(loaded):
    with pytest.raises(AuditError, match="Could not read the time"):
        loaded.mark_sent("alpha-roofing", "yesterday-ish")
    with pytest.raises(AuditError, match="first"):
        loaded.mark_reply("alpha-roofing", "2026-12-17 09:00")      # nothing sent yet
    loaded.mark_sent("alpha-roofing", "2026-12-16T14:00:00Z")
    with pytest.raises(AuditError, match="before the inquiry"):
        loaded.mark_reply("alpha-roofing", "2026-12-16T13:00:00Z")
    with pytest.raises(AuditError, match="already has an inquiry"):
        loaded.mark_sent("alpha-roofing", "2026-12-16T15:00:00Z")
    loaded.mark_sent("alpha-roofing", "2026-12-16T15:00:00Z", force=True)
    with pytest.raises(AuditError, match="No business matches"):
        loaded.mark_sent("nobody")


def test_lookup_by_exact_name_case_insensitive(loaded):
    assert loaded.get("ECHO PAINTING").id == "echo-painting"


def test_median_of_replied_businesses_only(loaded):
    for ref, hours in (("alpha-roofing", 1), ("bravo-hvac", 2), ("charlie-electric", 4), ("delta-plumbing", 24)):
        record(loaded, ref, "2026-12-16T12:00:00Z", hours=hours)
    loaded.mark_sent("echo-painting", "2026-12-16T12:00:00Z")          # never replied: not in the median
    assert loaded.median_hours() == pytest.approx(3.0)                 # median of 1, 2, 4, 24
    assert loaded.get("echo-painting").status == "waiting"


# ------------------------------------------------------------------ wording helpers
@pytest.mark.parametrize("hours,expected", [
    (0.001, "under a minute"), (0.5, "30 minutes"), (1, "1 hour"), (26.5, "26.5 hours"),
    (72, "3 days"),
])
def test_format_hours(hours, expected):
    assert format_hours(hours) == expected


def test_slugify():
    assert slugify("Bob's A/C & Heat!") == "bob-s-a-c-heat"


# ------------------------------------------------------------------ the report
@pytest.fixture()
def replied_list(loaded):
    for ref, hours in (("alpha-roofing", 26.0), ("bravo-hvac", 1.0), ("charlie-electric", 3.0),
                       ("delta-plumbing", 6.0)):
        record(loaded, ref, "2026-12-16T12:00:00Z", hours=hours)
    return loaded            # median of 1, 3, 6, 26 = 4.5 hours


def test_report_compares_slow_business_with_median(replied_list):
    html = report.build_report_html(replied_list, "alpha-roofing")
    assert "How fast did Alpha Roofing reply" in html
    assert "26 hours" in html                       # their time
    assert "4.5 hours" in html                      # median
    assert "21.5 hours slower than the median" in html
    assert "Inquiry sent" in html and "First reply received" in html
    assert "Dec 16, 2026" in html


def test_report_compares_fast_business_with_median(replied_list):
    html = report.build_report_html(replied_list, "bravo-hvac")
    assert "3.5 hours faster than the median" in html


def test_report_never_names_other_businesses(replied_list):
    html = report.build_report_html(replied_list, "alpha-roofing")
    for other in ("Bravo", "Charlie", "Delta", "Echo"):
        assert other not in html


def test_report_for_business_still_waiting(replied_list):
    now = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)           # 24 hours after the inquiry
    replied_list.mark_sent("echo-painting", "2026-12-16T12:00:00Z")
    html = report.build_report_html(replied_list, "echo-painting", now=now)
    assert "No reply yet" in html
    assert "24 hours since we sent our inquiry" in html
    assert "already longer than the median" in html
    assert "Not yet" in html


def test_report_waiting_but_within_median(replied_list):
    now = datetime(2026, 12, 16, 13, 0, tzinfo=UTC)           # 1 hour after
    replied_list.mark_sent("echo-painting", "2026-12-16T12:00:00Z")
    assert "still within the median" in report.build_report_html(replied_list, "echo-painting", now=now)


def test_report_needs_enough_replies_to_compare(loaded):
    record(loaded, "alpha-roofing", "2026-12-16T12:00:00Z", hours=2)
    record(loaded, "bravo-hvac", "2026-12-16T12:00:00Z", hours=5)
    html = report.build_report_html(loaded, "alpha-roofing")
    assert "not have enough replies yet" in html
    assert "2 hours" in html
    assert "median of the list" not in html.lower()


def test_report_requires_a_recorded_inquiry(loaded):
    with pytest.raises(AuditError, match="nothing to report"):
        report.build_report_html(loaded, "alpha-roofing")


def test_report_escapes_html_and_is_self_contained(tmp_path, store):
    store.import_targets(write_csv(tmp_path, 'name,website,contact_form_url\n"<script>alert(1)</script> & Sons",x.example,\n'))
    bid = store.businesses[0].id
    record(store, bid, "2026-12-16T12:00:00Z", hours=1)
    html = report.build_report_html(store, bid, prepared_by="<b>Me</b>")
    assert "<script>alert" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt; &amp; Sons" in html
    assert "&lt;b&gt;Me&lt;/b&gt;" in html
    lowered = html.lower()
    for external in ("<link", "<script", "src=", "@import", "url(http"):
        assert external not in lowered


@pytest.mark.parametrize("own,median,expected", [
    (1.0, 4.0, "3 hours faster"), (10.0, 4.0, "6 hours slower"), (4.1, 4.0, "about the same"),
])
def test_comparison_sentence(own, median, expected):
    assert expected in report.comparison_sentence(own, median)


# ------------------------------------------------------------------ command line
def run_cli(tmp_path, *args):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["--data", str(tmp_path / "cli.json"), *args], out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_cli_full_workflow(tmp_path):
    targets = write_csv(tmp_path, TARGETS)
    code, out, _ = run_cli(tmp_path, "import-targets", targets)
    assert code == 0 and "Added 5 business" in out

    for biz, hours in (("alpha-roofing", 26), ("bravo-hvac", 1), ("charlie-electric", 3), ("delta-plumbing", 6)):
        assert run_cli(tmp_path, "mark-sent", biz, "--at", "2026-12-16 09:00", "--channel", "web form")[0] == 0
        reply_time = (datetime(2026, 12, 16, 14, 0, tzinfo=UTC) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        code, out, _ = run_cli(tmp_path, "mark-reply", biz, "--at", reply_time, "--channel", "email")
        assert code == 0 and "Time to reply" in out

    code, out, _ = run_cli(tmp_path, "list")
    assert code == 0 and "alpha-roofing" in out and "replied" in out and "Median time to reply (4 replied)" in out

    single = tmp_path / "alpha.html"
    code, out, _ = run_cli(tmp_path, "report", "alpha-roofing", "--out", str(single))
    assert code == 0 and single.exists()
    assert "slower than the median" in single.read_text(encoding="utf-8")

    folder = tmp_path / "all"
    code, out, _ = run_cli(tmp_path, "report", "--all", "--out", str(folder))
    assert code == 0
    assert sorted(p.name for p in folder.iterdir()) == [
        "report-alpha-roofing.html", "report-bravo-hvac.html",
        "report-charlie-electric.html", "report-delta-plumbing.html"]     # Echo was never sent anything

    csv_path = tmp_path / "out.csv"
    assert run_cli(tmp_path, "export", str(csv_path))[0] == 0
    rows = list(csv.DictReader(open(csv_path, encoding="utf-8")))
    alpha = next(r for r in rows if r["id"] == "alpha-roofing")
    assert float(alpha["hours_to_reply"]) == pytest.approx(26.0) and alpha["status"] == "replied"
    assert next(r for r in rows if r["id"] == "echo-painting")["status"] == "not sent"


def test_cli_friendly_errors(tmp_path):
    code, out, err = run_cli(tmp_path, "mark-sent", "nobody")
    assert code == 1 and err.startswith("Error: No business matches")
    code, _, err = run_cli(tmp_path, "report")
    assert code == 1 and "one business" in err
    code, _, err = run_cli(tmp_path, "report", "--all")
    assert code == 1 and "no reports" in err.lower()


def test_cli_report_into_existing_folder(tmp_path):
    run_cli(tmp_path, "import-targets", write_csv(tmp_path, TARGETS))
    run_cli(tmp_path, "mark-sent", "echo-painting", "--at", "2026-12-16 09:00")
    folder = tmp_path / "reports_here"
    folder.mkdir()
    assert run_cli(tmp_path, "report", "echo-painting", "--out", str(folder))[0] == 0
    assert (folder / "report-echo-painting.html").exists()


def test_export_neutralizes_spreadsheet_formulas(tmp_path, store):
    store.import_targets(write_csv(tmp_path, 'name,website,contact_form_url\n"=HYPERLINK(""http://evil.example"")",x.example,\n'))
    path = tmp_path / "e.csv"
    store.export_csv(str(path))
    rows = list(csv.DictReader(open(path, encoding="utf-8")))
    assert rows[0]["name"] == "'=HYPERLINK(\"http://evil.example\")"


def test_python_dash_m_audit_runs():
    out = subprocess.run([sys.executable, "-m", "audit", "--help"], cwd=_ROOT,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0
    assert "mark-reply" in out.stdout and "import-targets" in out.stdout


# ------------------------------------------------------------------ "pure data, not wired in"
def _imports_of(path):
    tree = ast.parse(open(path, encoding="utf-8").read())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    return names


def test_audit_code_has_no_network_or_email_imports():
    forbidden = {"requests", "httpx", "urllib3", "smtplib", "socket", "ssl", "http", "ftplib",
                 "aiohttp", "bs4", "selenium", "playwright", "scrapy", "resend", "stripe", "app"}
    folder = os.path.join(_ROOT, "audit")
    for name in os.listdir(folder):
        if name.endswith(".py"):
            used = _imports_of(os.path.join(folder, name))
            assert not (used & forbidden), (name, used & forbidden)
            # urllib is allowed only for parsing addresses, never for opening them
    for name in os.listdir(folder):
        if name.endswith(".py"):
            assert "urlopen" not in open(os.path.join(folder, name), encoding="utf-8").read()


def test_live_site_does_not_import_audit():
    for fname in ("app.py", "outreach_engine.py"):
        assert "audit" not in _imports_of(os.path.join(_ROOT, fname))
