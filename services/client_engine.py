"""
services/client_engine.py — content + trend research for ANY client.

Get CHKD keeps its own built-in pipeline (services/content_gen.py and
services/social_intelligence.py, unchanged). Every other client is routed
here by the small dispatch at the top of run_weekly_content_gen() and
run_weekly_intelligence().

What it does for a client, driven by a ClientBrandProfile row:
  1. Reads the client's own website for real copy.
  2. Asks Claude for a weekly set of 10 pieces (tips, FAQs, an offer card,
     carousels, 3 ad angles). Only facts from the profile/website are allowed.
  3. Checks every piece before saving: no unsupported numbers or claims, and
     never any mention of Duding or Get CHKD.
  4. Renders the images with the same Playwright renderer used for CHKD.
  5. Saves to content_pieces / social_intelligence_reports for that client_id.

Nothing here runs on a schedule. It runs when an admin clicks a button.

Env: ANTHROPIC_API_KEY (copy), APIFY_API_KEY (real competitor posts; optional).
Without a key the engine still works and says so ("sample data" / "stub").
"""

import html as _html
import ipaddress
import json
import os
import re
import socket
import textwrap
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from services.email import send_email

TOMMY_EMAIL = os.getenv("TOMMY_EMAIL", "tomcampos1@aol.com")
CHKD_DOMAIN = "getchkd.app"
MODEL = "claude-sonnet-4-6"

# Words that must never appear in anything generated for a non-CHKD client.
FORBIDDEN_BRANDS = ("chkd", "duding")

ALLOWED_TYPES = {"tip_card", "faq_card", "offer_card", "carousel", "ad_angle_card"}

# Claims a model likes to invent. Allowed only if the phrase is in the source facts.
_UNSUPPORTED_PHRASES = (
    "award-winning", "award winning", "#1", "number one", "best in", "guarantee",
    "years of experience", "years in business", "family-owned", "family owned",
    "5-star", "five-star", "five star", "trusted by", "licensed", "insured",
    "bbb", "certified", "voted", "top-rated", "top rated", "satisfaction",
    "same-day", "same day", "24/7", "free estimate", "free quote",
)

# ──────────────────────────────────────────────────────────────────────────────
# Routing
# ──────────────────────────────────────────────────────────────────────────────


def is_chkd_domain(domain: Optional[str]) -> bool:
    return (domain or "").strip().lower().replace("https://", "").replace("http://", "").strip("/") == CHKD_DOMAIN


def is_generic_client(client_id: int) -> bool:
    """True when the client exists and is NOT Get CHKD.

    A missing client returns False so the legacy CHKD code path keeps
    behaving exactly as before for any id it was already called with.
    """
    from db import SessionLocal
    from models.client import Client

    db = SessionLocal()
    try:
        c = db.query(Client).filter(Client.id == client_id).first()
        return bool(c) and not is_chkd_domain(c.domain)
    finally:
        db.close()


# ──────────────────────────────────────────────────────────────────────────────
# Brand profile (CRUD + validation)
# ──────────────────────────────────────────────────────────────────────────────

_HANDLE_RE = re.compile(r"^[A-Za-z0-9_.]{1,40}$")
_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_PLATFORMS = ("instagram", "tiktok", "facebook")
DEFAULT_COLOR = "#1f2937"


def _clip(value: Any, limit: int) -> Optional[str]:
    s = (str(value) if value is not None else "").strip()
    return s[:limit] if s else None


def normalize_url(raw: Optional[str]) -> Optional[str]:
    s = (raw or "").strip()
    if not s:
        return None
    if re.match(r"^[a-z][a-z0-9+.-]*://", s, re.I) and not re.match(r"^https?://", s, re.I):
        return None                                   # ftp://, file://, ...
    if not re.match(r"^https?://", s, re.I):
        if re.match(r"^[a-z][a-z0-9+.-]*:(?!\d)", s, re.I):
            return None                               # javascript:, data:, mailto:, ...
        s = "https://" + s
    try:
        p = urlparse(s)
        host = p.hostname or ""
        p.port  # raises ValueError on a bad port
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not re.match(r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$", host):
        return None
    return s[:300]


def parse_competitors(text: Optional[str]) -> List[Dict[str, str]]:
    """One per line: '@handle', 'handle', or 'tiktok:handle'. Max 8."""
    out: List[Dict[str, str]] = []
    seen = set()
    for line in (text or "").replace(",", "\n").splitlines():
        line = line.strip()
        if not line:
            continue
        platform = "tiktok"
        if ":" in line:
            platform, line = [x.strip() for x in line.split(":", 1)]
            platform = platform.lower()
        handle = line.lstrip("@").strip()
        if platform not in _PLATFORMS or not _HANDLE_RE.match(handle):
            continue
        key = (platform, handle.lower())
        if key in seen:
            continue
        seen.add(key)
        out.append({"platform": platform, "handle": handle, "display_name": handle})
        if len(out) >= 8:
            break
    return out


def competitors_to_text(raw: Optional[str]) -> str:
    try:
        items = json.loads(raw) if raw else []
    except ValueError:
        items = []
    return "\n".join(f"{c.get('platform', 'tiktok')}:{c.get('handle', '')}" for c in items)


def get_profile(db, client_id: int):
    from models.client_brand_profile import ClientBrandProfile

    return db.query(ClientBrandProfile).filter(ClientBrandProfile.client_id == client_id).first()


def save_profile(db, client_id: int, form: Dict[str, Any]):
    """Create or update the profile from a submitted form. Returns the row."""
    from models.client_brand_profile import ClientBrandProfile

    row = get_profile(db, client_id)
    if not row:
        row = ClientBrandProfile(client_id=client_id)
        db.add(row)

    color = (form.get("brand_color") or "").strip()
    platforms = [p for p in re.split(r"[,\s]+", (form.get("platforms") or "").lower()) if p in _PLATFORMS]

    row.business_name = _clip(form.get("business_name"), 120)
    row.website_url = normalize_url(form.get("website_url"))
    row.category = _clip(form.get("category"), 80)
    row.city = _clip(form.get("city"), 80)
    row.voice_notes = _clip(form.get("voice_notes"), 600)
    row.offer = _clip(form.get("offer"), 400)
    row.cta = _clip(form.get("cta"), 120)
    row.brand_color = color if _COLOR_RE.match(color) else None
    row.platforms = ",".join(dict.fromkeys(platforms)) or None
    row.competitors = json.dumps(parse_competitors(form.get("competitors")))
    db.commit()
    db.refresh(row)
    return row


def profile_view(client, row) -> Dict[str, Any]:
    """Plain dict the engine and templates use. Falls back to the Client row."""
    domain = (client.domain or "").strip()
    return {
        "business_name": (getattr(row, "business_name", None) or client.name or "").strip(),
        "website_url": getattr(row, "website_url", None) or normalize_url(domain),
        "category": (getattr(row, "category", None) or "").strip(),
        "city": (getattr(row, "city", None) or "").strip(),
        "voice_notes": (getattr(row, "voice_notes", None) or "").strip(),
        "offer": (getattr(row, "offer", None) or "").strip(),
        "cta": (getattr(row, "cta", None) or "").strip(),
        "brand_color": getattr(row, "brand_color", None) or DEFAULT_COLOR,
        "platforms": [p for p in (getattr(row, "platforms", None) or "").split(",") if p],
        "competitors": json.loads(row.competitors) if getattr(row, "competitors", None) else [],
    }


# ──────────────────────────────────────────────────────────────────────────────
# Website reader (with basic SSRF protection)
# ──────────────────────────────────────────────────────────────────────────────

_MAX_BYTES = 600_000


def _is_public_http_url(url: str) -> bool:
    """Refuse non-http(s) URLs and anything that resolves to a private address."""
    try:
        p = urlparse(url)
        if p.scheme not in ("http", "https") or not p.hostname:
            return False
        infos = socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80))
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                    or ip.is_multicast or ip.is_unspecified):
                return False
        return bool(infos)
    except Exception:
        return False


def scrape_site(url: Optional[str]) -> Dict[str, Any]:
    """Read the client's public website. Never raises; returns empty lists on failure."""
    site: Dict[str, Any] = {"url": url, "title": "", "description": "", "headings": [], "paragraphs": [], "ok": False}
    if not url or not _is_public_http_url(url):
        return site
    try:
        with httpx.Client(timeout=10, follow_redirects=True,
                          headers={"User-Agent": "Mozilla/5.0 (compatible; DudingBot/1.0)"}) as c:
            r = c.get(url)
        if r.status_code != 200 or "html" not in r.headers.get("content-type", "").lower():
            return site
        # A redirect must not land on a private address either.
        if str(r.url) != url and not _is_public_http_url(str(r.url)):
            return site
        soup = BeautifulSoup(r.content[:_MAX_BYTES], "html.parser")
        for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "form"]):
            tag.decompose()
        site["title"] = (soup.title.string or "").strip()[:160] if soup.title and soup.title.string else ""
        meta = soup.find("meta", attrs={"name": "description"})
        site["description"] = (meta.get("content") or "").strip()[:300] if meta else ""
        site["headings"] = [h.get_text(" ", strip=True)[:120] for h in soup.find_all(["h1", "h2", "h3"])][:15]
        paras = [p.get_text(" ", strip=True) for p in soup.find_all(["p", "li"])]
        site["paragraphs"] = [t[:300] for t in paras if len(t) >= 40][:20]
        site["ok"] = bool(site["headings"] or site["paragraphs"] or site["description"])
    except Exception as exc:
        print(f"[client_engine] site read failed for {url}: {exc}")
    return site


def facts_text(profile: Dict[str, Any], site: Dict[str, Any]) -> str:
    """Everything the engine is allowed to treat as a fact about the business."""
    parts = [
        profile.get("business_name", ""), profile.get("category", ""), profile.get("city", ""),
        profile.get("offer", ""), profile.get("cta", ""), profile.get("voice_notes", ""),
        site.get("title", ""), site.get("description", ""),
        " ".join(site.get("headings", [])), " ".join(site.get("paragraphs", [])),
    ]
    return " ".join(p for p in parts if p)


# ──────────────────────────────────────────────────────────────────────────────
# Piece validation: facts only, no other brand names
# ──────────────────────────────────────────────────────────────────────────────

_NUM_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")


def piece_text(piece: Dict[str, Any]) -> str:
    bits: List[str] = [str(piece.get("title") or ""), str(piece.get("caption") or ""),
                       " ".join(str(h) for h in piece.get("hashtags") or [])]
    for s in piece.get("slides") or []:
        if isinstance(s, dict):
            bits.append(str(s.get("headline") or ""))
            bits.append(str(s.get("body") or ""))
            bits.append(str(s.get("subtext") or ""))
    return " ".join(bits)


def piece_problems(piece: Dict[str, Any], source: str) -> List[str]:
    """Reasons this piece must not be saved. Empty list = fine."""
    problems: List[str] = []
    text = piece_text(piece)
    low = text.lower()
    src = (source or "").lower()

    if piece.get("content_type") not in ALLOWED_TYPES:
        problems.append("unknown content_type")
    slides = piece.get("slides")
    if not isinstance(slides, list) or not slides or not all(isinstance(s, dict) for s in slides):
        problems.append("no slides")
    elif not any((s.get("headline") or "").strip() for s in slides):
        problems.append("empty headline")

    for brand in FORBIDDEN_BRANDS:
        if brand in low:
            problems.append(f"mentions {brand}")

    for token in _NUM_RE.findall(text):
        plain = token.replace(",", "")
        if plain.isdigit() and 1 <= int(plain) <= 10:
            continue  # list counts like "3 signs" are fine
        if token not in source and plain not in src.replace(",", ""):
            problems.append(f"number not in facts: {token}")
            break
    if ("%" in text and "%" not in source) or ("$" in text and "$" not in source):
        problems.append("price/percent not in facts")

    for phrase in _UNSUPPORTED_PHRASES:
        if phrase in low and phrase not in src:
            problems.append(f"unsupported claim: {phrase}")
            break
    return problems


def clean_pieces(pieces: Any, source: str) -> Tuple[List[Dict[str, Any]], List[str]]:
    good: List[Dict[str, Any]] = []
    dropped: List[str] = []
    for p in pieces if isinstance(pieces, list) else []:
        if not isinstance(p, dict):
            continue
        issues = piece_problems(p, source)
        if issues:
            dropped.append(f"{p.get('title', '?')}: {issues[0]}")
            continue
        good.append(p)
    return good[:10], dropped


# ──────────────────────────────────────────────────────────────────────────────
# Content plans: Claude first, honest fallback second
# ──────────────────────────────────────────────────────────────────────────────

def build_content_prompt(profile: Dict[str, Any], site: Dict[str, Any], intel: Dict[str, Any]) -> str:
    where = f" in {profile['city']}" if profile.get("city") else ""
    kind = profile.get("category") or "local business"
    heads = "\n".join(f"- {h}" for h in site.get("headings", [])[:12]) or "- (website could not be read)"
    paras = "\n".join(f"- {t}" for t in site.get("paragraphs", [])[:10]) or "- (none)"
    themes = "\n".join(f"- {t.get('theme', '')}: {t.get('why', '')}" for t in (intel.get("winning_themes") or [])[:3]) or "- (none yet)"
    angles = "\n".join(f"- {a.get('headline', '')}" for a in (intel.get("ad_angles") or [])[:3]) or "- (none yet)"
    cta = profile.get("cta") or (f"Visit {profile['website_url']}" if profile.get("website_url") else "Get in touch")
    return textwrap.dedent(f"""
        You write social media content for {profile['business_name']}, a {kind} business{where}.
        Voice notes from the owner: {profile.get('voice_notes') or 'plain, friendly, direct. No hype.'}

        FACTS YOU MAY USE (this is the only source of facts):
        Business: {profile['business_name']}
        Offer: {profile.get('offer') or '(not provided)'}
        Call to action: {cta}
        Website headings:
        {heads}
        Website text:
        {paras}

        IDEAS FROM TREND RESEARCH (themes only, not facts about the business):
        {themes}
        {angles}

        HARD RULES
        - Use only the facts above. Do not invent statistics, prices, percentages, years in business,
          awards, licenses, guarantees, reviews, testimonials, customer names or results.
        - Educational tips must be general, safe and true for any {kind} business.
        - Never mention any other company or product. No emojis.
        - Headlines are UPPERCASE, max 8 words.

        Make exactly 10 pieces:
        - 3 tip_card: one slide, a useful tip for the owner's customers
        - 1 faq_card: one slide, a common question and a short honest answer
        - 1 offer_card: one slide, the offer above (use tip_card instead if no offer was provided)
        - 2 carousel: 4-6 slides each, e.g. "What to check before you call" or "What to expect on the first visit"
        - 3 ad_angle_card: one slide each, a headline plus one short line

        For each piece return: content_type, title (5 words max), slides (array of {{headline, body}}),
        caption (3-4 short paragraphs, ends with the call to action), hashtags (8-10, include the city if known).
        Return ONLY valid JSON: {{"pieces": [...]}}
    """).strip()


def _extract_json(raw: str) -> Any:
    raw = raw.strip()
    if raw.startswith("```"):
        parts = raw.split("```")
        raw = parts[1] if len(parts) > 1 else raw
        if raw.startswith("json"):
            raw = raw[4:]
    return json.loads(raw.strip())


def _anthropic_text(prompt: str, max_tokens: int) -> str:
    import anthropic

    client = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY", ""))
    msg = client.messages.create(model=MODEL, max_tokens=max_tokens, messages=[{"role": "user", "content": prompt}])
    return msg.content[0].text


def stub_plans(profile: Dict[str, Any], site: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Generic, honest copy used when Claude is unavailable. Facts: profile + site only."""
    name = profile["business_name"]
    kind = profile.get("category") or "local service"
    city = profile.get("city")
    where = f" in {city}" if city else ""
    cta = profile.get("cta") or (f"Visit {profile['website_url']}" if profile.get("website_url") else "Get in touch")
    offer = profile.get("offer")
    tag_city = "#" + re.sub(r"[^A-Za-z0-9]", "", city) if city else None
    tags = [t for t in (f"#{re.sub(r'[^A-Za-z0-9]', '', kind)}", tag_city, "#localbusiness", "#smallbusiness",
                        "#supportlocal", "#shoplocal", "#homeowners", "#tips") if t]

    def piece(ctype, title, slides, caption):
        return {"content_type": ctype, "title": title, "slides": slides,
                "caption": f"{caption}\n\n{cta}", "hashtags": tags}

    heads = [h for h in site.get("headings", []) if 3 < len(h) < 60][:3]
    service_line = ", ".join(heads) if heads else kind

    pieces = [
        piece("tip_card", "Ask before you book",
              [{"headline": "ASK WHAT'S INCLUDED", "body": "Before you hire anyone, ask exactly what the price covers."}],
              f"A clear scope saves everyone time. Ask what is included before any work starts.\n\n{name} is happy to answer questions{where}."),
        piece("tip_card", "Write down the details",
              [{"headline": "WRITE IT DOWN", "body": "Note what you see, when it started and where. It helps any pro help you faster."}],
              "Good notes make the first call easier. Keep them handy."),
        piece("tip_card", "Take clear photos",
              [{"headline": "PHOTOS HELP", "body": "A few clear photos let a pro understand the job before the visit."}],
              "Photos save time on both sides."),
        piece("faq_card", "How to get started",
              [{"headline": "HOW DO I GET STARTED?", "body": f"Reach out to {name} and describe what you need. We will take it from there."}],
              f"New to {kind}? Start with a simple message about what you need."),
        piece("offer_card" if offer else "tip_card", "What we offer" if offer else "Ask about options",
              [{"headline": "WHAT WE OFFER" if offer else "ASK ABOUT OPTIONS", "body": offer or "There is often more than one way to solve a problem. Ask for options."}],
              (offer or "Ask about your options before you decide.")),
        piece("carousel", "What to check first",
              [{"headline": "BEFORE YOU CALL", "body": "A short checklist."},
               {"headline": "WRITE IT DOWN", "body": "What you see, and when it started."},
               {"headline": "TAKE PHOTOS", "body": "Clear pictures of the problem area."},
               {"headline": "ASK QUESTIONS", "body": "What is included, and what is not."},
               {"headline": "REACH OUT", "body": cta, "is_cta": True}],
              f"Four quick steps before you call any {kind} pro."),
        piece("carousel", "What we do",
              [{"headline": f"WHAT {name.upper()} DOES", "body": service_line[:140]},
               {"headline": "WHO WE HELP", "body": f"People{where} who need {kind} help."},
               {"headline": "GET IN TOUCH", "body": cta, "is_cta": True}],
              f"A quick look at what {name} does."),
        piece("ad_angle_card", "Ad angle one",
              [{"headline": "NEED HELP? ASK US.", "body": f"{name} helps with {kind}{where}. {cta}."}],
              f"{name}{where}."),
        piece("ad_angle_card", "Ad angle two",
              [{"headline": "REAL ANSWERS FIRST", "body": f"Ask {name} your questions before you decide."}],
              f"{name}{where}."),
        piece("ad_angle_card", "Ad angle three",
              [{"headline": "START WITH A MESSAGE", "body": f"Tell {name} what you need. {cta}."}],
              f"{name}{where}."),
    ]
    return pieces


def generate_client_plans(profile: Dict[str, Any], site: Dict[str, Any], intel: Optional[Dict[str, Any]] = None
                          ) -> Tuple[List[Dict[str, Any]], str, List[str]]:
    """Returns (pieces, mode, dropped). mode is 'claude' or 'stub'."""
    source = facts_text(profile, site)
    if os.getenv("ANTHROPIC_API_KEY", ""):
        try:
            data = _extract_json(_anthropic_text(build_content_prompt(profile, site, intel or {}), 8192))
            good, dropped = clean_pieces(data.get("pieces", []), source)
            if len(good) >= 6:
                return good, "claude", dropped
            print(f"[client_engine] only {len(good)} valid pieces from Claude — using stub. Dropped: {dropped}")
        except Exception as exc:
            print(f"[client_engine] Claude call failed: {exc}")
    good, dropped = clean_pieces(stub_plans(profile, site), source)
    return good, "stub", dropped


# ──────────────────────────────────────────────────────────────────────────────
# Rendering (same Playwright path as CHKD, different look)
# ──────────────────────────────────────────────────────────────────────────────

_FONT = "'Inter','Segoe UI',Helvetica,Arial,sans-serif"


def _e(s: Any) -> str:
    return _html.escape(str(s or ""), quote=True)


def _footer_domain(profile: Dict[str, Any]) -> str:
    host = urlparse(profile.get("website_url") or "").hostname or ""
    return host.replace("www.", "")


def _page(inner: str, bg: str = "#ffffff", fg: str = "#111827") -> str:
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>
*{{box-sizing:border-box;margin:0;padding:0}}
html,body{{width:1080px;height:1080px;overflow:hidden}}
body{{background:{bg};color:{fg};font-family:{_FONT};position:relative}}
</style></head><body>{inner}</body></html>"""


def _frame(profile: Dict[str, Any], body: str, dark: bool = False) -> str:
    accent = profile["brand_color"]
    fg = "#ffffff" if dark else "#111827"
    muted = "#9ca3af" if dark else "#6b7280"
    return _page(f"""
<div style="position:absolute;left:0;top:0;width:100%;height:14px;background:{accent}"></div>
<div style="padding:84px 88px 72px;height:100%;display:flex;flex-direction:column;justify-content:space-between">
  <div style="font-size:26px;font-weight:700;letter-spacing:.04em;color:{muted}">{_e(profile['business_name'])}</div>
  <div>{body}</div>
  <div style="font-size:24px;font-weight:600;color:{muted}">{_e(_footer_domain(profile))}</div>
</div>""", bg="#0f172a" if dark else "#ffffff", fg=fg)


def _html_single(profile: Dict[str, Any], headline: str, body: str, dark: bool = False) -> str:
    accent = profile["brand_color"] if not dark else "#ffffff"
    sub = "#cbd5e1" if dark else "#374151"
    return _frame(profile, f"""
<div style="font-size:92px;font-weight:900;line-height:.98;text-transform:uppercase;letter-spacing:-.02em">{_e(headline)}</div>
<div style="width:72px;height:8px;background:{accent};margin:40px 0"></div>
<div style="font-size:40px;font-weight:500;line-height:1.35;color:{sub};max-width:880px">{_e(body)}</div>""", dark=dark)


def _html_slide(profile: Dict[str, Any], n: int, total: int, headline: str, body: str, is_cta: bool) -> str:
    accent = profile["brand_color"]
    dots = "".join(
        f'<div style="flex:1;height:6px;border-radius:3px;background:{accent if i < n else "#e5e7eb"};margin:0 3px"></div>'
        for i in range(1, total + 1))
    return _frame(profile, f"""
<div style="display:flex;margin-bottom:56px">{dots}</div>
<div style="font-size:78px;font-weight:900;line-height:1;text-transform:uppercase;letter-spacing:-.02em;color:{accent if is_cta else '#111827'}">{_e(headline)}</div>
<div style="width:72px;height:8px;background:{accent};margin:36px 0"></div>
<div style="font-size:42px;font-weight:500;line-height:1.35;color:#374151">{_e(body)}</div>""")


def render_client_piece(piece: Dict[str, Any], profile: Dict[str, Any]) -> List[str]:
    """Base64 PNGs, one per slide. Empty list when rendering is unavailable."""
    from services.content_gen import _png_to_b64, _render_html_to_png

    ctype = piece.get("content_type")
    slides = piece.get("slides") or []
    out: List[str] = []
    try:
        if ctype == "carousel":
            total = len(slides)
            for i, s in enumerate(slides, 1):
                png = _render_html_to_png(_html_slide(profile, i, total, s.get("headline", ""), s.get("body", ""),
                                                      bool(s.get("is_cta"))))
                if png:
                    out.append(_png_to_b64(png))
        else:
            s = slides[0] if slides else {}
            png = _render_html_to_png(_html_single(profile, s.get("headline", ""), s.get("body", ""),
                                                   dark=(ctype == "ad_angle_card")))
            if png:
                out.append(_png_to_b64(png))
    except Exception as exc:
        print(f"[client_engine] render failed for {ctype}: {exc}")
    return out


# ──────────────────────────────────────────────────────────────────────────────
# Pipeline: content
# ──────────────────────────────────────────────────────────────────────────────

def _monday(today: Optional[date] = None) -> date:
    today = today or datetime.now(timezone.utc).date()
    return today - timedelta(days=today.weekday())


def latest_intel(db, client_id: int) -> Dict[str, Any]:
    from models.social_intelligence_report import SocialIntelligenceReport

    r = (db.query(SocialIntelligenceReport).filter(SocialIntelligenceReport.client_id == client_id)
         .order_by(SocialIntelligenceReport.week_of.desc()).first())
    try:
        return json.loads(r.analysis) if r and r.analysis else {}
    except ValueError:
        return {}


def run_client_content(client_id: int, intel_report: Optional[Dict[str, Any]] = None) -> int:
    """Generate and save this week's pieces for one non-CHKD client. Returns pieces saved."""
    from db import SessionLocal
    from models.client import Client
    from models.content_piece import ContentPiece

    db = SessionLocal()
    saved = 0
    try:
        client = db.query(Client).filter(Client.id == client_id).first()
        if not client or is_chkd_domain(client.domain):
            return 0
        profile = profile_view(client, get_profile(db, client_id))
        site = scrape_site(profile["website_url"])
        intel = intel_report or latest_intel(db, client_id)
        pieces, mode, dropped = generate_client_plans(profile, site, intel)
        print(f"[client_engine] content client_id={client_id} mode={mode} pieces={len(pieces)} dropped={len(dropped)}")
        week_of = _monday()
        for plan in pieces:
            images = render_client_piece(plan, profile)
            status = "draft" if images else "render_failed"
            title = (plan.get("title") or plan["content_type"])[:80]
            row = db.query(ContentPiece).filter(
                ContentPiece.client_id == client_id, ContentPiece.week_of == week_of,
                ContentPiece.title == title).first()
            fields = dict(content_type=plan["content_type"], caption=plan.get("caption", ""),
                          hashtags=json.dumps(plan.get("hashtags", [])),
                          image_data=json.dumps(images) if images else None,
                          slide_count=max(len(images), 1), status=status)
            if row:
                for k, v in fields.items():
                    setattr(row, k, v)
            else:
                db.add(ContentPiece(client_id=client_id, week_of=week_of, title=title, **fields))
            db.commit()
            saved += 1
        try:
            note = "" if mode == "claude" else "\n(Written from the built-in fallback copy: ANTHROPIC_API_KEY missing or the AI call failed.)\n"
            send_email(TOMMY_EMAIL, f"Content ready: {profile['business_name']} (week of {week_of:%b %d})",
                       f"{saved} pieces for {profile['business_name']} are ready to review.{note}\n"
                       f"https://duding.ai/dashboard/clients/{client_id}#brand-engine\n", from_name="Duding")
        except Exception as exc:
            print(f"[client_engine] email failed: {exc}")
    except Exception as exc:
        db.rollback()
        print(f"[client_engine] content ERROR client_id={client_id}: {exc}")
    finally:
        db.close()
    return saved


# ──────────────────────────────────────────────────────────────────────────────
# Pipeline: trend research
# ──────────────────────────────────────────────────────────────────────────────

def _sample_posts(profile: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Clearly fake placeholder posts so the report has its normal shape.

    No engagement numbers: sample data must not look like measurements.
    """
    kind = profile.get("category") or "local service"
    handles = [c["handle"] for c in profile.get("competitors", [])] or ["sample_account"]
    texts = [
        f"3 things to check before you hire a {kind} pro",
        "What the first visit looks like, step by step",
        "A question we get all the time, answered in 30 seconds",
        "Behind the scenes: a normal day on the job",
        "Common mistakes we see and how to avoid them",
    ]
    return [{"id": f"sample-{i}", "text": t, "_sample": True,
             "authorMeta": {"name": handles[i % len(handles)], "nickName": handles[i % len(handles)]},
             "stats": {"playCount": 0, "diggCount": 0, "commentCount": 0, "shareCount": 0, "collectCount": 0},
             "contentType": "reel"} for i, t in enumerate(texts)]


def gather_posts(profile: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], bool]:
    """(posts, is_sample). Real posts only with APIFY_API_KEY and TikTok handles."""
    from services import social_intelligence as si

    if si.APIFY_API_KEY:
        posts: List[Dict[str, Any]] = []
        for c in profile.get("competitors", []):
            if c.get("platform") == "tiktok":
                posts.extend(si._fetch_apify(c))
        if posts:
            return posts, False
    return _sample_posts(profile), True


def stub_analysis(profile: Dict[str, Any], sample: bool) -> Dict[str, Any]:
    name = profile["business_name"]
    kind = profile.get("category") or "local service"
    cta = profile.get("cta") or "Get in touch"
    return {
        "top_hooks": [f"3 things to check before you hire a {kind} pro",
                      "What the first visit looks like, step by step",
                      "The question every customer asks us",
                      "Common mistakes and how to avoid them",
                      f"A day on the job with {name}"],
        "winning_themes": [
            {"theme": "Helpful tips", "why": "Practical advice earns saves and shares from people who are not ready to buy yet."},
            {"theme": "Show the work", "why": "People trust what they can see. Short behind-the-scenes clips make a business feel real."},
            {"theme": "Answer the common question", "why": "Direct answers to questions customers already ask build trust before the first call."},
        ],
        "ad_angles": [
            {"headline": "Have a question? Ask first.", "first_line": f"{name} answers your questions before you decide. {cta}."},
            {"headline": "See what the first visit looks like", "first_line": f"A simple walk-through of how {name} works with new customers."},
            {"headline": "Start with a message", "first_line": f"Tell {name} what you need. {cta}."},
        ],
        "content_ideas": [{"hook": h, "structure": ["Open with the question", "Give 3 short, true points", f"End with: {cta}"]}
                          for h in ("3 things to check before you hire a pro", "What the first visit looks like",
                                    "Answering our most common question", "A normal day on the job",
                                    "Mistakes to avoid")],
        "power_words": [],
        "_stub": True, "_sample_data": sample,
    }


def analyze_client(profile: Dict[str, Any], posts: List[Dict[str, Any]], sample: bool) -> Dict[str, Any]:
    if not os.getenv("ANTHROPIC_API_KEY", ""):
        return stub_analysis(profile, sample)
    kind = profile.get("category") or "local service business"
    where = f" in {profile['city']}" if profile.get("city") else ""
    if sample:
        evidence = ("There is NO live competitor data. Do not pretend there is. Give general best-practice themes "
                    f"for a {kind}{where}.")
    else:
        lines = [f'- @{p["authorMeta"]["name"]}: "{(p.get("text") or "")[:140]}" '
                 f'({p.get("stats", {}).get("playCount", 0)} views)' for p in posts[:40]]
        evidence = "Top competitor posts this week:\n" + "\n".join(lines)
    prompt = textwrap.dedent(f"""
        You are a social media strategist for {profile['business_name']}, a {kind}{where}.
        {evidence}

        Return a JSON object with EXACTLY these keys:
        "top_hooks": 5 opening lines that work for this kind of business
        "winning_themes": 3 objects with "theme" and "why" (one sentence)
        "ad_angles": 3 objects with "headline" (max 8 words) and "first_line" (max 25 words) for {profile['business_name']} ads
        "content_ideas": 5 objects with "hook" (max 15 words) and "structure" (3 short steps)
        "power_words": 15 plain words customers of this kind of business use

        Rules: no made-up statistics, prices, awards, reviews or results. Never mention any other company.
        Return ONLY valid JSON.
    """).strip()
    try:
        data = _extract_json(_anthropic_text(prompt, 4096))
        text = json.dumps(data).lower()
        if any(b in text for b in FORBIDDEN_BRANDS) or not isinstance(data, dict):
            raise ValueError("analysis failed brand check")
        data["_sample_data"] = sample
        return data
    except Exception as exc:
        print(f"[client_engine] analysis failed: {exc}")
        return stub_analysis(profile, sample)


def run_client_intelligence(client_id: int) -> Dict[str, Any]:
    """Trend research for one non-CHKD client. Saves a report keyed to client_id."""
    from db import SessionLocal
    from models.client import Client
    from models.social_intelligence_report import SocialIntelligenceReport

    db = SessionLocal()
    analysis: Dict[str, Any] = {}
    try:
        client = db.query(Client).filter(Client.id == client_id).first()
        if not client or is_chkd_domain(client.domain):
            return {}
        profile = profile_view(client, get_profile(db, client_id))
        posts, sample = gather_posts(profile)
        analysis = analyze_client(profile, posts, sample)
        week_of = _monday()
        row = db.query(SocialIntelligenceReport).filter(
            SocialIntelligenceReport.client_id == client_id,
            SocialIntelligenceReport.week_of == week_of).first()
        if row:
            row.raw_data = json.dumps(posts)
            row.analysis = json.dumps(analysis)
        else:
            db.add(SocialIntelligenceReport(client_id=client_id, week_of=week_of,
                                            raw_data=json.dumps(posts), analysis=json.dumps(analysis)))
        db.commit()
        try:
            note = "SAMPLE DATA: no live competitor data (APIFY_API_KEY or competitors missing).\n" if sample else ""
            send_email(TOMMY_EMAIL, f"Trend research: {profile['business_name']} (week of {week_of:%b %d})",
                       f"{note}Top hooks:\n" + "\n".join(f"- {h}" for h in analysis.get("top_hooks", [])) +
                       f"\n\nhttps://duding.ai/dashboard/clients/{client_id}#brand-engine\n", from_name="Duding")
        except Exception as exc:
            print(f"[client_engine] email failed: {exc}")
    except Exception as exc:
        db.rollback()
        print(f"[client_engine] intelligence ERROR client_id={client_id}: {exc}")
    finally:
        db.close()
    return analysis


# ──────────────────────────────────────────────────────────────────────────────
# Table setup (idempotent; safe to call on every startup)
# ──────────────────────────────────────────────────────────────────────────────

def ensure_profile_table(bind) -> None:
    from models.client_brand_profile import ClientBrandProfile

    ClientBrandProfile.__table__.create(bind=bind, checkfirst=True)
