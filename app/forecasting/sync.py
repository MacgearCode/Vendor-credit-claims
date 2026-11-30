"""Forecasting data, all of it pulled from the reporting warehouse — there are no
uploads (user, 2026-11-30: "no datafeed option if everything can come from the
database"). Read through REPORTING_DB_URL (the read-only `reporting_read` role,
app.warehouse's connection slots) into the `forecasting` schema.

  product     reporting.dim_item — inventory items that are AU Active / EOL, or hold
              AU saleable stock, or sold through in AU in the last 26 weeks.
              buy_price_usd is filled with NetSuite's AVERAGE LANDED COST IN AUD (the
              column keeps its old name, like cycle.horizon_months): on-hand-weighted
              avg_cost over AU locations in the latest stock snapshot, else any AU
              location's avg_cost, else the last 12 months' estimated sales cost per
              unit, else 0. NetSuite exports no USD buy price. category = the NetSuite
              item category ('' where none is set) — groups the forecast grid.
  stock       reporting.fact_inventory_daily — latest snapshot, AU, Saleable locations,
              summed per item: on_hand → soh, committed, back_ordered → backordered,
              on_order → on_po. Point-in-time: never summed across dates.
  sellthru    reporting.fact_sell_through — unchanged from the standalone app
              (2026-10-09): AU, latest 26 weeks, matched codes, EUFY Historical out,
              stores + departments summed, zero weeks written for every week the
              retailer reported, only the channels the warehouse supplies replaced.
  actuals     reporting.fact_sales_line — AU, intercompany out, net_sales_qty (Sales
              account) per item × channel × calendar month, last 24 months.
  actuals_week  the same, per week ending Sunday (Mon–Sun), last 26 COMPLETE weeks — the
              current week is left out until it ends, like sell-through. Weekly cycles
              show these in the drill-in.
  open_order  reporting.fact_open_so — AU, order_class 'customer' (not holding /
              internal), intercompany out, open_qty per item × channel.
  price       reporting.dim_item_price (AUD) at each channel's price level: the level
              most of the channel's last-12-month sales were on (a customer with no
              level = 1, Base). Items without a price there fall back to RRP in calc.
  inbound     not available — the warehouse has no PO ETAs. The table stays empty, so
              Replenishment lands all of stock.on_po in week 0 (calc.projection).

NetSuite customer → channel (channel_for, pure): its NetSuite customer group first
(Modern Teaching Aids → MTA, The School Locker, Lagardere/AWPL → LS Travel), then the
sell-through retailer it belongs to (JB HIFI → JB HiFi, The Good Guys → Good Guys …),
then its category (Amazon → Amazon, DTC → D2C, Education → EDU, Corporate → Corp,
Online / Independent → IndyOnline). Anything else maps to no channel and is listed
with its sales in the Data dialog (e.g. JB HIFI Commercial, Costco, Baby Bunting).

A background thread (start) checks every FORECAST_SYNC_MINUTES (default 15). Each
feed is rewritten only when what the warehouse returns changed (digest; sell-through
on its own change signature). A failure keeps the last good data and is shown in the
Data dialog (STATUS). Each write holds a Postgres advisory lock.
"""
import hashlib
import logging
import os
import threading
import time
from datetime import datetime, timedelta

from .. import warehouse
from . import db, feeds

log = logging.getLogger("uvicorn.error")

WEEKS = 26                 # covers the 13-week run-rate and the 18-week sparkline
COUNTRY = "AU"
EXCLUDED_DEPT = "EUFY Historical"
SOURCE_LABEL = "Sell-through warehouse"
SYNCED = ("product", "stock", "sellthru", "actuals", "actuals_week", "open_order", "price")

# Warehouse customer name → Forecasting channel, where a case-insensitive match
# isn't enough. ('JB HIFI' already matches 'JB HiFi'.)
ALIASES = {"the good guys": "Good Guys"}

# NetSuite customer → channel rules (see the module docstring). Keys lower-case.
GROUP_CHANNELS = {"modern teaching aids": "MTA", "the school locker": "The School Locker",
                  "lagardere/awpl": "LS Travel",
                  # Costco has no sell-through retailer key; channel added for the Eufy cycle
                  "costco wholesale": "Costco"}
CATEGORY_CHANNELS = {"amazon": "Amazon", "dtc": "D2C", "education": "EDU", "corporate": "Corp",
                     "online": "IndyOnline", "independent": "IndyOnline"}
ACTUALS_MONTHS = 24

# Shown in the Data dialog; written by the sync thread only. The top-level keys are
# sell-through's (the front end predates the others).
STATUS = {"configured": False, "last_check": None, "last_sync": None,
          "latest_week": None, "channels": [], "skipped_customers": [],
          "rows": 0, "error": None,
          "product": {"last_sync": None, "rows": 0, "error": None},
          "stock": {"last_sync": None, "rows": 0, "error": None, "snapshot": None},
          "actuals": {"last_sync": None, "rows": 0, "error": None},
          "actuals_week": {"last_sync": None, "rows": 0, "error": None},
          "open_order": {"last_sync": None, "rows": 0, "error": None, "unmapped_units": 0},
          "price": {"last_sync": None, "rows": 0, "error": None, "levels": {}},
          "mapping": {"unmapped": []}}

_sig = {k: None for k in ("sellthru", "product", "stock", "actuals", "actuals_week", "open_order", "price")}
_lock = threading.Lock()


def _poll_minutes() -> float:
    try:
        return max(1.0, float(os.environ.get("FORECAST_SYNC_MINUTES", "15")))
    except ValueError:
        return 15.0


def configured() -> bool:
    return bool(os.environ.get("REPORTING_DB_URL")) and db.configured()


# ---- sell-through ------------------------------------------------------------
# Every query is scoped the same way: AU, Macgear's own rows (not EUFY Historical).
_CHECK_SQL = """
    SELECT max(f.loaded_at), count(*), max(d.full_date)
    FROM reporting.fact_sell_through f
    JOIN reporting.dim_region r ON r.region_key = f.region_key
    JOIN reporting.dim_date d   ON d.date_key   = f.date_key
    WHERE r.country_code = %(country)s
      AND f.customer_department IS DISTINCT FROM %(dept)s
      AND d.full_date >= current_date - 400
"""

_LATEST_SQL = """
    SELECT max(d.full_date)
    FROM reporting.fact_sell_through f
    JOIN reporting.dim_region r ON r.region_key = f.region_key
    JOIN reporting.dim_date d   ON d.date_key   = f.date_key
    WHERE r.country_code = %(country)s
      AND f.customer_department IS DISTINCT FROM %(dept)s
"""

_REPORTED_SQL = """
    SELECT c.customer_name, d.full_date
    FROM reporting.fact_sell_through f
    JOIN reporting.dim_region r   ON r.region_key   = f.region_key
    JOIN reporting.dim_date d     ON d.date_key     = f.date_key
    JOIN reporting.dim_customer c ON c.customer_key = f.customer_key
    WHERE r.country_code = %(country)s
      AND f.customer_department IS DISTINCT FROM %(dept)s
      AND d.full_date >= %(start)s
    GROUP BY 1, 2
"""

_ROWS_SQL = """
    SELECT i.macgear_code, c.customer_name, d.full_date, sum(f.qty_sold), sum(f.soh)
    FROM reporting.fact_sell_through f
    JOIN reporting.dim_region r   ON r.region_key   = f.region_key
    JOIN reporting.dim_date d     ON d.date_key     = f.date_key
    JOIN reporting.dim_customer c ON c.customer_key = f.customer_key
    JOIN reporting.dim_item i     ON i.item_key     = f.item_key
    WHERE r.country_code = %(country)s
      AND f.customer_department IS DISTINCT FROM %(dept)s
      AND d.full_date >= %(start)s
      AND i.is_matched
    GROUP BY 1, 2, 3
"""


def fetch_sellthru(pg):
    """(rows, reported, latest) from the warehouse.

    rows     = [(macgear_code, customer, week_ending date, units, soh|None)]
    reported = {customer: {week_ending, ...}} — weeks the retailer sent data
               for, across all its items (matched or not)
    """
    p = {"country": COUNTRY, "dept": EXCLUDED_DEPT}
    latest = pg.execute(_LATEST_SQL, p).fetchone()[0]
    if latest is None:
        return [], {}, None
    p["start"] = latest - timedelta(weeks=WEEKS - 1)
    reported = {}
    for cust, wk in pg.execute(_REPORTED_SQL, p):
        reported.setdefault(cust, set()).add(wk)
    return pg.execute(_ROWS_SQL, p).fetchall(), reported, latest


def build_sellthru(rows, reported, channels):
    """Map retailers onto channels, sum to SKU × channel × week, zero-fill.

    Returns (records {(sku, channel, 'YYYY-MM-DD'): [units, soh]},
             owned channels, skipped warehouse customers). Pure — testable.
    """
    lookup = {c.lower(): c for c in channels}
    chan_of = {}
    for cust in reported:
        ch = lookup.get(cust.lower()) or ALIASES.get(cust.lower())
        if ch in channels:
            chan_of[cust] = ch
    recs, pairs = {}, set()
    for code, cust, wk, units, soh in rows:
        ch = chan_of.get(cust)
        if ch is None:
            continue
        slot = recs.setdefault((code, ch, wk.isoformat()), [0.0, 0.0])
        slot[0] += float(units or 0)
        slot[1] += float(soh or 0)          # NULL = stock not reported → 0
        pairs.add((code, cust))
    for code, cust in pairs:
        ch = chan_of[cust]
        for wk in reported[cust]:
            recs.setdefault((code, ch, wk.isoformat()), [0.0, 0.0])
    skipped = sorted(set(reported) - set(chan_of))
    return recs, sorted(set(chan_of.values())), skipped


def persist_sellthru(conn, recs, owned, latest) -> int:
    """Replace the owned channels' sellthru rows in one transaction."""
    marks = ",".join("?" * len(owned))
    conn.execute(f"DELETE FROM sellthru WHERE customer IN ({marks})", owned)
    conn.executemany(
        "INSERT INTO sellthru (sku, customer, week_ending, units, soh) VALUES (?,?,?,?,?)",
        [(sku, ch, wk, round(u, 4), round(s, 4)) for (sku, ch, wk), (u, s) in recs.items()])
    total = conn.execute("SELECT COUNT(*) AS n FROM sellthru").fetchone()["n"]
    feeds.stamp_log(conn, "sellthru", f"{SOURCE_LABEL} · to WE {latest.isoformat()}", total)
    return total


# ---- product master ----------------------------------------------------------
_PRODUCT_SQL = """
    SELECT i.macgear_code, coalesce(i.description, ''), coalesce(i.brand, ''),
           coalesce(i.product_manager, ''),
           coalesce(i.au_status, CASE WHEN i.is_inactive THEN 'Inactive' ELSE '' END),
           coalesce(i.master_carton_qty, 0), coalesce(i.inner_carton_qty, 0),
           coalesce(i.cube_m3, 0), coalesce(i.aud_rrp, 0),
           coalesce(oh.c, lc.c, sc.c, 0), coalesce(i.category, '')
    FROM reporting.dim_item i
    LEFT JOIN (SELECT f.item_key, sum(f.avg_cost * f.on_hand) / sum(f.on_hand) AS c
               FROM reporting.fact_inventory_daily f
               JOIN reporting.dim_region r ON r.region_key = f.region_key
               WHERE f.is_latest AND r.country_code = %(country)s AND f.on_hand > 0 AND f.avg_cost > 0
               GROUP BY 1) oh ON oh.item_key = i.item_key
    LEFT JOIN (SELECT f.item_key, max(f.avg_cost) AS c
               FROM reporting.fact_inventory_daily f
               JOIN reporting.dim_region r ON r.region_key = f.region_key
               WHERE f.is_latest AND r.country_code = %(country)s AND f.avg_cost > 0
               GROUP BY 1) lc ON lc.item_key = i.item_key
    LEFT JOIN (SELECT s.item_key, sum(s.net_sales_est_cost) / sum(s.net_sales_qty) AS c
               FROM reporting.fact_sales_line s
               JOIN reporting.dim_region r ON r.region_key = s.region_key
               WHERE r.country_code = %(country)s AND NOT s.is_intercompany
                 AND s.tran_date >= current_date - 365
               GROUP BY 1
               HAVING sum(s.net_sales_qty) > 0 AND sum(s.net_sales_est_cost) > 0) sc
              ON sc.item_key = i.item_key
    WHERE i.item_type = 'Inventory Item'
      AND i.macgear_code IS NOT NULL
      AND (
        (NOT coalesce(i.is_inactive, false) AND i.au_status IN ('Active', 'EOL'))
        OR EXISTS (SELECT 1 FROM reporting.fact_inventory_daily f
                   JOIN reporting.dim_region r ON r.region_key = f.region_key
                   WHERE f.is_latest AND f.item_key = i.item_key AND r.country_code = %(country)s
                     AND f.stock_class = 'Saleable'
                     AND (f.on_hand <> 0 OR f.committed <> 0 OR f.back_ordered <> 0 OR f.on_order <> 0))
        OR EXISTS (SELECT 1 FROM reporting.fact_sell_through s
                   JOIN reporting.dim_region r ON r.region_key = s.region_key
                   JOIN reporting.dim_date d   ON d.date_key   = s.date_key
                   WHERE s.item_key = i.item_key AND r.country_code = %(country)s
                     AND d.full_date >= current_date - %(days)s
                     AND s.customer_department IS DISTINCT FROM %(dept)s))
    ORDER BY 1
"""

PRODUCT_COLS = ["sku", "description", "brand", "product_manager", "status",
                "carton_master", "carton_inner", "item_cubic", "sell_price", "buy_price_usd",
                "category"]


def fetch_product(pg) -> list[tuple]:
    rows = pg.execute(_PRODUCT_SQL, {"country": COUNTRY, "dept": EXCLUDED_DEPT,
                                     "days": WEEKS * 7}).fetchall()
    return [(code, desc, brand, pm, status, float(cm), float(ci), float(cube), float(rrp),
             round(float(cost), 4), cat.strip())
            for code, desc, brand, pm, status, cm, ci, cube, rrp, cost, cat in rows]


def persist_product(conn, rows) -> int:
    """Upsert the synced columns. An SKU that has dropped out of the list is
    deleted — unless a cycle has forecast cells or an order override for it, in
    which case it's kept and marked 'Not in NetSuite list' so the forecast doesn't
    vanish from the grid (Forecasting/CLAUDE.md rule)."""
    conn.executemany(db.upsert_sql("product", PRODUCT_COLS), rows)
    keep = [r[0] for r in rows]
    conn.execute(
        "UPDATE product SET status = 'Not in NetSuite list' "
        "WHERE sku <> ALL(?) AND (sku IN (SELECT sku FROM forecast) "
        "OR sku IN (SELECT sku FROM order_override))", (keep,))
    conn.execute(
        "DELETE FROM product WHERE sku <> ALL(?) AND sku NOT IN (SELECT sku FROM forecast) "
        "AND sku NOT IN (SELECT sku FROM order_override)", (keep,))
    total = conn.execute("SELECT COUNT(*) AS n FROM product").fetchone()["n"]
    feeds.stamp_log(conn, "product", "NetSuite item master (warehouse)", total)
    return total


# ---- stock -------------------------------------------------------------------
_STOCK_SQL = """
    SELECT i.macgear_code, sum(f.on_hand), sum(f.committed), sum(f.back_ordered),
           sum(f.on_order), max(d.full_date)
    FROM reporting.fact_inventory_daily f
    JOIN reporting.dim_item i   ON i.item_key   = f.item_key
    JOIN reporting.dim_region r ON r.region_key = f.region_key
    JOIN reporting.dim_date d   ON d.date_key   = f.date_key
    WHERE f.is_latest AND r.country_code = %(country)s AND f.stock_class = 'Saleable'
      AND i.macgear_code IS NOT NULL
    GROUP BY 1
    ORDER BY 1
"""


def fetch_stock(pg):
    """([(sku, soh, committed, backordered, on_po)], snapshot date)."""
    rows = pg.execute(_STOCK_SQL, {"country": COUNTRY}).fetchall()
    snap = max((r[5] for r in rows if r[5]), default=None)
    return [(code, float(oh or 0), float(cm or 0), float(bo or 0), float(po or 0))
            for code, oh, cm, bo, po, _d in rows], snap


def persist_stock(conn, rows, snap) -> int:
    conn.execute("DELETE FROM stock")
    conn.executemany(
        "INSERT INTO stock (sku, soh, committed, backordered, on_po) VALUES (?,?,?,?,?)", rows)
    label = "NetSuite stock (warehouse)" + (f" · {snap.isoformat()}" if snap else "")
    feeds.stamp_log(conn, "stock", label, len(rows))
    return len(rows)


# ---- NetSuite customers → channels ------------------------------------------
_CUSTOMERS_SQL = """
    SELECT n.customer_id, coalesce(n.customer_group, n.parent_name, n.customer_name),
           n.category, dc.customer_name, coalesce(n.price_level_id, 1),
           coalesce(s.amt, 0)
    FROM reporting.dim_ns_customer n
    JOIN reporting.dim_region r ON r.region_key = n.region_key
    LEFT JOIN reporting.dim_customer dc ON dc.customer_key = n.customer_key
    LEFT JOIN (SELECT s.customer_id, sum(s.net_sales) AS amt
               FROM reporting.fact_sales_line s
               JOIN reporting.dim_region r ON r.region_key = s.region_key
               WHERE r.country_code = %(country)s AND NOT s.is_intercompany
                 AND s.tran_date >= current_date - 365
               GROUP BY 1) s ON s.customer_id = n.customer_id
    WHERE r.country_code = %(country)s AND NOT coalesce(n.is_intercompany, false)
"""


def channel_for(group, category, st_customer, channels) -> str | None:
    """The Forecasting channel a NetSuite customer belongs to, or None. Pure."""
    chans = set(channels)
    lookup = {c.lower(): c for c in channels}
    ch = GROUP_CHANNELS.get((group or "").strip().lower())
    if ch is None and st_customer:
        key = st_customer.strip().lower()
        ch = lookup.get(key) or ALIASES.get(key)
    if ch is None:
        ch = CATEGORY_CHANNELS.get((category or "").strip().lower())
    return ch if ch in chans else None


def build_mapping(customers, channels):
    """customers = [(customer_id, group, category, st_customer, price_level_id, sales_12m)].
    Returns ({customer_id: channel}, {channel: price_level_id}, unmapped [(group, $)]). Pure."""
    cmap, level_amt, level_n, unmapped = {}, {}, {}, {}
    for cid, group, cat, stc, level, amt in customers:
        ch = channel_for(group, cat, stc, channels)
        if ch is None:
            if amt:
                unmapped[group] = unmapped.get(group, 0.0) + float(amt)
            continue
        cmap[cid] = ch
        level_amt.setdefault(ch, {}).setdefault(level, 0.0)
        level_amt[ch][level] += float(amt or 0)
        level_n.setdefault(ch, {}).setdefault(level, 0)
        level_n[ch][level] += 1
    levels = {}
    for ch in level_amt:
        # the level most of the channel's sales were on; no sales -> its commonest level
        levels[ch] = max(level_amt[ch], key=lambda lv: (level_amt[ch][lv], level_n[ch][lv], -lv))
    top = sorted(((g, round(a)) for g, a in unmapped.items() if round(a) > 0), key=lambda x: -x[1])
    return cmap, levels, top


def fetch_mapping(pg, channels):
    return build_mapping(pg.execute(_CUSTOMERS_SQL, {"country": COUNTRY}).fetchall(), channels)


# ---- sales history (actuals) -------------------------------------------------
_ACTUALS_SQL = """
    SELECT i.macgear_code, m.ch, to_char(s.tran_date, 'YYYY-MM'), sum(s.net_sales_qty)
    FROM reporting.fact_sales_line s
    JOIN reporting.dim_item i   ON i.item_key   = s.item_key
    JOIN reporting.dim_region r ON r.region_key = s.region_key
    JOIN unnest(%(ids)s::bigint[], %(chs)s::text[]) AS m(cid, ch) ON m.cid = s.customer_id
    WHERE r.country_code = %(country)s AND NOT s.is_intercompany
      AND s.tran_date >= (date_trunc('month', current_date) - make_interval(months => %(months)s))::date
      AND i.macgear_code IS NOT NULL
    GROUP BY 1, 2, 3
    HAVING sum(s.net_sales_qty) <> 0
    ORDER BY 1, 2, 3
"""


def fetch_actuals(pg, cmap) -> list[tuple]:
    ids = list(cmap)
    rows = pg.execute(_ACTUALS_SQL, {"country": COUNTRY, "ids": ids, "chs": [cmap[i] for i in ids],
                                     "months": ACTUALS_MONTHS - 1}).fetchall()
    return [(code, ch, month, float(q)) for code, ch, month, q in rows]


ACTUALS_WEEKS = 26

_ACTUALS_WEEK_SQL = """
    SELECT i.macgear_code, m.ch,
           to_char(date_trunc('week', s.tran_date)::date + 6, 'YYYY-MM-DD'), sum(s.net_sales_qty)
    FROM reporting.fact_sales_line s
    JOIN reporting.dim_item i   ON i.item_key   = s.item_key
    JOIN reporting.dim_region r ON r.region_key = s.region_key
    JOIN unnest(%(ids)s::bigint[], %(chs)s::text[]) AS m(cid, ch) ON m.cid = s.customer_id
    WHERE r.country_code = %(country)s AND NOT s.is_intercompany
      AND s.tran_date >= date_trunc('week', current_date)::date - 7 * %(weeks)s
      AND s.tran_date <  date_trunc('week', current_date)::date
      AND i.macgear_code IS NOT NULL
    GROUP BY 1, 2, 3
    HAVING sum(s.net_sales_qty) <> 0
    ORDER BY 1, 2, 3
"""


def fetch_actuals_week(pg, cmap) -> list[tuple]:
    """Weekly sales-out: (sku, channel, week ending Sunday, units). Weeks are Mon–Sun
    (Postgres date_trunc('week') = Monday), only complete weeks."""
    ids = list(cmap)
    rows = pg.execute(_ACTUALS_WEEK_SQL, {"country": COUNTRY, "ids": ids, "chs": [cmap[i] for i in ids],
                                          "weeks": ACTUALS_WEEKS}).fetchall()
    return [(code, ch, wk, float(q)) for code, ch, wk, q in rows]


def persist_replace(conn, table, cols, rows, label) -> int:
    conn.execute(f"DELETE FROM {table}")
    conn.executemany(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", rows)
    feeds.stamp_log(conn, table, label, len(rows))
    return len(rows)


# ---- open customer orders ----------------------------------------------------
# o.item_code, not a join to dim_item: dim_item is a view, and joining it here made the
# planner take >60 s (2026-11-30); without the join the query takes ~0.5 s.
_OPEN_SQL = """
    SELECT o.item_code, o.customer_id, sum(o.open_qty)
    FROM reporting.fact_open_so o
    WHERE o.country_code = %(country)s AND o.order_class = 'customer'
      AND NOT coalesce(o.is_intercompany, false) AND o.open_qty > 0
      AND o.item_code IS NOT NULL
    GROUP BY 1, 2
"""


def build_open_orders(rows, cmap):
    """[(sku, customer_id, qty)] -> ([(sku, channel, units)], units with no channel). Pure."""
    agg, lost = {}, 0.0
    for sku, cid, qty in rows:
        ch = cmap.get(cid)
        if ch is None:
            lost += float(qty)
            continue
        agg[(sku, ch)] = agg.get((sku, ch), 0.0) + float(qty)
    return sorted((s, c, u) for (s, c), u in agg.items()), lost


# ---- price levels ------------------------------------------------------------
_PRICE_SQL = """
    SELECT i.macgear_code, p.price_level_id, p.unit_price, p.price_level
    FROM reporting.dim_item_price p
    JOIN reporting.dim_item i ON i.item_key = p.item_key
    WHERE p.currency_code = 'AUD' AND p.price_level_id = ANY(%(levels)s) AND p.unit_price IS NOT NULL
      AND i.macgear_code IS NOT NULL
"""


def build_prices(rows, levels):
    """[(sku, level, price, level_name)] + {channel: level} -> ([(sku, channel, price)],
    {channel: level name}). Pure."""
    by_level, names = {}, {}
    for sku, lv, price, name in rows:
        by_level.setdefault(lv, []).append((sku, float(price)))
        names[lv] = name
    out = [(sku, ch, price) for ch, lv in levels.items() for sku, price in by_level.get(lv, [])]
    return sorted(out), {ch: names.get(lv, f"level {lv}") for ch, lv in levels.items()}


# ---- the loop ----------------------------------------------------------------

def _digest(rows) -> str:
    return hashlib.sha1(repr(rows).encode()).hexdigest()


def _write(fn, *args) -> int | None:
    """Run one persist in its own transaction under the advisory lock. None = another
    process holds the lock (it is doing the same write); try again next poll."""
    conn = db.connect()
    try:
        got = conn.execute("SELECT pg_try_advisory_xact_lock(hashtext(?)) AS ok",
                           (f"{db.schema()}.sync",)).fetchone()["ok"]
        if not got:
            conn.rollback()
            return None
        n = fn(conn, *args)
        conn.commit()
        return n
    finally:
        conn.close()


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def sync_once(force: bool = False) -> None:
    """Check the warehouse and rewrite whatever changed. Never raises."""
    if not _lock.acquire(blocking=False):
        return
    try:
        STATUS["last_check"] = _now()
        _sync_product(force)
        _sync_stock(force)
        _sync_sellthru(force)
        _sync_customer_feeds(force)
    finally:
        _lock.release()


def _sync_product(force):
    st = STATUS["product"]
    try:
        with warehouse.connect() as pg:
            rows = fetch_product(pg)
        if not rows:
            raise RuntimeError("the warehouse returned no items")
        sig = _digest(rows)
        if sig != _sig["product"] or force:
            n = _write(persist_product, rows)
            if n is None:
                return
            _sig["product"] = sig
            st.update(last_sync=_now(), rows=n)
            log.info("forecasting: product master synced, %d items", n)
        st["error"] = None
    except Exception as e:  # noqa: BLE001 — report, keep the old data, retry next poll
        st["error"] = f"{type(e).__name__}: {e}"
        log.warning("forecasting: product sync failed: %s", st["error"])


def _sync_stock(force):
    st = STATUS["stock"]
    try:
        with warehouse.connect() as pg:
            rows, snap = fetch_stock(pg)
        if not rows:
            raise RuntimeError("the warehouse returned no AU stock")
        sig = _digest(rows)
        if sig != _sig["stock"] or force:
            n = _write(persist_stock, rows, snap)
            if n is None:
                return
            _sig["stock"] = sig
            st.update(last_sync=_now(), rows=n, snapshot=snap.isoformat() if snap else None)
            log.info("forecasting: stock synced, %d SKUs (snapshot %s)", n, snap)
        st["error"] = None
    except Exception as e:  # noqa: BLE001
        st["error"] = f"{type(e).__name__}: {e}"
        log.warning("forecasting: stock sync failed: %s", st["error"])


def _sync_sellthru(force):
    try:
        with warehouse.connect() as pg:
            sig = pg.execute(_CHECK_SQL, {"country": COUNTRY, "dept": EXCLUDED_DEPT}).fetchone()
            if sig == _sig["sellthru"] and not force:
                STATUS["error"] = None
                return
            rows, reported, latest = fetch_sellthru(pg)
        if latest is None:
            raise RuntimeError("the warehouse returned no AU sell-through")
        conn = db.connect()
        try:
            channels = db.active_channels(conn)
        finally:
            conn.close()
        recs, owned, skipped = build_sellthru(rows, reported, channels)
        if not owned:
            raise RuntimeError("no warehouse retailer matches a Forecasting channel")
        total = _write(persist_sellthru, recs, owned, latest)
        if total is None:
            return
        _sig["sellthru"] = sig
        STATUS.update(rows=total, last_sync=STATUS["last_check"], latest_week=latest.isoformat(),
                      channels=owned, skipped_customers=skipped, error=None)
        log.info("forecasting: sell-through synced to WE %s: %d rows for %s (skipped %s)",
                 latest, len(recs), ", ".join(owned), ", ".join(skipped) or "none")
    except Exception as e:  # noqa: BLE001
        STATUS["error"] = f"{type(e).__name__}: {e}"
        log.warning("forecasting: sell-through sync failed: %s", STATUS["error"])


def _sync_customer_feeds(force):
    """actuals, open orders and prices - the three that need the channel mapping."""
    fetched = {}
    try:
        conn = db.connect()
        try:
            channels = db.active_channels(conn)
        finally:
            conn.close()
        with warehouse.connect() as pg:
            cmap, levels, unmapped = fetch_mapping(pg, channels)
            STATUS["mapping"]["unmapped"] = unmapped[:25]
            work = {
                "actuals": lambda: fetch_actuals(pg, cmap),
                "actuals_week": lambda: fetch_actuals_week(pg, cmap),
                "open_order": lambda: build_open_orders(
                    pg.execute(_OPEN_SQL, {"country": COUNTRY}).fetchall(), cmap),
                "price": lambda: build_prices(
                    pg.execute(_PRICE_SQL, {"levels": sorted(set(levels.values()))}).fetchall(), levels),
            }
            for feed, fn in work.items():
                try:
                    fetched[feed] = fn()
                except Exception as e:  # noqa: BLE001
                    STATUS[feed]["error"] = f"{type(e).__name__}: {e}"
                    log.warning("forecasting: %s sync failed: %s", feed, STATUS[feed]["error"])
                    pg.rollback()       # a failed statement aborts the transaction; the next feed needs it back
    except Exception as e:  # noqa: BLE001 - mapping / connection failed: every feed keeps its data
        for feed in ("actuals", "actuals_week", "open_order", "price"):
            STATUS[feed]["error"] = f"{type(e).__name__}: {e}"
        log.warning("forecasting: customer feeds failed: %s", e)
        return
    for feed, data in fetched.items():
        st = STATUS[feed]
        try:
            if feed == "actuals":
                rows, extra = data, {}
                label = f"NetSuite sales (warehouse) · {ACTUALS_MONTHS} months"
                cols = ["sku", "customer", "month", "units"]
            elif feed == "actuals_week":
                rows, extra = data, {}
                label = f"NetSuite sales by week (warehouse) · {ACTUALS_WEEKS} weeks"
                cols = ["sku", "customer", "week_ending", "units"]
            elif feed == "open_order":
                rows, lost = data
                label, extra = "NetSuite open sales orders (warehouse)", {"unmapped_units": round(lost)}
                cols = ["sku", "customer", "units"]
            else:
                rows, names = data
                label, extra = "NetSuite price levels (warehouse)", {"levels": names}
                cols = ["sku", "customer", "sell_price"]
            sig = _digest(rows)
            if sig != _sig[feed] or force:
                n = _write(persist_replace, feed, cols, rows, label)
                if n is None:
                    continue
                _sig[feed] = sig
                st.update(last_sync=_now(), rows=n)
                log.info("forecasting: %s synced, %d rows", feed, n)
            st.update(error=None, **extra)
        except Exception as e:  # noqa: BLE001
            st["error"] = f"{type(e).__name__}: {e}"
            log.warning("forecasting: %s sync failed: %s", feed, st["error"])


def _loop() -> None:
    while True:
        sync_once()
        time.sleep(_poll_minutes() * 60)


_started = False


def start() -> None:
    """Start the background sync if both the warehouse and the forecasting
    database are configured. Idempotent."""
    global _started
    STATUS["configured"] = configured()
    if not STATUS["configured"] or _started:
        return
    _started = True
    threading.Thread(target=_loop, name="forecasting-sync", daemon=True).start()
