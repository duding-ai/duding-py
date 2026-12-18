"""Tests for the honest homepage patch.

Safety: these tests force a throwaway SQLite database and stub every outbound
email. Nothing here talks to the network.
"""
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_TMP = tempfile.mkdtemp(prefix="duding-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP}/test.db"
for _k in ("RESEND_API_KEY", "STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET",
           "DISCORD_BOT_TOKEN", "DISCORD_CHANNEL_ID"):
    os.environ.pop(_k, None)

import pytest
from fastapi.testclient import TestClient

import app as app_module
from models.lead import Lead

if not str(app_module.engine.url).startswith("sqlite"):
    pytest.skip("refusing to run against a non-SQLite database", allow_module_level=True)

# Every form field name the /lead handler reads. These must never be renamed.
LEAD_FIELDS = ["name", "business", "email", "website", "role", "budget", "cadence", "recent"]


@pytest.fixture()
def client():
    return TestClient(app_module.app)


@pytest.fixture(autouse=True)
def clean_leads():
    db = app_module.SessionLocal()
    try:
        db.query(Lead).delete()
        db.commit()
    finally:
        db.close()
    yield


def _page(client) -> str:
    r = client.get("/")
    assert r.status_code == 200
    return r.text


def _visible_text(html: str) -> str:
    html = re.sub(r"(?s)<(script|style).*?</\1>", " ", html)
    html = re.sub(r"<[^>]+>", " ", html)
    return re.sub(r"\s+", " ", html).lower()


def test_homepage_renders(client):
    html = _page(client)
    assert "<h1" in html


def test_homepage_states_what_works_today(client):
    text = _visible_text(_page(client))
    assert "instant email reply" in text
    assert "scored" in text
    assert "dashboard" in text
    assert "alert" in text


def test_homepage_has_free_pilot_cta(client):
    text = _visible_text(_page(client))
    assert "start with a free 30-day pilot" in text


@pytest.mark.parametrize("phrase", [
    "missed call", "missed-call", "calls, texts", "every call", "every text",
    "under 60 seconds", "60 seconds",
    "deposit", "stripe", "booked job", "booked, paid",
    "$2,500", "$4,500", "$7,500", "2,500", "7,500",
    "one-time install", "delivered in",
    "$997", "$1,497", "retainer",
])
def test_homepage_drops_unsupported_claims(client, phrase):
    assert phrase not in _visible_text(_page(client))


def test_homepage_has_no_dollar_prices_outside_the_form(client):
    # The budget dropdown inside the form legitimately contains dollar ranges
    # (the lead scorer reads them), so only check the copy above the form.
    before_form = _page(client).split("<form", 1)[0]
    assert "$" not in _visible_text(before_form)


def test_homepage_does_not_push_builder_or_deposit_flow(client):
    html = _page(client)
    # the page body must not send visitors to the paid builder flow
    main = html.split("<main>", 1)[1].split("</main>", 1)[0]
    assert "/builder" not in main


def test_form_posts_to_lead_with_all_field_names(client):
    html = _page(client)
    m = re.search(r'<form[^>]*action="/lead"[^>]*>', html)
    assert m, "lead form must post to /lead"
    assert 'method="post"' in m.group(0)
    for field in LEAD_FIELDS + ["hp_website"]:
        assert re.search(rf'name="{field}"', html), f"missing form field {field}"


def test_redirect_anchor_exists(client):
    # /lead redirects to /?thanks=1#lead-form, so that id must exist on the page
    assert 'id="lead-form"' in _page(client)


def test_thanks_banner_does_not_overpromise(client):
    r = client.get("/?thanks=1")
    text = _visible_text(r.text)
    assert "confirmation email" in text
    assert "within 24 hours" not in text


def test_lead_form_still_works_end_to_end(client, monkeypatch):
    sent = []
    monkeypatch.setattr(app_module, "send_email", lambda *a, **k: sent.append(a) or True)

    r = client.post(
        "/lead",
        data={
            "name": "Jane Smith", "business": "Smith Plumbing LLC",
            "email": "Jane@Example.com", "website": "https://example.com",
            "role": "Owner", "budget": "$5k–$20k", "cadence": "Weekly",
            "recent": "Within 1 week", "hp_website": "",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/?thanks=1#lead-form"

    db = app_module.SessionLocal()
    try:
        lead = db.query(Lead).one()
        assert lead.email == "jane@example.com"
        assert lead.tier in ("hot", "warm", "cold")
        assert lead.score is not None
    finally:
        db.close()

    recipients = [a[0] for a in sent]
    assert "jane@example.com" in recipients  # instant reply to the lead
    assert app_module.ADMIN_NOTIFY_EMAIL in recipients  # owner alert


def test_honeypot_still_blocks_bots(client, monkeypatch):
    monkeypatch.setattr(app_module, "send_email", lambda *a, **k: True)
    r = client.post("/lead", data={"name": "Bot", "email": "b@example.com", "hp_website": "spam"},
                    follow_redirects=False)
    assert r.status_code == 303
    db = app_module.SessionLocal()
    try:
        assert db.query(Lead).count() == 0
    finally:
        db.close()
