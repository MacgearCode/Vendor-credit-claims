"""Roles, per-area access and per-user data scope.

Roles:
  admin  — Macgear; every report and tool, every brand, and user management.
  user   — Macgear staff; only the reports/tools ticked on their account.
  vendor — a brand's own staff; only the reports ticked, only the brands ticked.
           Never a tool, never user management, whatever is stored.

An "area" is anything a user can be granted: a report or a tool. Each user's
areas default by role but can be overridden per user (User.allowed_tools, a
JSON list of area keys — the column predates reports). NULL/empty => role default.

A "capability" widens what a report SHOWS rather than which pages open:
  sell_in       — Macgear sell-in QUANTITY (NetSuite sales units) and Macgear
                  warehouse stock quantity; may be given to a vendor
  sell_in_value — Macgear's sales $ amount; staff only (user, 2026-10-15)
  margin        — estimated GP $ / %; needs sell_in_value; staff only
Capabilities live in the same allowed_tools list (keys don't collide) and are
default-deny for everyone but admins.

Data scope is separate from areas: User.allowed_brands / allowed_regions limit
which rows a report returns. For staff NULL means "everything"; for a vendor
NULL or empty brands means NOTHING — a vendor account with no brands ticked sees
an empty report, never every brand. Brands are the confidentiality boundary.

User groups (2026-12-04): a user may belong to a UserGroup holding the same three
settings. Each setting resolves as the person's own value if set, else the group's,
else the role default — so a group is a starting point an admin can override per
person, per section (access / brands / regions). A group only counts for members of
its own role; admins ignore groups.

Deliberately the same shape as 3PL Portal's perms.py, so the two apps behave
alike. Storing NULL rather than the expanded default matters: when an area is
added, every admin picks it up automatically instead of silently lacking it.
"""
import json

# Area keys. Reports must match the `key` of each entry in main.REPORTS, tools
# the `key` of each entry in main.TOOLS.
REPORT_KEYS = ["sales", "sell_through", "items", "st_table", "st_weekly", "field", "ageing", "brand_profit",
               "open_orders", "gl_mova", "gl_anker"]
TOOL_KEYS = ["promos", "vendor_bills", "targets", "brand_profit_settings", "forecasting"]
AREA_KEYS = REPORT_KEYS + TOOL_KEYS
AREA_LABELS = {"sales": "Sales Explorer (needs Sell-in $)",
               "sell_through": "Sell-Through Dashboard", "items": "Item Explorer",
               "st_table": "Sell-Through Table",
               "st_weekly": "Weekly Sell-Through (consolidated report)",
               "field": "Field Activity (reps, display compliance)",
               "ageing": "Inventory Ageing (Macgear stock at cost; vendors see units only)",
               "promos": "Vendor Promos", "vendor_bills": "PDF Bill Upload",
               "targets": "Targets (prepare and commit sales targets)",
               "brand_profit": "Brand Profitability (needs Margin)",
               "open_orders": "Open Orders (what customers are waiting on; $ needs Sell-in $; vendors see unit totals by retailer)",
               "gl_mova": "GL Accounts — Mova (recoverables, MDF accruals)",
               "gl_anker": "GL Accounts — Anker / Eufy / Soundcore (recoverables, claims, CMF accruals)",
               "brand_profit_settings": "Brand Profitability settings (edit rebates, MDF, targets, PMs)",
               "forecasting": "Forecasting (demand forecasts and buy suggestions)"}

CAP_KEYS = ["sell_in", "sell_in_value", "margin"]
CAP_LABELS = {"sell_in": "Sell-in units & Macgear stock (quantities only)",
              "sell_in_value": "Sell-in $ — Macgear's sales amounts (staff only)",
              "margin": "Margin — net profit $ and % (staff only)"}

# What a vendor may ever be granted. Tools are internal workflows over Macgear's
# own costs and claims; Macgear's sales $ and margin are commercial — a vendor
# gets quantities only, never either of those, even if ticked
# even if it is ticked.
# Weekly Sell-Through and Open Orders added 2026-12-04 (user): a vendor sees quantities only,
# and Open Orders as customer-order totals by retailer x product (no order numbers).
# Inventory Ageing added 2026-12-05 (user): units only for vendors, never value.
VENDOR_AREAS = ["sell_through", "items", "st_table", "st_weekly", "open_orders", "ageing"]
VENDOR_CAPS = ["sell_in"]

ROLES = ["admin", "user", "vendor"]
ROLE_LABELS = {"admin": "Admin — full access and user management",
               "user": "Staff — only what is ticked below",
               "vendor": "Vendor — only the reports and brands ticked below"}

# Admins get everything. Anyone else gets nothing until areas are ticked;
# silence is safer than a default that quietly grants access to the next report.
ROLE_DEFAULT_AREAS = {"admin": AREA_KEYS, "user": [], "vendor": []}

REGIONS = ["AU", "NZ"]


def role_default(role: str) -> list[str]:
    return list(ROLE_DEFAULT_AREAS.get(role, []))


def _grantable(role: str) -> list[str]:
    return VENDOR_AREAS if role == "vendor" else AREA_KEYS


def _json_list(raw) -> list | None:
    if not raw:
        return None
    try:
        v = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return v if isinstance(v, list) else None


def user_group(user):
    """The person's group if it applies to them (same role, not an admin), else None."""
    g = getattr(user, "group", None)
    if g is None or user.role == "admin" or getattr(g, "role", None) != user.role:
        return None
    return g


def follows_group(user, attr: str) -> bool:
    """True when this setting comes from the group (the person has none of their own)."""
    return user_group(user) is not None and getattr(user, attr, None) is None


def _raw(user, attr: str):
    """The person's own stored value, else their group's (None = role default)."""
    own = getattr(user, attr, None)
    if own is not None:
        return own
    g = user_group(user)
    return getattr(g, attr, None) if g is not None else None


def effective_access(user) -> list[str]:
    """Resolved area access: the person's own if set, else their group's, else the role default."""
    if user is None:
        return []
    if user.role == "admin":
        return list(AREA_KEYS)          # admins are never locked out of anything
    chosen = _json_list(_raw(user, "allowed_tools"))
    keys = chosen if chosen is not None else role_default(user.role)
    grantable = set(_grantable(user.role))
    return [k for k in AREA_KEYS if k in set(keys) and k in grantable]


def effective_caps(user) -> set[str]:
    """Capabilities this user holds. Admins: all. Vendors: never margin."""
    if user is None:
        return set()
    if user.role == "admin":
        return set(CAP_KEYS)
    chosen = set(_json_list(_raw(user, "allowed_tools")) or [])
    grantable = VENDOR_CAPS if user.role == "vendor" else CAP_KEYS
    caps = {c for c in grantable if c in chosen}
    if "sell_in" not in caps:
        caps.discard("sell_in_value")   # $ is a column of sell-in
    if "sell_in_value" not in caps:
        caps.discard("margin")          # margin is a column of sell-in $
    return caps


def normalize_allowed(role: str, selected: list[str], explicit: bool = False) -> str | None:
    """Store NULL when the selection equals the role default (so defaults keep
    flowing as areas are added), otherwise a JSON list in canonical order —
    areas first, then capabilities. explicit=True always stores the list (even
    empty): in a group, NULL would mean "same as the group" instead."""
    sel = set(selected)
    areas = [k for k in AREA_KEYS if k in sel and k in set(_grantable(role))]
    caps = [c for c in CAP_KEYS if c in sel and c in (VENDOR_CAPS if role == "vendor" else CAP_KEYS)]
    if areas == role_default(role) and not caps and not explicit:
        return None
    return json.dumps(areas + caps)


def can_access(user, key: str) -> bool:
    return key in effective_access(user)


def is_admin(user) -> bool:
    return user is not None and user.role == "admin"


def is_vendor(user) -> bool:
    return user is not None and user.role == "vendor"


# ---- data scope ---------------------------------------------------------------
def effective_brands(user) -> list[str] | None:
    """Brands this user may see. None = every brand (staff only); a list = just
    those. A vendor always gets a list, empty when nothing is ticked."""
    if user is None or user.role == "admin":
        return None
    chosen = _json_list(_raw(user, "allowed_brands"))
    if user.role == "vendor":
        return [b for b in (chosen or []) if isinstance(b, str) and b]
    return [b for b in chosen if isinstance(b, str) and b] if chosen else None


def effective_regions(user) -> list[str]:
    """Regions this user may see; NULL/empty = both."""
    if user is None or user.role == "admin":
        return list(REGIONS)
    chosen = _json_list(_raw(user, "allowed_regions"))
    regions = [r for r in REGIONS if r in set(chosen or [])]
    return regions or list(REGIONS)


def normalize_brands(selected: list[str], explicit: bool = False) -> str | None:
    chosen = sorted({b.strip() for b in selected if b and b.strip()})
    return json.dumps(chosen) if chosen or explicit else None


def normalize_regions(selected: list[str], explicit: bool = False) -> str | None:
    chosen = [r for r in REGIONS if r in set(selected)]
    if explicit:
        return json.dumps(chosen or REGIONS)
    return None if not chosen or chosen == REGIONS else json.dumps(chosen)
