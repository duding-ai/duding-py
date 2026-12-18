"""Tests for the Discord owner-alert patch.

Safety: throwaway SQLite database; the Discord HTTP call and every email are
mocked. Nothing here talks to the network.
"""
import logging
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_TMP = tempfile.mkdtemp(prefix="duding-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP}/test.db"
for _k in ("RESEND_API_KEY", "STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET",
           "DISCORD_BOT_TOKEN", "DISCORD_CHANNEL_ID", "DISCORD_LEADS_CHANNEL_ID"):
    os.environ.pop(_k, None)

import httpx
import pytest
from fastapi.testclient import TestClient

import app as app_module
from models.lead import Lead
from services import lead_alerts

if not str(app_module.engine.url).startswith("sqlite"):
    pytest.skip("refusing to run against a non-SQLite database", allow_module_level=True)

FAKE_TOKEN = "fake-token-for-tests"
EMAIL = "jane.private@example.com"
PHONE = "407-555-0187"


class FakeResponse:
    def __init__(self, status_code=200):
        self.status_code = status_code
        self.text = "{}"


@pytest.fixture()
def discord_calls(monkeypatch):
    """Mock the Discord HTTP call and record every request."""
    calls = []

    def fake_post(url, **kwargs):
        calls.append({"url": url, **kwargs})
        return FakeResponse(200)

    monkeypatch.setattr(httpx, "post", fake_post)
    return calls


@pytest.fixture()
def discord_env(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("DISCORD_LEADS_CHANNEL_ID", "123456789")


@pytest.fixture(autouse=True)
def clean_leads(monkeypatch):
    monkeypatch.setattr(app_module, "send_email", lambda *a, **k: True)
    db = app_module.SessionLocal()
    try:
        db.query(Lead).delete()
        db.commit()
    finally:
        db.close()
    yield


# ---------------------------------------------------------------- message text
def test_message_has_name_business_score_tier():
    msg = lead_alerts.format_lead_alert("Jane Smith", "Smith Plumbing", 82, "hot")
    assert "Jane Smith" in msg
    assert "Smith Plumbing" in msg
    assert "82" in msg
    assert "HOT" in msg


def test_message_scrubs_email_and_phone_typed_into_text_fields():
    msg = lead_alerts.format_lead_alert(f"Jane {EMAIL}", f"Smith Plumbing call {PHONE}", 50, "warm")
    assert EMAIL not in msg
    assert "jane.private" not in msg
    assert PHONE not in msg
    assert "555-0187" not in msg


def test_message_cannot_ping_everyone_or_embed_links_or_flood():
    msg = lead_alerts.format_lead_alert("@everyone **hi**\nsecond line", "https://evil.example " + "x" * 500, 1, "cold")
    assert "@everyone" not in msg
    assert "\n" not in msg
    assert "https://" not in msg
    assert len(msg) < 300


def test_message_handles_missing_values():
    msg = lead_alerts.format_lead_alert(None, "", None, None)
    assert "Unknown name" in msg and "n/a" in msg


# ---------------------------------------------------------------- the sender
def test_skips_quietly_when_not_configured(discord_calls, caplog):
    with caplog.at_level(logging.INFO, logger="duding.lead_alerts"):
        assert lead_alerts.post_lead_alert("J", "B", 10, "cold") is False
    assert discord_calls == []
    assert any("not set" in r.getMessage() for r in caplog.records)


def test_skips_when_only_token_is_set(monkeypatch, discord_calls):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", FAKE_TOKEN)
    assert lead_alerts.post_lead_alert("J", "B", 10, "cold") is False
    assert discord_calls == []


def test_posts_to_the_channel_with_bot_auth(discord_env, discord_calls):
    assert lead_alerts.post_lead_alert("Jane", "Smith Plumbing", 77, "hot") is True
    assert len(discord_calls) == 1
    call = discord_calls[0]
    assert call["url"] == "https://discord.com/api/v10/channels/123456789/messages"
    assert call["headers"]["Authorization"] == f"Bot {FAKE_TOKEN}"
    assert call["json"]["allowed_mentions"] == {"parse": []}
    assert "Jane" in call["json"]["content"]
    assert call["timeout"]


def test_leads_channel_override_wins(discord_env, monkeypatch, discord_calls):
    monkeypatch.setenv("DISCORD_LEADS_CHANNEL_ID", "999")
    lead_alerts.post_lead_alert("Jane", "B", 1, "cold")
    assert discord_calls[0]["url"].endswith("/channels/999/messages")


def test_http_error_is_swallowed_and_logged_without_secrets(discord_env, monkeypatch, caplog):
    monkeypatch.setattr(httpx, "post", lambda *a, **k: FakeResponse(403))
    with caplog.at_level(logging.INFO, logger="duding.lead_alerts"):
        assert lead_alerts.post_lead_alert("Jane", "B", 1, "cold") is False
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "403" in logged
    assert FAKE_TOKEN not in logged


def test_network_exception_is_swallowed_and_logged_without_secrets(discord_env, monkeypatch, caplog):
    def boom(*a, **k):
        raise httpx.ConnectError(f"cannot connect using {FAKE_TOKEN}")

    monkeypatch.setattr(httpx, "post", boom)
    with caplog.at_level(logging.INFO, logger="duding.lead_alerts"):
        assert lead_alerts.post_lead_alert("Jane", "B", 1, "cold") is False
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "ConnectError" in logged
    assert FAKE_TOKEN not in logged


# ---------------------------------------------------------------- /lead wiring
FORM = {
    "name": "Jane Smith", "business": "Smith Plumbing LLC", "email": EMAIL,
    "website": "https://smith.example", "role": "Owner", "budget": "$20k–$100k",
    "cadence": "2–3x per week", "recent": "Within 1 week",
}


def test_lead_submission_posts_discord_alert_without_email_or_phone(discord_env, discord_calls):
    client = TestClient(app_module.app)
    r = client.post("/lead", data={**FORM, "link": f"call me {PHONE}"}, follow_redirects=False)
    assert r.status_code == 303
    assert len(discord_calls) == 1
    content = discord_calls[0]["json"]["content"]
    assert "Jane Smith" in content and "Smith Plumbing LLC" in content
    assert "HOT" in content or "WARM" in content or "COLD" in content
    assert EMAIL not in content and "jane.private" not in content
    assert PHONE not in content
    # nothing else in the request body carries them either
    assert EMAIL not in repr(discord_calls[0]) and PHONE not in repr(discord_calls[0])

    db = app_module.SessionLocal()
    try:
        lead = db.query(Lead).one()
        assert str(lead.score) in content and lead.tier.upper() in content
    finally:
        db.close()


def test_lead_still_saved_when_discord_is_down(discord_env, monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "post", boom)
    client = TestClient(app_module.app)
    r = client.post("/lead", data=FORM, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/?thanks=1#lead-form"
    db = app_module.SessionLocal()
    try:
        assert db.query(Lead).count() == 1
    finally:
        db.close()


def test_lead_works_with_discord_not_configured(discord_calls):
    client = TestClient(app_module.app)
    r = client.post("/lead", data=FORM, follow_redirects=False)
    assert r.status_code == 303
    assert discord_calls == []


def test_alert_is_sent_after_the_response(discord_env, monkeypatch):
    events = []

    class Probe:
        def __init__(self, inner):
            self.inner = inner

        async def __call__(self, scope, receive, send):
            async def _send(message):
                if message["type"] == "http.response.start":
                    events.append("response_start")
                await send(message)

            await self.inner(scope, receive, _send)

    monkeypatch.setattr(httpx, "post", lambda *a, **k: events.append("discord") or FakeResponse(200))
    client = TestClient(Probe(app_module.app))
    client.post("/lead", data=FORM, follow_redirects=False)
    assert events.index("response_start") < events.index("discord")


def test_honeypot_submissions_send_no_alert(discord_env, discord_calls):
    client = TestClient(app_module.app)
    client.post("/lead", data={**FORM, "hp_website": "bot"}, follow_redirects=False)
    assert discord_calls == []


def test_never_falls_back_to_public_chkd_channel(monkeypatch):
    """Only DISCORD_LEADS_CHANNEL_ID may be used; the CHKD community channel must never receive lead alerts."""
    calls = []
    monkeypatch.setattr(httpx, "post", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setenv("DISCORD_BOT_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("DISCORD_CHANNEL_ID", "999999999")
    monkeypatch.delenv("DISCORD_LEADS_CHANNEL_ID", raising=False)
    assert lead_alerts.post_lead_alert("Jane", "Acme", 50, "warm") is False
    assert calls == []
