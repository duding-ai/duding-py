"""Tests for the hardening patch (docs off, robots/favicon, https, background email).

Safety: forces a throwaway SQLite database, stubs Stripe and every email send.
Nothing here talks to the network.
"""
import os
import subprocess
import sys
import tempfile
import uuid

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

_TMP = tempfile.mkdtemp(prefix="duding-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP}/test.db"
for _k in ("RESEND_API_KEY", "STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET", "ENABLE_DOCS",
           "DISCORD_BOT_TOKEN", "DISCORD_CHANNEL_ID"):
    os.environ.pop(_k, None)

import pytest
from fastapi.testclient import TestClient

import app as app_module
from models.build import Build
from models.lead import Lead
from models.outreach_prospect import OutreachProspect
from models.retainer_client import RetainerClient

if not str(app_module.engine.url).startswith("sqlite"):
    pytest.skip("refusing to run against a non-SQLite database", allow_module_level=True)

HTTPS = {"X-Forwarded-Proto": "https"}


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
class Probe:
    """ASGI wrapper that records when the response starts, so a test can prove
    an email was sent AFTER the visitor already had their response."""

    def __init__(self, inner, events):
        self.inner = inner
        self.events = events

    async def __call__(self, scope, receive, send):
        async def _send(message):
            if message["type"] == "http.response.start":
                self.events.append("response_start")
            await send(message)

        await self.inner(scope, receive, _send)


def _admin_login(client):
    r = client.post(
        "/login",
        data={"email": app_module.ADMIN_EMAIL, "password": app_module.ADMIN_PASSWORD},
        follow_redirects=False,
    )
    assert r.status_code == 303


@pytest.fixture()
def client():
    return TestClient(app_module.app)


@pytest.fixture(autouse=True)
def clean_tables():
    db = app_module.SessionLocal()
    try:
        for model in (Lead, Build, OutreachProspect, RetainerClient):
            db.query(model).delete()
        db.commit()
    finally:
        db.close()
    app_module._unknown_path_hits.clear()  # keep the scanner rate-limit out of the way
    yield


def _make_build() -> str:
    db = app_module.SessionLocal()
    try:
        b = Build(
            build_id=str(uuid.uuid4()), contact_name="Jane", email="jane@example.com",
            business_name="Smith Plumbing", business_type="plumbing",
            lead_volume_tier="0_20", stripe_confirmed=True, package_tier="starter",
            total_price_cents=250000, timeline_days=5, deposit_amount_cents=50000,
            deposit_paid=False, status="CONFIGURED",
        )
        db.add(b)
        db.commit()
        return b.build_id
    finally:
        db.close()


class _FakeStripeSession:
    id = "cs_test_123"
    url = "https://checkout.stripe.com/c/pay/cs_test_123"


@pytest.fixture()
def stripe_stub(monkeypatch):
    calls = {}

    def fake_create(**kwargs):
        calls.update(kwargs)
        return _FakeStripeSession()

    monkeypatch.setattr(app_module, "STRIPE_SECRET_KEY", "sk_test_dummy")
    monkeypatch.setattr(app_module, "STRIPE_SUCCESS_URL", "")
    monkeypatch.setattr(app_module, "STRIPE_CANCEL_URL", "")
    monkeypatch.setattr(app_module.stripe.checkout.Session, "create", staticmethod(fake_create))
    return calls


# --------------------------------------------------------------------------
# docs are off unless ENABLE_DOCS=1
# --------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_docs_disabled_by_default(client, path):
    assert client.get(path).status_code == 404


@pytest.mark.parametrize("value,expected_disabled", [
    ("", True), ("0", True), ("true", True), ("yes", True), ("1", False), (" 1 ", False),
])
def test_docs_kwargs(monkeypatch, value, expected_disabled):
    monkeypatch.setenv("ENABLE_DOCS", value)
    kwargs = app_module._docs_kwargs()
    if expected_disabled:
        assert kwargs == {"docs_url": None, "redoc_url": None, "openapi_url": None}
    else:
        assert kwargs == {}


def test_docs_enabled_when_env_is_1():
    """Boot the app in a fresh interpreter with ENABLE_DOCS=1 (the env var is read at import)."""
    code = (
        "from fastapi.testclient import TestClient\n"
        "import app\n"
        "c = TestClient(app.app)\n"
        "print('DOCS', c.get('/docs').status_code, c.get('/openapi.json').status_code)\n"
    )
    env = {k: v for k, v in os.environ.items()
           if k not in ("RESEND_API_KEY", "STRIPE_SECRET_KEY", "DISCORD_BOT_TOKEN")}
    env.update({"ENABLE_DOCS": "1", "DATABASE_URL": f"sqlite:///{_TMP}/docs_on.db"})
    out = subprocess.run([sys.executable, "-c", code], cwd=_ROOT, env=env,
                         capture_output=True, text=True, timeout=120)
    assert "DOCS 200 200" in out.stdout, out.stdout + out.stderr


# --------------------------------------------------------------------------
# robots.txt / favicon
# --------------------------------------------------------------------------
def test_robots_txt(client):
    r = client.get("/robots.txt")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    lines = r.text.splitlines()
    assert "User-agent: *" in lines
    for path in ("/dashboard", "/automation", "/login", "/builder/summary", "/debug"):
        assert f"Disallow: {path}" in lines


def test_favicon_204_when_no_icon(client, monkeypatch, tmp_path):
    monkeypatch.setattr(app_module, "BASE_DIR", tmp_path)
    r = client.get("/favicon.ico")
    assert r.status_code == 204
    assert r.content == b""


def test_favicon_served_when_icon_exists(client, monkeypatch, tmp_path):
    (tmp_path / "static").mkdir()
    (tmp_path / "static" / "favicon.ico").write_bytes(b"\x00\x00\x01\x00")
    monkeypatch.setattr(app_module, "BASE_DIR", tmp_path)
    r = client.get("/favicon.ico")
    assert r.status_code == 200
    assert r.content == b"\x00\x00\x01\x00"


# --------------------------------------------------------------------------
# https everywhere
# --------------------------------------------------------------------------
def test_stripe_urls_are_https_with_forwarded_proto(client, stripe_stub):
    build_id = _make_build()
    r = client.post(f"/builder/deposit/{build_id}", headers=HTTPS, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == _FakeStripeSession.url
    assert stripe_stub["success_url"].startswith("https://testserver/builder/summary/")
    assert stripe_stub["success_url"].endswith("paid=1")
    assert stripe_stub["cancel_url"].startswith("https://testserver/builder/summary/")
    assert stripe_stub["cancel_url"].endswith("canceled=1")


def test_local_dev_stays_http_but_proxy_header_switches_to_https(stripe_stub):
    """On localhost without the proxy header nothing is forced; with it, https."""
    build_id = _make_build()
    local = TestClient(app_module.app, base_url="http://localhost")
    local.post(f"/builder/deposit/{build_id}", follow_redirects=False)
    assert stripe_stub["success_url"].startswith("http://localhost/")
    local.post(f"/builder/deposit/{build_id}", headers=HTTPS, follow_redirects=False)
    assert stripe_stub["success_url"].startswith("https://localhost/")


def test_stripe_urls_on_a_real_host_are_https_even_without_header(client, stripe_stub):
    build_id = _make_build()
    client.post(f"/builder/deposit/{build_id}", follow_redirects=False)  # host is "testserver"
    assert stripe_stub["success_url"].startswith("https://testserver/")


def test_env_supplied_stripe_urls_are_upgraded_to_https(client, stripe_stub, monkeypatch):
    monkeypatch.setattr(app_module, "STRIPE_SUCCESS_URL", "http://duding.example/thanks")
    monkeypatch.setattr(app_module, "STRIPE_CANCEL_URL", "http://duding.example/cancel")
    build_id = _make_build()
    client.post(f"/builder/deposit/{build_id}", follow_redirects=False)
    assert stripe_stub["success_url"] == "https://duding.example/thanks"
    assert stripe_stub["cancel_url"] == "https://duding.example/cancel"


def test_force_https_leaves_localhost_and_https_alone():
    f = app_module._force_https
    assert f("http://localhost:8000/x") == "http://localhost:8000/x"
    assert f("http://127.0.0.1/x") == "http://127.0.0.1/x"
    assert f("https://a.example/x") == "https://a.example/x"
    assert f("http://a.example/x") == "https://a.example/x"
    assert f("/relative") == "/relative"


def test_deposit_form_posts_to_relative_url(client):
    build_id = _make_build()
    r = client.get(f"/builder/summary/{build_id}", headers=HTTPS)
    assert r.status_code == 200
    assert f'action="/builder/deposit/{build_id}"' in r.text
    assert "http://testserver" not in r.text


def test_framework_redirects_use_https(client):
    # Starlette's trailing-slash redirect builds an absolute URL from the request scheme.
    r = client.get("/health/", headers=HTTPS, follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "https://testserver/health"


def test_app_redirects_are_relative(client):
    r = client.get("/builder/summary/does-not-exist", headers=HTTPS, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/builder"


@pytest.mark.parametrize("header,expected", [
    ("https", "https"), ("https, http", "https"), ("HTTPS", "https"),
    ("http", "http"), ("javascript:alert(1)", "http"), ("", "http"),
])
def test_forwarded_proto_parsing(header, expected):
    seen = {}

    async def inner(scope, receive, send):
        seen["scheme"] = scope["scheme"]

    mw = app_module.ForwardedProtoMiddleware(inner)
    scope = {"type": "http", "scheme": "http", "headers": [(b"x-forwarded-proto", header.encode())]}

    import asyncio
    asyncio.run(mw(scope, None, None))
    assert seen["scheme"] == expected


# --------------------------------------------------------------------------
# email is sent in the background, after the response
# --------------------------------------------------------------------------
def _recording_sender(events, sent):
    def fake(*args, **kwargs):
        events.append("email")
        sent.append(args)
        return True

    return fake


def _assert_email_after_response(events):
    assert "email" in events, "email was never sent"
    assert "response_start" in events
    assert events.index("response_start") < events.index("email"), events


def test_lead_emails_are_background(monkeypatch):
    events, sent = [], []
    monkeypatch.setattr(app_module, "send_email", _recording_sender(events, sent))
    c = TestClient(Probe(app_module.app, events))
    r = c.post("/lead", data={"name": "J", "business": "B", "email": "j@example.com"},
               follow_redirects=False)
    assert r.status_code == 303
    _assert_email_after_response(events)
    assert len(sent) == 2  # owner alert + reply to the lead


def test_pending_prospect_send_is_background(monkeypatch):
    db = app_module.SessionLocal()
    try:
        p = OutreachProspect(email="owner@example.com", status="pending_review",
                             last_email_subject="Hi", last_message="Hello there")
        db.add(p)
        db.commit()
        pid = p.id
    finally:
        db.close()

    events, sent = [], []
    monkeypatch.setattr(app_module, "send_email", _recording_sender(events, sent))
    c = TestClient(Probe(app_module.app, events))
    _admin_login(c)
    events.clear()
    r = c.post(f"/dashboard/outreach/{pid}/send", follow_redirects=False)
    assert r.status_code == 303
    _assert_email_after_response(events)
    assert sent[0][:3] == ("owner@example.com", "Hi", "Hello there")


def test_bulk_outreach_send_is_background(monkeypatch):
    monkeypatch.setattr(app_module, "scrape_business_profile",
                        lambda t: {"business_name": "Smith Plumbing", "final_url": "https://smith.example"})
    monkeypatch.setattr(app_module, "resolve_business_url", lambda t: "https://smith.example")
    monkeypatch.setattr(app_module, "_get_outreach_email_for_target",
                        lambda t, u: ("owner@smith.example", "direct", "stub"))
    monkeypatch.setattr(app_module, "build_outreach_email", lambda p, t: ("Subject", "Body"))
    events, sent = [], []
    monkeypatch.setattr(app_module, "send_email", _recording_sender(events, sent))
    c = TestClient(Probe(app_module.app, events))
    _admin_login(c)
    events.clear()
    r = c.post("/dashboard/outreach/run", data={"targets": "https://smith.example"},
               follow_redirects=False)
    assert r.status_code == 303
    _assert_email_after_response(events)
    assert sent[0][:3] == ("owner@smith.example", "Subject", "Body")


def test_retainer_onboard_alert_is_background(monkeypatch):
    db = app_module.SessionLocal()
    try:
        db.add(RetainerClient(build_id="b-1", tier="growth", email="c@example.com",
                              contact_name="C", business_name="Biz"))
        db.commit()
    finally:
        db.close()
    events, sent = [], []
    monkeypatch.setattr(app_module, "send_email", _recording_sender(events, sent))
    c = TestClient(Probe(app_module.app, events))
    r = c.post("/retainer/onboard/b-1/growth", data={"ad_account_email": "ads@example.com"})
    assert r.status_code == 200
    _assert_email_after_response(events)
    assert sent[0][0] == app_module.ADMIN_NOTIFY_EMAIL


def test_chkd_waitlist_confirmation_is_background(monkeypatch):
    class FakeResp:
        status_code = 201
        text = ""

    import httpx
    monkeypatch.setattr(httpx, "post", lambda *a, **k: FakeResp())
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "dummy")
    monkeypatch.setattr(app_module, "CHKD_CLIENT_SECRET", "test-secret")
    app_module._chkd_waitlist_ip_hits.clear()
    events, sent = [], []
    monkeypatch.setattr(app_module, "send_email", _recording_sender(events, sent))
    c = TestClient(Probe(app_module.app, events))
    r = c.post("/chkd/waitlist", json={"email": "fan@example.com"},
               headers={"CHKD-Client-Secret": "test-secret"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "already_on_list": False}
    _assert_email_after_response(events)
    assert sent[0][0] == "fan@example.com"
