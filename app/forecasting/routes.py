"""Forecasting tool — the JSON API behind /forecasting (moved in from the standalone
`Forecasting/` app on :8020, 2026-11-30). Area key `forecasting`; the middleware
guards the whole /forecasting prefix.

The handlers are the standalone app's routes with the API moved under
/forecasting/api and storage moved to the `forecasting` Postgres schema (db.py).
There are no uploads: every feed syncs from the reporting warehouse (sync.py) and
/feeds only reports their status.
"""
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from . import calc, csv_export, db, feeds, sync

router = APIRouter(prefix="/forecasting/api")


# ---------- models ----------

class CycleIn(BaseModel):
    name: str
    region: str = "Australia"
    grain: str = "month"                  # 'month' | 'week'
    horizon_start: str                    # 'YYYY-MM' (month) or 'YYYY-MM-DD' (week)
    horizon_months: int = 13              # periods, in the cycle's grain
    based_on_cycle_id: int | None = None  # carry-forward source
    container_cbm: float = 28.0
    lead_cover_months: int = 3            # periods, in the cycle's grain


class CycleUpdate(BaseModel):
    name: str | None = None
    horizon_start: str | None = None
    horizon_months: int | None = None
    container_cbm: float | None = None
    lead_cover_months: int | None = None
    # grain is intentionally absent: it defines what a saved cell's month_idx
    # means, so changing it would silently reinterpret the whole forecast.


class ForecastCell(BaseModel):
    sku: str
    customer: str
    month_idx: int                        # 0-based period offset, in the cycle's grain
    units: float


class ForecastSave(BaseModel):
    cells: list[ForecastCell]


class OrderOverride(BaseModel):
    sku: str
    units: float | None = None   # None clears the override (revert to calculated)


class OrderSave(BaseModel):
    overrides: list[OrderOverride]


class BrandLead(BaseModel):
    brand: str
    lead_days: float


class BrandLeadsSave(BaseModel):
    leads: list[BrandLead]


# ---------- helpers ----------

def _db():
    try:
        return db.connect()
    except db.NotConfigured:
        raise HTTPException(503, "The Forecasting database isn't configured "
                                 "(FORECAST_DB_URL or TARGETS_DB_URL).")


def _who(request: Request) -> str:
    user = getattr(request.state, "user", None)
    return user.email if user is not None else "local"


def _cycle(conn, cid):
    row = conn.execute("SELECT * FROM cycle WHERE id = ?", (cid,)).fetchone()
    if not row:
        raise HTTPException(404, "Cycle not found")
    return dict(row)


def _check_start(grain: str, horizon_start: str) -> None:
    """A cycle's horizon start has to match its grain, and a weekly one has to
    begin on a Sunday — a sales week ends Sunday, so a Monday start would misalign
    every weekly column against the sell-through data. Reported, not coerced."""
    if grain == "week":
        try:
            ok = calc.is_sunday(horizon_start)
        except ValueError:
            raise HTTPException(400, "Weekly cycles need a horizon start date as YYYY-MM-DD.")
        if not ok:
            raise HTTPException(400, f"{horizon_start} is not a Sunday. Weekly "
                                     "cycles start on a week-ending Sunday.")
    else:
        parts = horizon_start.split("-")
        if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
            raise HTTPException(400, "Monthly cycles need a horizon start as YYYY-MM.")


def _check_grain(grain: str) -> str:
    if grain not in ("month", "week"):
        raise HTTPException(400, "Grain must be 'month' or 'week'.")
    return grain


def _csv(content: str, fname: str) -> PlainTextResponse:
    return PlainTextResponse(content, media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{fname}"'})


# ---------- cycles ----------

@router.get("/cycles")
def list_cycles():
    with _db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, name, region, grain, horizon_start, horizon_months, "
            "container_cbm, lead_cover_months, created_by, updated_at "
            "FROM cycle ORDER BY updated_at DESC, id DESC")]


@router.post("/cycles")
def create_cycle(body: CycleIn, request: Request):
    grain = _check_grain(body.grain)
    _check_start(grain, body.horizon_start)
    with _db() as conn:
        # Carry-forward copies cells by period index, so the source has to count
        # periods the same way. Copying 13 monthly cells into a weekly cycle
        # would reinterpret a year of demand as a quarter of it.
        if body.based_on_cycle_id:
            src = _cycle(conn, body.based_on_cycle_id)
            if (src.get("grain") or "month") != grain:
                raise HTTPException(
                    400, f"Cannot carry forward from a {src.get('grain') or 'month'}ly "
                         f"cycle into a {grain}ly one — a period index means a "
                         f"different span of time in each.")
        cid = conn.execute(
            "INSERT INTO cycle (name, region, grain, horizon_start, horizon_months, "
            "based_on_cycle_id, container_cbm, lead_cover_months, created_by) "
            "VALUES (?,?,?,?,?,?,?,?,?) RETURNING id",
            (body.name, body.region, grain, body.horizon_start, body.horizon_months,
             body.based_on_cycle_id, body.container_cbm, body.lead_cover_months,
             _who(request))).fetchone()["id"]
        # carry-forward: copy the source cycle's forecast (clamped to this horizon)
        if body.based_on_cycle_id:
            conn.execute(
                "INSERT INTO forecast (cycle_id, sku, customer, month_idx, units) "
                "SELECT ?, sku, customer, month_idx, units FROM forecast "
                "WHERE cycle_id = ? AND month_idx < ?",
                (cid, body.based_on_cycle_id, body.horizon_months))
        # snapshot the current catalogue for new-product detection next cycle
        conn.execute("INSERT INTO cycle_product (cycle_id, sku) SELECT ?, sku FROM product",
                     (cid,))
        conn.commit()
        return _cycle(conn, cid)


@router.get("/cycles/{cid}")
def get_cycle(cid: int):
    with _db() as conn:
        return _cycle(conn, cid)


@router.put("/cycles/{cid}")
def update_cycle(cid: int, body: CycleUpdate):
    with _db() as conn:
        cur = _cycle(conn, cid)
        if body.horizon_start is not None:
            _check_start(cur.get("grain") or "month", body.horizon_start)
        fields, params = [], []
        for col in ("name", "horizon_start", "horizon_months", "container_cbm",
                    "lead_cover_months"):
            val = getattr(body, col)
            if val is not None:
                fields.append(f"{col} = ?")
                params.append(val)
        if fields:
            params.append(cid)
            conn.execute(f"UPDATE cycle SET {', '.join(fields)}, "
                         f"updated_at = datetime('now') WHERE id = ?", params)
            conn.commit()
        return _cycle(conn, cid)


@router.delete("/cycles/{cid}")
def delete_cycle(cid: int):
    with _db() as conn:
        conn.execute("DELETE FROM cycle WHERE id = ?", (cid,))
        conn.commit()
        return {"deleted": cid}


# ---------- grid / detail / summary ----------

@router.get("/cycles/{cid}/grid")
def get_grid(cid: int):
    with _db() as conn:
        return calc.compute_grid(conn, _cycle(conn, cid))


@router.get("/cycles/{cid}/sku/{sku}")
def get_sku(cid: int, sku: str):
    with _db() as conn:
        return calc.sku_detail(conn, _cycle(conn, cid), sku)


@router.get("/cycles/{cid}/by-customer")
def get_by_customer(cid: int):
    with _db() as conn:
        return calc.compute_by_customer(conn, _cycle(conn, cid))


@router.get("/cycles/{cid}/summary")
def get_summary(cid: int):
    with _db() as conn:
        return calc.summaries(conn, _cycle(conn, cid))


@router.get("/cycles/{cid}/projection")
def get_projection(cid: int, weeks: int = 26, demand: str = "runrate",
                   start: str | None = None, brand: str | None = None,
                   category: str | None = None):
    """Weekly replenishment roll-forward. Works on any cycle regardless of grain
    — it always projects in weeks, because that's the ordering rhythm."""
    if start:
        try:
            if not calc.is_sunday(start):
                raise HTTPException(400, f"{start} is not a Sunday. The projection "
                                         "starts on a week-ending Sunday.")
        except ValueError:
            raise HTTPException(400, "Start must be a date as YYYY-MM-DD.")
    with _db() as conn:
        return calc.projection(conn, _cycle(conn, cid), weeks=min(max(weeks, 1), 104),
                               demand=demand, start=start, brand=brand, category=category)


@router.post("/cycles/{cid}/forecast")
def save_forecast(cid: int, body: ForecastSave):
    with _db() as conn:
        _cycle(conn, cid)
        for c in body.cells:
            if c.units:
                conn.execute(
                    "INSERT INTO forecast (cycle_id, sku, customer, month_idx, units) "
                    "VALUES (?,?,?,?,?) ON CONFLICT (cycle_id, sku, customer, month_idx) "
                    "DO UPDATE SET units = EXCLUDED.units",
                    (cid, c.sku, c.customer, c.month_idx, c.units))
            else:  # zero means clear the cell (keeps the table sparse)
                conn.execute(
                    "DELETE FROM forecast WHERE cycle_id=? AND sku=? AND customer=? "
                    "AND month_idx=?", (cid, c.sku, c.customer, c.month_idx))
        conn.execute("UPDATE cycle SET updated_at = datetime('now') WHERE id = ?", (cid,))
        conn.commit()
        return {"saved": len(body.cells)}


@router.post("/cycles/{cid}/orders")
def save_orders(cid: int, body: OrderSave):
    with _db() as conn:
        _cycle(conn, cid)
        for o in body.overrides:
            if o.units is None:
                conn.execute("DELETE FROM order_override WHERE cycle_id=? AND sku=?",
                             (cid, o.sku))
            else:
                conn.execute(
                    "INSERT INTO order_override (cycle_id, sku, units) VALUES (?,?,?) "
                    "ON CONFLICT (cycle_id, sku) DO UPDATE SET units = EXCLUDED.units",
                    (cid, o.sku, o.units))
        conn.execute("UPDATE cycle SET updated_at = datetime('now') WHERE id = ?", (cid,))
        conn.commit()
        return {"saved": len(body.overrides)}


@router.get("/cycles/{cid}/export/forecast.csv")
def export_forecast(cid: int):
    with _db() as conn:
        cyc = _cycle(conn, cid)
        return _csv(csv_export.forecast_csv(conn, cyc),
                    f"{cyc['name']}_forecast.csv".replace(" ", "_"))


@router.get("/cycles/{cid}/export/replenishment.csv")
def export_replenishment(cid: int, weeks: int = 26, demand: str = "runrate",
                         start: str | None = None, brand: str | None = None,
                         category: str | None = None):
    with _db() as conn:
        cyc = _cycle(conn, cid)
        content = csv_export.replenishment_csv(
            conn, cyc, weeks=min(max(weeks, 1), 104), demand=demand,
            start=start, brand=brand, category=category)
        return _csv(content, f"{cyc['name']}_replenishment.csv".replace(" ", "_"))


@router.get("/cycles/{cid}/export/orders.csv")
def export_orders(cid: int):
    with _db() as conn:
        cyc = _cycle(conn, cid)
        return _csv(csv_export.order_csv(conn, cyc),
                    f"{cyc['name']}_orders.csv".replace(" ", "_"))


# ---------- brand lead times ----------

@router.get("/brand-leads")
def get_brand_leads():
    """Every brand in the catalogue with its current lead time (0 = unset)."""
    with _db() as conn:
        leads = {r["brand"]: r["lead_days"]
                 for r in conn.execute("SELECT brand, lead_days FROM brand_lead")}
        brands = [r["brand"] for r in conn.execute(
            "SELECT DISTINCT brand FROM product WHERE brand <> '' ORDER BY brand")]
        return [{"brand": b, "lead_days": leads.get(b, 0)} for b in brands]


@router.put("/brand-leads")
def save_brand_leads(body: BrandLeadsSave):
    with _db() as conn:
        conn.execute("DELETE FROM brand_lead")
        conn.executemany(
            db.upsert_sql("brand_lead", ["brand", "lead_days"]),
            [(l.brand, l.lead_days) for l in body.leads if l.lead_days])
        conn.commit()
        return {"saved": sum(1 for l in body.leads if l.lead_days)}


# ---------- data (read-only: everything syncs from the warehouse) ----------

@router.get("/feeds")
def feed_status():
    with _db() as conn:
        return {"feeds": feeds.status(conn), "channels": db.active_channels(conn),
                "synced": sorted(sync.SYNCED) if sync.STATUS["configured"] else [],
                "sellthru_sync": sync.STATUS}
