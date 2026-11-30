"""Forecasting tool on the site: the API under /forecasting/api end to end on a throwaway
Postgres schema (create a cycle, enter a forecast, read the grid, carry forward), the
synced-feed upload rules, and that only staff with the `forecasting` area get in."""
import json

import pytest
from fastapi.testclient import TestClient

from app import main
from app.db import SessionLocal
from app.forecasting import sync
from app.models import User
from app.security import sign

from forecasting_pg import conn, fc_schema, needs_pg  # noqa: F401

pytestmark = needs_pg


@pytest.fixture()
def client(conn, monkeypatch):
    conn.execute("INSERT INTO product (sku, description, brand, carton_master, buy_price_usd, sell_price, category) "
                 "VALUES ('A1', 'Widget', 'ACME', 10, 5, 20, 'Accessories')")
    conn.execute("INSERT INTO stock (sku, soh, committed, backordered, on_po) VALUES ('A1', 30, 5, 0, 0)")
    conn.commit()
    monkeypatch.setitem(sync.STATUS, "configured", False)
    monkeypatch.setattr(main.receipts, "status", lambda *a: None)
    db = SessionLocal(); db.query(User).delete(); db.commit(); db.close()
    return TestClient(main.app)           # no users = auth off (local dev)


def mk(role, areas, email):
    db = SessionLocal()
    u = User(email=email, name=email, role=role, password_hash="x", active=True,
             allowed_tools=json.dumps(areas), allowed_brands=json.dumps(["MOVA"]) if role == "vendor" else None)
    db.add(u); db.commit(); uid = u.id; db.close()
    return uid


def test_cycle_forecast_grid_round_trip(client):
    c = client.post("/forecasting/api/cycles", json={"name": "Dec 26", "horizon_start": "2026-12",
                                                     "horizon_months": 6, "lead_cover_months": 3})
    assert c.status_code == 200, c.text
    cid = c.json()["id"]
    assert c.json()["created_by"] == "local"
    r = client.post(f"/forecasting/api/cycles/{cid}/forecast", json={"cells": [
        {"sku": "A1", "customer": "JB HiFi", "month_idx": i, "units": 20} for i in range(3)]})
    assert r.json() == {"saved": 3}
    # saving the same cell again replaces it (the upsert), zero clears it
    client.post(f"/forecasting/api/cycles/{cid}/forecast", json={"cells": [
        {"sku": "A1", "customer": "JB HiFi", "month_idx": 0, "units": 25}]})
    g = client.get(f"/forecasting/api/cycles/{cid}/grid").json()
    row = next(r for r in g["rows"] if r["sku"] == "A1")
    # available 30 - 5 = 25; demand over 3 periods 25 + 20 + 20 = 65 -> short 40 -> 4 cartons
    assert row["order_units"] == 40
    # carry forward copies the cells; a weekly cycle can't carry a monthly one
    nxt = client.post("/forecasting/api/cycles", json={"name": "Jan 27", "horizon_start": "2027-01",
                                                       "based_on_cycle_id": cid}).json()
    assert client.get(f"/forecasting/api/cycles/{nxt['id']}/grid").json()["rows"][0]["order_units"] == 40
    bad = client.post("/forecasting/api/cycles", json={"name": "wk", "grain": "week",
                                                       "horizon_start": "2026-12-06", "based_on_cycle_id": cid})
    assert bad.status_code == 400
    assert client.post("/forecasting/api/cycles", json={"name": "wk", "grain": "week",
                                                        "horizon_start": "2026-12-07"}).status_code == 400  # Monday
    assert client.get(f"/forecasting/api/cycles/{cid}/export/orders.csv").status_code == 200
    assert client.delete(f"/forecasting/api/cycles/{cid}").json() == {"deleted": cid}


def test_category_reaches_the_grid_and_the_export(client):
    cid = client.post("/forecasting/api/cycles", json={"name": "c", "horizon_start": "2026-12"}).json()["id"]
    assert client.get(f"/forecasting/api/cycles/{cid}/grid").json()["rows"][0]["category"] == "Accessories"
    csv_text = client.get(f"/forecasting/api/cycles/{cid}/export/forecast.csv").text
    assert csv_text.splitlines()[0].startswith("SKU,Description,Brand,Category,PM")
    assert csv_text.splitlines()[1].startswith("A1,Widget,ACME,Accessories,")


def test_replenishment_filters_by_category(client, conn):
    conn.execute("INSERT INTO product (sku, description, brand, carton_master) VALUES ('B2', 'Gadget', 'ACME', 10)")
    conn.execute("INSERT INTO stock (sku, soh) VALUES ('B2', 4)")
    conn.commit()
    cid = client.post("/forecasting/api/cycles", json={"name": "r", "horizon_start": "2026-12"}).json()["id"]
    url = f"/forecasting/api/cycles/{cid}/projection"
    assert {r["sku"] for r in client.get(url).json()["rows"]} == {"A1", "B2"}
    rows = client.get(url, params={"category": "Accessories"}).json()["rows"]
    assert [(r["sku"], r["category"]) for r in rows] == [("A1", "Accessories")]
    assert [r["sku"] for r in client.get(url, params={"category": "Uncategorised"}).json()["rows"]] == ["B2"]
    assert client.get(f"/forecasting/api/cycles/{cid}/export/replenishment.csv",
                      params={"category": "Accessories"}).text.count("B2") == 0


def test_weekly_cycle_shows_weekly_sales_out(client, conn):
    conn.execute("INSERT INTO actuals (sku, customer, month, units) VALUES ('A1', 'JB HiFi', '2026-11', 40)")
    for wk, u in (("2026-11-22", 12), ("2026-11-08", 5), ("2026-07-05", 99)):   # 07-05 is outside 18 weeks
        conn.execute("INSERT INTO actuals_week (sku, customer, week_ending, units) VALUES ('A1', 'JB HiFi', ?, ?)", (wk, u))
    conn.commit()
    wk_id = client.post("/forecasting/api/cycles", json={"name": "w", "grain": "week",
                                                         "horizon_start": "2026-11-29"}).json()["id"]
    d = client.get(f"/forecasting/api/cycles/{wk_id}/sku/A1").json()
    assert d["history_grain"] == "week"
    assert d["history_labels"][:3] == ["11-22", "11-15", "11-08"] and len(d["history_labels"]) == 18
    jb = next(c for c in d["channels"] if c["customer"] == "JB HiFi")
    assert jb["history"][:3] == [12.0, 0.0, 5.0] and 99.0 not in jb["history"]
    # a monthly cycle still shows months
    mo_id = client.post("/forecasting/api/cycles", json={"name": "m", "horizon_start": "2026-12"}).json()["id"]
    d = client.get(f"/forecasting/api/cycles/{mo_id}/sku/A1").json()
    assert d["history_grain"] == "month" and d["history_labels"] == ["2026-11"]


def test_order_override_and_brand_leads(client):
    cid = client.post("/forecasting/api/cycles", json={"name": "x", "horizon_start": "2026-12"}).json()["id"]
    client.post(f"/forecasting/api/cycles/{cid}/orders", json={"overrides": [{"sku": "A1", "units": 100}]})
    client.post(f"/forecasting/api/cycles/{cid}/orders", json={"overrides": [{"sku": "A1", "units": 120}]})
    row = client.get(f"/forecasting/api/cycles/{cid}/grid").json()["rows"][0]
    assert row["order_units"] == 120 and row["order_overridden"]
    client.put("/forecasting/api/brand-leads", json={"leads": [{"brand": "ACME", "lead_days": 60}]})
    assert client.get("/forecasting/api/brand-leads").json() == [{"brand": "ACME", "lead_days": 60.0}]


def test_no_uploads_data_is_read_only(client, monkeypatch):
    monkeypatch.setitem(sync.STATUS, "configured", True)
    r = client.post("/forecasting/api/feeds/stock/upload",
                    files={"file": ("stock.csv", b"SKU,SOH\nA1,999\n", "text/csv")})
    assert r.status_code in (404, 405)                       # the upload route is gone
    assert client.get("/forecasting/api/feeds/product/template.csv").status_code in (404, 405)
    d = client.get("/forecasting/api/feeds").json()
    assert d["synced"] == sorted(sync.SYNCED)
    assert [f["feed"] for f in d["feeds"]] == ["product", "stock", "price", "sellthru", "actuals", "actuals_week", "open_order"]


def test_only_staff_with_the_area(client):
    mk("admin", [], "boss@example.com")
    for role, areas, code in (("user", ["forecasting"], 200), ("user", ["targets"], 403),
                              ("vendor", ["forecasting"], 403)):
        client.cookies.set(main.COOKIE_NAME, sign(str(mk(role, areas, f"{role}{areas[0]}@x.com")), main.APP_SECRET))
        assert client.get("/forecasting").status_code == code, (role, areas)
        assert client.get("/forecasting/api/cycles").status_code == code, (role, areas)
