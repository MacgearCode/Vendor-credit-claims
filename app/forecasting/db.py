"""Forecasting tool storage — the `forecasting` schema in the Postgres reporting
database (moved in from the standalone `Forecasting/` app, 2026-11-30: everything
the site writes lives in the database, no per-app SQLite).

Connection: FORECAST_DB_URL, else TARGETS_DB_URL — a role that may write its own
schema (the site's REPORTING_DB_URL role is read-only). Every connection sets
search_path to the schema (FORECAST_SCHEMA, default "forecasting"; tests use a
throwaway one), so the SQL in calc / feeds / routes stays unqualified. The schema
and tables are created on the first connection of the process.

The engine (calc.py) was written against sqlite3. Rather than rewrite every query,
`connect()` returns a thin wrapper that takes sqlite-style `?` placeholders and
`datetime('now')`, and hands back dict rows — the same shape sqlite3.Row gave by
name. The few statements that needed real Postgres syntax (upserts, RETURNING)
were changed where they are written.

Two kinds of data live here:

* Reference feeds (product, stock, sellthru, price, actuals, open_order), all
  written by the warehouse sync (sync.py) and stamped in import_log. No uploads.
* Forecast state (cycle, forecast, cycle_product, order_override, brand_lead,
  channel) — what the product managers enter. A `cycle` is one planning run over
  a horizon of periods, its `grain` fixed at creation ('month' | 'week').
"""
import os
import re

import psycopg
from psycopg.rows import dict_row

# Channels (customers) that get a column in the model. Mirrors the customer tabs
# in the MG Forecast workbook. Feeds referencing anything else are reported back.
DEFAULT_CHANNELS = [
    "JB HiFi", "Officeworks", "Good Guys", "Amazon", "Harvey Norman",
    "Bing Lee", "LS Travel", "Bunnings", "D2C", "IndyOnline",
    "MTA", "Corp", "EDU", "The School Locker",
]

# The feeds, all synced from the warehouse (sync.py). Keyed by the slug used in
# import_log. `inbound` (PO ETAs) still has a table — calc.projection reads it — but
# no source: the warehouse has no PO dates, so it stays empty and isn't listed.
FEEDS = ("product", "stock", "price", "sellthru", "actuals", "actuals_week", "open_order")

# Primary key of each table written with an upsert (sqlite's INSERT OR REPLACE).
PKEYS = {
    "product": ("sku",), "stock": ("sku",), "price": ("sku", "customer"),
    "sellthru": ("sku", "customer", "week_ending"), "actuals": ("sku", "customer", "month"),
    "open_order": ("sku", "customer"), "inbound": ("sku", "eta", "reference"),
    "import_log": ("feed",), "brand_lead": ("brand",),
    "forecast": ("cycle_id", "sku", "customer", "month_idx"),
    "order_override": ("cycle_id", "sku"),
}

# UTC 'YYYY-MM-DD HH:MM:SS' text — what sqlite's datetime('now') produced, kept so
# the timestamps read the same in the Data feeds dialog and the cycle list.
NOW_TXT = "to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')"


class NotConfigured(RuntimeError):
    """Neither FORECAST_DB_URL nor TARGETS_DB_URL is set."""


def url() -> str:
    return (os.environ.get("FORECAST_DB_URL") or os.environ.get("TARGETS_DB_URL") or "").strip()


def configured() -> bool:
    return bool(url())


def schema() -> str:
    s = os.environ.get("FORECAST_SCHEMA", "forecasting")
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", s):
        raise ValueError(f"bad FORECAST_SCHEMA {s!r}")
    return s


SCHEMA_SQL = f"""
-- ---- reference feeds -------------------------------------------------------

-- Product master: one row per SKU (synced from reporting.dim_item). Carton drives
-- order rounding; cubic drives container fill; prices drive the $ roll-ups.
-- buy_price_usd holds NetSuite's average landed cost in AUD (sync.py) — the name is
-- the original app's; lead_time_days is unused (lead times are per brand, brand_lead).
CREATE TABLE IF NOT EXISTS product (
    sku             TEXT PRIMARY KEY,
    description     TEXT NOT NULL DEFAULT '',
    brand           TEXT NOT NULL DEFAULT '',
    product_manager TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT '',
    carton_master   DOUBLE PRECISION NOT NULL DEFAULT 0,   -- units per master carton
    carton_inner    DOUBLE PRECISION NOT NULL DEFAULT 0,
    item_cubic      DOUBLE PRECISION NOT NULL DEFAULT 0,   -- m3 per unit
    buy_price_usd   DOUBLE PRECISION NOT NULL DEFAULT 0,
    sell_price      DOUBLE PRECISION NOT NULL DEFAULT 0,   -- AUD per unit (RRP)
    lead_time_days  DOUBLE PRECISION NOT NULL DEFAULT 0
);
-- NetSuite item category (dim_item.category; '' = none set in NetSuite). Groups the grid.
ALTER TABLE product ADD COLUMN IF NOT EXISTS category TEXT NOT NULL DEFAULT '';

-- Company-wide AU stock position (synced from reporting.fact_inventory_daily).
CREATE TABLE IF NOT EXISTS stock (
    sku          TEXT PRIMARY KEY,
    soh          DOUBLE PRECISION NOT NULL DEFAULT 0,
    committed    DOUBLE PRECISION NOT NULL DEFAULT 0,
    backordered  DOUBLE PRECISION NOT NULL DEFAULT 0,
    on_po        DOUBLE PRECISION NOT NULL DEFAULT 0
);

-- Per-channel sell price (price level). Overrides product.sell_price.
CREATE TABLE IF NOT EXISTS price (
    sku        TEXT NOT NULL,
    customer   TEXT NOT NULL,
    sell_price DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (sku, customer)
);

-- Retail sell-through, SKU x channel x week (synced from the warehouse; channels
-- the warehouse doesn't carry, e.g. IndyOnline, keep uploaded rows).
CREATE TABLE IF NOT EXISTS sellthru (
    sku         TEXT NOT NULL,
    customer    TEXT NOT NULL,
    week_ending TEXT NOT NULL,              -- 'YYYY-MM-DD'
    units       DOUBLE PRECISION NOT NULL DEFAULT 0,
    soh         DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (sku, customer, week_ending)
);

-- Open customer orders, summed per SKU x channel. Shown, not in the buy calc.
CREATE TABLE IF NOT EXISTS open_order (
    sku      TEXT NOT NULL,
    customer TEXT NOT NULL,
    units    DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (sku, customer)
);

-- Monthly sales-out actuals, SKU x channel x calendar month ('YYYY-MM').
CREATE TABLE IF NOT EXISTS actuals (
    sku      TEXT NOT NULL,
    customer TEXT NOT NULL,
    month    TEXT NOT NULL,
    units    DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (sku, customer, month)
);

-- Weekly sales-out actuals, SKU x channel x week ending Sunday ('YYYY-MM-DD'), last 26
-- complete weeks. A weekly cycle's drill-in shows these instead of the monthly ones.
CREATE TABLE IF NOT EXISTS actuals_week (
    sku         TEXT NOT NULL,
    customer    TEXT NOT NULL,
    week_ending TEXT NOT NULL,
    units       DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (sku, customer, week_ending)
);

-- Expected inbound receipts (optional). Where a SKU has rows they replace
-- stock.on_po in the replenishment projection (see calc.projection).
CREATE TABLE IF NOT EXISTS inbound (
    sku       TEXT NOT NULL,
    eta       TEXT NOT NULL,                 -- 'YYYY-MM-DD'
    units     DOUBLE PRECISION NOT NULL DEFAULT 0,
    reference TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (sku, eta, reference)
);

-- The most recent refresh of each feed, for display (UTC text).
CREATE TABLE IF NOT EXISTS import_log (
    feed        TEXT PRIMARY KEY,
    filename    TEXT,
    row_count   INTEGER NOT NULL DEFAULT 0,
    imported_at TEXT NOT NULL DEFAULT {NOW_TXT}
);

-- Editable channel list (customers with a column in the model).
CREATE TABLE IF NOT EXISTS channel (
    name       TEXT PRIMARY KEY,
    sort_order INTEGER NOT NULL DEFAULT 0,
    active     INTEGER NOT NULL DEFAULT 1
);

-- Supplier lead time per brand (days), set by the PM. Global, not per cycle.
CREATE TABLE IF NOT EXISTS brand_lead (
    brand     TEXT PRIMARY KEY,
    lead_days DOUBLE PRECISION NOT NULL DEFAULT 0
);

-- ---- forecast state ----------------------------------------------------------

-- One planning run. horizon_months / lead_cover_months / forecast.month_idx count
-- PERIODS IN THE CYCLE'S GRAIN (weeks on a weekly cycle) — the names are kept from
-- the original app on purpose; see Forecasting/CLAUDE.md "Periods and grain".
CREATE TABLE IF NOT EXISTS cycle (
    id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name              TEXT NOT NULL,
    region            TEXT NOT NULL DEFAULT 'Australia',
    grain             TEXT NOT NULL DEFAULT 'month',   -- 'month' | 'week'
    horizon_start     TEXT NOT NULL,                   -- 'YYYY-MM' or 'YYYY-MM-DD' (a Sunday)
    horizon_months    INTEGER NOT NULL DEFAULT 13,
    based_on_cycle_id BIGINT REFERENCES cycle(id) ON DELETE SET NULL,
    container_cbm     DOUBLE PRECISION NOT NULL DEFAULT 28,
    lead_cover_months INTEGER NOT NULL DEFAULT 3,
    created_by        TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL DEFAULT {NOW_TXT},
    updated_at        TEXT NOT NULL DEFAULT {NOW_TXT}
);

-- The editable demand forecast; only non-zero cells are stored.
CREATE TABLE IF NOT EXISTS forecast (
    cycle_id  BIGINT NOT NULL REFERENCES cycle(id) ON DELETE CASCADE,
    sku       TEXT NOT NULL,
    customer  TEXT NOT NULL,
    month_idx INTEGER NOT NULL,
    units     DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (cycle_id, sku, customer, month_idx)
);

-- Catalogue snapshot taken when a cycle is created (NEW-product detection).
CREATE TABLE IF NOT EXISTS cycle_product (
    cycle_id BIGINT NOT NULL REFERENCES cycle(id) ON DELETE CASCADE,
    sku      TEXT NOT NULL,
    PRIMARY KEY (cycle_id, sku)
);

-- Manual order-quantity overrides (replace the calculated suggestion).
CREATE TABLE IF NOT EXISTS order_override (
    cycle_id BIGINT NOT NULL REFERENCES cycle(id) ON DELETE CASCADE,
    sku      TEXT NOT NULL,
    units    DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (cycle_id, sku)
);
"""


def _translate(sql: str) -> str:
    """sqlite-isms the engine still writes → Postgres. `%` is doubled first so a
    literal percent survives psycopg's placeholder parsing."""
    sql = sql.replace("datetime('now')", NOW_TXT)
    return sql.replace("%", "%%").replace("?", "%s")


class Conn:
    """The sqlite3.Connection surface calc / feeds / routes use, over psycopg.
    Statements run in one transaction until commit() (as sqlite3 did)."""

    def __init__(self, pg: psycopg.Connection):
        self.pg = pg

    def execute(self, sql: str, params=None):
        if params is None:
            return self.pg.execute(sql.replace("datetime('now')", NOW_TXT))
        return self.pg.execute(_translate(sql), params)

    def executemany(self, sql: str, seq) -> None:
        with self.pg.cursor() as cur:
            cur.executemany(_translate(sql), list(seq))

    def commit(self) -> None:
        self.pg.commit()

    def rollback(self) -> None:
        self.pg.rollback()

    def close(self) -> None:
        self.pg.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def upsert_sql(table: str, cols: list[str]) -> str:
    """INSERT … ON CONFLICT (pk) DO UPDATE — sqlite's INSERT OR REPLACE."""
    pk = PKEYS[table]
    rest = [c for c in cols if c not in pk]
    action = ("DO UPDATE SET " + ", ".join(f"{c} = EXCLUDED.{c}" for c in rest)) if rest else "DO NOTHING"
    return (f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
            f"ON CONFLICT ({', '.join(pk)}) {action}")


_ready: set = set()


def connect() -> Conn:
    u = url()
    if not u:
        raise NotConfigured("FORECAST_DB_URL / TARGETS_DB_URL is not set")
    s = schema()
    pg = psycopg.connect(u, row_factory=dict_row, connect_timeout=10,
                         options=f"-c search_path={s} -c statement_timeout=120000")
    key = (u, s)
    if key not in _ready:
        with pg.transaction():
            pg.execute(f"CREATE SCHEMA IF NOT EXISTS {s}")
            pg.execute(SCHEMA_SQL)
            if pg.execute("SELECT count(*) AS n FROM channel").fetchone()["n"] == 0:
                with pg.cursor() as cur:
                    cur.executemany("INSERT INTO channel (name, sort_order) VALUES (%s, %s)",
                                    [(n, i) for i, n in enumerate(DEFAULT_CHANNELS)])
        _ready.add(key)
    return Conn(pg)


def active_channels(conn) -> list[str]:
    return [r["name"] for r in conn.execute(
        "SELECT name FROM channel WHERE active = 1 ORDER BY sort_order, name")]
