"""
services/lead_alerts.py — short "new lead" alert posted to a Discord channel.

Used by the /lead handler as a background task, so it must NEVER raise and
must never slow down or break the visitor's form submission.

Env vars (read at call time):
  DISCORD_BOT_TOKEN          bot token (same one services/discord.py uses)
  DISCORD_CHANNEL_ID         channel to post in
  DISCORD_LEADS_CHANNEL_ID   REQUIRED for alerts. DISCORD_CHANNEL_ID is never used, so
                             lead alerts can go to a private channel instead of
                             the channel the CHKD community bot already uses.

If the token or channel is missing, nothing is sent and one log line is written.

Privacy: the message only ever contains name, business, score and tier. The
lead's email and phone are never passed in, and anything that looks like an
email address or phone number inside the name/business text is scrubbed too.
"""
import logging
import os
import re
from typing import Optional

import httpx

logger = logging.getLogger("duding.lead_alerts")

DISCORD_API = "https://discord.com/api/v10"

_EMAIL_RE = re.compile(r"[^\s@<>()\[\]]+@[^\s@<>()\[\]]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?<![\w])\+?\d[\d\s().\-]{6,}\d(?![\w])")
_MAX_FIELD = 60


def _clean(value: Optional[str], fallback: str) -> str:
    """One short, single-line, ping-safe piece of text."""
    text = str(value or "").strip()
    text = _EMAIL_RE.sub("[removed]", text)
    text = _PHONE_RE.sub("[removed]", text)
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"[*_`~|>\\]", "", text)          # no markdown
    text = text.replace("@", "@\u200b")              # no @everyone / @here pings
    text = re.sub(r"(?i)https?://", "", text)       # no auto-embedding links
    text = text[:_MAX_FIELD].strip()
    return text or fallback


def format_lead_alert(name, business, score, tier) -> str:
    """Build the one-line alert text. Takes no email or phone on purpose."""
    tier_text = _clean(tier, "unscored").upper()
    try:
        score_text = str(int(score))
    except (TypeError, ValueError):
        score_text = "n/a"
    return (
        f"New lead: {_clean(name, 'Unknown name')} "
        f"({_clean(business, 'no business given')}) "
        f"— score {score_text}, tier {tier_text}"
    )


def post_lead_alert(name, business, score, tier) -> bool:
    """Post the alert. Returns True if Discord accepted it, False otherwise.

    Never raises. Never logs the bot token or the message body.
    """
    try:
        token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
        # Dedicated private channel ONLY. Never fall back to DISCORD_CHANNEL_ID:
        # that is the public Get CHKD community channel, and Duding must never
        # be visibly tied to it.
        channel_id = os.getenv("DISCORD_LEADS_CHANNEL_ID", "").strip()
        if not token or not channel_id:
            logger.info("lead alert skipped: DISCORD_BOT_TOKEN / DISCORD_LEADS_CHANNEL_ID not set")
            return False

        response = httpx.post(
            f"{DISCORD_API}/channels/{channel_id}/messages",
            headers={
                "Authorization": f"Bot {token}",
                "Content-Type": "application/json",
            },
            json={
                "content": format_lead_alert(name, business, score, tier),
                "allowed_mentions": {"parse": []},
            },
            timeout=10,
        )
        if response.status_code in (200, 201):
            return True
        logger.warning("lead alert failed: Discord returned HTTP %s", response.status_code)
        return False
    except Exception as exc:  # noqa: BLE001 — an alert must never break the lead form
        logger.warning("lead alert failed: %s", type(exc).__name__)
        return False
