"""Sales Explorer: financial-year periods, how a date range is split between the
monthly and daily summaries, slicing, and who may open it."""
import json
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app import main, sales_explorer as sx
from app.db import SessionLocal
from app.models import User
from app.security import sign

TODAY = date(2026, 10, 15)


# ---- periods ---------------------------------------------------------------------
@pytest.mark.parametrize("code,fy,a,b,ly_a,ly_b", [
    ("ytd", 2027, date(2026, 4, 1), TODAY, date(2025, 4, 1), date(2025, 10, 15)),
    ("mtd", 2027, date(2026, 10, 1), TODAY, date(2025, 10, 1), date(2025, 10, 15)),
    ("qtd", 2027, date(2026, 10, 1), TODAY, date(2025, 10, 1), date(2025, 10, 15)),
    ("week", 2027, date(2026, 10, 12), TODAY, date(2025, 10, 12), date(2025, 10, 15)),
    ("yesterday", 2027, date(2026, 10, 14), date(2026, 10, 14), date(2025, 10, 14), date(2025, 10, 14)),
    ("fy", 2026, date(2025, 4, 1), date(2026, 3, 31), date(2024, 4, 1), date(2025, 3, 31)),
    ("q1", 2027, date(2026, 4, 1), date(2026, 6, 30), date(2025, 4, 1), date(2025, 6, 30)),
    ("q4", 2026, date(2026, 1, 1), date(2026, 3, 31), date(2025, 1, 1), date(2025, 3, 31)),
    ("m1", 2027, date(2026, 4, 1), date(2026, 4, 30), date(2025, 4, 1), date(2025, 4, 30)),
    ("m10", 2026, date(2026, 1, 1), date(2026, 1, 31), date(2025, 1, 1), date(2025, 1, 31)),
    ("m7", 2027, date(2026, 10, 1), TODAY, date(2025, 10, 1), date(2025, 10, 15)),   # running: to date
    ("fy", 2027, date(2026, 4, 1), TODAY, date(2025, 4, 1), date(2025, 10, 15)),     # running: to date
])
def test_periods_follow_the_financial_year(code, fy, a, b, ly_a, ly_b):
    p = sx.period(code, fy, TODAY)
    assert (p["a"], p["b"], p["ly_a"], p["ly_b"]) == (a, b, ly_a, ly_b)


def test_future_period_is_flagged():
    assert sx.period("m9", 2027, TODAY)["future"] is True        # Dec 2026


def test_future_period_covers_the_whole_period_and_last_year():
    """A month that hasn't started is selectable (user, 2026-11-27): no sales yet, but the
    whole month's targets and the same whole month last year."""
    p = sx.period("m9", 2027, TODAY)
    assert (p["a"], p["b"], p["end"]) == (date(2026, 12, 1), date(2026, 12, 31), date(2026, 12, 31))
    assert (p["ly_a"], p["ly_b"]) == (date(2025, 12, 1), date(2025, 12, 31))


def test_ranges_use_whole_months_and_days_only_at_the_edges():
    assert sx._parts(date(2026, 4, 1), date(2026, 10, 15)) == [("m", 202604, 202609), ("d", 20261001, 20261015)]
    assert sx._parts(date(2026, 9, 28), date(2026, 10, 4)) == [("d", 20260928, 20260930), ("d", 20261001, 20261004)]
    assert sx._parts(date(2025, 4, 1), date(2026, 3, 31)) == [("m", 202504, 202603)]


# ---- slicing ---------------------------------------------------------------------
def _cube_fixture(monkeypatch):
    # account manager comes from the CUSTOMER record (third field), not the invoice rep
    nm = {"cust": {1: ("JB Hi-Fi Chatswood", "JB HIFI", 7), 2: ("HN Auburn", "Harvey Norman", 8)},
          "brand": {10: "MOVA", 11: "EUFY"}, "rep": {7: "Chris", 8: "Jeremy", 9: "Invoice rep"}}
    monthly = sx.Cube(sorted([
        (202604, 1, 10, 9, 100.0, 60.0, 1), (202605, 2, 11, 9, 50.0, 20.0, 2),
        (202504, 1, 10, 9, 40.0, 30.0, 1), (202510, 1, 10, 9, 999.0, 0.0, 9)]))
    daily = sx.Cube(sorted([
        (20261003, 1, 10, 9, 10.0, 5.0, 1), (20261020, 1, 10, 9, 5000.0, 0.0, 1),   # after "today": excluded
        (20251002, 2, 11, 9, 4.0, 1.0, 1)]))
    monkeypatch.setattr(sx, "names", lambda: nm)
    monkeypatch.setattr(sx, "cubes", lambda region, today: (monthly, daily))
    monkeypatch.setattr(sx, "target_lines", lambda: {})
    monkeypatch.setattr(sx.warehouse, "cached", lambda key, build, ttl=0: build())


def test_explore_sums_months_and_days_and_compares_same_dates_ly(monkeypatch):
    _cube_fixture(monkeypatch)
    r = sx.explore("AU", "ytd", 2027, TODAY, ["retailer", "brand"], {}, True)
    got = {tuple(x["k"]): (x["v"], x["ly"]) for x in r["rows"]}
    assert got[("JB HIFI", "MOVA")] == (110.0, 40.0)          # Apr month + 3 Oct day; LY Apr only
    assert got[("Harvey Norman", "EUFY")] == (50.0, 4.0)      # LY 2 Oct 2025 day row
    assert r["kpis"]["v"] == 160 and r["kpis"]["gp"] == 160 - 85


def test_filters_and_margin_off(monkeypatch):
    _cube_fixture(monkeypatch)
    r = sx.explore("AU", "ytd", 2027, TODAY, ["brand"], {"retailer": "JB HIFI"}, False)
    assert [x["k"] for x in r["rows"]] == [["MOVA"]]
    assert "gp" not in r["rows"][0] and "gp" not in r["kpis"]


def test_month_rows_line_up_ly_on_this_years_label(monkeypatch):
    _cube_fixture(monkeypatch)
    r = sx.explore("AU", "ytd", 2027, TODAY, ["month"], {}, False)
    got = {x["k"][0]: (x["v"], x["ly"]) for x in r["rows"]}
    assert got["2026-04"] == (100.0, 40.0)


# ---- targets (committed in Tools -> Targets, by retailer x brand x month) ----------
def _targets(monkeypatch):
    lines = {"AU": [(date(2026, 4, 1), "MOVA", "JB HIFI", 200.0),
                    (date(2026, 10, 1), "MOVA", "JB HIFI", 230.0),      # 22 weekdays in Oct 2026
                    (date(2026, 11, 1), "MOVA", "JB HIFI", 999.0),      # after the period
                    (date(2026, 4, 1), "EUFY", "Officeworks", 30.0)]}  # a target with no sales
    monkeypatch.setattr(sx, "target_lines", lambda: lines)


def test_targets_sit_on_retailer_brand_rows_and_part_months_count_by_weekdays(monkeypatch):
    _cube_fixture(monkeypatch); _targets(monkeypatch)
    r = sx.explore("AU", "fy", 2027, TODAY, ["retailer", "brand"], {}, False)    # FY27, to date
    got = {tuple(x["k"]): x.get("t") for x in r["rows"]}
    # Oct 1-15 2026 = 11 of 22 weekdays
    assert got[("JB HIFI", "MOVA")] == round(200 + 230 * 11 / 22, 2)
    assert got[("Officeworks", "EUFY")] == 30.0 and got[("Harvey Norman", "EUFY")] is None
    assert r["kpis"]["t"] == round(200 + 230 * 11 / 22 + 30)
    assert r["targets"]["full"] == 200 + 230 + 999 + 30        # the whole FY
    assert r["targets"]["rows"] is True


def test_targets_follow_filters_but_not_account_rows(monkeypatch):
    _cube_fixture(monkeypatch); _targets(monkeypatch)
    r = sx.explore("AU", "q1", 2027, TODAY, ["month"], {"brand": 11}, False)
    assert r["kpis"]["t"] == 30 and {tuple(x["k"]): x.get("t") for x in r["rows"]}[("2026-04",)] == 30.0
    r = sx.explore("AU", "q1", 2027, TODAY, ["account"], {}, False)
    assert r["targets"]["rows"] is False and r["kpis"]["t"] == 230
    assert sx.explore("AU", "q1", 2027, TODAY, ["retailer"], {"rep": 8}, False)["kpis"]["t"] == 0
    assert sx.explore("NZ", "q1", 2027, TODAY, ["retailer"], {}, False)["targets"]["has"] is False


def test_targets_belong_to_the_retailers_netsuite_account_manager(monkeypatch):
    _cube_fixture(monkeypatch); _targets(monkeypatch)
    # JB HIFI's accounts are Chris's (id 7); Officeworks has no NetSuite customer
    r = sx.explore("AU", "q1", 2027, TODAY, ["rep", "retailer"], {}, False)
    got = {tuple(x["k"]): x.get("t") for x in r["rows"]}
    assert got[("Chris", "JB HIFI")] == 200.0 and got[("(no account manager)", "Officeworks")] == 30.0
    r = sx.explore("AU", "q1", 2027, TODAY, ["brand"], {"rep": 7}, False)
    assert r["kpis"]["t"] == 200 and r["kpis"]["to_t"] == 100 / 200 * 100


def test_split_retailer_goes_to_the_manager_with_most_sales(monkeypatch):
    _cube_fixture(monkeypatch)
    nm = sx.names()
    nm["cust"][3] = ("JB Hi-Fi old account", "JB HIFI", 8)        # same retailer, other manager
    assert sx.retailer_ams("AU", TODAY)["JB HIFI"] == 7


def test_trend_has_a_target_line(monkeypatch):
    _cube_fixture(monkeypatch); _targets(monkeypatch)
    t = sx.explore("AU", "ytd", 2027, TODAY, ["retailer"], {}, False)["trend"]["target"]
    assert t[0] == 230 and t[6] == 230 and t[7] == 999 and t[1] is None


# ---- access ----------------------------------------------------------------------
@pytest.fixture()
def client(monkeypatch):
    calls = []
    monkeypatch.setattr(main.sales_explorer, "explore",
                        lambda *a, **k: calls.append(a) or {"period": {"label": "x", "from": "2026-04-01", "to": "2026-10-15", "future": False},
                                                            "dims": ["retailer"], "dim_labels": ["Retailer"], "rows": [], "margin": a[6],
                                                            "currency": "AUD", "region": a[0], "kpis": {}, "quick": [], "trend": {}})
    monkeypatch.setattr(main.sales_explorer, "options", lambda r, t: {"brands": [], "reps": [], "retailers": [], "fys": [2027]})
    monkeypatch.setattr(main.receipts, "status", lambda *a: None)
    db = SessionLocal(); db.query(User).delete(); db.commit(); db.close()
    c = TestClient(main.app)
    c.calls = calls
    return c


def mk(role, areas, email):
    db = SessionLocal()
    u = User(email=email, name=email, role=role, password_hash="x", active=True,
             allowed_tools=json.dumps(areas), allowed_brands=json.dumps(["ANKER"]) if role == "vendor" else None)
    db.add(u); db.commit(); uid = u.id; db.close()
    return uid


def as_(c, uid):
    c.cookies.set(main.COOKIE_NAME, sign(str(uid), main.APP_SECRET))


def test_sales_needs_the_area_and_the_dollar_tick(client):
    mk("admin", [], "boss@example.com")
    no_cap = mk("user", ["sales"], "a@example.com")
    as_(client, no_cap)
    assert client.get("/reports/sales").status_code == 403
    assert client.get("/reports/sales/data").status_code == 403
    assert "/reports/sales" not in client.get("/").text            # not offered either
    ok = mk("user", ["sales", "sell_in", "sell_in_value"], "b@example.com")
    as_(client, ok)
    assert client.get("/reports/sales/data").status_code == 200
    assert client.calls[-1][6] is False                             # no margin tick -> no GP


def test_vendor_never_reaches_sales_even_if_ticked(client):
    mk("admin", [], "boss@example.com")
    v = mk("vendor", ["sales", "sell_in", "sell_in_value", "margin"], "v@example.com")
    as_(client, v)
    for path in ("/reports/sales", "/reports/sales/data", "/reports/sales/export.xlsx"):
        assert client.get(path).status_code == 403, path
    assert client.calls == []


def test_account_manager_is_the_customers_current_manager_not_the_invoice_rep(monkeypatch):
    _cube_fixture(monkeypatch)
    r = sx.explore("AU", "ytd", 2027, TODAY, ["rep"], {}, False)
    assert {x["k"][0]: x["v"] for x in r["rows"]} == {"Chris": 110.0, "Jeremy": 50.0}
    r = sx.explore("AU", "ytd", 2027, TODAY, ["retailer"], {"rep": 8}, False)
    assert [x["k"] for x in r["rows"]] == [["Harvey Norman"]] and r["kpis"]["v"] == 50


def test_my_sales_summary_follows_the_filter_and_drops_a_crumb_region(monkeypatch):
    """Home "My sales" (2026-12-01): days, targets and tops come from the explorer's filtered
    builders; a country with no sales this FY and < $1,000 of target is left out."""
    from app import sales
    d = date(2026, 11, 30)
    days = {"AU": {date(2026, 11, 3): [100.0, 60.0, 2.0, 0.0]}, "NZ": {}}
    tg = {"AU": {date(2026, 11, 1): 500.0}, "NZ": {date(2026, 11, 1): 61.0}}
    monkeypatch.setattr(sx, "home_days", lambda r, lo, t, f: days[r])
    monkeypatch.setattr(sx, "home_targets", lambda r, t, f: tg[r])
    monkeypatch.setattr(sx, "home_tops", lambda r, lo, t, f: {})
    monkeypatch.setattr(sales.bp_np, "gl_missing", lambda r, t: False)
    s = sales.summary(d, True, {"rep": 619})
    assert list(s["regions"]) == ["AU"]
    au = s["regions"]["AU"]
    assert au["mtd"]["value"] == 100 and au["mtd"]["target"] == 500 and au["mtd"]["gp"] == 40
    assert au["intercompany_mtd"] == 0


def test_page_opens_on_the_current_month(client):
    # no period in the URL -> the current month's pill, not year to date (user, 2026-12-04)
    mk("admin", [], "boss@example.com")
    as_(client, mk("user", ["sales", "sell_in", "sell_in_value"], "b@example.com"))
    client.get("/reports/sales/data")
    m = main.sales_today().month
    assert client.calls[-1][1] == f"m{(m - 4) % 12 + 1}"
    client.get("/reports/sales/data?p=ytd")
    assert client.calls[-1][1] == "ytd"


def _link(uid, rep=None, pm=None):
    db = SessionLocal(); u = db.get(User, uid); u.ns_rep_id, u.pm_name = rep, pm; db.commit(); db.close()


def test_fresh_visit_opens_on_the_persons_own_view(client):
    # an account manager opens on their accounts, a PM on their brands; a URL with any
    # settings (e.g. after picking "All") is left alone (user, 2026-12-04)
    mk("admin", [], "boss@example.com")
    am = mk("user", ["sales", "sell_in", "sell_in_value"], "am@example.com"); _link(am, rep=619)
    as_(client, am)
    client.get("/reports/sales")
    assert client.calls[-1][5]["rep"] == 619 and client.calls[-1][5]["pm"] is None
    client.get("/reports/sales?region=AU&p=m9&fy=2027&dims=retailer")
    assert client.calls[-1][5]["rep"] is None                      # "All" picked
    pm = mk("user", ["sales", "sell_in", "sell_in_value"], "pm@example.com"); _link(pm, pm="Dale Farnham")
    as_(client, pm)
    client.get("/reports/sales")
    assert client.calls[-1][5]["pm"] == "Dale Farnham" and client.calls[-1][5]["rep"] is None
    plain = mk("user", ["sales", "sell_in", "sell_in_value"], "x@example.com")
    as_(client, plain)
    client.get("/reports/sales")
    assert client.calls[-1][5] == {"brand": None, "rep": None, "retailer": None, "pm": None}
