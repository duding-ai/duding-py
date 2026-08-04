"""
services/email_verification.py — Hard verification gate + confidence scoring

Root-cause fix for the 22.6% outreach bounce rate: the pipeline's only
pre-send check was an MX-record lookup (does the domain have a mail
server at all), which cannot tell "domain has mail" from "this
specific mailbox exists." verify_email_deliverable() adds a real
mailbox-existence check as the missing signal.

Fails CLOSED by design, matching the outreach kill-switch pattern:
any timeout, connection error, or ambiguous response (catch-all
domain) returns verified=False. There is no code path where an error
or an inconclusive result becomes a pass.

HISTORY: originally implemented as a raw SMTP RCPT-TO probe (see git
history) — connect directly to the domain's mail server on port 25
and ask whether the mailbox would accept mail. Confirmed in
production (2026-07-28 through 2026-08-04) that Railway blocks
outbound port 25: every single probe failed with
`smtp_unreachable: [Errno 101] Network is unreachable` or a timeout,
which silently zeroed out real send volume for a week (same fail-
closed design, just triggered by the network instead of a bad
address — the two look identical from inside this module, which is
why it went unnoticed). Replaced with Kickbox's HTTPS verification
API (https://api.kickbox.com) — same principle as sending via
Resend's API instead of raw SMTP, so it isn't subject to Railway's
port-25 block. Requires `KICKBOX_API_KEY`; see .env.example.
"""
from __future__ import annotations

import os
from typing import Any, Dict, Optional

import httpx

KICKBOX_API_KEY = os.getenv("KICKBOX_API_KEY", "").strip()
KICKBOX_TIMEOUT_SECONDS = 15

# Role-based local parts — same list the outreach engine already uses
# to classify direct vs. generic (see app.py::_GENERIC_LOCAL), kept
# here as a small independent copy since pattern-risk scoring is a
# distinct concern from email-quality classification.
_ROLE_LOCALPARTS = frozenset({
    "info", "contact", "hello", "hi", "support", "sales", "team",
    "office", "mail", "noreply", "no-reply", "enquiries", "enquiry",
    "billing", "accounts", "staff", "webmaster", "help", "service",
    "services", "general", "company", "business", "care", "news",
    "media", "pr", "marketing", "reservations", "feedback", "jobs",
    "careers", "hr", "legal", "privacy", "security", "customerservice",
    "customer", "customercare", "cs", "inquiry", "inquiries",
})


def verify_email_deliverable(email: str, timeout: int = KICKBOX_TIMEOUT_SECONDS) -> Dict[str, Any]:
    """
    Real mailbox-existence check via Kickbox's HTTPS API (no raw SMTP —
    Railway blocks outbound port 25, see module docstring). Returns
    {"verified": bool, "reason": str, "method": str, "sendex": float|None}.

    verified=True requires ALL of:
      - the Kickbox API call itself succeeded (success=true)
      - result == "deliverable"
      - accept_all is false (a catch-all domain accepts everything,
        which makes a "deliverable" result for one specific address
        meaningless — same reasoning the old SMTP probe used its
        second RCPT TO for)

    Anything else — API/network failure, result in
    {"undeliverable","risky","unknown"}, or accept_all=true — returns
    verified=False. Fails closed, never open, on ambiguity. No API
    key configured is treated the same as any other failure to reach
    the verifier: verified=False, not a bypass.
    """
    if not email or "@" not in email:
        return {"verified": False, "reason": "invalid_syntax", "method": "syntax"}

    if not KICKBOX_API_KEY:
        return {"verified": False, "reason": "kickbox_api_key_not_set", "method": "kickbox"}

    try:
        r = httpx.get(
            "https://api.kickbox.com/v2/verify",
            params={"email": email, "apikey": KICKBOX_API_KEY},
            timeout=timeout,
        )
    except Exception as exc:
        return {"verified": False, "reason": f"kickbox_unreachable: {exc}", "method": "kickbox"}

    if r.status_code != 200:
        return {"verified": False, "reason": f"kickbox_http_{r.status_code}", "method": "kickbox"}

    data = r.json()
    if not data.get("success"):
        return {"verified": False, "reason": f"kickbox_api_error: {data.get('message', 'unknown')}", "method": "kickbox"}

    sendex = data.get("sendex")
    result = data.get("result")

    if data.get("accept_all"):
        return {"verified": False, "reason": "catch_all_domain", "method": "kickbox", "sendex": sendex}
    if result == "deliverable":
        return {"verified": True, "reason": "kickbox_deliverable", "method": "kickbox", "sendex": sendex}
    return {
        "verified": False,
        "reason": f"kickbox_{result}: {data.get('reason', 'no_reason')}",
        "method": "kickbox",
        "sendex": sendex,
    }


def score_confidence(email: str, email_quality: Optional[str], verification: Dict[str, Any]) -> Dict[str, Any]:
    """
    source quality + verification result + pattern risk -> 0-100 score
    -> high/medium/low/none tier. Persisted per-prospect so the sender
    can enforce a minimum tier (see OUTREACH_MIN_CONFIDENCE_TIER).

    Targeting rebuild (2026-07-22): generic role addresses are
    structurally excluded, full stop — 95.5% of the bounce autopsy was
    exactly this category, and no verification result changes that
    conclusion. tier="none" here is a hard floor the job layer treats
    as "never queue this," not just a low score to weigh against
    other signals.
    """
    if email_quality == "generic":
        return {
            "score": 0, "tier": "none",
            "reasons": ["excluded: generic role address (info@/support@/etc.) — "
                        "structurally excluded from cold outreach per the 2026-07-22 targeting rebuild"],
        }

    score = 0
    reasons = []

    if email_quality == "direct":
        score += 40
        reasons.append("+40 source: named-person address")
    else:
        reasons.append("+0 source: no quality signal recorded")

    if verification.get("verified"):
        score += 40
        reasons.append("+40 verification: Kickbox deliverable")
    elif verification.get("reason") == "catch_all_domain":
        score += 10
        reasons.append("+10 verification: catch-all domain (inconclusive, not a pass)")
    else:
        score -= 30
        reasons.append(f"-30 verification: {verification.get('reason', 'failed')}")

    local = email.split("@")[0].lower() if email and "@" in email else ""
    if local in _ROLE_LOCALPARTS:
        score -= 10
        reasons.append("-10 pattern: role-based local part (info@/support@/etc.)")

    score = max(0, min(100, score))
    if score >= 70:
        tier = "high"
    elif score >= 40:
        tier = "medium"
    else:
        tier = "low"

    return {"score": score, "tier": tier, "reasons": reasons}
