"""Morning sales post to a Microsoft Teams channel — the home page's AU and NZ sales
cards as an Adaptive Card (user's request, 2026-11-16).

Windmill calls POST /internal/teams/daily-sales (bearer token) every morning; the route
builds the figures with `sales.summary()` — the home page's own code — and this module
turns them into the card and posts it to a Teams **Workflows** webhook ("Post to a
channel when a webhook request is received"; the old Incoming Webhook connectors are
retired).

Rules (user, 2026-11-16):
  - figures are as at the END OF YESTERDAY (Sydney): a morning post would otherwise show
    a near-empty "today" and, on the 1st, a month-to-date of ~$0;
  - "Yesterday" replaces the home page's "Today"; on a Monday it covers Fri–Sun;
  - NO GP: the summary is built with margin=False, so GP never reaches the card;
  - AU and NZ side by side, each in its own currency, never summed;
  - figures only (no chart) for now; target tracking per period (user, 2026-12-01).
"""
import json
import urllib.request
from datetime import date, timedelta

from . import teams_chart

SITE_URL = "https://reporting.macgeargroup.com"


def as_of(today: date) -> date:
    """The day the post reports up to: yesterday."""
    return today - timedelta(days=1)


def yesterday_window(asof: date) -> tuple[date, str]:
    """(first day, label) of the "Yesterday" figure. A Monday post (as at Sunday) covers
    Friday to Sunday, so the weekend's trickle sits with Friday's invoices."""
    if asof.weekday() == 6:
        return asof - timedelta(days=2), "Fri–Sun"
    return asof, "Yesterday"


def money(v, currency: str) -> str:
    """Compact money like the site's chips: $8.49M, $412k, NZ$9,870."""
    if v is None:
        return "—"
    p = "NZ$" if currency == "NZD" else "$"
    a = abs(v)
    if a >= 1e6:
        s = f"{a / 1e6:.{1 if a >= 1e7 else 2}f}M"
    elif a >= 1e4:
        s = f"{a / 1e3:.{0 if a >= 1e5 else 1}f}k"
    else:
        s = f"{round(a):,}"
    return ("-" if v < 0 else "") + p + s


def growth(g) -> str:
    if g is None:
        return "no LY sales"
    return f"{'▲' if g > 0.05 else '▼' if g < -0.05 else ''} {g:+.1f}% vs LY".strip()


def _colour(g) -> str:
    return "Default" if g is None or abs(g) <= 0.05 else ("Good" if g > 0 else "Attention")


def _label(text: str) -> dict:
    return {"type": "TextBlock", "text": text, "isSubtle": True, "size": "Small",
            "spacing": "Medium", "wrap": True}


def _value(text: str, size: str = "Medium") -> dict:
    return {"type": "TextBlock", "text": text, "weight": "Bolder", "size": size,
            "spacing": "None", "wrap": True}


def _note(text: str, colour: str = "Default") -> dict:
    return {"type": "TextBlock", "text": text, "size": "Small", "color": colour,
            "spacing": "None", "wrap": True}


def _status(pct) -> tuple[str, str]:
    """(Adaptive Card colour, container style) for a % of target: at / over target = good,
    within 10% short = warning, more than 10% short = attention."""
    if pct is None:
        return "Default", "emphasis"
    if pct >= 100:
        return "Good", "good"
    return ("Warning", "warning") if pct >= 90 else ("Attention", "attention")


def _bar(pct, n: int = 24) -> dict:
    """A thin progress bar as text: filled blocks in the status colour, the rest subtle.
    (Coloured columns rendered as tall padded blocks in Teams, 2026-12-01.)"""
    filled = max(0, min(n, int((pct or 0) / 100 * n)))
    runs = [{"type": "TextRun", "text": "█" * filled, "color": _status(pct)[0],
             "fontType": "Monospace"}]
    if filled < n:
        runs.append({"type": "TextRun", "text": "█" * (n - filled), "isSubtle": True,
                     "fontType": "Monospace"})
    return {"type": "RichTextBlock", "inlines": runs, "spacing": "None"}


def _target_lines(b: dict, cur: str, *, month: bool, full_month: bool) -> list:
    """Target tracking under a figure: coloured % line + bar (+ the whole period's progress
    for quarter / year). Month: a finished month = actual vs target; a running month =
    pace vs target. Quarter / year: vs the target up to the same day."""
    if not b.get("target"):
        if month and not full_month and b.get("pace") is not None:
            return [_note(f"On pace for {money(b['pace'], cur)} · no target loaded")]
        return [_note("No target loaded")]
    if month:
        pct = b.get("to_target") if full_month else b.get("pace_to_target")
        text = (f"{pct:.0f}% of {money(b['target'], cur)} target" if full_month
                else f"On pace for {money(b.get('pace'), cur)} · {pct:.0f}% of "
                     f"{money(b['target'], cur)} target")
    else:
        pct = b.get("to_target")
        text = f"{pct:.0f}% of {money(b['target'], cur)} target to date"
    out = [{"type": "TextBlock", "text": text, "size": "Small", "weight": "Bolder",
            "color": _status(pct)[0], "spacing": "Small", "wrap": True}, _bar(pct)]
    if not month and b.get("dial_target"):
        end = f", targets to {date.fromisoformat(b['dial_end']):%b}" if b.get("dial_end") else ""
        out.append(_note(f"{b['dial_pct']:.0f}% of the full {money(b['dial_target'], cur)}{end}"
                         f" · on pace for {money(b.get('pace'), cur)}", "Default"))
    return out


def _month_chart(cum: dict, asof: date) -> list:
    """The home page's cumulative month chart as an embedded PNG + a one-line legend in
    the card's own colours (the image carries no text)."""
    if not cum.get("this"):
        return []
    png = teams_chart.month_chart(cum, asof.day)
    prev = (asof.replace(day=1) - timedelta(days=1)).strftime("%b")
    this = asof.strftime("%b")
    runs = [(f"━ {this}  ", "Accent", False), (f"┅ {prev}  ", "Default", True),
            (f"┅ {this} LY  ", "Warning", False)]
    if cum.get("month_target"):
        runs.append(("┅ Target", "Good", False))
    legend = {"type": "RichTextBlock", "spacing": "None", "inlines": [
        {"type": "TextRun", "text": txt, "size": "Small", "color": colr, "isSubtle": sub}
        for txt, colr, sub in runs]}
    return [{"type": "Image", "url": teams_chart.data_uri(png), "size": "Stretch",
             "spacing": "Medium", "altText": f"Cumulative sales, {asof:%B}, vs last month, "
                                            f"last year and target"}, legend]


def _region_sections(code: str, r: dict, s: dict, asof: date, y_start: date, y_label: str,
                     charts: bool = True) -> list[list]:
    """One country's card items as sections — month, quarter, year, yesterday. The card
    lays each section out as its own AU | NZ row so the countries line up (user,
    2026-12-01) even when one side has an extra line (intercompany, a wrapped note)."""
    cur = r["currency"]
    mtd, qtd, ytd = r["mtd"], r["qtd"], r["ytd"]
    full_month = r["cum"]["month_days"] == asof.day
    yest = sum(x["v"] for x in r["recent"] if y_start.isoformat() <= x["d"] <= asof.isoformat())

    month = [{"type": "TextBlock", "text": f"{code} · {cur}", "weight": "Bolder",
              "size": "Large", "color": "Accent"}]
    month += [_label(f"{s['month']} — full month" if full_month else f"{s['month']} to date"),
              _value(money(mtd["value"], cur), "ExtraLarge"),
              _note(f"{growth(mtd['growth'])} · LY {money(mtd['ly'], cur)}", _colour(mtd["growth"]))]
    month += _target_lines(mtd, cur, month=True, full_month=full_month)
    if charts:
        month += _month_chart(r["cum"], asof)
    if r.get("intercompany_mtd"):
        month.append(_note(f"Excl. {money(r['intercompany_mtd'], cur)} intercompany to NZ"))
    out = [month]
    for name, b in ((f"{s['fq']} to date", qtd), (f"{s['fy']} to date", ytd)):
        sec = [_label(name), _value(money(b["value"], cur), "Large"),
               _note(growth(b["growth"]), _colour(b["growth"]))]
        out.append(sec + _target_lines(b, cur, month=False, full_month=False))
    out.append([_label(y_label), _value(money(yest, cur))])
    return out


def build_card(s: dict, asof: date, fresh: str = "", site_url: str = SITE_URL,
               charts: bool = True) -> dict:
    """The Adaptive Card for one morning. `s` = sales.summary(asof, margin=False);
    `fresh` = the newest NetSuite change in the data, already formatted."""
    y_start, y_label = yesterday_window(asof)
    regions = [_region_sections(code, s["regions"][code], s, asof, y_start, y_label, charts)
               for code in ("AU", "NZ") if code in s["regions"]]
    rows = [{"type": "ColumnSet", "spacing": "Medium", "separator": i == 0,
             "columns": [{"type": "Column", "width": "stretch", "items": reg[i]} for reg in regions]}
            for i in range(len(regions[0]))] if regions else []
    when = f"To the end of {asof:%a} {asof.day} {asof:%b %Y}"
    if y_start != asof:
        when += f" · {y_label} = {y_start:%a} {y_start.day} – {asof:%a} {asof.day} {asof:%b}"
    body = [
        {"type": "TextBlock", "text": "Macgear daily sales", "weight": "Bolder", "size": "Large",
         "wrap": True},
        {"type": "TextBlock", "text": when, "isSubtle": True, "spacing": "None", "wrap": True},
        *rows,
        {"type": "TextBlock", "wrap": True, "size": "Small", "isSubtle": True, "separator": True,
         "spacing": "Medium",
         "text": (f"NetSuite revenue, ex-GST, net of credits, AU → NZ intercompany excluded; each "
                  f"country in its own currency, not added together. Quarters and years are the "
                  f"financial year (Apr–Mar, {s['fy']}). vs LY = the same dates a year earlier. "
                  f"Pace = month to date ÷ weekdays so far × weekdays in the month. Target colours: green at or "
                  f"over target, amber within 10%, red more than 10% short."
                  + (f" Data as at {fresh} (Sydney)." if fresh else ""))},
    ]
    return {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "version": "1.4", "msteams": {"width": "Full"}, "body": body,
            "actions": [{"type": "Action.OpenUrl", "title": "Open the report", "url": site_url}]}


def payload(card: dict) -> dict:
    """The message body a Teams Workflows webhook expects."""
    return {"type": "message", "attachments": [{
        "contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None,
        "content": card}]}


def post(url: str, card: dict, timeout: int = 30) -> int:
    """POST the card; returns the HTTP status (Workflows answers 202 Accepted).
    Raises urllib.error.HTTPError / URLError on failure."""
    req = urllib.request.Request(url, data=json.dumps(payload(card)).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status
