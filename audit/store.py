"""Data layer for the audit: businesses, inquiry/reply times, import from CSV.

Pure data code. No network, no email, no scraping. Everything is kept in one
small JSON file (default: audit/data/audit_data.json, which git ignores; or the
path in env AUDIT_DATA, or --data on the command line).

All times are stored in UTC. Times you type without a timezone are read in
AUDIT_TZ (default America/New_York).
"""
import csv
import json
import os
import re
import statistics
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
DEFAULT_DATA_FILE = os.path.join(DATA_DIR, "audit_data.json")   # git-ignored, see audit/.gitignore
DEFAULT_TZ = "America/New_York"
REQUIRED_COLUMNS = ("name", "website", "contact_form_url")
DEFAULT_SENT_CHANNEL = "contact form"


class AuditError(Exception):
    """A problem the user can fix (bad input, unknown business...). Shown without a traceback."""


# --------------------------------------------------------------------------
# time helpers
# --------------------------------------------------------------------------
def local_tz() -> ZoneInfo:
    name = os.getenv("AUDIT_TZ", "").strip() or DEFAULT_TZ
    try:
        return ZoneInfo(name)
    except Exception as exc:  # noqa: BLE001
        raise AuditError(f"Unknown timezone in AUDIT_TZ: {name!r}") from exc


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def parse_when(text: Optional[str]) -> datetime:
    """Parse '2026-12-16 14:30' (local time), '2026-12-16T14:30:00Z', etc. Returns UTC.
    No text means "right now"."""
    if text is None or not str(text).strip():
        return now_utc()
    raw = str(text).strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise AuditError(
            f"Could not read the time {text!r}. Use a form like 2026-12-16 14:30 "
            "(your local time) or 2026-12-16T14:30:00Z (UTC)."
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=local_tz())
    return dt.astimezone(timezone.utc)


def to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def from_iso(text: Optional[str]) -> Optional[datetime]:
    if not text:
        return None
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


def format_local(dt: datetime) -> str:
    return dt.astimezone(local_tz()).strftime("%a %b %d, %Y at %I:%M %p %Z").replace(" 0", " ")


def format_hours(hours: float) -> str:
    """Plain-English length of time."""
    minutes = round(hours * 60)
    if minutes < 1:
        return "under a minute"
    if minutes < 60:
        return f"{minutes} minute" + ("" if minutes == 1 else "s")
    if hours < 48:
        value = round(hours, 1)
        text = f"{value:g}"
        return f"{text} hour" + ("" if value == 1 else "s")
    days = round(hours / 24, 1)
    return f"{days:g} days"


# --------------------------------------------------------------------------
# data
# --------------------------------------------------------------------------
@dataclass
class Business:
    id: str
    name: str
    website: str = ""
    contact_form_url: str = ""
    sent_at: Optional[str] = None          # UTC ISO text
    sent_channel: str = ""
    reply_at: Optional[str] = None         # UTC ISO text
    reply_channel: str = ""
    notes: str = ""

    @property
    def sent_dt(self) -> Optional[datetime]:
        return from_iso(self.sent_at)

    @property
    def reply_dt(self) -> Optional[datetime]:
        return from_iso(self.reply_at)

    @property
    def hours_to_reply(self) -> Optional[float]:
        if self.sent_dt and self.reply_dt:
            return (self.reply_dt - self.sent_dt).total_seconds() / 3600
        return None

    @property
    def status(self) -> str:
        if self.reply_at:
            return "replied"
        if self.sent_at:
            return "waiting"
        return "not sent"


@dataclass
class ImportResult:
    added: List[str] = field(default_factory=list)
    skipped: List[Tuple[int, str]] = field(default_factory=list)   # (csv row number, reason)


def _safe_cell(value) -> str:
    """Stop spreadsheet apps from running a business name like '=CMD(...)' as a formula."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "business"


def normalize_url(value: str) -> str:
    """Return a clean http(s) URL, or '' for blank. Raises AuditError for junk. Never fetches it."""
    text = (value or "").strip()
    if not text:
        return ""
    if re.search(r"\s", text):
        raise AuditError(f"not a valid web address: {value!r}")
    if "://" not in text:
        text = "https://" + text
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or "." not in parsed.netloc:
        raise AuditError(f"not a valid web address: {value!r}")
    return text


def _host(url: str) -> str:
    host = urlparse(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host


class AuditStore:
    def __init__(self, path: Optional[str] = None):
        self.path = path or os.getenv("AUDIT_DATA", "").strip() or DEFAULT_DATA_FILE
        self.businesses: List[Business] = []
        self._load()

    # ---- persistence
    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as fh:
                raw = json.load(fh)
            self.businesses = [Business(**item) for item in raw.get("businesses", [])]
        except (OSError, ValueError, TypeError) as exc:
            raise AuditError(f"Could not read the data file {self.path!r}: {exc}") from exc

    def save(self) -> None:
        folder = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(folder, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "businesses": [asdict(b) for b in self.businesses]},
                      fh, indent=2, ensure_ascii=False)
        os.replace(tmp, self.path)

    # ---- import
    def import_targets(self, csv_path: str) -> ImportResult:
        try:
            with open(csv_path, newline="", encoding="utf-8-sig") as fh:
                reader = csv.DictReader(fh)
                headers = [(h or "").strip().lower() for h in (reader.fieldnames or [])]
                missing = [c for c in REQUIRED_COLUMNS if c not in headers]
                if missing:
                    raise AuditError(
                        f"The CSV is missing column(s): {', '.join(missing)}. "
                        f"It needs a header row with: {', '.join(REQUIRED_COLUMNS)}."
                    )
                rows = [{(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
                        for row in reader]
        except OSError as exc:
            raise AuditError(f"Could not open {csv_path!r}: {exc}") from exc

        result = ImportResult()
        for index, row in enumerate(rows, start=2):  # row 1 is the header
            name = row.get("name", "")
            if not name:
                result.skipped.append((index, "no business name"))
                continue
            try:
                website = normalize_url(row.get("website", ""))
                form_url = normalize_url(row.get("contact_form_url", ""))
            except AuditError as exc:
                result.skipped.append((index, f"{name}: {exc}"))
                continue
            dup = self._find_duplicate(name, website)
            if dup:
                result.skipped.append((index, f"{name}: already in the list as {dup.name!r}"))
                continue
            biz = Business(id=self._unique_id(name), name=name, website=website, contact_form_url=form_url)
            self.businesses.append(biz)
            result.added.append(biz.id)
        self.save()
        return result

    def _find_duplicate(self, name: str, website: str) -> Optional[Business]:
        for b in self.businesses:
            if b.name.strip().lower() == name.strip().lower():
                return b
            if website and b.website and _host(b.website) == _host(website):
                return b
        return None

    def _unique_id(self, name: str) -> str:
        base = slugify(name)
        taken = {b.id for b in self.businesses}
        candidate, n = base, 2
        while candidate in taken:
            candidate = f"{base}-{n}"
            n += 1
        return candidate

    # ---- lookup
    def get(self, ref: str) -> Business:
        ref_l = (ref or "").strip().lower()
        if not ref_l:
            raise AuditError("Say which business (its id or exact name).")
        by_id = [b for b in self.businesses if b.id == ref_l]
        if by_id:
            return by_id[0]
        by_name = [b for b in self.businesses if b.name.strip().lower() == ref_l]
        if len(by_name) == 1:
            return by_name[0]
        if len(by_name) > 1:
            raise AuditError(f"More than one business is named {ref!r}. Use its id instead.")
        raise AuditError(f"No business matches {ref!r}. Run the 'list' command to see ids.")

    # ---- recording
    def mark_sent(self, ref: str, at: Optional[str] = None, channel: str = "",
                  force: bool = False) -> Business:
        biz = self.get(ref)
        if biz.sent_at and not force:
            raise AuditError(f"{biz.name} already has an inquiry recorded. Use --force to replace it.")
        when = parse_when(at)
        if biz.reply_at and when > biz.reply_dt:
            raise AuditError("The new sent time is after the recorded reply. Fix the reply first.")
        biz.sent_at = to_iso(when)
        biz.sent_channel = (channel or "").strip() or biz.sent_channel or DEFAULT_SENT_CHANNEL
        self.save()
        return biz

    def mark_reply(self, ref: str, at: Optional[str] = None, channel: str = "",
                   force: bool = False) -> Business:
        biz = self.get(ref)
        if not biz.sent_at:
            raise AuditError(f"Record when you sent the inquiry to {biz.name} first (mark-sent).")
        if biz.reply_at and not force:
            raise AuditError(f"{biz.name} already has a reply recorded. Use --force to replace it.")
        when = parse_when(at)
        if when < biz.sent_dt:
            raise AuditError("The reply time is before the inquiry was sent. Check both times.")
        biz.reply_at = to_iso(when)
        biz.reply_channel = (channel or "").strip() or biz.reply_channel or "unknown"
        self.save()
        return biz

    # ---- numbers
    def reply_hours(self) -> List[float]:
        return [b.hours_to_reply for b in self.businesses if b.hours_to_reply is not None]

    def median_hours(self) -> Optional[float]:
        hours = self.reply_hours()
        return statistics.median(hours) if hours else None

    def export_csv(self, path: str) -> int:
        columns = ["id", "name", "website", "contact_form_url", "sent_at_utc", "sent_channel",
                   "reply_at_utc", "reply_channel", "hours_to_reply", "status"]
        with open(path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(columns)
            for b in self.businesses:
                hours = b.hours_to_reply
                writer.writerow([_safe_cell(v) for v in (
                    b.id, b.name, b.website, b.contact_form_url, b.sent_at or "",
                    b.sent_channel, b.reply_at or "", b.reply_channel,
                    "" if hours is None else f"{hours:.2f}", b.status)])
        return len(self.businesses)
