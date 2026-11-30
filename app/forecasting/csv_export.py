"""CSV exports: the full per-SKU forecast, the purchase order summary, and the
weekly replenishment projection."""
import csv
import io

from . import calc


def forecast_csv(conn, cycle: dict) -> str:
    grid = calc.compute_grid(conn, cycle)
    labels = grid["labels"]
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["SKU", "Description", "Brand", "Category", "PM", "Status"] + labels
               + ["Total Units", "Sales Value", "SOH", "Available",
                  "Requirement", "Order Units", "Order Value AUD (cost)", "Order CBM"])
    for r in grid["rows"]:
        w.writerow([r["sku"], r["description"], r["brand"], r.get("category", ""),
                    r["product_manager"], r["status"]] + r["months"]
                   + [r["total_units"], r["sales_value"], r["soh"], r["available"],
                      r["requirement"], r["order_units"], r["order_value_usd"],
                      r["order_cbm"]])
    t = grid["totals"]
    w.writerow(["TOTAL", "", "", "", "", ""] + t["months"]
               + [t["total_units"], t["sales_value"], "", "", "", "",
                  t["order_value_usd"], t["order_cbm"]])
    return out.getvalue()


def replenishment_csv(conn, cycle: dict, **params) -> str:
    """The weekly projection, four rows per SKU (open / demand / inbound / close)
    so the roll-forward reads down the page the way it does on screen."""
    p = calc.projection(conn, cycle, **params)
    labels = p["labels"]
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["SKU", "Description", "Brand", "Line"] + labels
               + ["Lead days", "Stockout week", "Order by week", "Status",
                  "Suggested qty", "Suggested value AUD (cost)"])
    for r in p["rows"]:
        tail = [r["lead_days"],
                _week_label(labels, r["stockout_week"]),
                _week_label(labels, r["order_by_week"]),
                r["order_status"] or "", r["suggested_qty"],
                r["suggested_value_usd"]]
        head = [r["sku"], r["description"], r["brand"]]
        w.writerow(head + ["Opening"] + r["opening"] + tail)
        w.writerow(["", "", "", "Demand"] + r["demand"])
        w.writerow(["", "", "", "Inbound"] + r["inbound"])
        w.writerow(["", "", "", "Closing"] + r["closing"])
    return out.getvalue()


def _week_label(labels, idx):
    """A week index as its label. Negative means the order date is already past."""
    if idx is None:
        return ""
    if idx < 0:
        return f"{abs(idx)} wk(s) overdue"
    return labels[idx] if idx < len(labels) else f"beyond week {len(labels)}"


def order_csv(conn, cycle: dict) -> str:
    s = calc.summaries(conn, cycle)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Supplier", "Order Units", "Order Value AUD (cost)", "CBM",
                "% of Container", "Avg Lead Days"])
    for r in s["order_summary"]:
        w.writerow([r["brand"], r["order_units"], r["order_value_usd"], r["cbm"],
                    round(r["container_pct"] * 100, 1), r["avg_lead_days"]])
    return out.getvalue()
