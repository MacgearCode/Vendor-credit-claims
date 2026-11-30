"""Forecast calculation engine — the single source of truth for computed numbers.

Given a cycle (its horizon + purchasing knobs) and the reference feeds, this
produces:

  * grid    — one rolled row per SKU: per-period demand (summed across channels),
              sales$ / purchase$, live stock position, the buy decision
              (requirement -> cartoned order -> CBM -> container fill), cover.
  * detail  — per-channel per-period demand for one SKU (the editable drill-in),
              plus that SKU's sell-through and 12-month actual history.
  * summary — sales$ by channel and by brand (per period), purchase$ by brand,
              and an order summary by supplier.
  * projection — a week-by-week replenishment roll-forward, independent of the
              cycle's grain: open -> demand -> inbound -> close, with the week
              you must place the order to avoid a stockout.

A period is a month or a week, per the cycle's `grain` (see db.py). The maths
below is ordinal — it works on lists indexed by period offset and never parses a
date — so the same functions serve both grains. Only the labels and the
lead-time-to-periods conversion (PERIOD_DAYS) care which grain is in play.

Key definitions (mirroring the MG Forecast workbook):
  available   = SOH - Committed - Backordered + On PO
  requirement = available - (demand over the next `lead_cover_months` periods)
                (negative => a shortfall you need to cover)
  order units = shortfall rounded UP to a full master carton
"""
import math
from collections import defaultdict
from datetime import date, timedelta

from . import db

_MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
        "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def month_labels(horizon_start: str, n: int) -> list[str]:
    """['2026-06', 13] -> ['Jun 2026', 'Jul 2026', ...]."""
    y, m = int(horizon_start[:4]), int(horizon_start[5:7])
    out = []
    for _ in range(n):
        out.append(f"{_MON[m - 1]} {y}")
        m += 1
        if m > 12:
            m, y = 1, y + 1
    return out


def sunday_series(start_iso: str, n: int) -> list[str]:
    """['2026-08-16', 4] -> ['2026-08-16', '2026-08-23', ...].

    The n consecutive week-ending dates from start_iso. House convention is that
    a week ends on a Sunday (sales period Mon-Sun); this doesn't enforce that —
    validation lives at the route/feed boundary where a bad date can be reported.
    """
    d = date.fromisoformat(start_iso)
    return [(d + timedelta(weeks=i)).isoformat() for i in range(n)]


def is_sunday(iso: str) -> bool:
    """True when a 'YYYY-MM-DD' date falls on a Sunday."""
    return date.fromisoformat(iso).weekday() == 6


def next_sunday(d: date | None = None) -> str:
    """The week-ending Sunday on or after d (today by default), as 'YYYY-MM-DD'."""
    d = d or date.today()
    return (d + timedelta(days=(6 - d.weekday()) % 7)).isoformat()


def week_labels(horizon_start: str, n: int) -> list[str]:
    """['2026-08-16', 2] -> ['w/e 16 Aug', 'w/e 23 Aug']."""
    return [f"w/e {_short_week(w)}" for w in sunday_series(horizon_start, n)]


def _short_week(iso: str) -> str:
    """'2026-08-16' -> '16 Aug'."""
    d = date.fromisoformat(iso)
    return f"{d.day} {_MON[d.month - 1]}"


def period_labels(cycle: dict, n: int) -> tuple[list[str], list[str]]:
    """(labels, short_labels) for a cycle's horizon, in its own grain.

      month -> ('Jun 2026', 'Jun')
      week  -> ('w/e 16 Aug', '16 Aug')

    Short labels exist so the front end never has to guess how to abbreviate a
    label by splitting on whitespace — that trick turns 'w/e 16 Aug' into 'w/e'.
    """
    if cycle.get("grain") == "week":
        weeks = sunday_series(cycle["horizon_start"], n)
        return [f"w/e {_short_week(w)}" for w in weeks], [_short_week(w) for w in weeks]
    full = month_labels(cycle["horizon_start"], n)
    return full, [l.split(" ")[0] for l in full]


# Average length of one period, for turning a supplier lead time in days into a
# number of forecast periods.
LEAD_DAYS_PER_MONTH = 30.44
PERIOD_DAYS = {"month": LEAD_DAYS_PER_MONTH, "week": 7.0}


def _brand_leads(conn):
    """{brand: lead_days} for brands the PM has set a lead time on."""
    return {r["brand"]: r["lead_days"]
            for r in conn.execute("SELECT brand, lead_days FROM brand_lead")}


def _cover_periods(brand, leads, default_cover, grain="month"):
    """Periods of demand a SKU must cover = its brand's lead time (days -> periods
    of the cycle's grain), or the cycle default when the brand has no lead set.

    A 45-day lead is ~1.5 months on a monthly cycle and ~6.4 weeks on a weekly one.
    """
    days = leads.get(brand)
    return days / PERIOD_DAYS[grain] if days else default_cover


def _lead_demand(months, cover):
    """Sum demand over a fractional number of leading months (e.g. 2.3 months =
    months[0] + months[1] + 0.3*months[2])."""
    whole = int(cover)
    frac = cover - whole
    total = sum(months[:min(whole, len(months))])
    if frac > 0 and whole < len(months):
        total += months[whole] * frac
    return total


# If the shortfall spills only this far (or less) into an extra carton beyond the
# full cartons it needs, drop that partial carton (round down) rather than buying
# a whole one. e.g. shortfall 241.6 with a 240 carton -> 240, not 480.
CARTON_ROUNDDOWN = 0.20


def _round_carton(shortfall: float, carton: float) -> float:
    """Round a positive shortfall to whole master cartons. A small overage beyond
    a full carton (<= CARTON_ROUNDDOWN of a carton) rounds down; otherwise up.
    A sub-carton shortfall still rounds up to one carton."""
    if shortfall <= 0:
        return 0.0
    if not carton or carton <= 0:
        return math.ceil(shortfall)
    ratio = shortfall / carton
    full = math.floor(ratio)
    frac = ratio - full
    if full == 0:
        cartons = 1                       # any real sub-carton need -> one carton
    elif frac <= CARTON_ROUNDDOWN:
        cartons = full                    # trim the small overage
    else:
        cartons = full + 1
    return cartons * carton


def _load_forecast(conn, cycle_id, n):
    """{(sku, customer): [units x n]} for a cycle (missing cells default to 0)."""
    fc = defaultdict(lambda: [0.0] * n)
    for r in conn.execute(
        "SELECT sku, customer, month_idx, units FROM forecast WHERE cycle_id = ?",
        (cycle_id,)):
        if 0 <= r["month_idx"] < n:
            fc[(r["sku"], r["customer"])][r["month_idx"]] = r["units"]
    return fc


def _products(conn):
    return {r["sku"]: dict(r) for r in conn.execute("SELECT * FROM product")}


def _stock(conn):
    return {r["sku"]: dict(r) for r in conn.execute("SELECT * FROM stock")}


RECENT_WEEKS = 13   # window for the sell-through run-rate / weeks-of-cover
HIST_WEEKS = 18     # weekly sales-out columns in a weekly cycle's drill-in (= the sell-through panel)


def _sellthru_summary(conn, recent=RECENT_WEEKS):
    """{(sku, customer): {soh, weekly, series[]}}.

    soh    = customer stock on hand in the most recent week
    weekly = mean weekly units over the latest `recent` weeks
    series = [(week_ending, units, soh)] newest-first
    """
    rows = defaultdict(list)
    for r in conn.execute(
        "SELECT sku, customer, week_ending, units, soh FROM sellthru"):
        rows[(r["sku"], r["customer"])].append((r["week_ending"], r["units"], r["soh"]))
    out = {}
    for key, lst in rows.items():
        lst.sort(reverse=True)                      # newest first
        recent_units = [u for (_, u, _) in lst[:recent]]
        avg = sum(recent_units) / len(recent_units) if recent_units else 0.0
        out[key] = {"soh": lst[0][2], "weekly": avg, "series": lst}
    return out


def _sellthru_by_sku(summary):
    """Roll a per-(sku,customer) summary up to {sku: {soh, weekly}}."""
    agg = defaultdict(lambda: {"soh": 0.0, "weekly": 0.0})
    for (sku, _cust), v in summary.items():
        agg[sku]["soh"] += v["soh"]
        agg[sku]["weekly"] += v["weekly"]
    return agg


def _prices(conn):
    """{(sku, customer): sell_price} channel-level overrides."""
    return {(r["sku"], r["customer"]): r["sell_price"]
            for r in conn.execute("SELECT sku, customer, sell_price FROM price")}


def _open_orders(conn):
    """{(sku, customer): open units} booked customer demand."""
    return {(r["sku"], r["customer"]): r["units"]
            for r in conn.execute("SELECT sku, customer, units FROM open_order")}


def _order_overrides(conn, cycle_id):
    """{sku: units} manual order-qty overrides for a cycle."""
    return {r["sku"]: r["units"] for r in conn.execute(
        "SELECT sku, units FROM order_override WHERE cycle_id = ?", (cycle_id,))}


def _new_skus(conn, cycle):
    """SKUs new to this cycle: in the catalogue now but absent from the snapshot
    of the cycle it was carried forward from. Empty when there's no prior cycle
    (or the prior has no snapshot to compare against)."""
    based = cycle.get("based_on_cycle_id")
    if not based:
        return set()
    prior = {r["sku"] for r in conn.execute(
        "SELECT sku FROM cycle_product WHERE cycle_id = ?", (based,))}
    if not prior:
        return set()
    current = {r["sku"] for r in conn.execute("SELECT sku FROM product")}
    return current - prior


def _price_of(prices, products, sku, customer):
    """Channel price if set, else the product's default sell price."""
    p = prices.get((sku, customer))
    if p:
        return p
    prod = products.get(sku)
    return prod["sell_price"] if prod else 0.0


def _recent_runrate(conn):
    """{sku: avg monthly units over the latest 3 actual months present}."""
    months = [r["month"] for r in conn.execute(
        "SELECT DISTINCT month FROM actuals ORDER BY month DESC LIMIT 3")]
    if not months:
        return {}
    q = ("SELECT sku, SUM(units) u FROM actuals WHERE month IN "
         f"({','.join('?' * len(months))}) GROUP BY sku")
    return {r["sku"]: (r["u"] or 0.0) / len(months)
            for r in conn.execute(q, months)}


def compute_grid(conn, cycle: dict) -> dict:
    """The main SKU-rolled grid + a totals row."""
    n = cycle["horizon_months"]
    grain = cycle.get("grain") or "month"
    default_cover = max(0.0, float(cycle["lead_cover_months"]))
    container = cycle["container_cbm"] or 28
    products = _products(conn)
    stock = _stock(conn)
    fc = _load_forecast(conn, cycle["id"], n)
    prices = _prices(conn)
    leads = _brand_leads(conn)
    st = _sellthru_by_sku(_sellthru_summary(conn))
    runrate = _recent_runrate(conn)
    overrides = _order_overrides(conn, cycle["id"])
    new_skus = _new_skus(conn, cycle)
    open_by_sku = defaultdict(float)
    for (sku, _c), u in _open_orders(conn).items():
        open_by_sku[sku] += u

    # roll forecast up to SKU level; value sales at each channel's own price
    sku_months = defaultdict(lambda: [0.0] * n)
    sku_sales = defaultdict(float)
    for (sku, cust), months in fc.items():
        price = _price_of(prices, products, sku, cust)
        for i, u in enumerate(months):
            sku_months[sku][i] += u
            sku_sales[sku] += u * price

    rows = []
    tot_months = [0.0] * n
    tot_sales = tot_purchase = tot_order_val = tot_cbm = tot_order_units = 0.0
    for sku, p in products.items():
        months = sku_months.get(sku, [0.0] * n)
        total_units = sum(months)
        s = stock.get(sku, {})
        soh = s.get("soh", 0.0)
        committed = s.get("committed", 0.0)
        backordered = s.get("backordered", 0.0)
        on_po = s.get("on_po", 0.0)
        available = soh - committed - backordered + on_po
        cover_m = _cover_periods(p["brand"], leads, default_cover, grain)
        lead_demand = _lead_demand(months, cover_m)
        requirement = available - lead_demand
        suggested_order = _round_carton(-requirement, p["carton_master"])
        ov = overrides.get(sku)
        order_units = ov if ov is not None else suggested_order
        order_val = order_units * p["buy_price_usd"]
        order_cbm = order_units * p["item_cubic"]
        sales_value = sku_sales.get(sku, 0.0)
        purchase_value = total_units * p["buy_price_usd"]
        stw = st.get(sku, {"soh": 0.0, "weekly": 0.0})
        cover_weeks = (stw["soh"] / stw["weekly"]) if stw["weekly"] else None

        for i in range(n):
            tot_months[i] += months[i]
        tot_sales += sales_value
        tot_purchase += purchase_value
        tot_order_val += order_val
        tot_cbm += order_cbm
        tot_order_units += order_units

        rows.append({
            "sku": sku,
            "description": p["description"],
            "brand": p["brand"],
            "category": p.get("category") or "",
            "product_manager": p["product_manager"],
            "status": p["status"],
            "is_new": sku in new_skus,
            "months": [round(x, 1) for x in months],
            "total_units": round(total_units, 1),
            "sales_value": round(sales_value, 2),
            "purchase_value": round(purchase_value, 2),
            "soh": round(soh, 1),
            "committed": round(committed, 1),
            "backordered": round(backordered, 1),
            "on_po": round(on_po, 1),
            "available": round(available, 1),
            "open_orders": round(open_by_sku.get(sku, 0.0), 1),
            "requirement": round(requirement, 1),
            "cover_months": round(cover_m, 2),
            "lead_days": round(leads.get(p["brand"], 0), 0),
            "suggested_order": round(suggested_order, 1),
            "order_overridden": ov is not None,
            "order_units": round(order_units, 1),
            "order_value_usd": round(order_val, 2),
            "order_cbm": round(order_cbm, 4),
            "cover_weeks": round(cover_weeks, 1) if cover_weeks is not None else None,
            "runrate_monthly": round(runrate.get(sku, 0.0), 1),
            "sell_price": p["sell_price"],
            "buy_price_usd": p["buy_price_usd"],
            "carton_master": p["carton_master"],
            "item_cubic": p["item_cubic"],
        })

    rows.sort(key=lambda r: (r["brand"], r["description"], r["sku"]))
    totals = {
        "months": [round(x, 1) for x in tot_months],
        "total_units": round(sum(tot_months), 1),
        "sales_value": round(tot_sales, 2),
        "purchase_value": round(tot_purchase, 2),
        "order_units": round(tot_order_units, 1),
        "order_value_usd": round(tot_order_val, 2),
        "order_cbm": round(tot_cbm, 3),
        "container_equiv": round(tot_cbm / container, 2),
    }
    labels, short_labels = period_labels(cycle, n)
    return {
        "labels": labels,
        "short_labels": short_labels,
        "grain": grain,
        "lead_cover_months": default_cover,
        "rows": rows,
        "totals": totals,
        "sku_count": len(rows),
    }


def sku_detail(conn, cycle: dict, sku: str) -> dict:
    """Per-channel editable forecast for one SKU + its history panels."""
    n = cycle["horizon_months"]
    channels = db.active_channels(conn)
    # this SKU's rows only — the whole-cycle loaders cost a full scan per click
    fc = defaultdict(lambda: [0.0] * n)
    for r in conn.execute(
        "SELECT customer, month_idx, units FROM forecast WHERE cycle_id = ? AND sku = ?",
        (cycle["id"], sku)):
        if 0 <= r["month_idx"] < n:
            fc[(sku, r["customer"])][r["month_idx"]] = r["units"]
    products = {r["sku"]: dict(r) for r in conn.execute(
        "SELECT * FROM product WHERE sku = ?", (sku,))}
    prices = {(sku, r["customer"]): r["sell_price"] for r in conn.execute(
        "SELECT customer, sell_price FROM price WHERE sku = ?", (sku,))}
    open_ord = {r["customer"]: r["units"] for r in conn.execute(
        "SELECT customer, units FROM open_order WHERE sku = ?", (sku,))}

    # sell-through weekly series (this SKU only), newest-first, trimmed for display
    weeks = defaultdict(list)
    for r in conn.execute(
        "SELECT customer, week_ending, units, soh FROM sellthru WHERE sku = ? "
        "ORDER BY week_ending DESC", (sku,)):
        weeks[r["customer"]].append((r["week_ending"], r["units"], r["soh"]))
    week_labels = sorted({wk for lst in weeks.values() for (wk, _u, _s) in lst},
                         reverse=True)[:18]

    # sales-out actuals (this SKU only): monthly, or weekly on a weekly cycle
    hist = defaultdict(dict)
    hist_grain = "week" if (cycle.get("grain") or "month") == "week" else "month"
    if hist_grain == "week":
        # the last HIST_WEEKS week-endings up to the newest synced week, newest first
        # (like the sell-through panel); weeks with no sales show as zero, not missing
        last = conn.execute("SELECT max(week_ending) AS w FROM actuals_week").fetchone()["w"]
        hist_months = []
        if last:
            end = date.fromisoformat(last)
            hist_months = [(end - timedelta(weeks=k)).isoformat() for k in range(HIST_WEEKS)]
            for r in conn.execute(
                "SELECT customer, week_ending, units FROM actuals_week WHERE sku = ? "
                "AND week_ending >= ?", (sku, hist_months[-1])):
                hist[r["customer"]][r["week_ending"]] = r["units"]
    else:
        hist_months = []
        for r in conn.execute(
            "SELECT customer, month, units FROM actuals WHERE sku = ? ORDER BY month", (sku,)):
            hist[r["customer"]][r["month"]] = r["units"]
            if r["month"] not in hist_months:
                hist_months.append(r["month"])
        hist_months = sorted(set(hist_months))[-12:]

    channel_rows = []
    for c in channels:
        months = fc.get((sku, c), [0.0] * n)
        wk = weeks.get(c, [])
        recent = wk[:RECENT_WEEKS]
        weekly = sum(u for (_w, u, _s) in recent) / len(recent) if recent else 0.0
        csoh = wk[0][2] if wk else 0.0
        wmap = {w: u for (w, u, _s) in wk}
        channel_rows.append({
            "customer": c,
            "months": [round(x, 1) for x in months],
            "total": round(sum(months), 1),
            "sell_price": _price_of(prices, products, sku, c),
            "open_orders": round(open_ord.get(c, 0.0), 1),
            "customer_soh": round(csoh, 1),
            "avg_weekly": round(weekly, 2),
            "cover_weeks": round(csoh / weekly, 1) if weekly else None,
            "history": [round(hist[c].get(m, 0.0), 1) for m in hist_months],
            "sellthru": [round(wmap.get(w, 0.0), 1) for w in week_labels],
            "has_data": bool(wk) or any(hist[c].get(m) for m in hist_months),
        })

    p = conn.execute("SELECT * FROM product WHERE sku = ?", (sku,)).fetchone()
    labels, short_labels = period_labels(cycle, n)
    return {
        "sku": sku,
        "product": dict(p) if p else {"sku": sku, "description": "", "brand": ""},
        "labels": labels,
        "short_labels": short_labels,
        "history_labels": (hist_months if hist_grain == "month"
                           else [w[5:] for w in hist_months]),   # weeks as 'MM-DD'
        "history_grain": hist_grain,
        "week_labels": [w[5:] for w in week_labels],   # 'MM-DD' for compact display
        "channels": channel_rows,
    }


def compute_by_customer(conn, cycle: dict) -> dict:
    """Transpose of the SKU grid: customers on top, SKUs nested underneath.

    A pure demand/sales view (units + sales$ at each channel's price) — stock and
    the buy decision are company-wide SKU facts and live only in the SKU view.
    """
    n = cycle["horizon_months"]
    channels = db.active_channels(conn)
    products = _products(conn)
    prices = _prices(conn)
    fc = _load_forecast(conn, cycle["id"], n)
    new_skus = _new_skus(conn, cycle)
    open_ord = _open_orders(conn)

    grouped = defaultdict(dict)                      # customer -> {sku: months}
    for (sku, cust), months in fc.items():
        grouped[cust][sku] = months

    customers = []
    tot_months = [0.0] * n
    tot_units = tot_sales = 0.0
    for cust in channels:
        cust_months = [0.0] * n
        cust_units = cust_sales = cust_open = 0.0
        sku_rows = []
        for sku, months in grouped.get(cust, {}).items():
            p = products.get(sku)
            if not p:
                continue
            price = _price_of(prices, products, sku, cust)
            u = sum(months)
            sv = u * price
            oo = open_ord.get((sku, cust), 0.0)
            for i in range(n):
                cust_months[i] += months[i]
            cust_units += u
            cust_sales += sv
            cust_open += oo
            sku_rows.append({
                "sku": sku, "description": p["description"], "brand": p["brand"],
                "category": p.get("category") or "",
                "product_manager": p["product_manager"], "status": p["status"],
                "is_new": sku in new_skus, "sell_price": price,
                "open_orders": round(oo, 1),
                "months": [round(x, 1) for x in months],
                "total_units": round(u, 1), "sales_value": round(sv, 2),
            })
        sku_rows.sort(key=lambda r: (r["brand"], r["description"], r["sku"]))
        for i in range(n):
            tot_months[i] += cust_months[i]
        tot_units += cust_units
        tot_sales += cust_sales
        customers.append({
            "customer": cust,
            "months": [round(x, 1) for x in cust_months],
            "total_units": round(cust_units, 1),
            "sales_value": round(cust_sales, 2),
            "open_orders": round(cust_open, 1),
            "sku_count": len(sku_rows),
            "skus": sku_rows,
        })

    labels, short_labels = period_labels(cycle, n)
    return {
        "labels": labels,
        "short_labels": short_labels,
        "grain": cycle.get("grain") or "month",
        "customers": customers,
        "totals": {
            "months": [round(x, 1) for x in tot_months],
            "total_units": round(tot_units, 1),
            "sales_value": round(tot_sales, 2),
        },
    }


def summaries(conn, cycle: dict) -> dict:
    """Roll-ups for the summary tab: sales$ by channel & brand, purchase$ by
    brand, and an order summary by supplier."""
    n = cycle["horizon_months"]
    grain = cycle.get("grain") or "month"
    container = cycle["container_cbm"] or 28
    default_cover = max(0.0, float(cycle["lead_cover_months"]))
    products = _products(conn)
    stock = _stock(conn)
    fc = _load_forecast(conn, cycle["id"], n)
    prices = _prices(conn)
    leads = _brand_leads(conn)
    overrides = _order_overrides(conn, cycle["id"])

    chan_month = defaultdict(lambda: [0.0] * n)     # sales$ by channel x month
    brand_month = defaultdict(lambda: [0.0] * n)    # sales$ by brand x month
    brand_purch = defaultdict(lambda: [0.0] * n)    # purchase$ (USD) by brand x month
    for (sku, cust), months in fc.items():
        p = products.get(sku)
        if not p:
            continue
        price = _price_of(prices, products, sku, cust)
        for i, u in enumerate(months):
            chan_month[cust][i] += u * price
            brand_month[p["brand"]][i] += u * price
            brand_purch[p["brand"]][i] += u * p["buy_price_usd"]

    # order summary by supplier (brand)
    sku_months = defaultdict(lambda: [0.0] * n)
    for (sku, _c), months in fc.items():
        for i, u in enumerate(months):
            sku_months[sku][i] += u
    supplier = defaultdict(lambda: {"order_units": 0.0, "order_val": 0.0, "cbm": 0.0})
    for sku, p in products.items():
        months = sku_months.get(sku, [0.0] * n)
        s = stock.get(sku, {})
        available = (s.get("soh", 0.0) - s.get("committed", 0.0)
                     - s.get("backordered", 0.0) + s.get("on_po", 0.0))
        cover_m = _cover_periods(p["brand"], leads, default_cover, grain)
        suggested = _round_carton(-(available - _lead_demand(months, cover_m)),
                                  p["carton_master"])
        ov = overrides.get(sku)
        order_units = ov if ov is not None else suggested
        agg = supplier[p["brand"]]
        agg["order_units"] += order_units
        agg["order_val"] += order_units * p["buy_price_usd"]
        agg["cbm"] += order_units * p["item_cubic"]

    def table(d):
        return sorted(
            ([{"name": k, "months": [round(x, 2) for x in v],
               "total": round(sum(v), 2)} for k, v in d.items()]),
            key=lambda r: -r["total"])

    order_rows = sorted(
        [{"brand": b,
          "order_units": round(v["order_units"], 0),
          "order_value_usd": round(v["order_val"], 2),
          "cbm": round(v["cbm"], 3),
          "container_pct": round(v["cbm"] / container, 3),
          "avg_lead_days": round(leads[b], 0) if leads.get(b) else None}
         for b, v in supplier.items() if v["order_units"] > 0],
        key=lambda r: -r["order_value_usd"])

    labels, short_labels = period_labels(cycle, n)
    return {
        "labels": labels,
        "short_labels": short_labels,
        "grain": grain,
        "by_channel": table(chan_month),
        "by_brand": table(brand_month),
        "purchase_by_brand": table(brand_purch),
        "order_summary": order_rows,
        "container_cbm": container,
    }


# ---------------------------------------------------------------------------
# Weekly replenishment projection
# ---------------------------------------------------------------------------

COVER_LOOKAHEAD = 4      # weeks of forward demand used to express closing stock as cover
DEMAND_SOURCES = ("runrate", "forecast")


def _inbound(conn):
    """{sku: [(eta, units, reference)]} expected receipts, oldest ETA first."""
    inb = defaultdict(list)
    for r in conn.execute(
        "SELECT sku, eta, units, reference FROM inbound ORDER BY eta"):
        inb[r["sku"]].append((r["eta"], r["units"], r["reference"]))
    return inb


def _month_series(horizon_start: str, n: int) -> list[str]:
    """['2026-06', 3] -> ['2026-06', '2026-07', '2026-08']."""
    y, m = int(horizon_start[:4]), int(horizon_start[5:7])
    out = []
    for _ in range(n):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            m, y = 1, y + 1
    return out


def _week_index(weeks: list[str], eta: str) -> int:
    """Index of the week whose Mon-Sun span contains `eta`, i.e. the first
    week-ending date on or after it. Returns len(weeks) when it falls past the
    horizon; anything before the horizon lands in week 0."""
    for i, w in enumerate(weeks):
        if eta <= w:
            return i
    return len(weeks)


def _projected_demand(conn, cycle, weeks, source, st_by_sku):
    """{sku: [units per week]} over the projection horizon.

    'runrate'  — the 13-week mean weekly sell-through per SKU (summed over
                 channels), held flat across the horizon. What's actually
                 walking out of stores, which is the signal for a brand being
                 monitored weekly.
    'forecast' — the cycle's own entered forecast. A weekly cycle maps 1:1 by
                 week-ending date; a monthly cycle spreads each month's total
                 evenly over the projection weeks that fall inside that month.
    """
    n = len(weeks)
    out = defaultdict(lambda: [0.0] * n)

    if source == "runrate":
        for sku, v in st_by_sku.items():
            if v["weekly"]:
                out[sku] = [v["weekly"]] * n
        return out

    # 'forecast' — roll the cycle's per-channel forecast up to SKU x period
    periods = cycle["horizon_months"]
    fc = _load_forecast(conn, cycle["id"], periods)
    sku_periods = defaultdict(lambda: [0.0] * periods)
    for (sku, _cust), vals in fc.items():
        for i, u in enumerate(vals):
            sku_periods[sku][i] += u

    if (cycle.get("grain") or "month") == "week":
        # align by actual week-ending date; weeks outside the cycle are simply 0
        cycle_weeks = {w: i for i, w in enumerate(sunday_series(cycle["horizon_start"], periods))}
        for sku, vals in sku_periods.items():
            row = [0.0] * n
            for wi, w in enumerate(weeks):
                ci = cycle_weeks.get(w)
                if ci is not None:
                    row[wi] = vals[ci]
            out[sku] = row
        return out

    # monthly cycle: spread each month over the projection weeks inside it
    cycle_months = {m: i for i, m in enumerate(_month_series(cycle["horizon_start"], periods))}
    weeks_per_month = defaultdict(int)
    for w in weeks:
        weeks_per_month[w[:7]] += 1
    for sku, vals in sku_periods.items():
        row = [0.0] * n
        for wi, w in enumerate(weeks):
            ci = cycle_months.get(w[:7])
            if ci is not None:
                row[wi] = vals[ci] / weeks_per_month[w[:7]]
        out[sku] = row
    return out


UNCATEGORISED = "Uncategorised"     # how the page names products with no NetSuite category


def projection(conn, cycle: dict, weeks: int = 26, demand: str = "runrate",
               start: str | None = None, brand: str | None = None,
               category: str | None = None) -> dict:
    """Week-by-week stock roll-forward and the resulting order-by week.

        opening[0] = SOH - Committed - Backordered      (note: NOT + On PO)
        closing[w] = opening[w] - demand[w] + inbound[w]
        opening[w+1] = closing[w]

    Inbound stock, and why on_po is left out of the opening position:

      * If the `inbound` feed has rows for a SKU, they are landed in the week of
        their ETA and `stock.on_po` is IGNORED for that SKU — the feed is the
        precise version of the same fact, and adding both would double-count.
      * If the feed has no rows for that SKU, its whole `on_po` lands in week 0,
        which reproduces the monthly grid's `available` figure exactly.

    The buy decision here is deliberately separate from compute_grid's: that one
    answers "does the horizon's demand exceed stock?", this one answers "which
    week must I place an order so it arrives before I run out?".
    """
    if demand not in DEMAND_SOURCES:
        demand = "runrate"
    n = max(1, int(weeks))
    grain = cycle.get("grain") or "month"
    week_dates = sunday_series(start or next_sunday(), n)

    products = _products(conn)
    stock = _stock(conn)
    leads = _brand_leads(conn)
    inb = _inbound(conn)
    st_by_sku = _sellthru_by_sku(_sellthru_summary(conn))
    dem = _projected_demand(conn, cycle, week_dates, demand, st_by_sku)

    # The cycle's default buy-cover is expressed in its own grain; the projection
    # always works in weeks, so convert once.
    default_cover_weeks = max(0.0, float(cycle["lead_cover_months"])) * (PERIOD_DAYS[grain] / 7.0)

    rows = []
    late_inbound = 0.0
    for sku, p in products.items():
        if brand and p["brand"] != brand:
            continue
        if category and (p.get("category") or UNCATEGORISED) != category:
            continue
        s = stock.get(sku, {})
        opening0 = s.get("soh", 0.0) - s.get("committed", 0.0) - s.get("backordered", 0.0)
        demand_row = dem.get(sku, [0.0] * n)

        # land inbound by ETA week, else fall back to on_po arriving immediately
        inbound_row = [0.0] * n
        lines = []
        if inb.get(sku):
            for (eta, units, ref) in inb[sku]:
                i = _week_index(week_dates, eta)
                if i >= n:
                    late_inbound += units
                    continue
                inbound_row[i] += units
                lines.append({"week": i, "eta": eta, "units": round(units, 1),
                              "reference": ref})
        elif s.get("on_po"):
            inbound_row[0] += s["on_po"]
            lines.append({"week": 0, "eta": None, "units": round(s["on_po"], 1),
                          "reference": "on PO (no ETA)"})

        total_demand = sum(demand_row)
        total_inbound = sum(inbound_row)
        if not total_demand and not total_inbound and not opening0:
            continue                      # nothing to say about this SKU

        opening, closing = [], []
        pos = opening0
        for w in range(n):
            opening.append(pos)
            pos = pos - demand_row[w] + inbound_row[w]
            closing.append(pos)

        # closing stock expressed as weeks of forward cover
        avg_rate = (total_demand / n) if total_demand else 0.0
        cover = []
        for w in range(n):
            fwd = demand_row[w + 1:w + 1 + COVER_LOOKAHEAD]
            rate = (sum(fwd) / len(fwd)) if fwd else avg_rate
            cover.append(round(closing[w] / rate, 1) if rate > 0 else None)

        stockout_w = next((w for w in range(n) if closing[w] < 0), None)
        lead_days = leads.get(p["brand"], 0) or 0
        lead_weeks = (lead_days / 7.0) if lead_days else default_cover_weeks

        order_by_w = order_status = None
        suggested = 0.0
        if stockout_w is not None:
            order_by_w = stockout_w - math.ceil(lead_weeks)
            order_status = ("late" if order_by_w < 0 else
                            "now" if order_by_w == 0 else "scheduled")
            # buy enough to carry the lead time plus the cycle's cover window
            window = math.ceil(lead_weeks) + math.ceil(default_cover_weeks)
            need = (sum(demand_row[stockout_w:stockout_w + window])
                    - max(opening[stockout_w], 0.0))
            suggested = _round_carton(need, p["carton_master"])

        rows.append({
            "sku": sku,
            "description": p["description"],
            "brand": p["brand"],
            "category": p.get("category") or "",
            "product_manager": p["product_manager"],
            "status": p["status"],
            "opening": [round(x, 1) for x in opening],
            "demand": [round(x, 1) for x in demand_row],
            "inbound": [round(x, 1) for x in inbound_row],
            "closing": [round(x, 1) for x in closing],
            "cover_weeks": cover,
            "inbound_lines": lines,
            "weekly_rate": round(avg_rate, 1),
            "opening_stock": round(opening0, 1),
            "total_demand": round(total_demand, 1),
            "total_inbound": round(total_inbound, 1),
            "stockout_week": stockout_w,
            "order_by_week": order_by_w,
            "order_status": order_status,
            "lead_days": round(lead_days, 0),
            "lead_weeks": round(lead_weeks, 1),
            "suggested_qty": round(suggested, 1),
            "suggested_value_usd": round(suggested * p["buy_price_usd"], 2),
            "suggested_cbm": round(suggested * p["item_cubic"], 4),
            "carton_master": p["carton_master"],
        })

    # most urgent first: earliest stockout, then the usual brand/description order
    rows.sort(key=lambda r: (r["stockout_week"] if r["stockout_week"] is not None else 10**6,
                             r["brand"], r["description"], r["sku"]))

    needs_order = [r for r in rows if r["suggested_qty"] > 0]
    container = cycle["container_cbm"] or 28
    tot_cbm = sum(r["suggested_cbm"] for r in needs_order)
    return {
        "labels": [f"w/e {_short_week(w)}" for w in week_dates],
        "short_labels": [_short_week(w) for w in week_dates],
        "week_dates": week_dates,
        "weeks": n,
        "start": week_dates[0],
        "demand_source": demand,
        "late_inbound": round(late_inbound, 1),
        "rows": rows,
        "totals": {
            "sku_count": len(rows),
            "needs_order": len(needs_order),
            "order_now": sum(1 for r in rows if r["order_status"] in ("now", "late")),
            "suggested_units": round(sum(r["suggested_qty"] for r in needs_order), 1),
            "suggested_value_usd": round(sum(r["suggested_value_usd"] for r in needs_order), 2),
            "suggested_cbm": round(tot_cbm, 3),
            "container_equiv": round(tot_cbm / container, 2),
        },
    }
