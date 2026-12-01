"""The morning Teams sales post: the card builder (app/teams.py) and the token-protected
endpoint. The summary is faked, so nothing reaches the warehouse or Teams."""
import json
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import main, teams


def _block(value, ly, growth):
    return {"value": value, "ly": ly, "units": 0, "growth": growth, "target": None, "to_target": None}


def fake_summary(asof: date) -> dict:
    """The shape sales.summary(asof, margin=False) returns, with distinct AU / NZ figures."""
    def region(cur, base):
        mtd = _block(base, base - 1000, 12.5)
        mtd["pace"] = base * 2
        return {"currency": cur, "mtd": mtd,
                "qtd": _block(base * 3, base * 3 + 5000, -4.2),
                "ytd": _block(base * 10, base * 9, 11.1),
                "today": 0, "intercompany_mtd": 506110 if cur == "AUD" else 0,
                "cum": {"this": [], "last_month": [], "last_year": [],
                        "month_days": 30, "month_target": None},
                "recent": [{"d": (asof - timedelta(days=i)).isoformat(), "v": 1000 * (i + 1)}
                           for i in range(13, -1, -1)],
                "top": {}}
    return {"today": asof.isoformat(), "fy": "FY27", "fq": "Q3", "month": asof.strftime("%B"),
            "regions": {"AU": region("AUD", 8_485_109), "NZ": region("NZD", 1_749_081)},
            "weekdays": {"done": 10, "all": 21}, "has_targets": False}


def texts(card) -> list[str]:
    out = []

    def walk(x):
        if isinstance(x, dict):
            if x.get("type") == "TextBlock":
                out.append(x["text"])
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(card)
    return out


def test_as_of_is_yesterday():
    assert teams.as_of(date(2026, 11, 16)) == date(2026, 11, 15)
    assert teams.as_of(date(2026, 12, 1)) == date(2026, 11, 30)


def test_monday_covers_friday_to_sunday():
    assert teams.yesterday_window(date(2026, 11, 15)) == (date(2026, 11, 13), "Fri–Sun")   # Sun
    assert teams.yesterday_window(date(2026, 11, 16)) == (date(2026, 11, 16), "Yesterday")  # Mon
    assert teams.yesterday_window(date(2026, 11, 14)) == (date(2026, 11, 14), "Yesterday")  # Sat


def test_money_matches_site_format():
    assert teams.money(8_485_109, "AUD") == "$8.49M"
    assert teams.money(12_300_000, "AUD") == "$12.3M"
    assert teams.money(412_330, "AUD") == "$412k"
    assert teams.money(41_230, "NZD") == "NZ$41.2k"
    assert teams.money(9_870, "NZD") == "NZ$9,870"
    assert teams.money(-5_000, "AUD") == "-$5,000"
    assert teams.money(None, "AUD") == "—"


def region(card, i) -> dict:
    """Column i (0 = AU, 1 = NZ) of every AU | NZ row, as one column."""
    return {"items": [x for row in card["body"] if row.get("type") == "ColumnSet"
                      for x in row["columns"][i]["items"]]}


def test_rows_line_the_countries_up():
    asof = date(2026, 11, 12)
    rows = [b for b in teams.build_card(fake_summary(asof), asof)["body"] if b.get("type") == "ColumnSet"]
    assert len(rows) == 4 and all(len(r["columns"]) == 2 for r in rows)   # month, Q, FY, yesterday
    assert [texts(r["columns"][0])[0] for r in rows[1:]] == ["Q3 to date", "FY27 to date", "Yesterday"]
    assert [texts(r["columns"][1])[0] for r in rows[1:]] == ["Q3 to date", "FY27 to date", "Yesterday"]


def test_card_has_both_regions_in_own_currency_never_summed():
    asof = date(2026, 11, 12)                   # a Thursday
    card = teams.build_card(fake_summary(asof), asof, "13 Nov 7:47am")
    cols = card["body"][2]["columns"]
    assert [c["items"][0]["text"] for c in cols] == ["AU · AUD", "NZ · NZD"]
    t = texts(card)
    assert "$8.49M" in t and "NZ$1.75M" in t
    assert "$10.2M" not in " ".join(t)          # AU + NZ MTD, which must never appear
    assert any("Excl. $506k intercompany" in x for x in t)
    assert "Q3 to date" in t and "FY27 to date" in t
    assert any("13 Nov 7:47am" in x for x in t)
    assert card["actions"][0]["url"] == teams.SITE_URL


def test_card_has_no_gp():
    asof = date(2026, 11, 12)
    s = fake_summary(asof)
    for r in s["regions"].values():             # even if the summary carried GP
        r["mtd"].update(gp=1, gp_pct=30.0)
    blob = json.dumps(teams.build_card(s, asof))
    assert "GP" not in blob and "margin" not in blob.lower() and "gp_pct" not in blob


def test_yesterday_figure_and_monday_label():
    thu = date(2026, 11, 12)
    au = texts(region(teams.build_card(fake_summary(thu), thu), 0))
    assert au[au.index("Yesterday") + 1] == "$1,000"             # recent[-1] = asof
    sun = date(2026, 11, 15)
    card = teams.build_card(fake_summary(sun), sun)
    au = texts(region(card, 0))
    assert au[au.index("Fri–Sun") + 1] == "$6,000"               # 1000 + 2000 + 3000
    assert "Fri 13 – Sun 15 Nov" in card["body"][1]["text"]


def test_full_month_label_drops_pace():
    asof = date(2026, 11, 30)                   # posted on 1 Dec
    t = texts(teams.build_card(fake_summary(asof), asof))
    assert "November — full month" in t
    assert not any(x.startswith("On pace for") for x in t)
    mid = date(2026, 11, 12)
    assert any(x.startswith("On pace for") for x in texts(teams.build_card(fake_summary(mid), mid)))


def test_target_tracking_colours_and_bars():
    asof = date(2026, 11, 30)                   # finished month
    s = fake_summary(asof)
    au = s["regions"]["AU"]
    au["mtd"].update(target=10_000_000, to_target=95.4)                          # amber
    au["qtd"].update(target=20_000_000, to_target=106.6, dial_target=30_000_000,
                     dial_pct=82.4, dial_end=None, pace=40_000_000)              # green
    au["ytd"].update(target=90_000_000, to_target=80.0)                          # red
    card = teams.build_card(s, asof)
    col = region(card, 0)
    blocks = {b["text"]: b for b in col["items"] if b.get("type") == "TextBlock"}
    assert blocks["95% of $10.0M target"]["color"] == "Warning"
    assert blocks["107% of $20.0M target to date"]["color"] == "Good"
    assert blocks["80% of $90.0M target to date"]["color"] == "Attention"
    assert "82% of the full $30.0M · on pace for $40.0M" in texts(col)
    bars = [b["inlines"] for b in col["items"] if b.get("type") == "RichTextBlock"]
    assert [len(r["text"]) for r in bars[0]] == [22, 2]                          # 95% of 24
    assert bars[0][0]["color"] == "Warning" and bars[0][1]["isSubtle"]
    assert [len(r["text"]) for r in bars[1]] == [24]                             # capped
    assert "No target loaded" in texts(region(card, 1))            # NZ: none


def test_month_chart_is_an_embedded_png_with_legend():
    asof = date(2026, 11, 12)
    s = fake_summary(asof)
    for r in s["regions"].values():
        r["cum"].update(this=[1000 * (i + 1) for i in range(12)],
                        last_month=[900 * (i + 1) for i in range(31)], month_target=40_000)
    card = teams.build_card(s, asof)
    imgs = [x for i in (0, 1) for x in region(card, i)["items"] if x.get("type") == "Image"]
    assert len(imgs) == 2                                         # one per region
    assert imgs[0]["url"].startswith("data:image/png;base64,iVBORw0KGgo")
    assert "Target" in json.dumps(card) and len(json.dumps(card)) < 28_000   # Teams card limit
    assert "data:image" not in json.dumps(teams.build_card(s, asof, charts=False))


def test_month_chart_without_data_is_skipped():
    asof = date(2026, 11, 12)
    assert "data:image" not in json.dumps(teams.build_card(fake_summary(asof), asof))  # cum empty


def test_payload_is_a_workflows_message():
    p = teams.payload({"type": "AdaptiveCard"})
    assert p["type"] == "message"
    assert p["attachments"][0]["contentType"] == "application/vnd.microsoft.card.adaptive"


# ---- the endpoint -----------------------------------------------------------------------
@pytest.fixture()
def client(monkeypatch):
    calls = []
    monkeypatch.setenv("TEAMS_SALES_TOKEN", "t0ken")
    monkeypatch.setenv("REPORT_TODAY", "2026-11-16")
    monkeypatch.setattr(main.sales, "summary", lambda d, margin: calls.append((d, margin)) or fake_summary(d))
    monkeypatch.setattr(main, "_sales_fresh", lambda: "16 Nov 7:47am")
    c = TestClient(main.app)
    c.calls = calls
    return c


def test_endpoint_refuses_without_token(client):
    assert client.post("/internal/teams/daily-sales").status_code == 401
    r = client.post("/internal/teams/daily-sales", headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401
    assert client.calls == []


def test_endpoint_refuses_when_token_unset(client, monkeypatch):
    monkeypatch.setenv("TEAMS_SALES_TOKEN", "")
    r = client.post("/internal/teams/daily-sales", headers={"Authorization": "Bearer "})
    assert r.status_code == 401


def test_endpoint_dry_run_builds_without_gp(client):
    r = client.post("/internal/teams/daily-sales?dry_run=true",
                    headers={"Authorization": "Bearer t0ken"})
    assert r.status_code == 200, r.text
    assert r.json()["as_of"] == "2026-11-15" and r.json()["posted"] is False
    assert client.calls == [(date(2026, 11, 15), False)]          # yesterday, margin off


def test_endpoint_posts_to_webhook(client, monkeypatch):
    sent = []
    monkeypatch.setenv("TEAMS_SALES_WEBHOOK_URL", "https://example.invalid/hook")
    monkeypatch.setattr(main.teams, "post", lambda url, card: sent.append((url, card)) or 202)
    r = client.post("/internal/teams/daily-sales", headers={"Authorization": "Bearer t0ken"})
    assert r.status_code == 200 and r.json()["status"] == 202
    assert sent[0][0] == "https://example.invalid/hook"


def test_endpoint_without_webhook_is_503(client, monkeypatch):
    monkeypatch.delenv("TEAMS_SALES_WEBHOOK_URL", raising=False)
    r = client.post("/internal/teams/daily-sales", headers={"Authorization": "Bearer t0ken"})
    assert r.status_code == 503
