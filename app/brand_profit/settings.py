"""Brand Profitability settings — writes, each one checked and logged.

Every change goes through here so the rules hold everywhere:
  - months are the 1st, valid_to >= valid_from (NULL = open-ended)
  - rules with the same key (region, kind, customer, brand, item category) never overlap,
    so a month has exactly one rate per key; "New rate from <month>" ends the old row the
    month before and starts a new one
  - every add / edit / delete lands in change_log with before -> after and who did it
"""
from datetime import date

from . import calc, db

KIND_LABELS = {"base": "Customer rebate", "brand": "Brand exception", "store": "Store extra",
               "sku": "SKU exception",
               "mdf": "MDF", "gp_target": "GP target (NP % on gross)"}


class Invalid(ValueError):
    pass


def parse_month(v: str | None, required=True) -> date | None:
    v = (v or "").strip()
    if not v:
        if required:
            raise Invalid("A month is required.")
        return None
    try:
        return date.fromisoformat(v[:7] + "-01")
    except ValueError:
        raise Invalid(f"'{v}' isn't a month (YYYY-MM).")


def parse_pct(v) -> float:
    s = str(v or "").strip().rstrip("%").strip()
    try:
        x = float(s)
    except ValueError:
        raise Invalid(f"'{v}' isn't a percentage.")
    if not -100 <= x <= 100:
        raise Invalid("A percentage must be between -100 and 100.")
    return round(x / 100, 6)


def _clean_rule(f: dict) -> dict:
    kind = f.get("kind", "")
    if kind not in db.KINDS:
        raise Invalid("Unknown rule type.")
    region = f.get("region", "")
    if region not in db.REGIONS:
        raise Invalid("Unknown region.")
    r = {"region": region, "kind": kind, "customer_id": f.get("customer_id"),
         "customer_name": (f.get("customer_name") or "").strip(),
         "brand": calc.norm_brand(f.get("brand")),
         "item_category": (f.get("item_category") or "").strip() if kind == "brand" else "",
         "item_code": calc.norm_item(f.get("item_code")) if kind == "sku" else "",
         "pct": parse_pct(f.get("pct")),
         "valid_from": parse_month(f.get("valid_from")),
         "valid_to": parse_month(f.get("valid_to"), required=False),
         "note": (f.get("note") or "").strip()}
    if r["valid_to"] and r["valid_to"] < r["valid_from"]:
        raise Invalid("'To' is before 'From'.")
    if kind == "sku" and not r["item_code"]:
        raise Invalid("Enter the item code.")
    if kind in ("base", "brand", "store", "sku") and r["customer_id"] is None:
        raise Invalid("Pick a customer." if kind != "store" else "Pick a store.")
    if kind in ("brand", "mdf", "gp_target") and not r["brand"]:
        raise Invalid("Pick a brand.")
    if kind in ("base", "store", "sku"):
        r["brand"] = ""
    if kind == "gp_target":
        r["customer_id"], r["customer_name"] = None, ""
    return r


def _check_overlap(conn, r: dict, exclude_id=None):
    clash = db.overlaps(conn, "rate_rule", db.rule_key(r), r["valid_from"], r["valid_to"], exclude_id)
    if clash:
        c = clash[0]
        to = c["valid_to"].strftime("%b %Y") if c["valid_to"] else "open-ended"
        raise Invalid(f"That overlaps an existing {KIND_LABELS[r['kind']].lower()} for the same key "
                      f"({c['valid_from']:%b %Y} – {to}, {float(c['pct']) * 100:g}%). "
                      "End that one first, or use “New rate from”.")


def add_rule(conn, f: dict, by: str) -> int:
    r = _clean_rule(f)
    with conn.transaction():
        _check_overlap(conn, r)
        row = conn.execute(
            "INSERT INTO rate_rule (region, kind, customer_id, customer_name, brand, item_category, item_code, pct, "
            "valid_from, valid_to, note, updated_by) VALUES (%(region)s, %(kind)s, %(customer_id)s, "
            "%(customer_name)s, %(brand)s, %(item_category)s, %(item_code)s, %(pct)s, %(valid_from)s, %(valid_to)s, "
            "%(note)s, %(by)s) RETURNING *", {**r, "by": by}).fetchone()
        db.log(conn, by, "rate_rule", row["id"], "add", after=row)
    return row["id"]


def _get(conn, table, rid):
    row = conn.execute(f"SELECT * FROM {table} WHERE id = %s", (rid,)).fetchone()
    if not row:
        raise Invalid("That row no longer exists.")
    return row


def edit_rule(conn, rid: int, f: dict, by: str):
    with conn.transaction():
        before = _get(conn, "rate_rule", rid)
        # the edit form posts every field; region and type never change
        r = _clean_rule({**f, "region": before["region"], "kind": before["kind"]})
        _check_overlap(conn, r, exclude_id=rid)
        after = conn.execute(
            "UPDATE rate_rule SET customer_id=%(customer_id)s, customer_name=%(customer_name)s, brand=%(brand)s, "
            "item_category=%(item_category)s, item_code=%(item_code)s, pct=%(pct)s, valid_from=%(valid_from)s, valid_to=%(valid_to)s, "
            "note=%(note)s, updated_by=%(by)s, updated_at=now() WHERE id=%(id)s RETURNING *",
            {**r, "by": by, "id": rid}).fetchone()
        db.log(conn, by, "rate_rule", rid, "edit", before=before, after=after)


def change_from(conn, rid: int, month: str, pct, by: str, note: str = "") -> int:
    """End rule rid the month before `month` and start a new rate from `month`, same key."""
    m = parse_month(month)
    with conn.transaction():
        old = _get(conn, "rate_rule", rid)
        if m <= old["valid_from"]:
            raise Invalid(f"The new rate must start after {old['valid_from']:%b %Y} — or edit the row instead.")
        if old["valid_to"] and m > old["valid_to"]:
            raise Invalid(f"That row already ends {old['valid_to']:%b %Y}; add a new row instead.")
        ended = conn.execute("UPDATE rate_rule SET valid_to=%s, updated_by=%s, updated_at=now() "
                             "WHERE id=%s RETURNING *", (calc.month_add(m, -1), by, rid)).fetchone()
        db.log(conn, by, "rate_rule", rid, "edit", before=old, after=ended, note=f"ended for new rate from {m:%b %Y}")
        new = {**old, "pct": pct, "valid_from": m.isoformat(),
               "valid_to": old["valid_to"].isoformat() if old["valid_to"] else "", "note": note or old["note"]}
        r = _clean_rule(new)
        _check_overlap(conn, r)
        row = conn.execute(
            "INSERT INTO rate_rule (region, kind, customer_id, customer_name, brand, item_category, item_code, pct, "
            "valid_from, valid_to, note, updated_by) VALUES (%(region)s, %(kind)s, %(customer_id)s, "
            "%(customer_name)s, %(brand)s, %(item_category)s, %(item_code)s, %(pct)s, %(valid_from)s, %(valid_to)s, "
            "%(note)s, %(by)s) RETURNING *", {**r, "by": by}).fetchone()
        db.log(conn, by, "rate_rule", row["id"], "add", after=row, note=f"new rate from {m:%b %Y}")
    return row["id"]


def delete_rule(conn, rid: int, by: str):
    with conn.transaction():
        before = _get(conn, "rate_rule", rid)
        conn.execute("DELETE FROM rate_rule WHERE id = %s", (rid,))
        db.log(conn, by, "rate_rule", rid, "delete", before=before)


# ---- supporting documents (PDFs in Spaces) --------------------------------------------
def month_range(vf, vt) -> str:
    return f"{vf:%b %Y} – {vt:%b %Y}" if vt else f"{vf:%b %Y} – open (until changed)"


def rule_label(r) -> str:
    """One line that says what a rule is: 'Customer rebate · JB HI-FI - AU (#2374) · 19% · Sep 2026 – open'."""
    parts = [KIND_LABELS.get(r["kind"], r["kind"])]
    if r.get("customer_id") is not None:
        parts.append(f"{r['customer_name']} (#{r['customer_id']})")
    elif r["kind"] == "mdf":
        parts.append("every customer")
    if r.get("brand"):
        parts.append(r["brand"] + (f" / {r['item_category']}" if r.get("item_category") else ""))
    if r.get("item_code"):
        parts.append(r["item_code"])
    parts.append(f"{float(r['pct']) * 100:g}%")
    parts.append(month_range(r["valid_from"], r["valid_to"]))
    return " · ".join(parts)


def attach_document(conn, rule_id: int, meta: dict, key: str, note: str, by: str) -> int:
    """Record a PDF already stored at `key` against rule_id (logged)."""
    with conn.transaction():
        r = _get(conn, "rate_rule", rule_id)
        row = conn.execute(
            "INSERT INTO document (region, rule_table, rule_id, rule_label, filename, size_bytes, sha256, "
            "object_key, note, uploaded_by) VALUES (%s, 'rate_rule', %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
            (r["region"], rule_id, rule_label(r), meta["filename"], meta["size"], meta["sha256"], key,
             (note or "").strip(), by)).fetchone()
        db.log(conn, by, "document", row["id"], "upload",
               after={k: row[k] for k in ("rule_id", "rule_label", "filename", "size_bytes", "sha256", "note")})
    return row["id"]


def documents_by_rule(conn, region: str) -> dict:
    out = {}
    for d in conn.execute("SELECT * FROM document WHERE region = %s AND rule_table = 'rate_rule' "
                          "ORDER BY uploaded_at", (region,)).fetchall():
        out.setdefault(d["rule_id"], []).append(d)
    return out


# ---- brand -> PM -------------------------------------------------------------------
def save_pm(conn, f: dict, by: str, pid: int | None = None) -> int:
    region = f.get("region", "")
    if region not in db.REGIONS:
        raise Invalid("Unknown region.")
    brand, pm = calc.norm_brand(f.get("brand")), (f.get("pm") or "").strip()
    if not brand or not pm:
        raise Invalid("Brand and PM are both needed.")
    vf, vt = parse_month(f.get("valid_from")), parse_month(f.get("valid_to"), required=False)
    if vt and vt < vf:
        raise Invalid("'To' is before 'From'.")
    with conn.transaction():
        clash = db.overlaps(conn, "brand_pm", {"region": region, "brand": brand}, vf, vt, pid)
        if clash:
            raise Invalid(f"{brand} already has a PM ({clash[0]['pm']}) from {clash[0]['valid_from']:%b %Y}. "
                          "End that row first, or use “New PM from”.")
        args = {"region": region, "brand": brand, "pm": pm, "vf": vf, "vt": vt,
                "note": (f.get("note") or "").strip(), "by": by}
        if pid is None:
            row = conn.execute("INSERT INTO brand_pm (region, brand, pm, valid_from, valid_to, note, updated_by) "
                               "VALUES (%(region)s, %(brand)s, %(pm)s, %(vf)s, %(vt)s, %(note)s, %(by)s) RETURNING *",
                               args).fetchone()
            db.log(conn, by, "brand_pm", row["id"], "add", after=row)
        else:
            before = _get(conn, "brand_pm", pid)
            row = conn.execute("UPDATE brand_pm SET brand=%(brand)s, pm=%(pm)s, valid_from=%(vf)s, valid_to=%(vt)s, "
                               "note=%(note)s, updated_by=%(by)s, updated_at=now() WHERE id=%(id)s RETURNING *",
                               {**args, "id": pid}).fetchone()
            db.log(conn, by, "brand_pm", pid, "edit", before=before, after=row)
    return row["id"]


def pm_change_from(conn, pid: int, month: str, pm: str, by: str) -> int:
    m = parse_month(month)
    with conn.transaction():
        old = _get(conn, "brand_pm", pid)
        if m <= old["valid_from"] or (old["valid_to"] and m > old["valid_to"]):
            raise Invalid("The change month must fall inside that row's months, after its first month.")
        ended = conn.execute("UPDATE brand_pm SET valid_to=%s, updated_by=%s, updated_at=now() WHERE id=%s RETURNING *",
                             (calc.month_add(m, -1), by, pid)).fetchone()
        db.log(conn, by, "brand_pm", pid, "edit", before=old, after=ended, note=f"ended for new PM from {m:%b %Y}")
    return save_pm(conn, {"region": old["region"], "brand": old["brand"], "pm": pm, "valid_from": m.isoformat(),
                          "valid_to": old["valid_to"].isoformat() if old["valid_to"] else "", "note": ""}, by)


def delete_pm(conn, pid: int, by: str):
    with conn.transaction():
        before = _get(conn, "brand_pm", pid)
        conn.execute("DELETE FROM brand_pm WHERE id = %s", (pid,))
        db.log(conn, by, "brand_pm", pid, "delete", before=before)


# ---- GL accounts + batches ------------------------------------------------------------
def save_account(conn, region: str, account: str, kind: str, by: str):
    account = (account or "").strip()
    if region not in db.REGIONS or kind not in db.GL_KINDS or not account:
        raise Invalid("Region, account and type (freight / vendor rebate) are needed.")
    with conn.transaction():
        before = conn.execute("SELECT * FROM gl_account WHERE region=%s AND upper(account)=upper(%s)",
                              (region, account)).fetchone()
        if before:
            conn.execute("DELETE FROM gl_account WHERE region=%s AND account=%s", (region, before["account"]))
        after = conn.execute("INSERT INTO gl_account (region, account, kind, updated_by) VALUES (%s,%s,%s,%s) "
                             "RETURNING *", (region, account, kind, by)).fetchone()
        db.log(conn, by, "gl_account", f"{region}:{account}", "edit" if before else "add", before=before, after=after)


def delete_account(conn, region: str, account: str, by: str):
    with conn.transaction():
        before = conn.execute("SELECT * FROM gl_account WHERE region=%s AND account=%s", (region, account)).fetchone()
        if before:
            conn.execute("DELETE FROM gl_account WHERE region=%s AND account=%s", (region, account))
            db.log(conn, by, "gl_account", f"{region}:{account}", "delete", before=before)


# ---- manual adjustments (not in the NetSuite GL) ---------------------------------------
def parse_amount(v) -> float:
    s = str(v or "").strip().replace("$", "").replace(",", "")
    neg = s.startswith("(") and s.endswith(")")
    try:
        x = float(s.strip("()"))
    except ValueError:
        raise Invalid(f"'{v}' isn't an amount.")
    return -x if neg else x


def _adjustment_fields(f: dict) -> dict:
    region, kind = f.get("region", ""), f.get("kind", "")
    brand = calc.norm_brand(f.get("brand", ""))
    memo = (f.get("memo") or "").strip()
    if region not in db.REGIONS or kind not in db.GL_KINDS:
        raise Invalid("Region and type (freight / vendor rebate) are needed.")
    if not brand:
        raise Invalid("A brand is needed.")
    if not memo:
        raise Invalid("Say what the adjustment is in the memo (it shows on the report's drill-down).")
    amount = parse_amount(f.get("amount"))
    if amount == 0:
        raise Invalid("The amount can't be zero.")
    return {"region": region, "month": parse_month(f.get("month")), "brand": brand, "kind": kind,
            "amount": round(amount, 2), "memo": memo}


def add_adjustment(conn, f: dict, by: str):
    v = _adjustment_fields(f)
    with conn.transaction():
        after = conn.execute(
            "INSERT INTO manual_adjustment (region, month, brand, kind, amount, memo, created_by, updated_by) "
            "VALUES (%(region)s, %(month)s, %(brand)s, %(kind)s, %(amount)s, %(memo)s, %(by)s, %(by)s) RETURNING *",
            {**v, "by": by}).fetchone()
        db.log(conn, by, "manual_adjustment", after["id"], "add", after=after)


def edit_adjustment(conn, aid: int, f: dict, by: str):
    v = _adjustment_fields(f)
    with conn.transaction():
        before = _get(conn, "manual_adjustment", aid)
        after = conn.execute(
            "UPDATE manual_adjustment SET region=%(region)s, month=%(month)s, brand=%(brand)s, kind=%(kind)s, "
            "amount=%(amount)s, memo=%(memo)s, updated_by=%(by)s, updated_at=now() WHERE id=%(id)s RETURNING *",
            {**v, "by": by, "id": aid}).fetchone()
        db.log(conn, by, "manual_adjustment", aid, "edit", before=before, after=after)


def delete_adjustment(conn, aid: int, by: str):
    with conn.transaction():
        before = _get(conn, "manual_adjustment", aid)
        conn.execute("DELETE FROM manual_adjustment WHERE id = %s", (aid,))
        db.log(conn, by, "manual_adjustment", aid, "delete", before=before)


# ---- reinstating a deletion (change log) -----------------------------------------------
REINSTATABLE = {"rate_rule": "rate", "brand_pm": "PM", "manual_adjustment": "manual adjustment",
                "gl_account": "GL account mapping"}


def reinstate_note(log_id: int) -> str:
    return f"reinstates change #{log_id}"


def reinstated_ids(conn) -> set[int]:
    """Log ids of deletions that have already been put back."""
    return {int(r["note"].split("#", 1)[1]) for r in conn.execute(
        "SELECT note FROM change_log WHERE action = 'reinstate' AND note LIKE 'reinstates change #%%'").fetchall()}


def reinstate(conn, log_id: int, by: str, regions=None) -> str:
    """Put back the row a 'delete' in the change log removed, exactly as it was (same id, so a
    rate's attached documents reconnect), with the same checks as adding it: a rate or PM that
    would now overlap another for the same key is refused. Logged as 'reinstate'. Returns the
    region, for the redirect."""
    with conn.transaction():
        e = conn.execute("SELECT * FROM change_log WHERE id = %s", (log_id,)).fetchone()
        if not e or e["action"] != "delete" or e["entity"] not in REINSTATABLE or not e["before"]:
            raise Invalid("Only a deleted rate, PM, manual adjustment or GL account mapping can be reinstated.")
        if log_id in reinstated_ids(conn):
            raise Invalid(f"Change #{log_id} has already been reinstated.")
        row = dict(e["before"])
        table, region = e["entity"], row.get("region")
        if regions is not None and region not in regions:
            raise Invalid("That row belongs to a region you can't change.")
        if table == "rate_rule":
            row.setdefault("item_code", "")
            vf = parse_month(str(row["valid_from"])[:7])
            vt = parse_month(str(row["valid_to"])[:7], required=False) if row.get("valid_to") else None
            _check_overlap(conn, {**row, "valid_from": vf, "valid_to": vt})
        elif table == "brand_pm":
            vf = parse_month(str(row["valid_from"])[:7])
            vt = parse_month(str(row["valid_to"])[:7], required=False) if row.get("valid_to") else None
            clash = db.overlaps(conn, "brand_pm", {"region": region, "brand": row["brand"]}, vf, vt)
            if clash:
                raise Invalid(f"{row['brand']} now has a PM ({clash[0]['pm']}) from {clash[0]['valid_from']:%b %Y} "
                              "for those months. End that row first.")
        elif table == "gl_account":
            now = conn.execute("SELECT * FROM gl_account WHERE region=%s AND upper(account)=upper(%s)",
                               (region, row["account"])).fetchone()
            if now:
                raise Invalid(f"{row['account']} is mapped again already (as {now['kind']}).")
        cols = [r["column_name"] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() "
            "AND table_name = %s", (table,)).fetchall()]
        if "id" in row and conn.execute(f"SELECT 1 FROM {table} WHERE id = %s", (row["id"],)).fetchone():
            row.pop("id")                                    # never happens with identity ids; be safe
        vals = {c: row[c] for c in cols if c in row and c not in ("updated_at", "updated_by")}
        if "updated_by" in cols:
            vals["updated_by"] = by
        names = ", ".join(vals)
        marks = ", ".join(f"%({c})s" for c in vals)
        over = " OVERRIDING SYSTEM VALUE" if "id" in vals else ""
        after = conn.execute(f"INSERT INTO {table} ({names}){over} VALUES ({marks}) RETURNING *", vals).fetchone()
        eid = f"{region}:{after['account']}" if table == "gl_account" else after["id"]
        db.log(conn, by, table, eid, "reinstate", after=after, note=reinstate_note(log_id))
    return region


def move_non_gl_seed_rows(conn, by: str = "migration") -> dict:
    """One-off: the seeded CYA rows marked "Non-GL posting" become manual adjustments (and leave
    gl_line), so they survive the switch to the NetSuite GL feed, which never carries them."""
    moved = {}
    with conn.transaction():
        rows = conn.execute("SELECT * FROM gl_line WHERE memo ILIKE %s ORDER BY region, month, id",
                            ("%non-gl posting%",)).fetchall()
        for r in rows:
            after = conn.execute(
                "INSERT INTO manual_adjustment (region, month, brand, kind, amount, memo, created_by, updated_by) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
                (r["region"], r["month"], calc.norm_brand(r["brand"]), r["kind"], r["amount"],
                 r["memo"].strip(), by, by)).fetchone()
            conn.execute("DELETE FROM gl_line WHERE id = %s", (r["id"],))
            db.log(conn, by, "manual_adjustment", after["id"], "add", before={"gl_line": r}, after=after,
                   note="moved from the seeded CYA rows (Non-GL posting)")
            k = (r["region"], r["month"].strftime("%Y-%m"))
            moved[k] = round(moved.get(k, 0.0) + float(r["amount"]), 2)
    return moved


def delete_batch(conn, bid: int, by: str):
    """Remove an uploaded batch; lines it had superseded come back into force."""
    with conn.transaction():
        b = _get(conn, "gl_batch", bid)
        n = conn.execute("SELECT count(*) AS n FROM gl_line WHERE batch_id=%s", (bid,)).fetchone()["n"]
        conn.execute("UPDATE gl_line SET superseded_by = NULL WHERE superseded_by = %s", (bid,))
        conn.execute("DELETE FROM gl_batch WHERE id = %s", (bid,))
        # a month another batch still covers keeps only that batch's lines (the newest one)
        conn.execute("""
            WITH cover AS (
                SELECT region, month, max(batch_id) AS keep FROM gl_line
                WHERE superseded_by IS NULL GROUP BY region, month)
            UPDATE gl_line l SET superseded_by = c.keep
            FROM cover c
            WHERE l.region = c.region AND l.month = c.month AND l.superseded_by IS NULL
              AND l.batch_id <> c.keep""")
        db.log(conn, by, "gl_batch", bid, "delete", before={**b, "lines": n})
