"""Tests for the homepage polish patch (nav, footer, form fields, scoring)."""
import importlib

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client():
    import app as app_module

    importlib.reload(app_module)
    return TestClient(app_module.app)


def _score(**kw):
    import app as app_module

    base = dict(budget="", cadence="", recent="", role="", website="", link="", email="")
    base.update(kw)
    return app_module._score_lead(**base)


def test_homepage_has_no_leftover_creator_copy(client):
    html = client.get("/").text
    low = html.lower()
    assert "create. share. scale" not in low
    assert "post content" not in low
    assert "marketing campaign" not in low
    assert "chkd" not in low
    assert "Web inquiries you get each month" in html
    assert "How fast do you reply today?" in html


def test_public_nav_has_no_builder_or_admin_button(client):
    html = client.get("/").text
    assert 'href="/builder"' not in html
    assert ">Admin<" not in html
    assert 'href="/#apply"' in html
    # admin login stays reachable from the footer
    assert 'href="/login"' in html


def test_pilot_cta_not_repeated_as_a_wall(client):
    html = client.get("/").text
    assert html.count("Start with a free 30") <= 2


def test_form_posts_to_lead_with_expected_fields(client):
    html = client.get("/").text
    for name in ("name", "business", "email", "website", "role", "budget", "cadence", "recent"):
        assert f'name="{name}"' in html


def test_scoring_understands_new_form_answers():
    busy_slow, _, notes = _score(
        cadence="Inquiries: 30+ a month", recent="Reply: next day or later"
    )
    quiet_fast, _, _ = _score(
        cadence="Inquiries: under 10 a month", recent="Reply: within an hour"
    )
    assert busy_slow > quiet_fast
    assert "Inquiries: 30+/month" in notes
    assert "Reply speed: next day or later" in notes


def test_old_scoring_values_still_work():
    s, _, notes = _score(cadence="Weekly", recent="Within 1 week")
    assert s == 25
    assert "Cadence: weekly" in notes


def test_lead_submission_still_saves(client):
    r = client.post(
        "/lead",
        data={
            "name": "Polish Test",
            "business": "Polish Plumbing",
            "email": "",
            "role": "Owner",
            "budget": "$5k–$20k",
            "cadence": "Inquiries: 10-30 a month",
            "recent": "Reply: same day",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303


def test_public_pages_never_name_get_chkd(client):
    for path in ("/", "/privacy", "/terms"):
        assert "chkd" not in client.get(path).text.lower(), path


def test_homepage_shows_both_jobs_and_stays_honest(client):
    text = client.get("/").text
    assert "Turn a no-name business into the name people call." in text
    assert "Never lose a lead" in text
    assert "Get chosen" in text
    assert "Starts after your pilot" in text
    assert "we do not promise results" in text.lower()
