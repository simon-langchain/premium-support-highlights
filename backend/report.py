"""HTML report generator for Premium Support Highlights.

Generates a self-contained HTML report that can be:
  - Opened in a browser tab (GET /report)
  - Sent as an HTML email body (all styles are inlined)

build_report_model() returns the same report as plain data for the dashboard's
downloadable PDF, which is rendered client-side with React-PDF.

Usage:
    from report import generate_report_html
    html = generate_report_html(account_name, period, payload, ticket_summaries)
"""

from __future__ import annotations

import html as _html
from datetime import datetime, timezone
from typing import Any

import markdown as _markdown


# ---------------------------------------------------------------------------
# Labels
# ---------------------------------------------------------------------------

_PERIOD_LABELS: dict[str, str] = {
    "7d": "Last 7 Days",
    "1m": "Last Month",
    "3m": "Last 3 Months",
    "6m": "Last 6 Months",
    "1y": "Last Year",
    "all": "All Time",
}

_PRIORITY_LABELS: dict[str, str] = {
    "urgent": "Sev 1",
    "high":   "Sev 2",
    "medium": "Sev 3",
    "low":    "Sev 4",
    "none":   "None",
}

# Badge colours mirror the dashboard's light-mode --badge-* tokens (frontend globals.css,
# used by TicketCard) so exports and the dashboard agree. Hex, not CSS variables:
# email clients don't support custom properties. Keep the two in sync.
_PRIORITY_COLORS: dict[str, tuple[str, str, str]] = {
    # (background, text, border)
    "urgent": ("#fecaca", "#7f1d1d", "#f87171"),  # --badge-red-*
    "high":   ("#fed7aa", "#7c2d12", "#fb923c"),  # --badge-orange-*
    "medium": ("#fef08a", "#713f12", "#facc15"),  # --badge-yellow-*
    "low":    ("#e2e8f0", "#334155", "#94a3b8"),  # --badge-slate-*
    "none":   ("#e2e8f0", "#334155", "#94a3b8"),
}

def _get_state_labels(account_name: str = "") -> dict[str, str]:
    return {
        "new":                  "New",
        "waiting_on_you":       "Waiting on LangChain",
        "on_hold":              "On Hold",
        "waiting_on_customer":  f"Waiting on {account_name}" if account_name else "Waiting on Customer",
        "closed":               "Closed",
        "resolved":             "Resolved",
    }

_STATE_COLORS: dict[str, tuple[str, str, str]] = {
    # (background, text, border)
    "new":                 ("#bfdbfe", "#1e3a8a", "#60a5fa"),  # --badge-new-*
    "waiting_on_you":      ("#dbeafe", "#1e40af", "#7cc8f0"),  # --badge-lc-*
    "on_hold":             ("#ddd6fe", "#4c1d95", "#a78bfa"),  # --badge-hold-*
    "waiting_on_customer": ("#f1f5f9", "#334155", "#94a3b8"),  # --badge-sky-*
    "closed":              ("#a7f3d0", "#064e3b", "#34d399"),  # --badge-emerald-*
    "resolved":            ("#99f6e4", "#134e4a", "#2dd4bf"),  # --badge-teal-*
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _e(text: Any) -> str:
    """HTML-escape a value."""
    return _html.escape(str(text) if text is not None else "")


def _badge(label: str, bg: str, color: str, border: str) -> str:
    return (
        f'<span style="display:inline-block;padding:1px 7px;border-radius:4px;border:1px solid {border};'
        f'font-size:11px;font-weight:600;background:{bg};color:{color};">'
        f"{_e(label)}</span>"
    )


# Prefix on our Sev badge while business priority is shown, so each badge says whose rating it is
SUPPORT_PRIORITY_PREFIX = "Support: "


def _priority_badge(priority: str, prefix: str = "") -> str:
    label = prefix + _PRIORITY_LABELS.get(priority, priority)
    return _badge(label, *_PRIORITY_COLORS.get(priority, _PRIORITY_COLORS["none"]))


def _state_badge(state: str, account_name: str = "") -> str:
    label = _get_state_labels(account_name).get(state, state.replace("_", " ").title())
    return _badge(label, *_STATE_COLORS.get(state, _STATE_COLORS["waiting_on_customer"]))


# Customer-set business priority (Pylon custom field): same colours as the Sev badge for
# the matching level (Urgent = Sev 1 red …); the "Business:" label tells them apart
BUSINESS_PRIORITY_LABELS: dict[str, str] = {"urgent": "Urgent", "high": "High", "medium": "Medium", "low": "Low"}


# Breakdown key (and label) for open tickets with no business priority set
BUSINESS_PRIORITY_UNSET = "unset"
BUSINESS_PRIORITY_BREAKDOWN_LABELS = {**BUSINESS_PRIORITY_LABELS, BUSINESS_PRIORITY_UNSET: "Not set"}


def business_priority_breakdown(issues: list[dict]) -> dict[str, int]:
    """Count normalised issues by business priority, Urgent → Low, then "unset"."""
    counts: dict[str, int] = {}
    for issue in issues:
        level = issue.get("business_priority") or BUSINESS_PRIORITY_UNSET
        counts[level] = counts.get(level, 0) + 1
    return {k: counts[k] for k in BUSINESS_PRIORITY_BREAKDOWN_LABELS if k in counts}


def _business_priority_colors(level: str) -> tuple[str, str, str]:
    return _PRIORITY_COLORS.get(level, _PRIORITY_COLORS["none"])


def _business_priority_badge(level: str) -> str:
    if level not in BUSINESS_PRIORITY_LABELS:
        return ""
    return _badge(f"Business: {BUSINESS_PRIORITY_LABELS[level]}", *_business_priority_colors(level))


def _fmt_resolution(hours: float) -> str:
    weeks = int(hours // 40)
    after_weeks = hours - weeks * 40
    days = int(after_weeks // 8)
    remaining_hours = round(after_weeks - days * 8)
    if weeks > 0:
        return f"{weeks}w {days}d" if days > 0 else f"{weeks}w"
    if days > 0:
        return f"{days}d {remaining_hours}h" if remaining_hours > 0 else f"{days}d"
    return f"{remaining_hours}h"


def _metric_card(label: str, value: str, sub: str = "", unit: str = "") -> str:
    sub_html = f'<div style="font-size:12px;color:#6b7280;margin-top:2px;">{_e(sub)}</div>' if sub else ""
    unit_html = f'<span style="font-size:14px;font-weight:400;color:#6b7280;margin-left:3px;">{_e(unit)}</span>' if unit else ""
    return f"""
    <div style="border:1px solid #e5e7eb;border-radius:8px;padding:12px 14px;">
      <div style="font-size:10px;font-weight:600;letter-spacing:0.05em;
                  text-transform:uppercase;color:#6b7280;margin-bottom:6px;">
        {_e(label)}
      </div>
      <div style="font-size:24px;font-weight:700;color:#111827;white-space:nowrap;">{_e(value)}{unit_html}</div>
      {sub_html}
    </div>"""


def _section_heading(title: str) -> str:
    return (
        f'<h2 style="font-size:13px;font-weight:700;letter-spacing:0.06em;'
        f'text-transform:uppercase;color:#374151;margin:32px 0 12px;">'
        f"{_e(title)}</h2>"
    )


def _days_open(created_at: str) -> str:
    try:
        created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        days = (datetime.now(timezone.utc) - created).days
        return f"{days}d"
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Section renderers
# ---------------------------------------------------------------------------

def _metric_cards(payload: dict, period_label: str) -> tuple[list[dict], list[dict]]:
    """Key metric cards as ({label, value, sub, unit}), split into the top row (volume)
    and the bottom row (timing/SLA, plus CSAT when there is one)."""
    open_count    = len(payload.get("open_issues", []))
    monthly       = payload.get("monthly_metrics", [])
    total_raised  = sum(m["tickets_raised"] for m in monthly)
    total_closed  = sum(m["closed_tickets"] for m in monthly)
    avg_rt        = payload.get("avg_response_time")
    avg_res       = payload.get("avg_resolution_time")
    sla_pct       = payload.get("sla_compliance_pct")
    csat          = payload.get("csat")

    def card(label: str, value: str, sub: str = "", unit: str = "") -> dict:
        return {"label": label, "value": value, "sub": sub, "unit": unit}

    top_row = [
        card("Open Issues", str(open_count), "Current"),
        card("Tickets Raised", str(total_raised), period_label),
        card("Tickets Closed", str(total_closed), period_label),
    ]
    bottom_row = []
    if avg_rt is not None:
        bottom_row.append(card("Avg Time to First Response", f"{avg_rt:.1f} hrs", period_label))
    if avg_res is not None:
        bottom_row.append(card("Avg Resolution Time", _fmt_resolution(avg_res), period_label))
    if sla_pct is not None:
        bottom_row.append(card("SLA Compliance", f"{sla_pct}%", period_label))
    if csat is not None:
        bottom_row.append(card("CSAT", f"{int(csat) if csat == int(csat) else f'{csat:.1f}'}", period_label, "/ 5"))
    return top_row, bottom_row


def _render_metrics(payload: dict, period_label: str, max_cols: int = 4) -> str:
    top, bottom = _metric_cards(payload, period_label)
    top_row = [_metric_card(**c) for c in top]
    bottom_row = [_metric_card(**c) for c in bottom]

    def _render_row(cards: list[str]) -> str:
        cols = len(cards)
        pct = f"{100 // cols}%"
        cells = "".join(
            f'<td style="width:{pct};padding:6px;vertical-align:top;">{card}</td>'
            for card in cards
        )
        return f'<table style="width:100%;border-collapse:collapse;"><tr>{cells}</tr></table>'

    html = _render_row(top_row)
    if bottom_row:
        html += f'<div style="height:6px;"></div>{_render_row(bottom_row)}'
    return html


def trend_labels(monthly: list[dict]) -> list[str]:
    """Short row labels for the ticket trend (HTML/email, PDF, Slack).

    Daily buckets keep their day ("Dec 6"). Monthly buckets ("Dec 2025", which carry
    `year`) drop the year, unless the series runs past 12 months (all time), where
    "Dec '25" keeps repeated month names apart."""
    if not all("year" in m for m in monthly):
        return [m["month"] for m in monthly]
    if len(monthly) > 12:
        return [f"{m['month'][:3]} '{m['year'] % 100:02d}" for m in monthly]
    return [m["month"][:3] for m in monthly]


def _render_trend(monthly: list[dict]) -> str:
    if not monthly:
        return ""

    max_val = max((max(m["tickets_raised"], m["closed_tickets"]) for m in monthly), default=1)
    max_val = max(max_val, 1)

    header = (
        '<tr style="border-bottom:1px solid #e5e7eb;">'
        '<th style="padding:8px 12px;text-align:left;font-size:11px;font-weight:600;'
        'letter-spacing:0.05em;text-transform:uppercase;color:#6b7280;white-space:nowrap;">Month</th>'
        '<th style="padding:8px 12px;text-align:left;font-size:11px;font-weight:600;'
        'letter-spacing:0.05em;text-transform:uppercase;color:#006ddd;" colspan="2">'
        '&#9646; Raised</th>'
        '<th style="padding:8px 12px;text-align:left;font-size:11px;font-weight:600;'
        'letter-spacing:0.05em;text-transform:uppercase;color:#10b981;" colspan="2">'
        '&#9646; Closed</th>'
        '</tr>'
    )

    rows = []
    for short, m in zip(trend_labels(monthly), monthly):
        raised = m["tickets_raised"]
        closed = m["closed_tickets"]
        r_pct = max(int(raised / max_val * 100), 2) if raised else 0
        c_pct = max(int(closed / max_val * 100), 2) if closed else 0
        rows.append(
            f'<tr style="border-bottom:1px solid #f3f4f6;">'
            f'<td style="padding:8px 12px;font-size:12px;color:#6b7280;white-space:nowrap;">{_e(short)}</td>'
            f'<td style="padding:8px 4px 8px 12px;width:35%;">'
            f'<div style="background:#006ddd;height:12px;width:{r_pct}%;border-radius:2px;'
            f'min-width:2px;opacity:0.85;"></div></td>'
            f'<td style="padding:8px 12px 8px 4px;font-size:12px;font-weight:600;color:#374151;'
            f'white-space:nowrap;">{raised}</td>'
            f'<td style="padding:8px 4px 8px 12px;width:35%;">'
            f'<div style="background:#10b981;height:12px;width:{c_pct}%;border-radius:2px;'
            f'min-width:2px;opacity:0.85;"></div></td>'
            f'<td style="padding:8px 12px 8px 4px;font-size:12px;font-weight:600;color:#374151;'
            f'white-space:nowrap;">{closed}</td>'
            f'</tr>'
        )

    return (
        f'<div style="border:1px solid #e5e7eb;border-radius:8px;overflow:hidden;">'
        f'<table style="width:100%;border-collapse:collapse;">'
        f'<thead>{header}</thead>'
        f'<tbody>{"".join(rows)}</tbody>'
        f'</table></div>'
    )


def _breakdown_rows(breakdown: dict[str, int], labels: dict[str, str] | None = None) -> list[dict]:
    """[{label, count, pct}], largest first."""
    total = sum(breakdown.values()) or 1
    return [
        {
            "label": (labels or {}).get(key, key.replace("_", " ").title()) if labels else key,
            "count": count,
            "pct": count / total * 100,
        }
        for key, count in sorted(breakdown.items(), key=lambda x: -x[1])
    ]


def _breakdown_sections(
    payload: dict, account_name: str = "", show_business_priority: bool = False,
) -> list[tuple[str, list[dict]]]:
    """(title, rows) for each non-empty breakdown. With business priority shown, the
    priority breakdown counts business priority instead of our Sev."""
    sections = []
    if show_business_priority and payload.get("business_priority_breakdown"):
        sections.append(("Business Priority", _breakdown_rows(
            payload["business_priority_breakdown"], BUSINESS_PRIORITY_BREAKDOWN_LABELS,
        )))
    elif payload.get("priority_breakdown"):
        sections.append(("Priority", _breakdown_rows(payload["priority_breakdown"], _PRIORITY_LABELS)))
    if payload.get("state_breakdown"):
        sections.append(("State", _breakdown_rows(payload["state_breakdown"], _get_state_labels(account_name))))
    if payload.get("disposition_breakdown"):
        sections.append(("Disposition", _breakdown_rows(payload["disposition_breakdown"])))
    return sections


def _render_breakdown(rows_data: list[dict]) -> str:
    rows = []
    for row in rows_data:
        label, count, pct = row["label"], row["count"], row["pct"]
        rows.append(f"""
        <tr>
          <td style="padding:7px 12px;color:#374151;font-size:13px;">{_e(label)}</td>
          <td style="padding:7px 12px;text-align:right;color:#374151;font-size:13px;
                     font-weight:600;">{count}</td>
          <td style="padding:7px 12px;width:120px;">
            <div style="background:#f3f4f6;border-radius:4px;height:6px;">
              <div style="background:#006ddd;border-radius:4px;height:6px;
                          width:{pct:.0f}%;"></div>
            </div>
          </td>
        </tr>""")
    return f"""
    <table style="width:100%;border-collapse:collapse;">
      <tbody>{"".join(rows)}</tbody>
    </table>"""


def _render_breakdowns(
    payload: dict, stacked: bool = False, account_name: str = "", show_business_priority: bool = False,
) -> str:
    sections = [
        (title, _render_breakdown(rows))
        for title, rows in _breakdown_sections(payload, account_name, show_business_priority)
    ]

    if not sections:
        return ""

    def _box(title: str, content: str) -> str:
        return (
            f'<div style="border:1px solid #e5e7eb;border-radius:8px;padding:16px;">'
            f'<div style="font-size:11px;font-weight:700;letter-spacing:0.06em;'
            f'text-transform:uppercase;color:#6b7280;margin-bottom:10px;">{_e(title)}</div>'
            f"{content}</div>"
        )

    if stacked:
        rows = "".join(
            f'<tr><td style="padding:6px 0;">{_box(title, content)}</td></tr>'
            for title, content in sections
        )
        return f'<table style="width:100%;border-collapse:collapse;">{rows}</table>'

    cols = "".join(
        f'<td style="width:33%;padding:6px;vertical-align:top;">{_box(title, content)}</td>'
        for title, content in sections
    )
    return f'<table style="width:100%;border-collapse:collapse;"><tr>{cols}</tr></table>'


def _md_to_html(text: str) -> str:
    """Convert markdown to HTML using the markdown library."""
    return _markdown.markdown(text, extensions=["nl2br", "sane_lists"])


def _render_summary(summary_text: str | None) -> str:
    if not summary_text:
        return ""
    return f"""
    <div style="background:#f0f7ff;border-left:3px solid #006ddd;
                border-radius:0 8px 8px 0;padding:16px 20px;">
      <div style="font-size:13px;line-height:1.7;color:#1e3a5f;">{_md_to_html(summary_text)}</div>
    </div>"""


_PRIORITY_ORDER = {"urgent": 0, "high": 1, "medium": 2, "low": 3, "none": 4}
_STATE_ORDER = {"waiting_on_you": 0, "new": 1, "on_hold": 2, "waiting_on_customer": 3}


def _sort_issues(issues: list[dict], sort_by: str, sort_order: str = "asc") -> list[dict]:
    reverse = sort_order == "desc"
    if sort_by == "business_priority":
        # Unset business priority sorts after the levels; ties fall back to our priority
        return sorted(issues, key=lambda i: (
            _PRIORITY_ORDER.get(i.get("business_priority") or "", 98),
            _PRIORITY_ORDER.get(i.get("priority", ""), 99),
        ), reverse=reverse)
    if sort_by == "state":
        return sorted(issues, key=lambda i: _STATE_ORDER.get(i.get("state", ""), 99), reverse=reverse)
    if sort_by == "created":
        return sorted(issues, key=lambda i: i.get("created_at", ""), reverse=reverse)
    # default: priority
    return sorted(issues, key=lambda i: _PRIORITY_ORDER.get(i.get("priority", ""), 99), reverse=reverse)


def export_sort(sort_by: str, show_business_priority: bool) -> str:
    """The sort an export uses: never business priority when the export doesn't show it,
    so the order is always explained by what's on the page."""
    return "priority" if sort_by == "business_priority" and not show_business_priority else sort_by


def _render_linked_ids(external_issues: list[dict]) -> str:
    """'Linked: DEP-570 · deepagents#6449' line. Plain text, not links: reports go to
    customers, who can't open our Linear/GitHub issues."""
    ids = [_e(ei["display_id"]) for ei in external_issues if ei.get("display_id")]
    if not ids:
        return ""
    return (
        '<div style="font-size:11px;color:#6b7280;margin-top:3px;">Linked: '
        '<span style="font-family:ui-monospace,Menlo,Consolas,monospace;color:#374151;">'
        + ' <span style="color:#d1d5db;">·</span> '.join(ids)
        + "</span></div>"
    )


def _render_duplicate_reasons(reasons: list[dict]) -> str:
    """A duplicate group's reasons as a 2-column table: the tickets a reason covers (set only
    in 3+ ticket groups when it isn't all of them) in a non-wrapping left column, the text
    wrapping on the right. Reasons about the whole group span both columns."""
    has_ticket_column = any(r.get("tickets") for r in reasons)
    rows = []
    for r in reasons:
        text_style = "padding:3px 0 0;vertical-align:top;font-size:11px;line-height:1.45;color:#475569;"
        if r.get("tickets"):
            tickets = " + ".join(f"#{n}" for n in r["tickets"])
            cells = (
                '<td style="padding:3px 12px 0 0;vertical-align:top;white-space:nowrap;'
                f'font-size:11px;font-weight:700;color:#1e3a8a;">{_e(tickets)}</td>'
                f'<td style="{text_style}">{_e(r["text"])}</td>'
            )
        else:
            colspan = ' colspan="2"' if has_ticket_column else ""
            cells = f'<td{colspan} style="{text_style}">{_e(r["text"])}</td>'
        rows.append(f"<tr>{cells}</tr>")
    return f'<table style="border-collapse:collapse;margin-top:2px;">{"".join(rows)}</table>'


def _ticket_layout(issues: list[dict], duplicate_groups: list[dict] | None) -> list[dict]:
    """Sorted issues as display entries: {group: None, issues: [issue]} for a ticket on its
    own, or {group, issues: members} for a possible-duplicate group, which is shown as one
    block (members in sort order) at the position of its first ticket."""
    group_of = {n: g for g in duplicate_groups or [] for n in g["tickets"]}
    entries: list[dict] = []
    shown: set[int] = set()
    for issue in issues:
        group = group_of.get(issue.get("number"))
        members = [i for i in issues if group and i.get("number") in group["tickets"]]
        if len(members) < 2:
            entries.append({"group": None, "issues": [issue]})
        elif id(group) not in shown:
            shown.add(id(group))
            entries.append({"group": group, "issues": members})
    return entries


def _render_tickets(
    issues: list[dict],
    ticket_summaries: dict[int, dict],
    sort_by: str = "priority",
    sort_order: str = "asc",
    account_name: str = "",
    member_labels: dict[str, dict] | None = None,
    show_linked_ids: bool = False,
    duplicate_groups: list[dict] | None = None,
    show_business_priority: bool = False,
) -> str:
    if not issues:
        return '<p style="color:#9ca3af;font-size:13px;">No open issues.</p>'

    issues = _sort_issues(issues, sort_by, sort_order)
    # Left column holds the member account label (above the number) for account groups;
    # widen it to fit the longest label on one line (~6.5px per 11px bold char + dot)
    longest = max((len(m["label"]) for m in (member_labels or {}).values()), default=0)
    number_col_width = max(60, 20 + longest * 7) if member_labels else 60

    def _row(issue: dict, grouped: bool = False) -> str:
        number     = issue.get("number", "")
        title      = issue.get("title", "")
        state      = issue.get("state", "")
        priority   = issue.get("priority", "")
        created    = issue.get("created_at", "")
        disp       = issue.get("disposition", "")
        portal_url = issue.get("portal_url")
        entry    = ticket_summaries.get(int(number), {}) if number else {}
        summary  = entry.get("summary", "")
        next_steps = entry.get("next_steps", "")

        age = _days_open(created)
        member = (member_labels or {}).get(issue.get("account_id") or "")
        # Account group: which member account this ticket is from. A coloured text dot
        # rather than a styled shape so it survives Gmail/Outlook.
        member_html = (
            f'<div style="margin-bottom:4px;font-size:11px;font-weight:600;color:#374151;white-space:nowrap;" title="{_e(member["full_name"])}">'
            # Arial pinned: ● size varies a lot by font (tiny in Arial at 11px, large in the
            # system font), so a fixed font keeps it ~8px (matching the dashboard) in PDF and email
            f'<span style="color:{member["color_hex"]};font-family:Arial,Helvetica,sans-serif;font-size:20px;line-height:11px;vertical-align:-1px;">&#9679;</span> {_e(member["label"])}</div>'
        ) if member else ""
        summary_parts = []
        if summary:
            summary_parts.append(
                f'<div style="font-size:12px;color:#6b7280;margin-top:6px;line-height:1.5;">'
                f'<span style="font-weight:600;color:#374151;">Summary:</span> {_e(summary)}</div>'
            )
        if next_steps:
            summary_parts.append(
                f'<div style="font-size:12px;color:#6b7280;margin-top:4px;line-height:1.5;">'
                f'<span style="font-weight:600;color:#374151;">Next steps:</span> {_e(next_steps)}</div>'
            )
        summary_html = "".join(summary_parts)
        linked_html = _render_linked_ids(issue.get("external_issues") or []) if show_linked_ids else ""
        requester = issue.get("requester_name") or ""
        # Footer line under the summary (like the dashboard's "Created … by") to keep the title area light
        requester_html = (
            f'<div style="font-size:11px;color:#9ca3af;margin-top:6px;">Raised by {_e(requester)}</div>'
        ) if requester else ""
        disp_html = (
            f'<span style="font-size:11px;color:#9ca3af;margin-left:8px;white-space:nowrap;">{_e(disp)}</span>'
        ) if disp else ""
        business_badge = _business_priority_badge(issue.get("business_priority") or "") if show_business_priority else ""
        business_html = f'<div style="margin-bottom:4px;">{business_badge}</div>' if business_badge else ""

        # Tickets in a possible-duplicate group: tinted, with a blue left edge
        row_style = "border-top:1px solid #e0ecfb;background:#f8fbff;" if grouped else "border-top:1px solid #f3f4f6;"
        edge = "border-left:3px solid #006ddd;" if grouped else ""
        return f"""
        <tr style="{row_style}">
          <td style="padding:12px;vertical-align:top;width:{number_col_width}px;{edge}">
            {member_html}
            {"<a href='" + _e(portal_url) + "' style='font-size:12px;font-weight:600;color:#9ca3af;text-decoration:none;' target='_blank'>" if portal_url else "<span style='font-size:12px;font-weight:600;color:#9ca3af;'>"}#{_e(number)}{"</a>" if portal_url else "</span>"}
          </td>
          <td style="padding:12px;vertical-align:top;">
            <div style="font-size:13px;font-weight:600;color:#111827;">
              {_e(title)}{disp_html}
            </div>
            {linked_html}
            {summary_html}
            {requester_html}
          </td>
          <td style="padding:12px;vertical-align:top;white-space:nowrap;text-align:right;">
            {business_html}<div style="margin-bottom:4px;">{_priority_badge(priority, SUPPORT_PRIORITY_PREFIX if show_business_priority else "")}</div>
            <div style="margin-bottom:4px;">{_state_badge(state, account_name)}</div>
            <div style="font-size:11px;color:#9ca3af;">{_e(age)}</div>
          </td>
        </tr>"""

    rows: list[str] = []
    for entry in _ticket_layout(issues, duplicate_groups):
        if entry["group"] is None:
            rows.append(_row(entry["issues"][0]))
            continue
        reasons = _render_duplicate_reasons(entry["group"]["reasons"])
        rows.append(f"""
        <tr style="border-top:1px solid #dbeafe;background:#eff6ff;">
          <td colspan="3" style="padding:10px 12px 8px;border-left:3px solid #006ddd;">
            <div style="font-size:11px;font-weight:700;color:#1e40af;letter-spacing:0.02em;">POSSIBLE DUPLICATES &middot; {len(entry["issues"])} TICKETS</div>
            {reasons}
          </td>
        </tr>""")
        rows.extend(_row(m, grouped=True) for m in entry["issues"])

    return f"""
    <table style="width:100%;border-collapse:collapse;">
      <tbody>{"".join(rows)}</tbody>
    </table>"""


# ---------------------------------------------------------------------------
# Data model for the downloadable PDF
# ---------------------------------------------------------------------------

def _badge_model(label: str, colors: tuple[str, str, str]) -> dict:
    bg, color, border = colors
    return {"label": label, "bg": bg, "color": color, "border": border}


def build_report_model(
    account_name: str,
    period: str,
    payload: dict,
    ticket_summaries: dict[int, dict],
    account_summary: str | None = None,
    sort_by: str = "priority",
    sort_order: str = "asc",
    sections: set[str] | None = None,
    member_labels: dict[str, dict] | None = None,
    show_linked_ids: bool = False,
    duplicate_groups: list[dict] | None = None,
    show_business_priority: bool = False,
) -> dict:
    """The report as plain data, for the dashboard's client-side PDF (React-PDF). Same
    content, labels, colours and order as generate_report_html; only sections that are
    requested and have content are included."""
    secs = sections if sections is not None else _ALL_SECTIONS
    period_label = _PERIOD_LABELS.get(period, period)
    open_issues = payload.get("open_issues", [])
    state_labels = _get_state_labels(account_name)

    def ticket(issue: dict) -> dict:
        number = issue.get("number")
        entry = ticket_summaries.get(int(number), {}) if number else {}
        priority, state = issue.get("priority", ""), issue.get("state", "")
        member = (member_labels or {}).get(issue.get("account_id") or "")
        return {
            "number": number,
            "title": issue.get("title", ""),
            # Customer portal link, as on the HTML report's ticket number (https only)
            "portal_url": portal_url if (portal_url := issue.get("portal_url") or "").startswith("https://") else None,
            "disposition": issue.get("disposition") or "",
            "summary": entry.get("summary", ""),
            "next_steps": entry.get("next_steps", ""),
            "requester": issue.get("requester_name") or "",
            "age": _days_open(issue.get("created_at", "")),
            "linked_ids": [ei["display_id"] for ei in issue.get("external_issues") or [] if ei.get("display_id")]
            if show_linked_ids else [],
            "priority": _badge_model((SUPPORT_PRIORITY_PREFIX if show_business_priority else "") + _PRIORITY_LABELS.get(priority, priority),
                                     _PRIORITY_COLORS.get(priority, _PRIORITY_COLORS["none"])),
            "state": _badge_model(state_labels.get(state, state.replace("_", " ").title()),
                                  _STATE_COLORS.get(state, _STATE_COLORS["waiting_on_customer"])),
            "business_priority": _badge_model(f"Business: {BUSINESS_PRIORITY_LABELS[bp]}", _business_priority_colors(bp))
            if show_business_priority and (bp := issue.get("business_priority") or "") in BUSINESS_PRIORITY_LABELS else None,
            "member": {"label": member["label"], "color": member["color_hex"]} if member else None,
        }

    model: dict = {
        "account_name": account_name,
        "period_label": period_label,
        "generated": datetime.now().strftime("%-d %B %Y"),
    }
    if "key_metrics" in secs:
        top, bottom = _metric_cards(payload, period_label)
        model["metrics"] = {"top": top, "bottom": bottom}
    if "ticket_trend" in secs and payload.get("monthly_metrics"):
        monthly = payload["monthly_metrics"]
        model["trend"] = [
            {"month": label, "raised": m["tickets_raised"], "closed": m["closed_tickets"]}
            for label, m in zip(trend_labels(monthly), monthly)
        ]
    if "breakdowns" in secs:
        model["breakdowns"] = [
            {"title": t, "rows": rows}
            for t, rows in _breakdown_sections(payload, account_name, show_business_priority)
        ]
    if "account_summary" in secs and account_summary:
        model["summary"] = account_summary
    if "open_issues" in secs:
        model["open_issue_count"] = len(open_issues)
        model["tickets"] = [
            {
                "group": {"reasons": [{"tickets": r.get("tickets"), "text": r["text"]} for r in e["group"]["reasons"]]}
                if e["group"] else None,
                "tickets": [ticket(i) for i in e["issues"]],
            }
            for e in _ticket_layout(
                _sort_issues(open_issues, export_sort(sort_by, show_business_priority), sort_order), duplicate_groups,
            )
        ]
    return model


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

_LOGO_SVG = (
    '<svg width="22" height="22" viewBox="0 0 128 128" fill="none" xmlns="http://www.w3.org/2000/svg">'
    '<path d="M40.1024 85.0722C47.6207 77.5537 51.8469 67.3453 51.8469 56.7136C51.8469 46.0818 47.617 35.8734 40.1024 28.355L11.7446 0C4.22995 7.5185 0 17.7269 0 28.3586C0 38.9903 4.22995 49.1987 11.7446 56.7172L40.0987 85.0722H40.1024Z" fill="#006ddd"/>'
    '<path d="M99.4385 87.698C91.9239 80.1832 81.7121 75.9531 71.0844 75.9531C60.4566 75.9531 50.2448 80.1832 42.7266 87.698L71.0844 116.057C78.599 123.571 88.8107 127.802 99.4421 127.802C110.074 127.802 120.282 123.571 127.8 116.057L99.4421 87.698H99.4385Z" fill="#006ddd"/>'
    '<path d="M11.8146 115.987C19.3329 123.502 29.541 127.732 40.1724 127.732V87.6289H0.0664062C0.0700559 98.2606 4.29635 108.469 11.8146 115.987Z" fill="#006ddd"/>'
    '<path d="M110.387 45.7684C102.869 38.2535 92.6608 34.0198 82.0258 34.0234C71.3943 34.0234 61.1863 38.2535 53.668 45.772L82.0258 74.1306L110.387 45.7684Z" fill="#006ddd"/>'
    '</svg>'
)


_ALL_SECTIONS = frozenset({"key_metrics", "ticket_trend", "breakdowns", "account_summary", "open_issues"})


def generate_report_html(
    account_name: str,
    period: str,
    payload: dict,
    ticket_summaries: dict[int, dict],
    account_summary: str | None = None,
    sort_by: str = "priority",
    sort_order: str = "asc",
    logo_url: str | None = None,
    is_email: bool = False,
    banner_url: str | None = None,
    sections: set[str] | None = None,
    member_labels: dict[str, dict] | None = None,
    show_linked_ids: bool = False,
    duplicate_groups: list[dict] | None = None,
    show_business_priority: bool = False,
) -> str:
    """show_linked_ids: list each ticket's linked Linear/GitHub issue IDs (off by default).
    show_business_priority: show the customer-set business priority on each ticket; a
    "business_priority" sort falls back to "priority" when it's off (see export_sort).
    duplicate_groups: possible-duplicate groups [{tickets, reasons: [{tickets, text}]}]
    (customer-facing wording, see main._export_duplicate_groups); shown together.
    member_labels: for an account group, member account id -> {label, full_name,
    color_hex} (main._member_labels), shown on each ticket."""
    secs = sections if sections is not None else _ALL_SECTIONS
    period_label = _PERIOD_LABELS.get(period, period)
    generated    = datetime.now().strftime("%-d %B %Y")
    open_issues  = payload.get("open_issues", [])
    monthly      = payload.get("monthly_metrics", [])
    logo_html    = (
        f'<img src="{_e(logo_url)}" width="22" height="22" alt="LangChain" style="display:block;">'
        if logo_url else _LOGO_SVG
    )

    sections_html = ""
    if "key_metrics" in secs:
        sections_html += f"""
    {_section_heading("Key Metrics")}
    {_render_metrics(payload, period_label, max_cols=2 if is_email else 4)}
"""
    if "ticket_trend" in secs:
        sections_html += f"""
    {_section_heading("Ticket Trend")}
    {_render_trend(monthly)}
"""
    if "breakdowns" in secs:
        sections_html += f"""
    {_section_heading("Breakdowns")}
    {_render_breakdowns(payload, stacked=is_email, account_name=account_name, show_business_priority=show_business_priority)}
"""
    if "account_summary" in secs and account_summary:
        sections_html += f"""
    {_section_heading("Account Summary")}
    {_render_summary(account_summary)}
"""
    if "open_issues" in secs:
        sections_html += f"""
    {_section_heading(f"Open Issues ({len(open_issues)})")}
    {_render_tickets(open_issues, ticket_summaries, export_sort(sort_by, show_business_priority), sort_order, account_name, member_labels, show_linked_ids, duplicate_groups, show_business_priority)}
"""

    # Inner report content — shared by both email and browser/PDF versions
    body_content = f"""
    <!-- Header -->
    <table style="width:100%;border-collapse:collapse;padding-bottom:24px;
                  border-bottom:2px solid #006ddd;margin-bottom:32px;">
      <tr>
        <td style="vertical-align:top;padding-bottom:24px;">
          <table style="border-collapse:collapse;margin-bottom:8px;">
            <tr>
              <td style="vertical-align:middle;padding-right:8px;">
                {logo_html}
              </td>
              <td style="vertical-align:middle;font-size:11px;font-weight:600;
                         letter-spacing:0.08em;text-transform:uppercase;color:#006ddd;">
                Support Highlights
              </td>
            </tr>
          </table>
          <h1 style="font-size:28px;font-weight:700;color:#111827;line-height:1.2;margin:0;">
            {_e(account_name)}
          </h1>
        </td>
        <td style="vertical-align:top;text-align:right;font-size:12px;color:#6b7280;
                   padding-top:4px;padding-bottom:24px;white-space:nowrap;">
          <div>{_e(period_label)}</div>
          <div style="margin-top:2px;">Generated {_e(generated)}</div>
        </td>
      </tr>
    </table>
    {sections_html}
"""

    if is_email:
        return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>{_e(account_name)} — Support Highlights</title>
</head>
<body style="margin:0;padding:0;font-family:Arial,sans-serif;background-color:#f8f7ff;">
  <table border="0" cellpadding="0" cellspacing="0" width="100%" style="background-color:#f8f7ff;">
    <tr>
      <td align="center">
        <table border="0" cellpadding="0" cellspacing="0" width="660"
               style="max-width:660px;width:100%;background:#ffffff;">

          <!-- Banner -->
          {f'''<tr>
            <td style="padding:0;">
              <img src="{_e(banner_url)}"
                   alt="LangChain"
                   width="660"
                   style="display:block;width:100%;max-width:660px;height:auto;border:0;">
            </td>
          </tr>''' if banner_url else ""}

          <!-- Body -->
          <tr>
            <td style="padding:24px 28px;font-size:14px;line-height:1.5;color:#111827;">
              {body_content}
            </td>
          </tr>

          <!-- Divider -->
          <tr>
            <td style="padding:10px 20px;">
              <hr style="border:0;border-top:2px solid #000;">
            </td>
          </tr>

          <!-- Footer -->
          <tr>
            <td align="center" style="padding:10px;font-size:12px;background-color:#f8f7ff;color:#333;">
              <em>Copyright &copy; {datetime.now().year} LangChain. All rights reserved.</em>
            </td>
          </tr>

        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""

    # Browser / print-to-PDF version
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{_e(account_name)} — Support Highlights</title>
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
      background: #fff;
      color: #111827;
      font-size: 14px;
      line-height: 1.5;
    }}
    @media print {{
      body {{ -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
      .page-break {{ page-break-before: always; }}
    }}
  </style>
</head>
<body>
  <div style="max-width:900px;margin:0 auto;">
    {f'<img src="{_e(banner_url)}" alt="LangChain" style="display:block;width:100%;height:auto;border:0;">' if banner_url else ""}
    <div style="padding:40px 32px;">
    {body_content}

    <hr style="margin-top:48px;border:0;border-top:2px solid #000;">
    <div style="padding:10px;font-size:12px;background-color:#f8f7ff;color:#333;text-align:center;">
      <em>Copyright &copy; {datetime.now().year} LangChain. All rights reserved.</em>
    </div>
    </div>
  </div>
</body>
</html>"""
