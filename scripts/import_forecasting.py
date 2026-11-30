"""One-off: carry the standalone Forecasting app's settings into the site's `forecasting`
schema (2026-11-30). User's choice: start fresh — no cycles or forecasts come across,
only what PMs set up by hand:

  brand_lead   supplier lead time per brand (days)
  channel      the channel list and its order

Everything else syncs from the warehouse (app/forecasting/sync.py); this runs one sync
first so the schema is populated straight away. Reads ../Forecasting/forecasting.db
read-only. Writes through FORECAST_DB_URL / TARGETS_DB_URL (a real environment
variable beats the .env file). Safe to re-run: it upserts.

    .\\.venv\\Scripts\\python.exe scripts\\import_forecasting.py
"""
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
    if "=" in line and not line.lstrip().startswith("#"):
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"'))

from app.forecasting import db, sync  # noqa: E402

SRC = ROOT.parent / "Forecasting" / "forecasting.db"


def main() -> None:
    src = sqlite3.connect(f"file:{SRC}?mode=ro", uri=True)
    leads = src.execute("SELECT brand, lead_days FROM brand_lead").fetchall()
    chans = src.execute("SELECT name, sort_order, active FROM channel").fetchall()
    src.close()

    with db.connect() as c:
        c.executemany(db.upsert_sql("brand_lead", ["brand", "lead_days"]), leads)
        c.executemany("INSERT INTO channel (name, sort_order, active) VALUES (?,?,?) ON CONFLICT (name) "
                      "DO UPDATE SET sort_order = EXCLUDED.sort_order, active = EXCLUDED.active", chans)
        c.execute("DELETE FROM import_log WHERE feed = 'product_buy'")   # from the upload era
        c.commit()
    print(f"brand lead times: {len(leads)} {leads}")
    print(f"channels: {len(chans)}")

    print("Syncing everything from the warehouse...")
    sync.STATUS["configured"] = sync.configured()
    sync.sync_once(force=True)
    for f in ("product", "stock", "actuals", "open_order", "price"):
        print(f"  {f}: {sync.STATUS[f]}")
    print(f"  sellthru: rows={sync.STATUS['rows']} latest={sync.STATUS['latest_week']} "
          f"error={sync.STATUS['error']}")
    print(f"  not in any channel (12m $): {sync.STATUS['mapping']['unmapped'][:15]}")


if __name__ == "__main__":
    main()
