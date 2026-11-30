r"""Tests for the warehouse sell-through mapping (app/forecasting/sync.py).

Only the pure parts — build() and persist() — against an in-memory database;
nothing here connects to the warehouse or opens forecasting.db.

Run: .\.venv\Scripts\python.exe -m pytest tests -q
"""
from datetime import date

import pytest

from app.forecasting import calc, db
from app.forecasting import sync as warehouse

from forecasting_pg import conn, fc_schema, needs_pg  # noqa: F401

W1, W2, W3 = date(2026, 9, 20), date(2026, 9, 27), date(2026, 10, 4)
CHANNELS = ["JB HiFi", "Good Guys", "Harvey Norman", "IndyOnline"]




def test_retailer_names_map_onto_channels():
    reported = {"JB HIFI": {W3}, "The Good Guys": {W3}, "Retravision": {W3}}
    rows = [("A", "JB HIFI", W3, 5, 10), ("A", "The Good Guys", W3, 2, 3),
            ("A", "Retravision", W3, 9, 9)]
    recs, owned, skipped = warehouse.build_sellthru(rows, reported, CHANNELS)
    assert recs == {("A", "JB HiFi", "2026-10-04"): [5.0, 10.0],
                    ("A", "Good Guys", "2026-10-04"): [2.0, 3.0]}
    assert owned == ["Good Guys", "JB HiFi"]
    assert skipped == ["Retravision"]


def test_zero_fills_only_weeks_the_retailer_reported():
    # JB reported W1..W3; the SKU only has a row in W1 (sold nothing after).
    # Harvey Norman sent nothing for W2, so that week stays unknown, not zero.
    reported = {"JB HIFI": {W1, W2, W3}, "Harvey Norman": {W1, W3}}
    rows = [("A", "JB HIFI", W1, 6, 1), ("A", "Harvey Norman", W1, 4, 2)]
    recs, _, _ = warehouse.build_sellthru(rows, reported, CHANNELS)
    jb = {wk: v for (s, ch, wk), v in recs.items() if ch == "JB HiFi"}
    hn = {wk: v for (s, ch, wk), v in recs.items() if ch == "Harvey Norman"}
    assert jb == {"2026-09-20": [6.0, 1.0], "2026-09-27": [0.0, 0.0], "2026-10-04": [0.0, 0.0]}
    assert hn == {"2026-09-20": [4.0, 2.0], "2026-10-04": [0.0, 0.0]}


def test_zero_fill_corrects_the_run_rate(conn):
    # 12 units in one of 3 reported weeks is 4/wk, not 12/wk.
    reported = {"JB HIFI": {W1, W2, W3}}
    recs, owned, _ = warehouse.build_sellthru([("A", "JB HIFI", W1, 12, 0)], reported, CHANNELS)
    warehouse.persist_sellthru(conn, recs, owned, W3)
    assert calc._sellthru_summary(conn)[("A", "JB HiFi")]["weekly"] == pytest.approx(4.0)


def test_null_soh_counts_as_zero():
    recs, _, _ = warehouse.build_sellthru([("A", "JB HIFI", W3, 3, None)], {"JB HIFI": {W3}}, CHANNELS)
    assert recs[("A", "JB HiFi", "2026-10-04")] == [3.0, 0.0]


def test_persist_replaces_only_owned_channels(conn):
    conn.executemany("INSERT INTO sellthru VALUES (?,?,?,?,?)", [
        ("A", "JB HiFi", "2026-05-31", 99, 9),      # stale: replaced
        ("A", "IndyOnline", "2026-05-31", 7, 1),    # not from the warehouse: kept
    ])
    recs, owned, _ = warehouse.build_sellthru([("A", "JB HIFI", W3, 5, 10)], {"JB HIFI": {W3}}, CHANNELS)
    total = warehouse.persist_sellthru(conn, recs, owned, W3)
    got = sorted(tuple(r.values()) for r in conn.execute("SELECT * FROM sellthru"))
    assert got == [("A", "IndyOnline", "2026-05-31", 7.0, 1.0),
                   ("A", "JB HiFi", "2026-10-04", 5.0, 10.0)]
    assert total == 2
    log = conn.execute("SELECT filename, row_count FROM import_log WHERE feed='sellthru'").fetchone()
    assert tuple(log.values()) == ("Sell-through warehouse · to WE 2026-10-04", 2)


# ---- NetSuite customer -> channel, and the three pullers that use it ----------------
CH14 = ["JB HiFi", "Officeworks", "Good Guys", "Amazon", "Harvey Norman", "Bing Lee", "LS Travel",
        "Bunnings", "D2C", "IndyOnline", "MTA", "Corp", "EDU", "The School Locker"]


@pytest.mark.parametrize("group,category,st,expected", [
    ("JB HIFI", "Mass Retail", "JB HIFI", "JB HiFi"),                 # by sell-through retailer
    ("The Good Guys", "Mass Retail", "The Good Guys", "Good Guys"),   # via ALIASES
    ("Harvey Norman", "Mass Retail", "Harvey Norman", "Harvey Norman"),
    ("Amazon VC", "Amazon", "Amazon", "Amazon"),
    ("Modern Teaching Aids", "Education", None, "MTA"),               # group beats category
    ("The School Locker", "Independent", None, "The School Locker"),  # group beats IndyOnline
    ("Lagardere/AWPL", "Mass Retail", None, "LS Travel"),
    ("Mova AU Online", "DTC", None, "D2C"),
    ("CD-Soft Educational Resources", "Education", None, "EDU"),
    ("Computers Now", "Corporate", None, "Corp"),
    ("Mwave", "Online", None, "IndyOnline"),
    ("Scorptec Computers", "Independent", None, "IndyOnline"),
    ("JB HIFI Commercial", "Mass Retail", None, None),                # no retailer key: no channel
    ("Costco Wholesale", "Mass Retail", None, None),
    ("Retravision", "Mass Retail", "Retravision", None),              # a retailer, not a channel
    ("Collinson Group", "Loyalty Programs", None, None),
])
def test_channel_for(group, category, st, expected):
    assert warehouse.channel_for(group, category, st, CH14) == expected


def test_added_channels_map_by_group_or_retailer():
    # Baby Bunting / Retravision / Costco became channels on 2026-11-30 (Eufy cycle)
    chans = CH14 + ["Baby Bunting", "Retravision", "Costco"]
    assert warehouse.channel_for("Costco Wholesale", "Mass Retail", None, chans) == "Costco"
    assert warehouse.channel_for("Retravision", "Mass Retail", "Retravision", chans) == "Retravision"
    assert warehouse.channel_for("Baby Bunting", "Mass Retail", "Baby Bunting", chans) == "Baby Bunting"
    # independents trading as Retravision have no retailer key: still IndyOnline
    assert warehouse.channel_for("Manjimup Retravision", "Independent", None, chans) == "IndyOnline"


def test_a_channel_not_in_the_list_maps_to_nothing():
    assert warehouse.channel_for("Mwave", "Online", None, ["JB HiFi"]) is None


def test_mapping_price_level_follows_the_sales():
    customers = [  # id, group, category, st, level, 12m $
        (1, "Mwave", "Online", None, 2, 100.0),
        (2, "Scorptec", "Independent", None, 3, 900.0),     # most IndyOnline sales on level 3
        (3, "Small shop", "Independent", None, 2, 0.0),
        (4, "Costco Wholesale", "Mass Retail", None, 12, 500.0),
        (5, "TK Maxx", "Mass Retail", None, 1, 0.0),         # no sales: not listed as unmapped
        (6, "The School Locker", "Independent", None, 2, 0.0),
    ]
    cmap, levels, unmapped = warehouse.build_mapping(customers, CH14)
    assert cmap == {1: "IndyOnline", 2: "IndyOnline", 3: "IndyOnline", 6: "The School Locker"}
    assert levels == {"IndyOnline": 3, "The School Locker": 2}
    assert unmapped == [("Costco Wholesale", 500)]


def test_open_orders_sum_per_channel_and_count_the_rest():
    rows, lost = warehouse.build_open_orders(
        [("A", 1, 5), ("A", 2, 3), ("B", 1, 1), ("A", 99, 7)], {1: "JB HiFi", 2: "JB HiFi"})
    assert rows == [("A", "JB HiFi", 8.0), ("B", "JB HiFi", 1.0)]
    assert lost == 7.0


def test_prices_per_channel_from_its_level():
    rows = [("A", 13, 99.0, "JBHiFi"), ("B", 13, 49.0, "JBHiFi"), ("A", 2, 90.0, "Dealer 1")]
    out, names = warehouse.build_prices(rows, {"JB HiFi": 13, "Corp": 2, "IndyOnline": 2, "MTA": 6})
    assert out == [("A", "Corp", 90.0), ("A", "IndyOnline", 90.0), ("A", "JB HiFi", 99.0), ("B", "JB HiFi", 49.0)]
    assert names["JB HiFi"] == "JBHiFi" and names["MTA"] == "level 6"     # a level with no prices


def test_persist_replace_rewrites_the_table(conn):
    conn.execute("INSERT INTO open_order (sku, customer, units) VALUES ('OLD', 'JB HiFi', 1)")
    n = warehouse.persist_replace(conn, "open_order", ["sku", "customer", "units"],
                                  [("A", "JB HiFi", 8.0)], "NetSuite open sales orders (warehouse)")
    assert n == 1
    assert [tuple(r.values()) for r in conn.execute("SELECT * FROM open_order")] == [("A", "JB HiFi", 8.0)]
    assert conn.execute("SELECT row_count FROM import_log WHERE feed = 'open_order'").fetchone()["row_count"] == 1
