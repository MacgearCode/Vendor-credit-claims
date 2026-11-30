"""Feed bookkeeping: each feed's last refresh (import_log) and live row count.

The standalone app's CSV parser / uploader lived here; it was removed on 2026-11-30
when every feed moved to the warehouse sync (sync.py) — the user wanted no uploads.
"""
from . import db


def stamp_log(conn, feed: str, filename: str, rows: int) -> None:
    conn.execute(
        "INSERT INTO import_log (feed, filename, row_count, imported_at) "
        "VALUES (?, ?, ?, datetime('now')) ON CONFLICT (feed) DO UPDATE SET "
        "filename = EXCLUDED.filename, row_count = EXCLUDED.row_count, "
        "imported_at = EXCLUDED.imported_at", (feed, filename, rows))


def status(conn) -> list[dict]:
    """Per-feed refresh status + live row count, for the Data dialog."""
    logs = {r["feed"]: dict(r) for r in conn.execute("SELECT * FROM import_log")}
    out = []
    for feed in db.FEEDS:
        live = conn.execute(f"SELECT COUNT(*) AS n FROM {feed}").fetchone()["n"]
        log = logs.get(feed, {})
        out.append({
            "feed": feed,
            "rows": live,
            "filename": log.get("filename"),
            "imported_at": log.get("imported_at"),
        })
    return out
