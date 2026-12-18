"""Tests for the per-client content + trend engine (patch 09).

Safety: no network and no real Anthropic calls. Claude, the website reader,
the image renderer and email are all replaced with stubs. Runs only on SQLite.
"""
import importlib.util
import json
import os
import sys
import tempfile
import uuid

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
_TMP = tempfile.mkdtemp(prefix="duding-test-")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TMP}/test.db")
for _k in ("ANTHROPIC_API_KEY", "APIFY_API_KEY", "RESEND_API_KEY", "STRIPE_SECRET_KEY"):
    os.environ.pop(_k, None)

import pytest
from fastapi.testclient import TestClient

import app as app_module
from models.client import Client
from models.client_brand_profile import ClientBrandProfile
from models.content_piece import ContentPiece
from models.social_intelligence_report import SocialIntelligenceReport
from services import client_engine as ce
from services import content_gen, social_intelligence

if not str(app_module.engine.url).startswith("sqlite"):
    pytest.skip("refusing to run against a non-SQLite database", allow_module_level=True)


# ------------------------------------------------------------------ fixtures
@pytest.fixture()
def db():
    s = app_module.SessionLocal()
    yield s
    s.close()


@pytest.fixture()
def no_side_effects(monkeypatch):
    sent = []
    monkeypatch.setattr(ce, "send_email", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(ce, "render_client_piece", lambda piece, profile: ["QUJD"])
    monkeypatch.setattr(ce, "scrape_site", lambda url: {
        "url": url, "title": "Smith Plumbing", "description": "Plumbing repairs in Orlando.",
        "headings": ["Water heater repair", "Drain cleaning", "Leak detection"],
        "paragraphs": ["We repair water heaters, clear drains and find leaks for Orlando homeowners."],
        "ok": True})
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    return sent


def make_client(db, name="Smith Plumbing", domain="smithplumbing.example", ctype="retainer"):
    c = Client(name=f"{name} {uuid.uuid4().hex[:6]}", type=ctype, status="active", domain=domain)
    db.add(c)
    db.commit()
    db.refresh(c)
    return c


@pytest.fixture()
def plumber(db):
    c = make_client(db)
    yield c
    db.query(ContentPiece).filter(ContentPiece.client_id == c.id).delete()
    db.query(SocialIntelligenceReport).filter(SocialIntelligenceReport.client_id == c.id).delete()
    db.query(ClientBrandProfile).filter(ClientBrandProfile.client_id == c.id).delete()
    db.query(Client).filter(Client.id == c.id).delete()
    db.commit()


@pytest.fixture()
def admin():
    tc = TestClient(app_module.app)
    r = tc.post("/login", data={"email": app_module.ADMIN_EMAIL, "password": app_module.ADMIN_PASSWORD},
                follow_redirects=False)
    assert r.status_code in (302, 303)
    return tc


def good_piece(i, ctype="tip_card", body="Ask what is included before any work starts."):
    return {"content_type": ctype, "title": f"Piece {i}",
            "slides": [{"headline": f"TIP NUMBER {i}", "body": body}],
            "caption": "Plain advice from Smith Plumbing in Orlando.\n\nCall for a free quote",
            "hashtags": ["#orlando", "#plumbing"]}


# ------------------------------------------------------------------ profile CRUD
def test_profile_create_update_and_validation(db, plumber):
    row = ce.save_profile(db, plumber.id, {
        "business_name": "Smith Plumbing", "website_url": "smithplumbing.example", "category": "plumbing",
        "city": "Orlando", "offer": "Water heater repair", "cta": "Call for a free quote",
        "brand_color": "#ff5a5f", "platforms": "Instagram, tiktok, myspace",
        "competitors": "@rival_one\ntiktok:rival_two\nfacebook:rival_three\nbad handle!\n@rival_one"})
    assert row.website_url == "https://smithplumbing.example"        # scheme added
    assert row.platforms == "instagram,tiktok"                       # unknown platform dropped
    comps = json.loads(row.competitors)
    assert [(c["platform"], c["handle"]) for c in comps] == [
        ("tiktok", "rival_one"), ("tiktok", "rival_two"), ("facebook", "rival_three")]  # dupes + junk dropped

    again = ce.save_profile(db, plumber.id, {"business_name": "Smith & Sons", "brand_color": "red",
                                             "website_url": "javascript:alert(1)"})
    assert again.id == row.id                                        # update, not a second row
    assert again.business_name == "Smith & Sons"
    assert again.brand_color is None                                 # invalid color rejected
    assert again.website_url is None                                 # non-http(s) rejected
    assert db.query(ClientBrandProfile).filter_by(client_id=plumber.id).count() == 1
    assert ce.competitors_to_text(row.competitors) == ""             # overwritten by the second save


def test_profile_view_falls_back_to_client_row(db, plumber):
    view = ce.profile_view(plumber, None)
    assert view["business_name"] == plumber.name
    assert view["website_url"] == "https://smithplumbing.example"
    assert view["competitors"] == []


# ------------------------------------------------------------------ Get CHKD is unchanged
def test_chkd_prompt_and_stub_unchanged(monkeypatch):
    captured = {}

    class _Msg:
        content = [type("B", (), {"text": json.dumps({"pieces": []})})()]

    class _Client:
        def __init__(self, api_key=None):
            self.messages = self

        def create(self, **kw):
            captured.update(kw)
            return _Msg()

    fake = type(sys)("anthropic")
    fake.Anthropic = _Client
    monkeypatch.setitem(sys.modules, "anthropic", fake)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")

    ctx = {"stats": {"total_users": 10, "total_checkins": 20, "active_streaks": 5, "highest_streak": 7}}
    content_gen.generate_content_plans({"top_hooks": ["h"]}, ctx)
    prompt = captured["messages"][0]["content"]
    assert captured["model"] == "claude-sonnet-4-6"
    assert "You are a social media content strategist for CHKD" in prompt
    assert "Generate exactly 10 Instagram content pieces for CHKD" in prompt
    assert "https://getchkd.app" in prompt
    assert "- 2 quote_card" in prompt and "- 2 ad_angle_card" in prompt
    assert "- Total users: 10" in prompt

    monkeypatch.delenv("ANTHROPIC_API_KEY")
    stub = content_gen._stub_content_plans({}, ctx)
    assert len(stub) == 10 and stub[0]["title"] == "Go dark" and stub[0]["content_type"] == "quote_card"


def test_chkd_client_never_goes_through_generic_engine(db, monkeypatch):
    chkd = db.query(Client).filter(Client.domain == "getchkd.app").first()
    created = False
    if not chkd:
        chkd = Client(name="CHKD", type="internal", status="active", domain="getchkd.app")
        db.add(chkd)
        db.commit()
        created = True
    try:
        def boom(*a, **k):
            raise AssertionError("generic engine must not run for Get CHKD")

        monkeypatch.setattr(ce, "run_client_content", boom)
        monkeypatch.setattr(ce, "run_client_intelligence", boom)
        assert ce.is_generic_client(chkd.id) is False
        # legacy paths run (stubbed to stop early, no network)
        monkeypatch.setattr(content_gen, "scrape_app_context", lambda: {"stats": {}})
        monkeypatch.setattr(content_gen, "generate_content_plans", lambda *a, **k: [])
        assert content_gen.run_weekly_content_gen(chkd.id) == 0
        monkeypatch.setattr(social_intelligence, "scrape_competitor_data", lambda: [])
        assert social_intelligence.run_weekly_intelligence(chkd.id) == {}
    finally:
        if created:
            db.query(Client).filter(Client.id == chkd.id).delete()
            db.commit()


def test_unknown_client_id_keeps_legacy_behavior(monkeypatch):
    assert ce.is_generic_client(10_000_000) is False


def test_chkd_profile_route_refused(db, admin):
    chkd = db.query(Client).filter(Client.domain == "getchkd.app").first()
    created = False
    if not chkd:
        chkd = Client(name="CHKD", type="internal", status="active", domain="getchkd.app")
        db.add(chkd)
        db.commit()
        created = True
    try:
        r = admin.post(f"/dashboard/clients/{chkd.id}/brand-profile", data={"business_name": "x"},
                       follow_redirects=False)
        assert r.status_code == 400
    finally:
        if created:
            db.query(Client).filter(Client.id == chkd.id).delete()
            db.commit()


# ------------------------------------------------------------------ content for a plumber
def test_content_for_plumber_with_claude_mocked(db, plumber, no_side_effects, monkeypatch):
    ce.save_profile(db, plumber.id, {"business_name": "Smith Plumbing", "website_url": "https://smithplumbing.example",
                                     "category": "plumbing", "city": "Orlando", "cta": "Call for a free quote"})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    pieces = [good_piece(i) for i in range(1, 9)]
    pieces.append(good_piece(9, body="Trusted by 5,000 families and 50% cheaper than anyone."))   # invented numbers
    pieces.append(good_piece(10, body="Powered by Get CHKD and Duding."))                          # other brands
    monkeypatch.setattr(ce, "_anthropic_text", lambda prompt, n: json.dumps({"pieces": pieces}))

    saved = ce.run_client_content(plumber.id)
    assert saved == 8
    rows = db.query(ContentPiece).filter(ContentPiece.client_id == plumber.id).all()
    assert len(rows) == 8 and {r.status for r in rows} == {"draft"}
    blob = " ".join((r.title or "") + (r.caption or "") for r in rows).lower()
    assert "chkd" not in blob and "duding" not in blob and "5,000" not in blob
    assert db.query(ContentPiece).filter(ContentPiece.client_id != plumber.id,
                                         ContentPiece.title.like("Piece %")).count() == 0
    assert no_side_effects, "owner email should be sent"


def test_prompt_contains_only_this_clients_facts(plumber):
    profile = ce.profile_view(plumber, None)
    profile.update(category="plumbing", city="Orlando", offer="Water heater repair", cta="Call us")
    site = {"headings": ["Drain cleaning"], "paragraphs": ["We clear drains."]}
    prompt = ce.build_content_prompt(profile, site, {})
    assert "Drain cleaning" in prompt and "Orlando" in prompt and "plumbing" in prompt
    assert "chkd" not in prompt.lower() and "duding" not in prompt.lower()
    assert "Do not invent statistics" in prompt


def test_fallback_when_no_api_key(db, plumber, no_side_effects):
    ce.save_profile(db, plumber.id, {"business_name": "Smith Plumbing", "category": "plumbing",
                                     "city": "Orlando", "cta": "Call for a free quote",
                                     "offer": "Water heater repair"})
    saved = ce.run_client_content(plumber.id)
    assert saved == 10
    rows = db.query(ContentPiece).filter(ContentPiece.client_id == plumber.id).all()
    text = " ".join((r.caption or "") for r in rows).lower()
    assert "smith plumbing" in text
    for banned in ("chkd", "duding", "award", "guarantee", "%", "$"):
        assert banned not in text


def test_fallback_when_claude_errors_or_returns_junk(db, plumber, no_side_effects, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    monkeypatch.setattr(ce, "_anthropic_text", lambda p, n: (_ for _ in ()).throw(RuntimeError("down")))
    assert ce.run_client_content(plumber.id) == 10
    monkeypatch.setattr(ce, "_anthropic_text", lambda p, n: "not json at all")
    assert ce.run_client_content(plumber.id) == 10          # same titles upsert, no duplicates
    assert db.query(ContentPiece).filter(ContentPiece.client_id == plumber.id).count() == 10


def test_piece_validation_rules():
    src = "Smith Plumbing in Orlando. Call for a free quote. Open since 1998."
    assert ce.piece_problems(good_piece(1), src) == []
    bad_number = good_piece(1, body="We fixed 4,200 leaks.")
    assert any("number" in p for p in ce.piece_problems(bad_number, src))
    assert ce.piece_problems(good_piece(1, body="Open since 1998."), src) == []        # number is in the facts
    assert any("unsupported" in p for p in ce.piece_problems(good_piece(1, body="Award-winning service."), src))
    assert any("chkd" in p for p in ce.piece_problems(good_piece(1, body="Try CHKD."), src))
    assert any("duding" in p for p in ce.piece_problems(good_piece(1, body="Made by Duding."), src))
    assert ce.piece_problems({"content_type": "nope", "slides": []}, src)


# ------------------------------------------------------------------ trend research
def test_report_is_keyed_to_the_right_client(db, plumber, no_side_effects):
    other = make_client(db, name="Other Roofing", domain="otherroofing.example")
    try:
        ce.save_profile(db, plumber.id, {"business_name": "Smith Plumbing", "category": "plumbing",
                                         "competitors": "tiktok:rival_one"})
        result = ce.run_client_intelligence(plumber.id)
        assert result["_sample_data"] is True and result["_stub"] is True
        mine = db.query(SocialIntelligenceReport).filter_by(client_id=plumber.id).all()
        assert len(mine) == 1
        assert db.query(SocialIntelligenceReport).filter_by(client_id=other.id).count() == 0
        analysis = json.loads(mine[0].analysis)
        assert {"top_hooks", "winning_themes", "ad_angles", "content_ideas"} <= set(analysis)
        raw = json.loads(mine[0].raw_data)
        assert all(p["_sample"] for p in raw) and raw[0]["authorMeta"]["name"] == "rival_one"
        assert "chkd" not in mine[0].analysis.lower() and "discipline" not in mine[0].analysis.lower()
        ce.run_client_intelligence(plumber.id)                       # same week: updates, no duplicate
        assert db.query(SocialIntelligenceReport).filter_by(client_id=plumber.id).count() == 1
    finally:
        db.query(Client).filter(Client.id == other.id).delete()
        db.commit()


def test_social_entrypoint_dispatches_other_clients_to_generic_engine(db, plumber, no_side_effects):
    out = social_intelligence.run_weekly_intelligence(plumber.id)
    assert out.get("_sample_data") is True
    assert db.query(SocialIntelligenceReport).filter_by(client_id=plumber.id).count() == 1


def test_content_entrypoint_dispatches_other_clients_to_generic_engine(db, plumber, no_side_effects):
    assert content_gen.run_weekly_content_gen(plumber.id) == 10


def test_live_posts_used_when_apify_key_present(db, plumber, no_side_effects, monkeypatch):
    monkeypatch.setattr(social_intelligence, "APIFY_API_KEY", "key-not-real")
    live = [{"id": "1", "text": "Real post", "authorMeta": {"name": "rival_one", "nickName": "r"},
             "stats": {"playCount": 100, "diggCount": 1, "commentCount": 0, "shareCount": 0, "collectCount": 0}}]
    monkeypatch.setattr(social_intelligence, "_fetch_apify", lambda c: live)
    posts, sample = ce.gather_posts({"competitors": [{"platform": "tiktok", "handle": "rival_one"}],
                                     "category": "plumbing"})
    assert sample is False and posts == live


# ------------------------------------------------------------------ website reader safety
@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://example.com", "http://127.0.0.1:8000",
                                 "http://localhost/admin", "http://169.254.169.254/latest/meta-data",
                                 "http://10.0.0.5", "", "not a url"])
def test_site_reader_refuses_private_and_odd_urls(url):
    assert ce._is_public_http_url(url) is False
    assert ce.scrape_site(url)["ok"] is False


# ------------------------------------------------------------------ admin-only + UI
def test_routes_require_admin(db, plumber):
    tc = TestClient(app_module.app)
    r = tc.get(f"/dashboard/clients/{plumber.id}", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/login"
    for path in ("brand-profile", "content/run", "social-intelligence/run"):
        r = tc.post(f"/dashboard/clients/{plumber.id}/{path}", data={}, follow_redirects=False)
        assert r.status_code == 403, path
    assert db.query(ClientBrandProfile).filter_by(client_id=plumber.id).count() == 0


def test_brand_panel_save_and_render(db, plumber, admin, no_side_effects):
    page = admin.get(f"/dashboard/clients/{plumber.id}")
    assert page.status_code == 200
    assert "Brand growth" in page.text and "Save brand profile" in page.text
    assert "Generate this week" in page.text and "Run trend research" in page.text

    r = admin.post(f"/dashboard/clients/{plumber.id}/brand-profile",
                   data={"business_name": "Smith Plumbing", "category": "plumbing", "city": "Orlando",
                         "website_url": "smithplumbing.example", "competitors": "@rival_one"},
                   follow_redirects=False)
    assert r.status_code == 303 and "saved=1" in r.headers["location"]
    page = admin.get(f"/dashboard/clients/{plumber.id}?saved=1")
    assert 'value="Smith Plumbing"' in page.text and "tiktok:rival_one" in page.text
    assert "Brand profile saved" in page.text

    ce.run_client_content(plumber.id)
    page = admin.get(f"/dashboard/clients/{plumber.id}")
    assert "This week's content (10)" in page.text and "data:image/png;base64,QUJD" in page.text


def test_brand_panel_on_install_clients_too(db, admin):
    c = make_client(db, name="Install Co", domain="installco.example", ctype="install")
    try:
        assert "Brand growth" in admin.get(f"/dashboard/clients/{c.id}").text
    finally:
        db.query(Client).filter(Client.id == c.id).delete()
        db.commit()


def test_download_filename_is_not_chkd_for_other_clients(db, plumber, admin, no_side_effects):
    ce.run_client_content(plumber.id)
    piece = db.query(ContentPiece).filter_by(client_id=plumber.id).first()
    r = admin.get(f"/dashboard/clients/{plumber.id}/content/{piece.id}/download")
    assert r.status_code == 200
    assert "chkd" not in r.headers["content-disposition"].lower()


# ------------------------------------------------------------------ migration idempotency
def test_table_setup_is_idempotent():
    ce.ensure_profile_table(app_module.engine)
    ce.ensure_profile_table(app_module.engine)
    from sqlalchemy import inspect
    assert "client_brand_profiles" in inspect(app_module.engine).get_table_names()


def test_alembic_migration_runs_twice_and_on_fresh_db():
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, inspect

    path = os.path.join(_ROOT, "migrations", "versions", "d4a7c1e9b2f0_add_client_brand_profiles.py")
    spec = importlib.util.spec_from_file_location("mig_d4a7", path)
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)
    assert mig.down_revision == "b3e9f1a2c847"

    eng = create_engine("sqlite://")
    with eng.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            mig.upgrade()
            mig.upgrade()           # second run must be a no-op
        assert "client_brand_profiles" in inspect(conn).get_table_names()
        cols = {c["name"] for c in inspect(conn).get_columns("client_brand_profiles")}
        assert {"client_id", "business_name", "website_url", "category", "city", "voice_notes",
                "offer", "cta", "brand_color", "platforms", "competitors"} <= cols


@pytest.mark.parametrize("raw,expected", [
    ("smithplumbing.example", "https://smithplumbing.example"),
    ("http://smithplumbing.example/about", "http://smithplumbing.example/about"),
    ("https://smithplumbing.example:8443/x", "https://smithplumbing.example:8443/x"),
    ("javascript:alert(1)", None), ("data:text/html,hi", None), ("mailto:a@b.co", None),
    ("ftp://files.example.com", None), ("localhost", None), ("https://bad host.com", None),
    ("", None), (None, None),
])
def test_normalize_url(raw, expected):
    assert ce.normalize_url(raw) == expected
