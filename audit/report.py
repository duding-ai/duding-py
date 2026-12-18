"""One-page, owner-facing HTML report for a single business.

Shows how long that business took to reply to a new inquiry compared with the
median of everyone on the list. Other businesses are never named.
Pure data-to-HTML code: no network, no external fonts/images/scripts.
"""
import html as _html
from datetime import datetime
from typing import Optional

from audit.store import AuditError, AuditStore, Business, format_hours, format_local, now_utc

# A median of one or two businesses says very little, so below this we only show
# the business's own time and say the comparison is not ready.
MIN_BUSINESSES_FOR_COMPARISON = 3


def comparison_sentence(own_hours: float, median: float) -> str:
    if own_hours <= 0 or median <= 0:
        return "Your reply time was about the same as the median."
    ratio = own_hours / median
    gap = format_hours(abs(own_hours - median))
    if 0.9 <= ratio <= 1.1:
        return "Your reply time was about the same as the median."
    if own_hours < median:
        return f"You replied {gap} faster than the median."
    return f"You replied {gap} slower than the median."


def build_report_html(store: AuditStore, ref: str, prepared_by: str = "Duding",
                      now: Optional[datetime] = None) -> str:
    biz = store.get(ref)
    if not biz.sent_at:
        raise AuditError(f"No inquiry has been recorded for {biz.name}, so there is nothing to report yet.")
    now = now or now_utc()
    replied_hours = store.reply_hours()
    enough = len(replied_hours) >= MIN_BUSINESSES_FOR_COMPARISON
    median = store.median_hours() if enough else None
    total_tested = sum(1 for b in store.businesses if b.sent_at)
    not_replied = sum(1 for b in store.businesses if b.sent_at and not b.reply_at)

    e = _html.escape
    own = biz.hours_to_reply
    if own is not None:
        headline_value = format_hours(own)
        headline_label = "Your time to first reply"
        status_sentence = ""
    else:
        waited = (now - biz.sent_dt).total_seconds() / 3600
        headline_value = "No reply yet"
        headline_label = "Your time to first reply"
        status_sentence = (f"As of {format_local(now)}, we had not received a reply. "
                           f"That is {format_hours(waited)} since we sent our inquiry.")

    if median is not None:
        median_value = format_hours(median)
        if own is not None:
            verdict = comparison_sentence(own, median)
        else:
            waited = (now - biz.sent_dt).total_seconds() / 3600
            verdict = ("We are still waiting, and that is already longer than the median reply time."
                       if waited > median else
                       "We are still waiting, but that is still within the median reply time.")
        max_h = max([median, own if own is not None else waited]) or 1
        own_h = own if own is not None else waited
        bars = (
            f'<div class="bar-row"><span class="bar-label">{e(headline_label)}</span>'
            f'<span class="track"><span class="bar own" style="width:{max(2, round(own_h / max_h * 100))}%"></span></span>'
            f'<span class="bar-num">{e(headline_value if own is not None else format_hours(own_h) + " and counting")}</span></div>'
            f'<div class="bar-row"><span class="bar-label">Median of the list</span>'
            f'<span class="track"><span class="bar med" style="width:{max(2, round(median / max_h * 100))}%"></span></span>'
            f'<span class="bar-num">{e(median_value)}</span></div>'
        )
        compare_block = (
            f'<p class="verdict">{e(verdict)}</p>{bars}'
            f'<p class="small">The median is the middle reply time among the {len(replied_hours)} '
            f'{"business" if len(replied_hours) == 1 else "businesses"} on our list that replied'
            f'{"" if not not_replied else f", out of {total_tested} we contacted"}. '
            f'About half replied faster and about half slower. Other businesses are not named.</p>'
        )
    else:
        compare_block = (
            '<p class="verdict">We do not have enough replies yet to compare you with a median.</p>'
            f'<p class="small">A comparison needs at least {MIN_BUSINESSES_FOR_COMPARISON} businesses '
            f'that replied. So far: {len(replied_hours)}.</p>'
        )

    rows = [("Inquiry sent", f"{format_local(biz.sent_dt)} via {biz.sent_channel or 'contact form'}")]
    if biz.reply_at:
        rows.append(("First reply received", f"{format_local(biz.reply_dt)} via {biz.reply_channel or 'unknown'}"))
    else:
        rows.append(("First reply received", "Not yet"))
    table = "".join(f"<tr><th>{e(k)}</th><td>{e(v)}</td></tr>" for k, v in rows)

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Reply-time report: {e(biz.name)}</title>
<style>
  @page {{ size: letter; margin: 0.6in; }}
  body {{ font-family: Arial, Helvetica, sans-serif; color: #111827; margin: 0; padding: 24px; background: #fff; }}
  .page {{ max-width: 7in; margin: 0 auto; }}
  h1 {{ font-size: 22px; margin: 0 0 4px; }}
  .sub {{ color: #6b7280; margin: 0 0 24px; font-size: 14px; }}
  .big {{ border: 1px solid #e5e7eb; border-radius: 10px; padding: 18px 20px; margin-bottom: 20px; }}
  .big .label {{ font-size: 13px; color: #6b7280; }}
  .big .value {{ font-size: 34px; font-weight: bold; margin-top: 2px; }}
  .verdict {{ font-size: 17px; font-weight: bold; margin: 18px 0 10px; }}
  .bar-row {{ display: flex; align-items: center; margin: 8px 0; font-size: 13px; }}
  .bar-label {{ width: 150px; flex: none; }}
  .track {{ flex: 1; display: block; }}
  .bar {{ display: block; height: 16px; border-radius: 4px; }}
  .bar.own {{ background: #111827; }}
  .bar.med {{ background: #9ca3af; }}
  .bar-num {{ margin-left: 10px; white-space: nowrap; }}
  table {{ border-collapse: collapse; width: 100%; font-size: 14px; margin: 16px 0; }}
  th {{ text-align: left; width: 190px; padding: 6px 0; color: #6b7280; font-weight: normal; vertical-align: top; }}
  td {{ padding: 6px 0; }}
  .small {{ font-size: 12px; color: #6b7280; line-height: 1.5; }}
  .foot {{ margin-top: 28px; border-top: 1px solid #e5e7eb; padding-top: 12px; }}
</style></head>
<body><div class="page">
  <h1>How fast did {e(biz.name)} reply to a new inquiry?</h1>
  <p class="sub">Prepared by {e(prepared_by)} on {e(format_local(now))}</p>

  <div class="big">
    <div class="label">{e(headline_label)}</div>
    <div class="value">{e(headline_value)}</div>
    {f'<p class="small" style="margin:6px 0 0">{e(status_sentence)}</p>' if status_sentence else ''}
  </div>

  {compare_block}

  <table>{table}</table>

  <p class="small foot">How we measured this: we sent one inquiry through your public contact form and
  recorded the time. We then recorded the time of your first reply, by any channel. Reply time is the gap
  between the two. This is one inquiry, not a full picture of how you handle every customer.</p>
</div></body></html>
"""
