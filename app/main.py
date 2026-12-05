"""FastAPI app: Macgear Reporting — reports over the warehouse, plus internal tools."""
import base64
from types import SimpleNamespace
import hashlib
import hmac
import json
import os
import shutil
import time
import urllib.request
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               RedirectResponse, StreamingResponse)
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .db import (Base, SessionLocal, UPLOAD_DIR, engine, ensure_schema, get_db,
                 migrate_statuses, rebuild_reference_tables)
from .export import build_claim_workbook, build_workbook
from .models import (Attachment, CustomerClaim, LineItem, ProcessedInvoice, PromoDocument,
                     PromoSeparator,
                     PromoRetailer, Promotion, Retailer, User, UserGroup,
                     VendorRequest)
from .service import build_promo_view, line_dates
from .pricing_sync import sync_pricing
from .security import (hash_password, hash_token, make_reset_token, sign,
                       unsign, verify_password)
from . import (ageing, audit, bill_export, bill_service, field, gl_accounts, items, notify, open_orders, perms, promo_data,
               receipts, sales,
               sales_explorer, sell_through, st_table, st_weekly, teams, updates, warehouse, workflow)

HERE = os.path.dirname(os.path.abspath(__file__))
rebuild_reference_tables()   # drop legacy products/retailers so they rebuild country-scoped
Base.metadata.create_all(engine)
ensure_schema()
with SessionLocal() as _s:
    audit.prune(_s)         # sign-in history older than audit.KEEP_EVENTS_DAYS
migrate_statuses()

app = FastAPI(title="Macgear Reporting", lifespan=lambda a: _lifespan(a))
# Report pages embed their data as JSON (the table can be several hundred KB);
# gzip cuts that ~8x over the wire once deployed.
app.add_middleware(GZipMiddleware, minimum_size=1024)
app.mount("/static", StaticFiles(directory=os.path.join(HERE, "static")), name="static")
# Targets tool's JSON API (/targets/api/...); the page is the /targets route below
from .targets import routes as targets_routes          # noqa: E402
app.include_router(targets_routes.router)
# Forecasting tool's JSON API (/forecasting/api/...); the page is the /forecasting route
from .forecasting import routes as forecasting_routes  # noqa: E402
from .forecasting import sync as forecasting_sync       # noqa: E402
app.include_router(forecasting_routes.router)
# Brand Profitability settings posts (/brand-profit/...); pages are routes below
from .brand_profit import routes as bp_routes          # noqa: E402
from .brand_profit import data as bp_data, export as bp_export, np as bp_np, settings as bp_settings  # noqa: E402
app.include_router(bp_routes.router)
from . import portfolio, portfolio_routes                 # noqa: E402
app.include_router(portfolio_routes.router)
templates = Jinja2Templates(directory=os.path.join(HERE, "templates"))


# ---- template helpers --------------------------------------------------------
def money(v):
    return "" if v is None else f"{v:,.2f}"


def pct(v):
    return "" if v is None else f"{v * 100:.1f}%"


# SQLite stores server_default=now() timestamps in UTC, and the droplet runs UTC
# too, so a bare timestamp reads a day early for most of the Sydney working day.
def sydney(dt):
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo("Australia/Sydney")).strftime("%d/%m/%Y")


templates.env.filters["money"] = money
templates.env.filters["pct"] = pct
templates.env.filters["sydney"] = sydney


def sydney_dt(dt):
    """UTC timestamp as Sydney date and time: 'Thu 19 Nov 2026, 8:05am'."""
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    d = dt.astimezone(ZoneInfo("Australia/Sydney"))
    return f"{d:%a} {d.day} {d:%b %Y}, {d.hour % 12 or 12}:{d:%M}{'am' if d.hour < 12 else 'pm'}"


templates.env.filters["sydney_dt"] = sydney_dt
# Repsly times are the rep's local wall-clock time (no zone), shown as they are.
templates.env.filters["hm"] = lambda dt: "" if dt is None else dt.strftime("%H:%M")
templates.env.filters["dmy"] = lambda d: "" if d is None else f"{d:%a} {d.day} {d:%b}"
# slug for pill css classes, and the workflow taxonomy, available in all templates
templates.env.filters["slug"] = lambda s: (s or "").lower().replace(" ", "")
templates.env.globals.update(workflow.context())
# cache-busting version for static assets (changes whenever any static file is updated)
try:
    _static = os.path.join(HERE, "static")
    asset_ver = str(int(max(os.path.getmtime(os.path.join(_static, f)) for f in os.listdir(_static))))
except (OSError, ValueError):
    asset_ver = "1"
templates.env.globals["asset_ver"] = asset_ver


# ---- authentication (per-user accounts, signed-cookie session) ---------------
# Users live in the `users` table and are managed at /admin/users. Env on the droplet:
#   APP_SECRET    random string signing the session cookie (set a long one!)
#   APP_USERNAME  legacy shared username (default "macgear")
#   APP_PASSWORD  legacy shared password — see the fallback note below
#
# LEGACY SHARED LOGIN: while APP_PASSWORD is set, those credentials still sign you
# in as a synthetic admin. It is the migration path off the old single shared
# login and the way back in if the last real admin account is lost. Blank
# APP_PASSWORD once real admin accounts exist and are known to work.
#
# If APP_PASSWORD is blank AND no users exist, auth is disabled entirely — that
# is local dev, and it is why a deployment must always set one or the other.
APP_USERNAME = os.environ.get("APP_USERNAME", "macgear")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
APP_SECRET = os.environ.get("APP_SECRET", "") or "dev-insecure-secret-change-me"
COOKIE_NAME = "claims_session"
COOKIE_MAX_AGE = 60 * 60 * 24 * 30          # 30 days
# Repeated failed sign-ins (2026-12-05): after LOGIN_MAX_FAILS failures for one email inside
# LOGIN_WINDOW_S, that email is refused for the rest of the window; LOGIN_MAX_FAILS_IP does the
# same for one address trying many emails. In memory - the app runs as a single uvicorn process -
# so a restart clears it, which is fine for slowing down guessing.
LOGIN_WINDOW_S = 15 * 60
LOGIN_MAX_FAILS = 5
LOGIN_MAX_FAILS_IP = 30
_login_fails: dict = defaultdict(list)       # ("email", x) / ("ip", x) -> failure times
# A reset is asked for by the person who will use it, seconds later; an invite may sit in
# an inbox until tomorrow. Same split as 3PL Portal.
RESET_TOKEN_TTL_MIN = int(os.environ.get("RESET_TOKEN_TTL_MIN", "45"))
INVITE_TOKEN_TTL_MIN = int(os.environ.get("INVITE_TOKEN_TTL_MIN", str(7 * 24 * 60)))
# paths reachable without a login (static assets, the login and set-password
# pages, the token-authenticated pricing sync endpoint that n8n posts to, and the
# bearer-token Teams post that Windmill calls)
_AUTH_EXEMPT_PREFIXES = ("/static", "/login", "/logout", "/set-password", "/forgot",
                         "/admin/sync-pricing", "/internal/teams")


def _is_https(request: Request) -> bool:
    """True behind Caddy too: uvicorn runs without --proxy-headers, so the request itself
    looks like http and only Caddy's X-Forwarded-Proto says it came in over HTTPS."""
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or proto == "https"


def _password_fp(password_hash: str | None) -> str:
    """A short fingerprint of the stored hash, carried in the session cookie. Setting a new
    password (Settings, reset link, invite) changes it, so every older session stops working."""
    return hashlib.sha256((password_hash or "").encode()).hexdigest()[:16]


def session_token(user) -> str:
    """The signed session cookie value for a user (or a user id)."""
    if not hasattr(user, "password_hash"):
        db = SessionLocal()
        try:
            user = db.get(User, int(user))
        finally:
            db.close()
    return sign(f"{user.id}.{_password_fp(user.password_hash)}", APP_SECRET)


def _set_session(resp, request: Request, user) -> None:
    resp.set_cookie(COOKIE_NAME, session_token(user), max_age=COOKIE_MAX_AGE,
                    httponly=True, samesite="lax", secure=_is_https(request))


def _login_blocked(email: str, ip: str) -> bool:
    cutoff = time.time() - LOGIN_WINDOW_S
    for key in (("email", email), ("ip", ip)):
        _login_fails[key] = [t for t in _login_fails[key] if t > cutoff]
    return (len(_login_fails[("email", email)]) >= LOGIN_MAX_FAILS
            or len(_login_fails[("ip", ip)]) >= LOGIN_MAX_FAILS_IP)


def _login_failed(email: str, ip: str) -> None:
    now = time.time()
    _login_fails[("email", email)].append(now)
    _login_fails[("ip", ip)].append(now)


class LegacyAdmin:
    """Stand-in user for the shared APP_PASSWORD login. Quacks like a User for
    perms.py and the templates, but has no database row and cannot be edited."""
    id = None
    email = APP_USERNAME
    name = "Shared login"
    role = "admin"
    allowed_tools = None
    allowed_brands = None
    allowed_regions = None
    company = ""
    active = True
    is_legacy = True


# ---- View as a vendor (user, 2026-12-05) ---------------------------------------------
# An admin sees the site exactly as a vendor would, without a vendor account: a signed
# cookie holds the vendor's reports, brands and regions, and the middleware swaps in a
# VendorPreview for the request, so the same perms / SQL scope / page code run as for a
# real vendor. Read-only: anything but GET is refused while previewing (except Stop), and
# the preview has no id, so nothing is ever saved against it.
PREVIEW_COOKIE = "mg_vendor_preview"
PREVIEW_MAX_AGE = 8 * 3600
_PREVIEW_STOP = "/preview/stop"


class VendorPreview:
    """Stand-in vendor for an admin's preview. Quacks like a User for perms.py and the
    templates; no database row, so it can't be edited or logged against."""
    id = None
    role = "vendor"
    active = True
    group = None
    group_id = None
    prefs = None
    ns_rep_id = None
    pm_name = None
    is_preview = True

    def __init__(self, label: str, tools: list, brands: list, regions: list, of_user: int | None = None):
        self.name = self.company = label or "Vendor preview"
        self.email = "preview"
        self.allowed_tools = json.dumps(tools)
        self.allowed_brands = json.dumps(brands)
        self.allowed_regions = json.dumps(regions) if regions else None
        self.brand_list, self.region_list, self.of_user = list(brands), list(regions), of_user


def _preview_token(label: str, tools: list, brands: list, regions: list, of_user=None) -> str:
    raw = json.dumps({"n": label, "t": tools, "b": brands, "r": regions, "u": of_user}, separators=(",", ":"))
    return sign(base64.urlsafe_b64encode(raw.encode()).decode().rstrip("="), APP_SECRET)   # no "=": cookie-safe


def _preview_from_cookie(request: Request):
    value = unsign(request.cookies.get(PREVIEW_COOKIE, ""), APP_SECRET)
    if not value:
        return None
    try:
        d = json.loads(base64.urlsafe_b64decode((value + "=" * (-len(value) % 4)).encode()).decode())
        return VendorPreview(str(d.get("n") or ""), [str(x) for x in d.get("t") or []],
                             [str(x) for x in d.get("b") or []], [str(x) for x in d.get("r") or []],
                             d.get("u"))
    except (ValueError, TypeError, AttributeError):
        return None


def _any_users(db: Session) -> bool:
    return db.scalar(select(func.count()).select_from(User)) > 0


def _user_from_cookie(request: Request):
    """Resolve the signed cookie to a user, or None. The cookie holds either a
    user id or the literal "legacy" for the shared login."""
    value = unsign(request.cookies.get(COOKIE_NAME, ""), APP_SECRET)
    if not value:
        return None
    if value == "legacy":
        return LegacyAdmin() if APP_PASSWORD else None
    uid, _, fp = value.partition(".")
    if not uid.isdigit() or not fp:       # a bare id is a cookie from before 2026-12-05: sign in again
        return None
    db = SessionLocal()
    try:
        user = db.get(User, int(uid))
        if user and user.active and hmac.compare_digest(fp, _password_fp(user.password_hash)):
            db.expunge(user)       # detached copy for the request; never written back
            return user
        return None
    finally:
        db.close()


# Which tool owns which URL prefix. Enforced in the middleware rather than on
# each handler: a tool has a dozen routes and forgetting one is a silent hole.
# Longest prefix wins, so a new tool nested under an existing one still works.
_TOOL_PATHS = [
    ("/reports/sales", "sales"),
    ("/reports/sell-through", "sell_through"),
    ("/reports/items", "items"),
    ("/reports/table", "st_table"),
    ("/reports/weekly", "st_weekly"),
    ("/reports/field", "field"),
    ("/reports/ageing", "ageing"),
    ("/reports/brand-profit", "brand_profit"),
    ("/reports/open-orders", "open_orders"),
    ("/reports/gl/mova", "gl_mova"),
    ("/reports/gl/anker", "gl_anker"),
    ("/brand-profit", "brand_profit_settings"),
    ("/vendor-bills", "vendor_bills"),
    ("/targets", "targets"),
    ("/forecasting", "forecasting"),
    ("/promos", "promos"),
    ("/promo", "promos"),          # /promo/new, /promo/{id}, /promo/{id}/...
    ("/line", "promos"),
    ("/retailer", "promos"),
    ("/claim", "promos"),
    ("/vendor-request", "promos"),
    ("/attachment", "promos"),
    ("/help", "promos"),
]


# Paths every signed-in user, vendors included, may open without an area.
_VENDOR_OPEN_PATHS = ("/", "/updates", "/settings", "/settings/password")


def _tool_for_path(path: str) -> str | None:
    best = None
    for prefix, key in _TOOL_PATHS:
        if (path == prefix or path.startswith(prefix + "/")) and (
                best is None or len(prefix) > len(best[0])):
            best = (prefix, key)
    return best[1] if best else None


@app.middleware("http")
async def require_login(request: Request, call_next):
    path = request.url.path
    if any(path == p or path.startswith(p + "/") for p in _AUTH_EXEMPT_PREFIXES):
        return await call_next(request)

    # Auth off only when there is nothing at all to authenticate against.
    auth_off = False
    if not APP_PASSWORD:
        db = SessionLocal()
        try:
            auth_off = not _any_users(db)
        finally:
            db.close()

    user = None if auth_off else _user_from_cookie(request)
    if user is None and not auth_off:
        return RedirectResponse("/login", status_code=303)

    # Admin viewing the site as a vendor: from here on the request IS that vendor.
    preview = _preview_from_cookie(request) if (auth_off or perms.is_admin(user)) else None
    if preview is not None:
        request.state.real_user = user
        if path == _PREVIEW_STOP:
            request.state.user = user
            return await call_next(request)
        if request.method not in ("GET", "HEAD"):
            return templates.TemplateResponse(request, "denied.html", {
                "message": "You're viewing the site as a vendor, so nothing can be changed. "
                           "Stop the preview (top of the page) to go back to your own account."},
                status_code=403)
        user = preview
    elif auth_off:
        request.state.user = None
        return await call_next(request)
    request.state.user = user

    if (path == "/admin" or path.startswith("/admin/")) and not perms.is_admin(user):
        return templates.TemplateResponse(request, "denied.html",
                                          {"tool": "User management"}, status_code=403)

    tool = _tool_for_path(path)
    # Vendors are allow-listed, not deny-listed: the landing page plus the
    # reports ticked on their account, and nothing else. A path no area claims
    # (a new tool someone forgot to add to _TOOL_PATHS, /api/..., /tools) is
    # refused rather than let through.
    if perms.is_vendor(user) and path not in _VENDOR_OPEN_PATHS and tool is None:
        return templates.TemplateResponse(request, "denied.html",
                                          {"tool": "this page"}, status_code=403)
    if tool and not perms.can_access(user, tool):
        return templates.TemplateResponse(
            request, "denied.html",
            {"tool": perms.AREA_LABELS.get(tool, tool)}, status_code=403)

    response = await call_next(request)
    # Usage log (admin pages): count page opens, not data / asset / JSON calls.
    if (request.method == "GET" and getattr(user, "id", None) and response.status_code == 200
            and response.headers.get("content-type", "").startswith("text/html")):
        area = tool or ("home" if path == "/" else "admin" if path.startswith("/admin") else "other")
        audit.page_view(user.id, area)
    return response


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Standard browser protections on every response (2026-12-05): no framing by other sites
    (clickjacking), no MIME sniffing, no full URLs leaked to other sites, and HTTPS-only
    for a year once a browser has seen the site over HTTPS."""
    response = await call_next(request)
    h = response.headers
    h.setdefault("X-Frame-Options", "SAMEORIGIN")
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if _is_https(request):
        h.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


def current_user(request: Request):
    return getattr(request.state, "user", None)


def previewing(request: Request):
    """The vendor preview in force for this request, else None (for the banner)."""
    u = getattr(request.state, "user", None)
    return u if getattr(u, "is_preview", False) else None


templates.env.globals["previewing"] = previewing


templates.env.globals["current_user"] = current_user
templates.env.globals["perms"] = perms


# ---- My settings (user, 2026-12-04) ----------------------------------------------
# Per person, saved on their account (User.prefs, JSON) so they follow them to any
# computer: default country and which view the home page opens on. Appearance (light /
# dark, palette, glass, hide margin) stays per browser as before; the page just gathers
# those switches in one place. Opened from the profile button at the foot of the rail.
def user_prefs(user) -> dict:
    try:
        p = json.loads(getattr(user, "prefs", None) or "{}")
    except (TypeError, ValueError):
        return {}
    return p if isinstance(p, dict) else {}


def _save_prefs(user_id: int, **changes) -> None:
    """Merge changes into the person's prefs; a None / "" value removes the key."""
    db = SessionLocal()
    try:
        u = db.get(User, user_id)
        if u is None:
            return
        p = user_prefs(u)
        for k, v in changes.items():
            if v in (None, ""):
                p.pop(k, None)
            else:
                p[k] = v
        u.prefs = json.dumps(p, sort_keys=True) if p else None
        db.commit()
    finally:
        db.close()


def pref_region(request: Request) -> str:
    """The person's default country if they may see it, else "" (pages keep their own)."""
    p = user_prefs(current_user(request)).get("region")
    return p if p in _scope(request)[1] else ""


templates.env.globals["pref_region"] = pref_region


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, ok: str = "", err: str = ""):
    user = current_user(request)
    brands, regions = _scope(request)
    p = user_prefs(user)
    return templates.TemplateResponse(request, "settings.html", {
        "me": user, "real": bool(getattr(user, "id", None)), "prefs": p,
        "regions": regions, "region": p.get("region") if p.get("region") in regions else "",
        "views": [{"key": v["key"], "label": v["label"]} for v in _home_views(user)],
        "brands": brands, "reports": nav_reports(request), "tools": nav_tools(request),
        "margin": "margin" in _caps(request), "ok": ok, "err": err})


@app.post("/settings")
async def settings_save(request: Request):
    user = current_user(request)
    if not getattr(user, "id", None):
        return RedirectResponse("/settings?err=account", status_code=303)
    form = await request.form()
    _, regions = _scope(request)
    region = form.get("region", "")
    keys = [v["key"] for v in _home_views(user)]
    view = form.get("home_view", "")
    _save_prefs(user.id, region=region if region in regions else None,
                home_view=view if view in keys else None)
    return RedirectResponse("/settings?ok=saved", status_code=303)


@app.post("/settings/password")
async def settings_password(request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    if not getattr(user, "id", None):
        return RedirectResponse("/settings?err=account", status_code=303)
    form = await request.form()
    u = db.get(User, user.id)
    cur, pw, confirm = form.get("current", ""), form.get("password", ""), form.get("confirm", "")
    if not (u and u.password_hash and verify_password(cur, u.password_hash)):
        audit.log(db, "password_change_failed", request, user=u, detail="wrong current password")
        return RedirectResponse("/settings?err=current#password", status_code=303)
    if len(pw) < 10:
        return RedirectResponse("/settings?err=short#password", status_code=303)
    if pw != confirm:
        return RedirectResponse("/settings?err=match#password", status_code=303)
    u.password_hash = hash_password(pw)
    db.commit()
    audit.log(db, "password_changed", request, user=u)
    resp = RedirectResponse("/settings?ok=password#password", status_code=303)
    _set_session(resp, request, u)          # the new password signs out every other session, not this one
    return resp


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    if _user_from_cookie(request):
        return RedirectResponse("/", status_code=303)
    notice = ("Your password has been set — please sign in."
              if request.query_params.get("msg") == "set" else "")
    return templates.TemplateResponse(request, "login.html",
                                      {"error": "", "notice": notice})


@app.post("/login")
async def login_submit(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    ident = (form.get("username", "") or "").strip()
    pw = form.get("password", "")
    ip = audit.client_ip(request)
    if _login_blocked(ident.lower(), ip):
        audit.log(db, "sign_in_failed", request, email=ident.lower(), detail="too many attempts")
        return templates.TemplateResponse(
            request, "login.html",
            {"error": "Too many sign-in attempts. Wait 15 minutes and try again, "
                      "or use Forgot password.", "notice": ""},
            status_code=429)

    user = db.scalar(select(User).where(User.email == ident.lower()))
    if user and user.active and user.password_hash and verify_password(pw, user.password_hash):
        audit.signed_in(db, user, request)
        token = session_token(user)
    elif (APP_PASSWORD and hmac.compare_digest(ident, APP_USERNAME)
            and hmac.compare_digest(pw, APP_PASSWORD)):
        audit.log(db, "sign_in", request, email=f"{APP_USERNAME} (shared login)")
        token = sign("legacy", APP_SECRET)
    else:
        why = ("no such account" if user is None else "account disabled" if not user.active
               else "no password set yet" if not user.password_hash else "wrong password")
        audit.log(db, "sign_in_failed", request, user=user, email=ident.lower(), detail=why)
        _login_failed(ident.lower(), ip)
        # One message for every failure — a distinct "no such user" would let
        # anyone enumerate who has an account here.
        return templates.TemplateResponse(
            request, "login.html",
            {"error": "Incorrect email or password.", "notice": ""},
            status_code=401)

    resp = RedirectResponse("/", status_code=303)
    _login_fails.pop(("email", ident.lower()), None)
    resp.set_cookie(COOKIE_NAME, token, max_age=COOKIE_MAX_AGE,
                    httponly=True, samesite="lax", secure=_is_https(request))
    return resp


@app.get("/logout")
def logout(request: Request, db: Session = Depends(get_db)):
    user = _user_from_cookie(request)
    if user is not None and getattr(user, "id", None):
        audit.log(db, "sign_out", request, user=user)
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE_NAME)
    return resp


# ---- invites, resets and set-password (public, single-use token) -------------
# Same design as 3PL Portal: only the token's SHA-256 digest, its expiry and its purpose are
# stored; the email goes out through the shared n8n workflow (app/notify.py); the link is
# also shown to the admin, because "the webhook accepted it" is not "it arrived".
def _issue_link(db: Session, user: User, request: Request, *, purpose: str,
                note: str = "", invited_by: str = "", send: bool = True) -> tuple[str, bool]:
    """Mint a single-use link and (optionally) email it. Returns (link, emailed).
    A disabled account gets no token. Minting kills any earlier link for the user."""
    if not user.active:
        return "", False
    ttl = INVITE_TOKEN_TTL_MIN if purpose == notify.INVITE else RESET_TOKEN_TTL_MIN
    raw = make_reset_token()
    user.reset_token_hash = hash_token(raw)
    user.reset_expires_at = datetime.utcnow() + timedelta(minutes=ttl)
    user.reset_purpose = purpose
    db.commit()
    base = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/") or str(request.base_url).rstrip("/")
    link = f"{base}/set-password?token={raw}"
    emailed = send and notify.send_account_link(
        to=user.email, url=link, purpose=purpose, note=note, invited_by=invited_by,
        expires_min=ttl, vendor=user.role == "vendor")
    return link, emailed


def _user_for_token(db: Session, raw: str):
    if not raw:
        return None
    user = db.scalar(select(User).where(User.reset_token_hash == hash_token(raw)))
    if not user or not user.reset_expires_at or user.reset_expires_at < datetime.utcnow():
        return None
    if not user.active:            # a link minted before the account was disabled dies
        return None
    return user


def _purpose_for_token(db: Session, raw: str) -> str:
    """Invite or reset, even for an expired link, so the page words it right. Safe without
    a validity check: the token is 256 random bits, not a guessable address."""
    if not raw:
        return notify.RESET
    user = db.scalar(select(User).where(User.reset_token_hash == hash_token(raw)))
    return (user.reset_purpose if user and user.reset_purpose else notify.RESET)


def user_status(u: User) -> tuple[str, str]:
    """(pill class, label) — shared by the users list and the user form."""
    if not u.active:
        return "pg-red", "disabled"
    if u.password_hash:
        return "pg-green", "active"
    if u.reset_expires_at and u.reset_expires_at > datetime.utcnow():
        return "pg-amber", "invited · link expires " + _short_time(
            u.reset_expires_at.replace(tzinfo=timezone.utc).astimezone(ZoneInfo("Australia/Sydney")))
    return "pg-grey", "not invited yet"


templates.env.globals["user_status"] = user_status


# Mail-bomb guard for /forgot, by address and by client IP: in-process and forgotten on
# restart — it stops someone holding down F5 on a person's inbox, it is not a security
# control. Admin buttons aren't limited: an admin pressing send twice means it.
_FORGOT_WINDOW_S = 15 * 60
_FORGOT_MAX_EMAIL = 3
_FORGOT_MAX_IP = 10
_forgot_hits: dict = {}


def _forgot_allowed(email: str, ip: str) -> bool:
    now = time.monotonic()
    if len(_forgot_hits) > 500:
        _forgot_hits.clear()
    ok = True
    for key, cap in ((f"e:{email}", _FORGOT_MAX_EMAIL), (f"i:{ip}", _FORGOT_MAX_IP)):
        hits = [t for t in _forgot_hits.get(key, []) if now - t < _FORGOT_WINDOW_S]
        if len(hits) >= cap:
            ok = False
        hits.append(now)
        _forgot_hits[key] = hits
    return ok


@app.get("/forgot", response_class=HTMLResponse)
def forgot_form(request: Request):
    return templates.TemplateResponse(request, "forgot_password.html",
                                      {"sent": False, "ttl": notify.in_words(RESET_TOKEN_TTL_MIN)})


@app.post("/forgot", response_class=HTMLResponse)
async def forgot_submit(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    email = (form.get("email", "") or "").strip().lower()
    user = db.scalar(select(User).where(User.email == email)) if email else None
    ip = request.client.host if request.client else "?"
    if user and user.active and _forgot_allowed(email, ip):
        audit.log(db, "reset_requested", request, user=user)
        _issue_link(db, user, request, purpose=notify.RESET)
    # The same page whether or not the address exists, and whether or not we throttled —
    # anything else would tell a stranger who has an account here.
    return templates.TemplateResponse(request, "forgot_password.html",
                                      {"sent": True, "ttl": notify.in_words(RESET_TOKEN_TTL_MIN)})


@app.get("/set-password", response_class=HTMLResponse)
def set_password_form(request: Request, token: str = "", db: Session = Depends(get_db)):
    user = _user_for_token(db, token)
    return templates.TemplateResponse(request, "set_password.html", {
        "token": token, "email": user.email if user else "",
        "invalid": user is None, "error": "", "purpose": _purpose_for_token(db, token)})


@app.post("/set-password", response_class=HTMLResponse)
async def set_password_submit(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    token = form.get("token", "")
    pw = form.get("password", "")
    confirm = form.get("confirm", "")
    user = _user_for_token(db, token)

    ctx = {"token": token, "email": user.email if user else "", "invalid": user is None,
           "purpose": _purpose_for_token(db, token)}
    if user is None:
        return templates.TemplateResponse(request, "set_password.html",
                                          {**ctx, "error": ""}, status_code=400)
    if len(pw) < 10:
        return templates.TemplateResponse(
            request, "set_password.html",
            {**ctx, "error": "Use at least 10 characters."}, status_code=400)
    if pw != confirm:
        return templates.TemplateResponse(
            request, "set_password.html",
            {**ctx, "error": "The two passwords do not match."}, status_code=400)

    purpose = user.reset_purpose or "reset"
    user.password_hash = hash_password(pw)
    user.reset_token_hash = None       # single use
    user.reset_expires_at = None
    user.reset_purpose = None
    audit.log(db, "password_set", request, user=user, commit=False,
              detail="from an invite" if purpose == "invite" else "from a reset link")
    db.commit()
    return RedirectResponse("/login?msg=set", status_code=303)


# live FX (local->USD) for guidance on the new-promo form, cached ~6h, fails soft
_FX_CACHE = {"ts": 0.0, "rates": None}


def get_live_fx():
    now = time.time()
    if _FX_CACHE["rates"] is not None and now - _FX_CACHE["ts"] < 6 * 3600:
        return _FX_CACHE["rates"]
    try:
        with urllib.request.urlopen("https://open.er-api.com/v6/latest/USD", timeout=4) as resp:
            data = json.load(resp)
        aud = data.get("rates", {}).get("AUD")
        nzd = data.get("rates", {}).get("NZD")
        if aud and nzd:
            _FX_CACHE.update(ts=now, rates={"AUD": round(1 / aud, 4),
                                            "NZD": round(1 / nzd, 4)})
    except Exception:
        pass  # leave any prior (stale) value in place; template hides it if None
    return _FX_CACHE["rates"]


def _parse_float(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _parse_date(v):
    return datetime.strptime(v, "%Y-%m-%d").date() if v else None


# ---- landing pages -----------------------------------------------------------
# "/" lists the reports a user may open; "/tools" lists the internal tools.
# Add a tile here when a report or tool is added, its key to perms.REPORT_KEYS /
# TOOL_KEYS and AREA_LABELS, and its URL prefix to _TOOL_PATHS.
REPORTS = [
    {"key": "sales", "group": "sales", "href": "/reports/sales", "title": "Sales Explorer", "icon": "$",
     "blurb": "Macgear revenue by any period, vs last year — build the table however you like."},
    {"key": "items", "group": "sales", "href": "/reports/items", "title": "Item Explorer", "icon": "◎",
     "blurb": "Search any product: sell-through, stock and cover by retailer, with trends and insights."},
    {"key": "st_table", "group": "sell_through", "href": "/reports/table", "title": "Sell-Through Table", "icon": "▦",
     "blurb": "The weekly workbook as a live table — filter, sort, and download to Excel."},
    {"key": "st_weekly", "group": "sell_through", "href": "/reports/weekly", "title": "Weekly Sell-Through", "icon": "▤",
     "blurb": "The consolidated weekly report: sell-through vs sell-in, stock, cover and PO ETAs."},
    {"key": "sell_through", "group": "sell_through", "href": "/reports/sell-through", "title": "Sell-Through Dashboard", "icon": "◔",
     "blurb": "Weekly units, retail value, stock and cover by retailer and product."},
    {"key": "field", "group": "field", "href": "/reports/field", "title": "Field Activity", "icon": "⚑",
     "blurb": "Mova reps: visits, schedule, photos and display compliance (Harvey Norman core range)."},
    {"key": "ageing", "group": "product", "href": "/reports/ageing", "title": "Inventory Ageing", "icon": "◷",
     "blurb": "How old Macgear's stock is, day by day — by brand, product and location, at cost.",
     "vendor_blurb": "How long your products have been in Macgear's warehouses, day by day — units by product and location."},
    {"key": "brand_profit", "group": "product", "href": "/reports/brand-profit", "title": "Brand Profitability", "icon": "◩",
     "blurb": "Net profit by PM and brand after customer rebates, freight, vendor rebates and MDF."},
    {"key": "open_orders", "group": "sales", "href": "/reports/open-orders", "title": "Open Orders", "icon": "⧗",
     "blurb": "What customers have ordered and the warehouse hasn't shipped: value, picking lines, age.",
     "vendor_blurb": "What retailers have ordered and Macgear hasn't shipped yet: units ready to ship and back-ordered."},
    {"key": "gl_mova", "group": "product", "href": "/reports/gl/mova", "title": "GL Accounts — Mova", "icon": "≡",
     "blurb": "Every NetSuite transaction on the Mova recoverable and MDF accrual accounts, with balances."},
    {"key": "gl_anker", "group": "product", "href": "/reports/gl/anker", "title": "GL Accounts — Anker / Eufy / Soundcore", "icon": "≡",
     "blurb": "Every NetSuite transaction on the Anker / Eufy / Soundcore recoverable, claim and CMF accounts."},
]
TOOLS = [
    {"key": "promos", "href": "/promos", "title": "Vendor Promos", "icon": "%",
     "blurb": "Promotional credit claims — customer claims in, vendor credits out."},
    {"key": "vendor_bills", "href": "/vendor-bills", "title": "PDF Bill Upload", "icon": "⇪",
     "blurb": "Amazon Advertising invoices → NetSuite vendor bill import CSV."},
    {"key": "targets", "href": "/targets", "title": "Targets", "icon": "◎",
     "blurb": "Prepare sales targets from last year's actuals, then commit the official set."},
    {"key": "forecasting", "href": "/forecasting", "title": "Forecasting", "icon": "▦",
     "blurb": "Forecast demand by SKU and channel; buy suggestions from live NetSuite stock and sell-through."},
    {"key": "brand_profit_settings", "href": "/brand-profit/settings", "title": "Brand Profitability settings",
     "icon": "⚙", "blurb": "Customer rebates by month, brand exceptions, MDF, GP targets, PMs, freight & vendor rebates."},
]


def _allowed(request: Request) -> list[str]:
    user = current_user(request)
    return perms.effective_access(user) if user else perms.AREA_KEYS   # auth off = local dev


def nav_tools(request: Request) -> list[dict]:
    return [t for t in TOOLS if t["key"] in _allowed(request)]


def nav_reports(request: Request) -> list[dict]:
    # Sales Explorer is all Macgear $: list it only for people who may see them.
    caps = _caps(request)
    mine = [r for r in REPORTS if r["key"] in _allowed(request)
            and (r["key"] != "sales" or "sell_in_value" in caps)
            and (r["key"] != "brand_profit" or "margin" in caps)]
    # Vendors read their own description where the staff one talks about $ or cost (2026-12-05).
    if perms.is_vendor(current_user(request)):
        mine = [{**r, "blurb": r.get("vendor_blurb", r["blurb"])} for r in mine]
    return mine


# Menu sections for the reports (user, 2026-12-04): each REPORTS entry's "group", in this
# order, items in REPORTS order. A report with no / an unknown group lands in "More reports".
NAV_GROUPS = [
    ("sales", "Sales reporting"),
    ("sell_through", "Sell-through reporting"),
    ("product", "Product reporting"),
    ("field", "Field"),
]


def nav_groups(request: Request) -> list[dict]:
    known = {k for k, _ in NAV_GROUPS}
    mine = nav_reports(request)
    out = [{"key": k, "title": t, "items": [r for r in mine if r.get("group") == k]} for k, t in NAV_GROUPS]
    other = [r for r in mine if r.get("group") not in known]
    if other:
        out.append({"key": "more", "title": "More reports", "items": other})
    return [g for g in out if g["items"]]


def my_updates(request: Request) -> list[dict]:
    """The update log entries this user may see (areas as the side menu lists them)."""
    user = current_user(request)
    areas = {r["key"] for r in nav_reports(request)} | {t["key"] for t in nav_tools(request)}
    if user is None or perms.is_admin(user):
        areas.add("admin")
    return updates.visible(updates.load(), areas)


def updates_latest(request: Request) -> str:
    """The newest What's new FEATURE this user may see: the side menu's dot lights for those
    only, not for release notes."""
    u = [e for e in my_updates(request) if e.get("feature")]
    return u[0]["date"].isoformat() if u else ""


@app.get("/updates", response_class=HTMLResponse)
def updates_page(request: Request):
    entries = my_updates(request)
    return templates.TemplateResponse(request, "updates.html", {
        "features": [e for e in entries if e.get("feature")],
        "notes": [e for e in entries if not e.get("feature")]})


templates.env.globals["updates_latest"] = updates_latest
templates.env.globals["nav_tools"] = nav_tools
templates.env.globals["nav_reports"] = nav_reports
templates.env.globals["nav_groups"] = nav_groups


def _home_views(user) -> list[dict]:
    """The sales panel's views for this person: their accounts (as an account manager), their
    brands (as a PM) — linked on /admin/users — then everyone. First = the default."""
    out = []
    if user is not None and getattr(user, "ns_rep_id", None):
        out.append({"key": "am", "label": "My accounts", "f": {"rep": user.ns_rep_id}})
    if user is not None and getattr(user, "pm_name", None):
        out.append({"key": "pm", "label": "My brands", "f": {"pm": user.pm_name}})
    if out:
        out.append({"key": "all", "label": "All Macgear", "f": None})
    return out


def _view_as(who: str) -> dict | None:
    """An admin's "View as" (rep:<id> | pm:<name>) -> a pseudo view, or None."""
    kind, _, val = (who or "").partition(":")
    if kind == "rep" and val.lstrip("-").isdigit():
        return {"key": who, "label": "", "f": {"rep": int(val)}}
    if kind == "pm" and val.strip():
        return {"key": who, "label": "", "f": {"pm": val.strip()}}
    return None


@app.get("/", response_class=HTMLResponse)
def home(request: Request, view: str = "", m: str = "", who: str = ""):
    """Home: internal sales (sell_in_value capability only — Macgear's sales $
    never reach a vendor), a sell-through snapshot for anyone with a sell-through
    report, then the report and tool cards.
    view = am | pm | all: a linked account manager / PM opens on their own sales (user,
    2026-12-01), remembered in a cookie. m=prev = the sales panel as at the end of last
    month (for the first days of a month); open orders and sell-through stay current."""
    user = current_user(request)
    caps = _screen_caps(request)
    brands, regions = _scope(request)
    views = _home_views(user)
    keys = [v["key"] for v in views]
    saved = user_prefs(user).get("home_view")
    chosen = view if view in keys else (saved if saved in keys else request.cookies.get("home_view", ""))
    chosen = chosen if chosen in keys else (keys[0] if keys else "")
    f = next((v["f"] for v in views if v["key"] == chosen), None)
    # admins (and local runs with sign-in off) can see the page as any account manager / PM
    can_view_as = user is None or user.role == "admin"
    as_view = _view_as(who) if can_view_as and "sell_in_value" in caps else None
    if as_view:
        f, chosen = as_view["f"], ""
    today = sales_today()
    prev = m == "prev"
    asof = today.replace(day=1) - timedelta(days=1) if prev else today
    ctx = {"reports": nav_reports(request), "tools": nav_tools(request),
           "first_name": ((user.name or "").split() or [""])[0] if user is not None else "",
           "sales": None, "sales_error": "", "sales_fresh": "", "margin": "margin" in caps,
           "st": None, "st_week": "", "scoped": brands is not None, "oo": None,
           "views": [{"key": v["key"], "label": v["label"]} for v in views], "view": chosen,
           "prev": prev, "prev_month": (today.replace(day=1) - timedelta(days=1)).strftime("%B"),
           "this_month": today.strftime("%B"), "who": who if as_view else "", "view_as": None}
    try:
        if can_view_as and "sell_in_value" in caps:
            ctx["view_as"] = _people_choices(None)
        if f and "sell_in_value" in caps:
            ctx["scope_label"] = (f"{sales_explorer.names()['rep'].get(f['rep'], 'Account manager')}'s accounts"
                                  if "rep" in f else f"{f['pm']}'s brands")
        if "sell_in_value" in caps:
            ctx["sales"] = sales.summary(asof, "margin" in caps, f)
            ctx["sales_fresh"] = _sales_fresh()
        allowed = _allowed(request)
        if "items" in allowed or "sell_through" in allowed or "st_table" in allowed:
            st = {}
            for r in regions:
                board = items.leaderboard_for(brands, r)
                its = board["items"]
                if not its:
                    continue
                n = len(board["weeks"])
                spark = [sum(i["spark"][k] for i in its) for k in range(n)]
                top = sorted([i for i in its if i["units"] > 0], key=lambda i: (-i["units"], i["code"]))[:5]
                st[r] = {"units": spark[-1], "prev": spark[-2] if n > 1 else 0, "spark": spark,
                         "top": [{"code": i["code"], "name": i["name"], "units": i["units"]} for i in top]}
                ctx["st_week"] = _weekfmt(board["weeks"][-1])
            ctx["st"] = st or None
        if "open_orders" in allowed:
            try:
                oo = open_orders.for_user(brands, regions, "sell_in_value" in caps)
                if perms.is_vendor(user):      # vendors: customer orders only (user, 2026-12-04)
                    oo = open_orders.customer_only(oo)
                ctx["oo"] = {"regions": open_orders.summary(oo), "money": oo["money"],
                             "as_at": _sydney_short((oo.get("as_at") or {}).get("loaded"))}
            except open_orders.NotLoaded:
                pass
    except warehouse.WarehouseUnavailable as e:
        ctx["sales_error"] = _warehouse_error(e)
    resp = templates.TemplateResponse(request, "home.html", ctx)
    if view and view in keys:
        if getattr(user, "id", None) and view != saved:
            _save_prefs(user.id, home_view=view)          # My settings shows the same choice
        resp.set_cookie("home_view", view, max_age=365 * 24 * 3600, httponly=True, samesite="lax",
                        secure=_is_https(request))
    return resp


def _sales_fresh() -> str:
    """The newest NetSuite change in the sales data, as '16 Nov 7:47am' Sydney time."""
    fresh = warehouse.cached(("sales_fresh",), ttl=sales.SALES_TTL, build=lambda: warehouse.query(
        "select max(last_modified) from reporting.fact_sales_line where date_key >= %s",
        (int((date.today() - timedelta(days=7)).strftime("%Y%m%d")),))[0][0])
    return _short_time(_brisbane_to_sydney(fresh))


def _brisbane_to_sydney(dt):
    """NetSuite's Last Modified carries no zone. The 15-minute Zone exports stamp
    it in Brisbane time (no daylight saving), an hour behind Sydney in summer —
    read as Sydney it looked an hour stale. Manual exports stamp Sydney time, but
    the newest change is always from a scheduled run."""
    if not dt:
        return dt
    return dt.replace(tzinfo=ZoneInfo("Australia/Brisbane")).astimezone(ZoneInfo("Australia/Sydney"))


def _sydney_short(iso) -> str:
    """An ISO timestamp with a zone (e.g. an S3 upload time) as '19 Nov 7:49am' Sydney."""
    if not iso:
        return ""
    return _short_time(datetime.fromisoformat(iso).astimezone(ZoneInfo("Australia/Sydney")))


def _short_time(dt) -> str:
    """'15 Oct 3:01pm'. NetSuite's Last Modified is the exporting user's local
    time (Sydney or Brisbane), shown as-is."""
    if not dt:
        return "—"
    return f"{dt.day} {dt:%b} {dt.hour % 12 or 12}:{dt:%M}{'am' if dt.hour < 12 else 'pm'}"


def sales_today() -> date:
    """'Today' in Sydney — the server runs UTC, which is yesterday until 10–11am.
    REPORT_TODAY=YYYY-MM-DD pretends it's another day (local testing only, e.g.
    to see Monday's receipt strip before the files arrive)."""
    fake = os.environ.get("REPORT_TODAY", "")
    if fake:
        return date.fromisoformat(fake)
    return datetime.now(ZoneInfo("Australia/Sydney")).date()


@app.get("/targets", response_class=HTMLResponse)
def targets_page(request: Request):
    return templates.TemplateResponse(request, "targets.html", {})


@app.get("/forecasting", response_class=HTMLResponse)
def forecasting_page(request: Request):
    return templates.TemplateResponse(request, "forecasting.html", {})


@app.get("/tools", response_class=HTMLResponse)
def tools_home(request: Request):
    return templates.TemplateResponse(request, "tools.html", {"tools": nav_tools(request)})


# ---- reports -----------------------------------------------------------------
def _scope(request: Request):
    """The rows this user may see: (brands, or None for all; regions)."""
    user = current_user(request)
    if user is None:                     # auth off = local dev
        return None, list(perms.REGIONS)
    return perms.effective_brands(user), perms.effective_regions(user)


@app.get("/reports/sell-through", response_class=HTMLResponse)
def report_sell_through(request: Request):
    brands, regions = _scope(request)
    error = ""
    data = None
    try:
        data = sell_through.for_user(brands, regions)
    except warehouse.WarehouseUnavailable as e:
        error = f"The reporting warehouse could not be reached ({e})."
    return templates.TemplateResponse(request, "report_sell_through.html", {
        "data": data, "error": error, "scoped": brands is not None})


@app.get("/reports/weekly", response_class=HTMLResponse)
def report_weekly(request: Request):
    _, regions = _scope(request)
    return templates.TemplateResponse(request, "st_weekly.html", {
        "regions": regions, "sell_in": "sell_in" in _caps(request)})


@app.get("/reports/weekly/data.json")
def report_weekly_data(request: Request):
    """The page's whole dataset for this user's scope; the browser filters it."""
    brands, regions = _scope(request)
    try:
        return JSONResponse(st_weekly.for_user(brands, regions, "sell_in" in _caps(request)),
                            headers={"Cache-Control": "private, no-cache"})
    except warehouse.WarehouseUnavailable as e:
        return JSONResponse({"error": _warehouse_error(e)}, status_code=503)


@app.get("/reports/weekly/stores.json")
def report_weekly_stores(request: Request, region: str = "", retailer: str = "", code: str = ""):
    """Store-level rows on demand: one retailer's stores, or one product's stores."""
    brands, regions = _scope(request)
    if region not in regions:
        return JSONResponse({"error": "no access"}, status_code=403)
    try:
        return JSONResponse(st_weekly.stores_for(brands, region, retailer, code),
                            headers={"Cache-Control": "private, no-cache"})
    except warehouse.WarehouseUnavailable as e:
        return JSONResponse({"error": _warehouse_error(e)}, status_code=503)


@app.get("/reports/ageing", response_class=HTMLResponse)
def report_ageing(request: Request):
    """Inventory ageing at cost, scoped by brand and region in SQL. Vendors (user,
    2026-12-05) get units only: ageing.units_only overwrites every value with units
    before the payload leaves the server (company policy: no stock value to vendors)."""
    brands, regions = _scope(request)
    vendor = perms.is_vendor(current_user(request))
    data, error = None, ""
    try:
        data = ageing.for_user(brands, regions)
        if vendor:
            data = ageing.units_only(data)
    except ageing.NotLoaded:
        error = ("Inventory ageing isn't in the reporting warehouse yet. The daily NetSuite ageing report "
                 "has to be loaded there first (Sell Through/ageing_intake.py).")
    except warehouse.WarehouseUnavailable as e:
        error = _warehouse_error(e)
    return templates.TemplateResponse(request, "ageing.html", {
        "data": data, "error": error, "regions": regions, "units_only": vendor,
        "items_link": "items" in _allowed(request)})


@app.get("/reports/open-orders", response_class=HTMLResponse)
def report_open_orders(request: Request, region: str = ""):
    """Open sales orders. Brand / region scope in SQL; $ only with sell_in_value (NULL in SQL
    otherwise). Vendors (user, 2026-12-04) get their own page: customer orders only, unit
    totals by retailer x product — no order numbers, accounts, dates or $ reach them."""
    brands, _ = _scope(request)
    region, regions = _region(request, region)
    if perms.is_vendor(current_user(request)):
        vdata, error = None, ""
        try:
            vdata = open_orders.vendor_view(open_orders.for_user(brands, regions, False))
        except open_orders.NotLoaded:
            error = "Open orders aren't available yet."
        except warehouse.WarehouseUnavailable as e:
            error = _warehouse_error(e)
        return templates.TemplateResponse(request, "open_orders_vendor.html", {
            "data": vdata, "error": error, "regions": regions, "region": region,
            "as_at": _sydney_short(((vdata or {}).get("as_at") or {}).get("loaded")),
            "items_link": "items" in _allowed(request)})
    money = "sell_in_value" in _caps(request)
    data, error = None, ""
    try:
        data = open_orders.for_user(brands, regions, money)
    except open_orders.NotLoaded:
        error = ("Open orders aren't in the reporting warehouse yet (the NetSuite export "
                 "DW_open_sales_orders, loaded by Sell Through/netsuite_intake.py).")
    except warehouse.WarehouseUnavailable as e:
        error = _warehouse_error(e)
    return templates.TemplateResponse(request, "open_orders.html", {
        "data": data, "error": error, "regions": regions, "region": region, "money": money,
        "items_link": "items" in _allowed(request)})


# ---- GL Accounts (app/gl_accounts.py, built 2026-11-20) ----------------------------------
def _gl_args(request: Request, slug: str, region: str, frm: str, to: str):
    group = gl_accounts.BY_SLUG.get(slug)
    if group is None:
        raise HTTPException(status_code=404)
    region, regions = _region(request, region)
    today = sales_today()
    last = gl_accounts.parse_month(to, date(today.year, today.month, 1))
    first = gl_accounts.parse_month(frm, gl_accounts.fy_start(today))
    if first > last:
        first, last = last, first
    return group, region, regions, first, last, today


@app.get("/reports/gl/{slug}", response_class=HTMLResponse)
def report_gl(request: Request, slug: str, region: str = "", frm: str = "", to: str = ""):
    """The transactions on one group of balance-sheet accounts (Mova, or Anker / Eufy /
    Soundcore) — staff only, each group its own area key (gl_mova / gl_anker, matched on the
    URL prefix in the middleware). Region scope applies; brand scope doesn't (accounts are
    the scope)."""
    group, region, regions, first, last, today = _gl_args(request, slug, region, frm, to)
    data = v = None
    error = ""
    try:
        data = gl_accounts.for_user(group, regions)
        v = gl_accounts.view(group, data, region, first, last)
    except gl_accounts.NotLoaded:
        error = ("GL lines aren't in the reporting warehouse yet (the NetSuite export "
                 "DW_gl_lines, loaded by Sell Through/netsuite_intake.py).")
    except warehouse.WarehouseUnavailable as e:
        error = _warehouse_error(e)
    ns = os.environ.get("NETSUITE_ACCOUNT_ID", "")
    return templates.TemplateResponse(request, "gl_accounts.html", {
        "g": gl_accounts.GROUPS[group], "slug": slug, "v": v, "data": data, "error": error,
        "region": region, "regions": regions, "first": first, "last": last,
        "months": gl_accounts.month_options(today, v["first_month"] if v else None),
        "fy_start": gl_accounts.fy_start(today), "this_month": date(today.year, today.month, 1),
        "ns_link": lambda tid: gl_accounts.netsuite_link(ns, tid)})


@app.get("/reports/gl/{slug}/export.xlsx")
def report_gl_export(request: Request, slug: str, region: str = "", frm: str = "", to: str = ""):
    group, region, regions, first, last, _ = _gl_args(request, slug, region, frm, to)
    try:
        v = gl_accounts.view(group, gl_accounts.for_user(group, regions), region, first, last)
    except (gl_accounts.NotLoaded, warehouse.WarehouseUnavailable) as e:
        raise HTTPException(status_code=503, detail=str(e))
    body = gl_accounts.to_xlsx(group, region, first, last, v)
    fname = f"GL_{slug}_{region}_{first:%Y%m}-{last:%Y%m}.xlsx"
    return Response(body, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


def _caps(request: Request) -> set:
    user = current_user(request)
    return set(perms.CAP_KEYS) if user is None else perms.effective_caps(user)


# Hide margin on screen (user, 2026-12-04): people with the margin capability often share
# their screen, so the eye button in the top bar (_theme_btn.html) sets this cookie in their
# browser and net profit drops off the on-screen pages. Presentation only: the capability is
# unchanged, Excel downloads keep margin, and the nav still lists Brand Profitability.
HIDE_MARGIN_COOKIE = "hide_margin"


def margin_hidden(request: Request) -> bool:
    return request.cookies.get(HIDE_MARGIN_COOKIE) == "1"


def _screen_caps(request: Request) -> set:
    """_caps for what is drawn on screen: without "margin" while it is hidden."""
    caps = _caps(request)
    return caps - {"margin"} if margin_hidden(request) else caps


def margin_toggle(request: Request):
    """For the top-bar eye button: None if the user has no margin to hide, else hidden?"""
    return margin_hidden(request) if "margin" in _caps(request) else None


templates.env.globals["margin_toggle"] = margin_toggle


def _region(request: Request, wanted: str) -> tuple[str, list[str]]:
    """The requested region if the user may see it, else their default country from My
    settings (user, 2026-12-04), else their first one (Australia)."""
    _, regions = _scope(request)
    if wanted in regions:
        return wanted, regions
    pref = user_prefs(current_user(request)).get("region")
    return (pref if pref in regions else regions[0]), regions


def _warehouse_error(e) -> str:
    return f"The reporting warehouse could not be reached ({e})."


# ---- Brand Profitability (app/brand_profit/, built 2026-11-17) -------------------------
def _bp_args(request: Request, region: str, fy: int | None, period: str):
    region, regions = _region(request, region)
    today = sales_today()
    fy = fy or bp_data.calc.fy_of(date(today.year, today.month, 1))
    lines = bp_data.sales_lines(region, fy)
    period = period or bp_data.default_period(lines, today)
    return region, regions, fy, period


@app.get("/reports/brand-profit", response_class=HTMLResponse)
def report_brand_profit(request: Request, region: str = "", fy: int | None = None, period: str = "",
                        pm: str = ""):
    """PM -> brand -> customer net profit, the CYA workbook's method. Needs the margin capability
    (route-checked) on top of the brand_profit area; staff only."""
    if "margin" not in _caps(request):
        return templates.TemplateResponse(request, "denied.html",
                                          {"tool": "Brand Profitability (needs the Margin capability)"},
                                          status_code=403)
    if margin_hidden(request):
        return templates.TemplateResponse(request, "margin_hidden.html", {})
    brands, _ = _scope(request)
    ctx = {"rep": None, "error": "", "regions": [], "can_edit": "brand_profit_settings" in _allowed(request)}
    try:
        region, regions, fy, period = _bp_args(request, region, fy, period)
        ctx["rep"] = bp_data.report(region, fy, period, brands, pm)
        today = sales_today()
        ctx["current_fy"] = bp_data.calc.fy_of(date(today.year, today.month, 1))
        ctx["regions"] = regions
    except warehouse.WarehouseUnavailable as e:
        ctx["error"] = _warehouse_error(e)
    except bp_data.db.NotConfigured:
        ctx["error"] = "The brand profitability settings database isn't configured (BRAND_PROFIT_DB_URL / TARGETS_DB_URL)."
    except ValueError as e:
        ctx["error"] = f"That period isn't valid ({e})."
    return templates.TemplateResponse(request, "brand_profit.html", ctx)


@app.get("/reports/brand-profit/gl.json")
def report_brand_profit_gl(request: Request, region: str = "", fy: int | None = None, period: str = "",
                           brand: str = ""):
    """The freight / vendor-rebate GL lines behind one brand's figures."""
    if "margin" not in _screen_caps(request):
        return JSONResponse({"error": "no access"}, status_code=403)
    brands, _ = _scope(request)
    if brands is not None and bp_data.calc.norm_brand(brand) not in {bp_data.calc.norm_brand(b) for b in brands}:
        return JSONResponse({"error": "no access"}, status_code=403)
    region, _, fy, period = _bp_args(request, region, fy, period)
    months, _ = bp_data.period_months(fy, period)
    rows = bp_data.gl_detail(region, fy, months, brand)
    return JSONResponse([{**r, "month": r["month"].isoformat()} for r in rows])


@app.get("/reports/brand-profit/export.xlsx")
def report_brand_profit_xlsx(request: Request, region: str = "", fy: int | None = None, period: str = "",
                             pm: str = ""):
    if "margin" not in _caps(request):
        return JSONResponse({"error": "no access"}, status_code=403)
    brands, _ = _scope(request)
    region, _, fy, period = _bp_args(request, region, fy, period)
    rep = bp_data.report(region, fy, period, brands, pm)
    name = f"Brand profitability {region} {rep['label']}{' ' + rep['pm_label'] if rep['pm'] else ''}.xlsx"
    return Response(bp_export.to_xlsx(rep),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/brand-profit/settings", response_class=HTMLResponse)
def brand_profit_settings(request: Request, region: str = "", tab: str = "base", ok: str = "", err: str = ""):
    region, regions = _region(request, region)
    ctx = {"region": region, "regions": regions, "tab": tab, "ok": ok, "err": err, "view": None,
           "pick": {"heads": [], "stores": [], "brands": [], "categories": []},
           "kind_labels": bp_settings.KIND_LABELS, "error": ""}
    try:
        ctx["view"] = bp_data.settings_view(region)
    except bp_data.db.NotConfigured:
        ctx["error"] = "The settings database isn't configured (BRAND_PROFIT_DB_URL / TARGETS_DB_URL)."
    try:
        ctx["pick"] = bp_data.pickers(region)
    except warehouse.WarehouseUnavailable as e:
        ctx["err"] = ctx["err"] or (_warehouse_error(e) + " Customer and brand pickers are empty.")
    return templates.TemplateResponse(request, "brand_profit_settings.html", ctx)


def _weekfmt(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.day} {d:%b %Y} (wk {d.isocalendar().week})"


templates.env.filters["weekfmt"] = _weekfmt
templates.env.filters["bp_month"] = lambda iso: date.fromisoformat(str(iso)[:10]).strftime("%b %Y")


_ST_AREAS = ("sell_through", "items", "st_table", "st_weekly")


def st_status(request: Request):
    """Receipt strip data (templates/_st_status.html) for this user's scope, or
    None when they have no sell-through report or the warehouse is down."""
    if not any(a in _allowed(request) for a in _ST_AREAS):
        return None
    brands, regions = _scope(request)
    try:
        return receipts.status(brands, regions, sales_today())
    except warehouse.WarehouseUnavailable:
        return None


templates.env.globals["st_status"] = st_status
templates.env.filters["datefmt"] = lambda iso: f"{date.fromisoformat(iso).day} {date.fromisoformat(iso):%b %Y}"


# ---- cache warm-up --------------------------------------------------------------
def _warm_tasks() -> list:
    """The views most people open first, for the all-brands scope, in the order
    they're wanted — each a callable built on its own."""
    t, regions = sales_today(), list(perms.REGIONS)

    def st_table_latest(region):
        opts = st_table.options(None, region)
        if opts["weeks"]:
            st_table.build_for(None, region, "retailer", date.fromisoformat(opts["weeks"][0]),
                               12, "", "")

    def field_dashboard():
        for load in (field.display_rows, field.visits, field.schedule, field.photos,
                     field.stores, field.unmapped_questions):
            load()

    def weekly_stores(region):
        for retailer in st_weekly.store_retailers(None, region):
            st_weekly.stores_for(None, region, retailer)

    tasks = [lambda: sales.summary(t, True)]
    tasks += [lambda r=r: sales_explorer.cubes(r, t) for r in perms.REGIONS]
    tasks += [lambda: st_weekly.for_user(None, regions, True),
              lambda: ageing.for_user(None, regions),
              lambda: open_orders.for_user(None, regions, True),
              lambda: sell_through.for_user(None, regions),
              items._units_by_item,
              lambda: receipts.status(None, regions, t),
              field_dashboard]
    tasks += [lambda r=r: sales_explorer.options(r, t) for r in perms.REGIONS]
    tasks += [lambda r=r: items.leaderboard_for(None, r) for r in perms.REGIONS]
    tasks += _warm_people_tasks(t)
    tasks += [lambda r=r: st_table_latest(r) for r in perms.REGIONS]
    # Weekly Sell-Through's store data last: the slowest (~10-20 s per retailer)
    tasks += [lambda r=r: weekly_stores(r) for r in perms.REGIONS]
    return tasks


def _warm_people_tasks(t) -> list:
    """Each active person's home page as they first see it — their own scope (brands /
    regions), their default view (My accounts / My brands) and margin or not (user,
    2026-12-04: the first visit after a redeploy was slow for anyone not on the all-brands
    view). One task per distinct combination: people who see the same page share it."""
    db = SessionLocal()
    try:
        people = []
        for u in db.scalars(select(User).where(User.active.is_(True))):
            caps, allowed = perms.effective_caps(u), set(perms.effective_access(u))
            views = _home_views(u)
            people.append((perms.effective_brands(u), perms.effective_regions(u),
                           "sell_in_value" in caps, "margin" in caps,
                           next((v["f"] for v in views if v["key"] == user_prefs(u).get("home_view")),
                                views[0]["f"] if views else None),
                           bool(allowed & {"items", "sell_through", "st_table"}), "open_orders" in allowed))
    finally:
        db.close()

    def home_page(brands, regions, money, margin, f, st, oo):
        if money:
            sales.summary(t, margin, f)
        if st:
            for r in regions:
                items.leaderboard_for(brands, r)
        if oo:
            try:
                open_orders.for_user(brands, regions, money)
            except open_orders.NotLoaded:
                pass

    seen, tasks = set(), []
    for p in people:
        key = repr(p)
        if key not in seen:
            seen.add(key)
            tasks.append(lambda p=p: home_page(*p))
    return tasks


def _warm_reports():
    """Build the views most people open first so the first visit after a restart is
    instant. A few at a time (it took several minutes one by one, and anyone opening
    a page not yet built waited the whole cold build), leaving one warehouse slot for
    people's own requests. One view failing doesn't stop the rest. Vendor and
    brand-limited scopes stay warm once used (warehouse.refresh_due)."""
    from concurrent.futures import ThreadPoolExecutor

    def run(task):
        try:
            task()
        except Exception as e:
            warehouse.log.warning("warm-up step failed: %s", e)

    with ThreadPoolExecutor(max_workers=max(1, min(3, warehouse.MAX_CONNECTIONS - 1)),
                            thread_name_prefix="warm") as pool:
        list(pool.map(run, _warm_tasks()))


def deployment_problems(public_base_url: str, secret: str, shared_password: str,
                        has_users: bool) -> list[str]:
    """Reasons a DEPLOYED instance must not start. PUBLIC_BASE_URL is the marker
    of a deployment (it's required there for set-password links); local dev never
    sets it, so local runs are unaffected."""
    if not public_base_url:
        return []
    problems = []
    if not secret:
        problems.append("APP_SECRET is not set — sign-in cookies would be signed with the "
                        "built-in development secret and could be forged.")
    if not shared_password and not has_users:
        problems.append("APP_PASSWORD is blank and there are no user accounts — sign-in "
                        "would be switched off entirely.")
    return problems


def _check_deployment():
    db = SessionLocal()
    try:
        has_users = _any_users(db)
    finally:
        db.close()
    problems = deployment_problems(os.environ.get("PUBLIC_BASE_URL", ""),
                                   os.environ.get("APP_SECRET", ""), APP_PASSWORD, has_users)
    if problems:
        raise RuntimeError("Refusing to start: " + " ".join(problems))


@asynccontextmanager
async def _lifespan(app):
    _check_deployment()
    # Tests and machines without a warehouse URL skip the warm-up entirely.
    if os.environ.get("REPORTING_DB_URL"):
        warehouse.watch(sales.data_version, sales.SALES_CACHE_PREFIXES, drop_first=bp_np.SALES_DROP)
        warehouse.watch(field.data_version, field.CACHE_PREFIXES)
        warehouse.start_refresher(lambda: _warm_reports())
        forecasting_sync.start()     # product / stock / sell-through into the forecasting schema
    yield


# ---- Item Explorer -------------------------------------------------------------
# Product images live on disk, one file per item code. Images aren't confidential
# (they're on the retailers' sites) but the route still checks the item is in
# the user's scope, like everything else here.
ITEM_IMG_DIR = os.path.join(os.path.dirname(HERE), "data", "item_images")
_IMG_TYPES = {".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}


def _img_name(code: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in code)


def _img_path(code: str) -> str | None:
    base = os.path.join(ITEM_IMG_DIR, _img_name(code))
    for ext in _IMG_TYPES:
        if os.path.exists(base + ext):
            return base + ext
    return None


@app.get("/reports/items", response_class=HTMLResponse)
def report_items(request: Request, region: str = ""):
    brands, _ = _scope(request)
    region, regions = _region(request, region)
    board, error = {"weeks": [], "items": []}, ""
    try:
        board = items.leaderboard_for(brands, region)
    except warehouse.WarehouseUnavailable as e:
        error = _warehouse_error(e)
    have = set(os.listdir(ITEM_IMG_DIR)) if os.path.isdir(ITEM_IMG_DIR) else set()
    stems = {os.path.splitext(n)[0] for n in have}
    images = [i["code"] for i in board["items"] if _img_name(i["code"]) in stems]
    return templates.TemplateResponse(request, "items.html", {
        "board": board, "region": region, "regions": regions, "error": error, "images": images})


@app.get("/reports/items/search")
def report_items_search(request: Request, q: str = "", limit: int = 12):
    brands, _ = _scope(request)
    try:
        return JSONResponse(items.search(q, brands, limit=max(1, min(limit, 50))))
    except warehouse.WarehouseUnavailable:
        return JSONResponse([], status_code=503)


@app.get("/reports/items/i/{code:path}", response_class=HTMLResponse)
def report_item(request: Request, code: str, region: str = "", weeks: int = 26):
    brands, _ = _scope(request)
    region, regions = _region(request, region)
    weeks = weeks if weeks in (4, 13, 26, 52) else 26
    caps = _screen_caps(request)
    try:
        h, d = items.item_for(code, brands, region, weeks, caps)
        board = items.leaderboard_for(brands, region) if h else None
    except warehouse.WarehouseUnavailable as e:
        return templates.TemplateResponse(request, "denied.html",
                                          {"message": _warehouse_error(e)}, status_code=503)
    if h is None:                      # not found and out-of-scope look the same
        return templates.TemplateResponse(request, "denied.html",
                                          {"message": f"No item {code} in your reports."}, status_code=404)
    img = _img_path(h["code"])
    oo = None
    vendor = perms.is_vendor(current_user(request))
    if "open_orders" in _allowed(request):
        try:
            data = open_orders.for_user(brands, regions, "sell_in_value" in caps)
            # a vendor gets retailer totals, never order numbers or accounts (user, 2026-12-04)
            oo = (open_orders.item_open_vendor(data, h["code"], region) if vendor
                  else open_orders.item_open(data, h["code"], region))
        except (open_orders.NotLoaded, warehouse.WarehouseUnavailable):
            pass
    return templates.TemplateResponse(request, "item.html", {
        "oo": oo,
        "h": {k: v for k, v in h.items()
              if k not in ("item_key", "ns_item_id") and not (vendor and k == "pm")}, "d": d,
        "region": region, "regions": regions, "weeks": weeks, "caps": sorted(caps),
        "cur": "NZD" if region == "NZ" else "AUD", "rank": items.ranks(h["code"], h["brand"], board),
        "initials": "".join(w[0] for w in (h["name"] or "?").split()[:2]).upper(),
        "has_image": img is not None, "image_ver": int(os.path.getmtime(img)) if img else 0,
        "can_upload": perms.is_admin(current_user(request)) or current_user(request) is None})


@app.get("/reports/items/img/{code:path}")
def report_item_image(request: Request, code: str):
    brands, _ = _scope(request)
    path = _img_path(code)
    if path is None:
        return Response(status_code=404)
    try:
        if items.item_for(code, brands, perms.REGIONS[0], 4, set())[0] is None:
            return Response(status_code=404)
    except warehouse.WarehouseUnavailable:
        return Response(status_code=503)
    return FileResponse(path, media_type=_IMG_TYPES[os.path.splitext(path)[1]],
                        headers={"Cache-Control": "private, max-age=3600"})


@app.post("/reports/items/img/{code:path}")
async def report_item_image_upload(request: Request, code: str, image: UploadFile = File(...)):
    user = current_user(request)
    if user is not None and not perms.is_admin(user):
        return templates.TemplateResponse(request, "denied.html",
                                          {"tool": "image upload"}, status_code=403)
    ext = os.path.splitext(image.filename or "")[1].lower().replace(".jpeg", ".jpg")
    data = await image.read()
    if ext not in _IMG_TYPES or not data or len(data) > 5 * 1024 * 1024:
        return Response("Upload a JPG, PNG or WebP under 5 MB.", status_code=400)
    os.makedirs(ITEM_IMG_DIR, exist_ok=True)
    old = _img_path(code)
    if old:
        os.remove(old)
    with open(os.path.join(ITEM_IMG_DIR, _img_name(code) + ext), "wb") as fh:
        fh.write(data)
    return RedirectResponse(str(request.url_for("report_item", code=code)), status_code=303)


# ---- Sell-Through Table --------------------------------------------------------
def _table_args(request: Request, region, grain, week, prior, brand, retailer):
    brands, _ = _scope(request)
    region, regions = _region(request, region)
    opts = st_table.options(brands, region)
    week = week if week in opts["weeks"] else (opts["weeks"][0] if opts["weeks"] else "")
    prior = prior if prior in (4, 8, 12, 26, 52) else 12
    brand = brand if brand in opts["brands"] else ""
    if len(opts["brands"]) == 1:
        brand = opts["brands"][0]
    retailer = retailer if retailer in opts["retailers"] else ""
    grain = grain if grain in st_table.GRAINS else "retailer"
    f = {"region": region, "grain": grain, "week": week, "prior": prior,
         "brand": brand, "retailer": retailer}
    return brands, regions, opts, f


@app.get("/reports/table", response_class=HTMLResponse)
def report_table(request: Request, region: str = "", grain: str = "retailer", week: str = "",
                 prior: int = 12, brand: str = "", retailer: str = ""):
    try:
        brands, regions, opts, f = _table_args(request, region, grain, week, prior, brand, retailer)
        t = st_table.build_for(brands, f["region"], f["grain"],
                               date.fromisoformat(f["week"]) if f["week"] else None,
                               f["prior"], f["brand"], f["retailer"])
    except warehouse.WarehouseUnavailable as e:
        return templates.TemplateResponse(request, "denied.html",
                                          {"message": _warehouse_error(e)}, status_code=503)
    return templates.TemplateResponse(request, "st_table.html", {
        "t": t, "f": f, "opts": opts, "regions": regions,
        "wos_low": st_table.WOS_LOW, "wos_high": st_table.WOS_HIGH,
        "can_items": "items" in _allowed(request)})


@app.get("/reports/table/export.xlsx")
def report_table_xlsx(request: Request, region: str = "", grain: str = "retailer", week: str = "",
                      prior: int = 12, brand: str = "", retailer: str = ""):
    try:
        brands, _, _, f = _table_args(request, region, grain, week, prior, brand, retailer)
        t = st_table.build_for(brands, f["region"], f["grain"],
                               date.fromisoformat(f["week"]) if f["week"] else None,
                               f["prior"], f["brand"], f["retailer"])
    except warehouse.WarehouseUnavailable as e:
        return Response(_warehouse_error(e), status_code=503)
    desc = " · ".join(x for x in [f["region"], {"retailer": "Product x retailer", "product": "Product total",
                                               "store": "Product x store"}[f["grain"]],
                                  f["brand"] or ("All brands" if brands is None else ", ".join(brands)),
                                  f["retailer"] or "All retailers",
                                  f"week ending {f['week']}"] if x)
    body = st_table.to_xlsx(t, "Macgear Sell-Through", desc)
    name = f"Macgear_Sell_Through_{f['region']}_{f['grain']}_WE{f['week'].replace('-', '')}.xlsx"
    return Response(body, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


# ---- Sales Explorer ----------------------------------------------------------------
# Macgear's own revenue: Sales Explorer access AND the sell_in_value capability (the
# middleware checks the first; these routes check the second). Never vendors.
def _sx_args(request: Request, region: str, p: str, fy: int, dims: str,
             brand: str, rep: str, retailer: str, pm: str = "", screen: bool = True):
    caps = _screen_caps(request) if screen else _caps(request)
    if "sell_in_value" not in caps:
        return None
    region, regions = _region(request, region)
    today = sales_today()
    fy = fy or (sales.fy_start(today).year + 1)
    f = {"brand": int(brand) if brand.lstrip("-").isdigit() else None,
         "rep": int(rep) if rep.lstrip("-").isdigit() else None,
         "retailer": retailer or None, "pm": pm.strip() or None}
    dl = [d for d in (dims or "retailer").split(",") if d in sales_explorer.DIMS]
    # no period asked for -> the current month's pill (user, 2026-12-04; was year to date)
    code = p or f"m{(today.month - 4) % 12 + 1}"
    return {"region": region, "regions": regions, "today": today, "code": code,
            "fy": fy, "dims": dl, "f": f, "margin": "margin" in caps}


def _sx_denied(request):
    return templates.TemplateResponse(request, "denied.html", {
        "message": "Sales Explorer shows Macgear's sales $ — ask an admin to tick "
                   "\"Sell-in $\" on your account."}, status_code=403)


@app.get("/reports/sales", response_class=HTMLResponse)
def report_sales(request: Request, region: str = "", p: str = "", fy: int = 0, dims: str = "",
                 brand: str = "", rep: str = "", retailer: str = "", pm: str = ""):
    # A fresh visit (nothing in the URL) opens on the person's own view (user, 2026-12-04),
    # as home does: their accounts if they're a linked account manager, else their brands as
    # a PM, else everything. Once the page has run, the URL carries the choice ("All"
    # included), so a refresh keeps what they picked.
    if not request.query_params:
        view = next(iter(_home_views(current_user(request))), None)
        if view and view["f"]:
            rep = str(view["f"].get("rep", "") or "")
            pm = view["f"].get("pm", "") or ""
    a = _sx_args(request, region, p, fy, dims, brand, rep, retailer, pm)
    if a is None:
        return _sx_denied(request)
    try:
        data = sales_explorer.explore(a["region"], a["code"], a["fy"], a["today"], a["dims"],
                                      a["f"], a["margin"])
        opts = sales_explorer.options(a["region"], a["today"])
    except warehouse.WarehouseUnavailable as e:
        return templates.TemplateResponse(request, "denied.html",
                                          {"message": _warehouse_error(e)}, status_code=503)
    return templates.TemplateResponse(request, "sales_explorer.html", {
        "data": data, "opts": opts, "a": {k: v for k, v in a.items() if k != "today"},
        "regions": a["regions"], "dims_all": sales_explorer.DIMS,
        "fy_months": sales_explorer.FY_MONTHS})


@app.get("/reports/sales/data")
def report_sales_data(request: Request, region: str = "", p: str = "", fy: int = 0,
                      dims: str = "", brand: str = "", rep: str = "", retailer: str = "", pm: str = ""):
    a = _sx_args(request, region, p, fy, dims, brand, rep, retailer, pm)
    if a is None:
        return JSONResponse({"error": "no access"}, status_code=403)
    try:
        return JSONResponse(sales_explorer.explore(a["region"], a["code"], a["fy"], a["today"],
                                                   a["dims"], a["f"], a["margin"]))
    except warehouse.WarehouseUnavailable as e:
        return JSONResponse({"error": _warehouse_error(e)}, status_code=503)


@app.get("/reports/sales/export.xlsx")
def report_sales_xlsx(request: Request, region: str = "", p: str = "", fy: int = 0,
                      dims: str = "", brand: str = "", rep: str = "", retailer: str = "", pm: str = ""):
    a = _sx_args(request, region, p, fy, dims, brand, rep, retailer, pm, screen=False)
    if a is None:
        return _sx_denied(request)
    try:
        data = sales_explorer.explore(a["region"], a["code"], a["fy"], a["today"], a["dims"],
                                      a["f"], a["margin"])
        nm = sales_explorer.names()
    except warehouse.WarehouseUnavailable as e:
        return Response(_warehouse_error(e), status_code=503)
    f = a["f"]
    desc = " · ".join(x for x in [
        a["region"], data["period"]["label"], f"{data['period']['from']} to {data['period']['to']}",
        "vs same dates LY",
        f"brand {nm['brand'].get(f['brand'], f['brand'])}" if f["brand"] is not None else "",
        f"account manager {nm['rep'].get(f['rep'], f['rep'])}" if f["rep"] is not None else "",
        (f"product manager {f['pm'][5:]} (team)" if f["pm"].startswith("team:") else f"product manager {f['pm']}")
        if f.get("pm") else "",
        f"retailer {f['retailer']}" if f["retailer"] else ""] if x)
    body = sales_explorer.to_xlsx(data, "Macgear Sales", desc)
    name = f"Macgear_Sales_{a['region']}_{data['period']['from']}_{data['period']['to']}.xlsx"
    return Response(body, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


# ---- Field Activity (Repsly) -----------------------------------------------------
# Mova reps from Repsly via the warehouse (app/field.py). Staff only: the area key
# "field" is not in VENDOR_AREAS. Rep GPS, notes and photos are internal.
def _date(v: str, default: date) -> date:
    try:
        return date.fromisoformat(v) if v else default
    except ValueError:
        return default


def _field_ctx(request: Request, page: str):
    try:
        status = field.sync_status()
        rep_list = field.reps()
    except warehouse.WarehouseUnavailable as e:
        return None, templates.TemplateResponse(request, "denied.html",
                                                {"message": _warehouse_error(e)}, status_code=503)
    return {"page": page, "sync": status, "rep_list": rep_list, "today": sales_today(),
            "banners": field.BANNERS}, None


@app.get("/reports/field", response_class=HTMLResponse)
def field_dashboard(request: Request):
    t = sales_today()
    ctx, err = _field_ctx(request, "dash")
    if err:
        return err
    wk = field.week_start(t)
    m0, _ = field.month_bounds(t)
    rows = field.display_rows()
    vis = field.visits()
    week_vis = [v for v in vis if v["visit_date"] and wk <= v["visit_date"] <= t]
    sched = [s for s in field.schedule() if wk <= s["schedule_date"] <= t]
    gaps = field.persistent_gaps(rows, t)
    ctx.update({"t": t, "wk": wk, "m0": m0, "comp": field.compliance(rows, m0, t, network=field.hn_network(field.stores())),
                "week_visits": len(week_vis), "week_stores": len({v["client_code"] for v in week_vis}),
                "week_sched": len(sched), "week_sched_done": sum(1 for s in sched if s["visited"]),
                "week_photos": sum(1 for p in field.photos() if p["photo_date"] and wk <= p["photo_date"] <= t),
                "gaps": gaps[:12], "n_gaps": len(gaps), "recent": vis[:10],
                "unmapped": len(field.unmapped_questions())})
    return templates.TemplateResponse(request, "field_dashboard.html", ctx)


@app.get("/reports/field/compliance", response_class=HTMLResponse)
def field_compliance(request: Request, month: str = "", start: str = "", end: str = "",
                     rep: str = "", banner: str = "", category: str = "", measure: str = "hn"):
    t = sales_today()
    ctx, err = _field_ctx(request, "comp")
    if err:
        return err
    m = _date(month + "-01" if len(month) == 7 else "", t)
    s, e = field.month_bounds(m)
    s, e = _date(start, s), min(_date(end, e), t)
    rows = field.display_rows()
    measure = measure if measure in ("hn", "merch") else "hn"
    comp = field.compliance(rows, s, e, rep=rep, banner=banner, category=category,
                                network=field.hn_network(field.stores()))
    gaps = field.persistent_gaps(rows, e, measure=measure)
    if rep:
        gaps = [g for g in gaps if g["rep_code"] == rep]
    ctx.update({"comp": comp, "measure": measure, "m": comp[measure], "s": s, "e": e,
                "month": m.strftime("%Y-%m"),
                "months": sorted({r["answer_date"].strftime("%Y-%m") for r in rows}, reverse=True),
                "rep": rep, "banner": banner, "category": category,
                "categories": sorted({r["category"] for r in rows if r["category"]}),
                "gaps": gaps[:40], "n_gaps": len(gaps), "unmapped": field.unmapped_questions()[:20]})
    return templates.TemplateResponse(request, "field_compliance.html", ctx)


@app.get("/reports/field/feed", response_class=HTMLResponse)
def field_feed(request: Request, day: str = "", rep: str = ""):
    t = sales_today()
    ctx, err = _field_ctx(request, "feed")
    if err:
        return err
    d = _date(day, t)
    allv = field.visits()
    vis = [v for v in allv if v["visit_date"] == d and (not rep or v["rep_code"] == rep)]
    ids = {v["visit_id"] for v in vis}
    disp = defaultdict(lambda: {"yes": 0, "n": 0, "missing": []})
    for r in field.display_rows():
        if r["visit_id"] in ids:
            x = disp[r["visit_id"]]
            x["n"] += 1
            if r["answer"] == "Yes":
                x["yes"] += 1
            else:
                x["missing"].append(r["product_name"])
    ph, nt = defaultdict(list), defaultdict(list)
    for p in field.photos():
        if p["visit_id"] in ids:
            ph[p["visit_id"]].append(p)
    for n in field.notes():
        if n["visit_id"] in ids:
            nt[n["visit_id"]].append(n)
    stores = {s["client_code"]: s for s in field.stores()}
    points = [{"lat": stores[v["client_code"]]["lat"], "lng": stores[v["client_code"]]["lng"],
               "name": v["store_name"], "rep": v["rep_name"]}
              for v in vis if v["client_code"] in stores and stores[v["client_code"]]["lat"]]
    last_active = None
    if not vis:
        prior = [v["visit_date"] for v in allv if v["visit_date"] and v["visit_date"] < d]
        last_active = max(prior) if prior else None
    ctx.update({"d": d, "rep": rep, "visits": vis, "disp": disp, "photos": ph, "notes": nt,
                "points": points, "last_active": last_active,
                "prev": d - timedelta(days=1), "next": d + timedelta(days=1)})
    return templates.TemplateResponse(request, "field_feed.html", ctx)


@app.get("/reports/field/schedule", response_class=HTMLResponse)
def field_schedule(request: Request, week: str = "", rep: str = ""):
    t = sales_today()
    ctx, err = _field_ctx(request, "sched")
    if err:
        return err
    wk = field.week_start(_date(week, t))
    days = [wk + timedelta(days=i) for i in range(7)]
    grid, done, names = defaultdict(list), defaultdict(list), {}
    for s in field.schedule():
        if wk <= s["schedule_date"] <= days[-1] and (not rep or s["rep_code"] == rep):
            grid[(s["rep_code"], s["schedule_date"])].append(s)
            names[s["rep_code"]] = s["rep_name"] or s["rep_code"]
    for v in field.visits():            # visits made, scheduled or not
        if v["visit_date"] and wk <= v["visit_date"] <= days[-1] and (not rep or v["rep_code"] == rep):
            done[(v["rep_code"], v["visit_date"])].append(v)
            names.setdefault(v["rep_code"], v["rep_name"] or v["rep_code"])
    ctx.update({"wk": wk, "days": days, "grid": grid, "done": done, "rep": rep, "t": t,
                "shown": sorted(names.items(), key=lambda x: x[1]),
                "prev": wk - timedelta(days=7), "next": wk + timedelta(days=7)})
    return templates.TemplateResponse(request, "field_schedule.html", ctx)


@app.get("/reports/field/visits", response_class=HTMLResponse)
def field_visits(request: Request, start: str = "", end: str = "", rep: str = "", banner: str = "",
                 q: str = ""):
    t = sales_today()
    ctx, err = _field_ctx(request, "visits")
    if err:
        return err
    s, e = _date(start, t - timedelta(days=13)), _date(end, t)
    ql = q.lower().strip()
    vis = [v for v in field.visits() if v["visit_date"] and s <= v["visit_date"] <= e
           and (not rep or v["rep_code"] == rep) and (not banner or v["banner"] == banner)
           and (not ql or ql in (v["store_name"] or "").lower())]
    ctx.update({"visits": vis[:1000], "n": len(vis), "s": s, "e": e, "rep": rep, "banner": banner, "q": q})
    return templates.TemplateResponse(request, "field_visits.html", ctx)


@app.get("/reports/field/visits/{visit_id}", response_class=HTMLResponse)
def field_visit(request: Request, visit_id: int):
    ctx, err = _field_ctx(request, "visits")
    if err:
        return err
    v = next((x for x in field.visits() if x["visit_id"] == visit_id), None)
    if v is None:
        return templates.TemplateResponse(request, "denied.html", {"message": "No such visit."}, status_code=404)
    forms = defaultdict(list)
    for a in field.visit_answers(visit_id):
        forms[(a["form_id"], a["form_name"])].append(a)
    ctx.update({"v": v, "forms": dict(forms),
                "photos": [p for p in field.photos() if p["visit_id"] == visit_id],
                "notes": [n for n in field.notes() if n["visit_id"] == visit_id],
                "display": [r for r in field.display_rows() if r["visit_id"] == visit_id]})
    return templates.TemplateResponse(request, "field_visit.html", ctx)


@app.get("/reports/field/activity", response_class=HTMLResponse)
def field_activity(request: Request, start: str = "", end: str = ""):
    t = sales_today()
    ctx, err = _field_ctx(request, "act")
    if err:
        return err
    m0, _ = field.month_bounds(t)
    s, e = _date(start, m0), _date(end, t)
    ctx.update({"s": s, "e": e, "rows": field.rep_activity(field.visits(), field.schedule(), s, e, t)})
    return templates.TemplateResponse(request, "field_activity.html", ctx)


@app.get("/reports/field/photos", response_class=HTMLResponse)
def field_photos(request: Request, start: str = "", end: str = "", rep: str = "", q: str = ""):
    t = sales_today()
    ctx, err = _field_ctx(request, "photos")
    if err:
        return err
    s, e = _date(start, t - timedelta(days=6)), _date(end, t)
    ql = q.lower().strip()
    ph = [p for p in field.photos() if p["photo_date"] and s <= p["photo_date"] <= e
          and (not rep or p["rep_code"] == rep) and (not ql or ql in (p["store_name"] or "").lower())]
    ctx.update({"photos": ph[:400], "n": len(ph), "s": s, "e": e, "rep": rep, "q": q})
    return templates.TemplateResponse(request, "field_photos.html", ctx)


# ---- dashboard ---------------------------------------------------------------
@app.get("/promos", response_class=HTMLResponse)
def dashboard(request: Request, brand: str = "", status: str = "", country: str = "",
              db: Session = Depends(get_db)):
    q = select(Promotion).order_by(Promotion.created_at.desc())
    if country:
        q = q.where(Promotion.country == country)
    if brand:
        q = q.where(Promotion.brand == brand)
    if status:
        q = q.where(Promotion.status == status)
    rows = [build_promo_view(p) for p in db.scalars(q).all()]

    # compact summary tiles over the currently-shown (filtered) set
    customer_claimed = sum(
        rv.pr.customer_claim.amount_claimed or 0.0
        for r in rows for rv in r.retailers
        if rv.pr.customer_claim and rv.pr.customer_claim.amount_claimed is not None)
    vr_done = "Credit Received"
    stats = {
        "count": len(rows),
        "active": sum(1 for r in rows if r.promo.status not in ("Draft", "Closed")),
        "customer_claimed": customer_claimed,
        "vendor_outstanding": sum(
            r.claim_aud for r in rows
            if not (r.promo.vendor_request and r.promo.vendor_request.status == vr_done)),
        "vendor_recovered": sum(
            r.claim_aud for r in rows
            if r.promo.vendor_request and r.promo.vendor_request.status == vr_done),
        "mg_absorbed": sum(r.actual_mg_aud if r.has_actuals else r.mg_total_aud for r in rows),
    }
    brands = [b for b in db.scalars(
        select(Promotion.brand).distinct().order_by(Promotion.brand)).all() if b]
    countries = [c for c in db.scalars(
        select(Promotion.country).distinct().order_by(Promotion.country)).all() if c]
    return templates.TemplateResponse(request, "dashboard.html", {
        "rows": rows, "stats": stats, "brands": brands, "countries": countries,
        "sel_brand": brand, "sel_status": status, "sel_country": country})


# ---- help / instructions -----------------------------------------------------
@app.get("/help", response_class=HTMLResponse)
def help_page(request: Request):
    return templates.TemplateResponse(request, "help.html", {})


# ---- pricing sync (NetSuite -> products), called by n8n -----------------------
PRICING_SYNC_TOKEN = os.environ.get("PRICING_SYNC_TOKEN", "")


@app.post("/admin/sync-pricing")
async def sync_pricing_endpoint(request: Request, db: Session = Depends(get_db)):
    """Upsert product/customer pricing from a NetSuite saved-search export.

    Auth: shared secret in the X-Sync-Token header (set PRICING_SYNC_TOKEN).
    Body: {"country": "AU"|"NZ", "rows": [ {<saved-search row>}, ... ]}.
    """
    if not PRICING_SYNC_TOKEN or request.headers.get("X-Sync-Token") != PRICING_SYNC_TOKEN:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    country = (payload.get("country") or "").upper()
    rows = payload.get("rows")
    if country not in ("AU", "NZ"):
        return JSONResponse({"error": "country must be AU or NZ"}, status_code=400)
    if not isinstance(rows, list):
        return JSONResponse({"error": "rows must be a list"}, status_code=400)
    prune = payload.get("prune", True)
    return JSONResponse(sync_pricing(db, country, rows, prune=bool(prune)))


# ---- morning sales post to Teams, called by Windmill (app/teams.py) ----------
@app.post("/internal/teams/daily-sales")
def teams_daily_sales(request: Request, day: str = "", dry_run: bool = False):
    """Post the home page's AU / NZ sales figures (as at the end of yesterday, no GP) to
    the Teams Workflows webhook in TEAMS_SALES_WEBHOOK_URL.

    Auth: `Authorization: Bearer <TEAMS_SALES_TOKEN>`; unset token = every call refused.
    `?day=YYYY-MM-DD` reports as at that day instead of yesterday; `?dry_run=true`
    returns the card without posting. Errors are non-2xx so the Windmill job fails loudly.
    """
    token = os.environ.get("TEAMS_SALES_TOKEN", "")
    given = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    if not token or not hmac.compare_digest(given.encode(), token.encode()):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        asof = date.fromisoformat(day) if day else teams.as_of(sales_today())
    except ValueError:
        return JSONResponse({"error": "day must be YYYY-MM-DD"}, status_code=400)
    try:
        s = sales.summary(asof, False)          # margin=False: no GP in the post (user)
        fresh = _sales_fresh()
    except warehouse.WarehouseUnavailable as e:
        return JSONResponse({"error": f"warehouse unavailable: {e}"}, status_code=503)
    site = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/") or teams.SITE_URL
    card = teams.build_card(s, asof, fresh, site)
    if dry_run:
        return JSONResponse({"as_of": asof.isoformat(), "posted": False, "card": card})
    url = os.environ.get("TEAMS_SALES_WEBHOOK_URL", "")
    if not url:
        return JSONResponse({"error": "TEAMS_SALES_WEBHOOK_URL is not set"}, status_code=503)
    try:
        status = teams.post(url, card)
    except Exception as e:                      # HTTPError / URLError / timeout
        return JSONResponse({"error": f"Teams webhook failed: {e}"}, status_code=502)
    return JSONResponse({"as_of": asof.isoformat(), "posted": True, "status": status})


# ---- create promotion --------------------------------------------------------
@app.get("/promo/new", response_class=HTMLResponse)
def new_promo_form(request: Request, db: Session = Depends(get_db)):
    retailers = _retailer_picker(db, ("AU", "NZ"))
    try:
        brands = warehouse.brand_names()
    except warehouse.WarehouseUnavailable:
        brands = db.scalars(select(Promotion.brand).distinct().order_by(Promotion.brand)).all()
    return templates.TemplateResponse(request, "promo_new.html", {
        "retailers": retailers, "brands": [b for b in brands if b],
        "wh_down": retailers is None,
        "today": date.today().isoformat(), "live_fx": get_live_fx()})


# ---- promo reference data: the warehouse (app/promo_data.py) ------------------
def _retailer_picker(db, countries):
    """Retailer picker rows, each with its default rebate from the tool's own
    retailer list. None when the warehouse can't be reached."""
    rebates = db.scalars(select(Retailer)).all()
    try:
        return [{"key": e.key, "name": e.name, "country": e.country,
                 "price_level": e.price_level, "sell_through": e.st_customer_key is not None,
                 "default_rebate": promo_data.default_rebate(e, rebates)}
                for c in countries for e in promo_data.retailer_entries(c)]
    except warehouse.WarehouseUnavailable:
        return None


def _block_entry(pr):
    """The picker entry behind a promo retailer block. A block made before the
    warehouse switch is matched by name once, then remembers its ids (caller
    commits). Raises WarehouseUnavailable."""
    entry = promo_data.entry_for_block(pr)
    if entry and pr.price_level_id is None:
        pr.price_level_id, pr.st_customer_key = entry.price_level_id, entry.st_customer_key
    return entry


HAND = "Entered by hand"          # avg_6wk_source for a figure someone typed


def _fill_avg_6wk(pr, lines, keep_hand=False):
    """Set avg_6wk + its source on lines from the block's sell-through, each over
    the six weeks before its own product's start. keep_hand leaves figures typed by
    hand alone. False when the retailer sends no sell-through (lines untouched).
    Raises WarehouseUnavailable."""
    entry = _block_entry(pr)
    if entry is None or entry.st_customer_key is None:
        return False
    promo = pr.promotion
    by_start = defaultdict(list)
    for l in lines:
        if l.product_code and not (keep_hand and l.avg_6wk_source == HAND):
            by_start[line_dates(l, promo)[0]].append(l)
    for start, group in by_start.items():
        avg = promo_data.six_week_avg(entry, [l.product_code for l in group], start)
        if avg is not None:
            for l in group:
                l.avg_6wk, l.avg_6wk_source = avg.get(l.product_code), avg.source
    return True


def _own_dates(promo, start, end):
    """What a line stores for a product window: None where it equals the promo's,
    so the product keeps following the promo dates."""
    start, end = start or promo.start_date, end or promo.end_date
    return (None if start == promo.start_date else start,
            None if end == promo.end_date else end)


def _product_key(line):
    return (line.product_code or "").strip().upper() or f"#{line.id}"


def _set_product_dates(promo, keys, start, end):
    """Give every line of these products the window start..end (None = promo's),
    and re-pull the sell-through 6wk avg of lines whose start moved (hand-typed
    figures kept). Returns False if the warehouse couldn't be reached for that."""
    s, e = _own_dates(promo, start, end)
    moved = defaultdict(list)
    for pr in promo.retailers:
        for l in pr.lines:
            if _product_key(l) in keys:
                before = line_dates(l, promo)[0]
                l.start_date, l.end_date = s, e
                if line_dates(l, promo)[0] != before:
                    moved[pr].append(l)
    try:
        for pr, ls in moved.items():
            _fill_avg_6wk(pr, ls, keep_hand=True)
    except warehouse.WarehouseUnavailable:
        return False
    return True


def _new_line(pr, info, pct, start, end):
    """A line for one product on one retailer block, with the promo's defaults and
    the block's buy price. The caller fills the 6wk avg."""
    promo = pr.promotion
    basis = promo.support_basis_default or "pct_off"
    return LineItem(
        promo_retailer_id=pr.id,
        product_code=info["code"],
        description=info["description"],
        rrp_inc=info["rrp_inc"],
        retailer_buy_ex=info["prices"].get(pr.price_level_id) or 0.0,
        pct_off=(pct or 0.0) / 100.0,
        support_basis=basis,
        target_margin=promo.target_margin_default if basis == "margin" else None,
        cogs_supplier_pct=promo.cogs_supplier_pct_default if basis == "cogs" else None,
        cogs_mg_pct=promo.cogs_mg_pct_default if basis == "cogs" else None,
        start_date=start,
        end_date=end,
    )


def _validated_split(form):
    """Return (supplier, mg, retailer) with retailer as the remainder, or None if invalid."""
    s = _parse_float(form.get("ratio_supplier")) or 0.0
    m = _parse_float(form.get("ratio_mg")) or 0.0
    r = round(1.0 - s - m, 6)
    if s < 0 or m < 0 or r < -1e-9:
        return None
    return s, m, r


@app.post("/promo/new")
async def create_promo(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    start = _parse_date(form.get("start_date")) or date.today()
    end = _parse_date(form.get("end_date")) or date.today()
    if end < start:
        return RedirectResponse("/promo/new?err=dates", status_code=303)
    split = _validated_split(form)
    if split is None:
        return RedirectResponse("/promo/new?err=split", status_code=303)
    supplier, mg, retailer = split
    tgt_default = _parse_float(form.get("target_margin_default"))
    csp_default = _parse_float(form.get("cogs_supplier_pct_default"))
    cmp_default = _parse_float(form.get("cogs_mg_pct_default"))
    country = (form.get("country") or "AU").upper()
    promo = Promotion(
        claim_number=form.get("claim_number", "").strip(),
        vendor_reference=form.get("vendor_reference", "").strip(),
        name=form.get("name", "").strip(),
        brand=form.get("brand", "").strip(),
        country=country,
        start_date=start,
        end_date=end,
        aud_usd_rate=_parse_float(form.get("aud_usd_rate")) or 0.65,
        ratio_retailer=retailer,
        ratio_mg=mg,
        ratio_supplier=supplier,
        growth_default=_parse_float(form.get("growth_default")) or 0.0,
        support_basis_default=form.get("support_basis_default") or "pct_off",
        target_margin_default=(tgt_default / 100.0) if tgt_default is not None else None,
        cogs_supplier_pct_default=(csp_default / 100.0) if csp_default is not None else None,
        cogs_mg_pct_default=(cmp_default / 100.0) if cmp_default is not None else None,
        notes=form.get("notes", "").strip(),
    )
    keys = form.getlist("retailer")
    try:
        entries = [(k, promo_data.entry_by_key(country, k)) for k in keys]
    except warehouse.WarehouseUnavailable:
        return RedirectResponse("/promo/new?err=warehouse", status_code=303)
    db.add(promo)
    db.flush()
    for key, entry in entries:
        if entry is None:
            continue
        rebate = _parse_float(form.get(f"rebate_{key}")) or 0.0
        db.add(PromoRetailer(promo_id=promo.id, retailer_name=entry.name, rebate=rebate,
                             price_level_id=entry.price_level_id,
                             st_customer_key=entry.st_customer_key))
    db.add(VendorRequest(promo_id=promo.id))
    db.commit()
    return RedirectResponse(f"/promo/{promo.id}", status_code=303)


# ---- promotion detail --------------------------------------------------------
@app.get("/promo/{promo_id}", response_class=HTMLResponse)
def promo_detail(promo_id: int, request: Request, view: str = "internal",
                 db: Session = Depends(get_db)):
    promo = db.get(Promotion, promo_id)
    if not promo:
        return RedirectResponse("/promos", status_code=303)
    pv = build_promo_view(promo)
    retailers = _retailer_picker(db, (promo.country,))
    if view not in ("internal", "sales", "vendor", "claim"):
        view = "internal"
    return templates.TemplateResponse(request, "promo_detail.html", {
        "pv": pv, "promo": promo, "view": view,
        "all_retailers": retailers})


# ---- products (the promo grid) -----------------------------------------------
@app.get("/promo/{promo_id}/items")
def promo_find_items(promo_id: int, q: str = "", wide: int = 0, db: Session = Depends(get_db)):
    """The Add products finder: NetSuite items matching q — the promo's brand only
    unless wide=1 (every brand) — with on_promo marking the ones already in the grid."""
    promo = db.get(Promotion, promo_id)
    if not promo:
        return JSONResponse({"error": "no such promotion"}, status_code=404)
    brand = "" if wide else (promo.brand or "")
    try:
        items, total = promo_data.find_items(promo.country, q, brand)
    except warehouse.WarehouseUnavailable:
        return JSONResponse({"error": "The product list comes from the reporting warehouse, "
                                      "which couldn't be reached — try again shortly."},
                            status_code=503)
    on = {_product_key(l) for pr in promo.retailers for l in pr.lines}
    return JSONResponse({"items": [dict(i, on_promo=i["code"].upper() in on) for i in items],
                         "total": total, "brand": brand})


@app.post("/promo/{promo_id}/products")
async def add_products(promo_id: int, request: Request, db: Session = Depends(get_db)):
    """Add pasted and/or picked products to the ticked retailer blocks. Each line gets
    that retailer's buy price and 6wk avg; a product already on a block keeps its line
    (a pasted % off updates it). Codes not in NetSuite are skipped and listed."""
    form = await request.form()
    promo = db.get(Promotion, promo_id)
    if not promo:
        return RedirectResponse("/promos", status_code=303)
    # pasted text, then anything ticked in the finder (one "pick" per product); the
    # paste's trailing blank lines go, or they'd read as a separator before the picks
    text = "\n".join([form.get("codes", "").rstrip()] + form.getlist("pick"))
    rows, bad, breaks, row_dates = promo_data.parse_paste(text)
    ticked = set(form.getlist("pr"))
    blocks = [pr for pr in promo.retailers if str(pr.id) in ticked]
    start, end = _parse_date(form.get("start_date")), _parse_date(form.get("end_date"))
    if (end or promo.end_date) < (start or promo.start_date):
        return RedirectResponse(f"/promo/{promo_id}?err=dates", status_code=303)
    if not rows or not blocks:
        return RedirectResponse(f"/promo/{promo_id}?err=paste", status_code=303)
    try:
        for pr in blocks:
            _block_entry(pr)
        info = promo_data.items([c for c, _ in rows], promo.country,
                                [pr.price_level_id for pr in blocks])
    except warehouse.WarehouseUnavailable:
        return RedirectResponse(f"/promo/{promo_id}?err=warehouse", status_code=303)

    order_before = _product_order(promo)
    # A product already in the promo keeps its window on the new lines.
    known = {}
    for pr in promo.retailers:
        for l in pr.lines:
            known.setdefault(_product_key(l), (l.start_date, l.end_date))
    found = [(info[c.upper()], pct) for c, pct in rows if c.upper() in info]
    missing = [c for c, _ in rows if c.upper() not in info]
    added = updated = 0
    wh_err = False
    for pr in blocks:
        have = {_product_key(l): l for l in pr.lines}
        new = []
        for it, pct in found:
            key = it["code"].upper()
            if key in have:
                if pct is not None:
                    have[key].pct_off = pct / 100.0
                    updated += 1
                continue
            s, e = known.get(key, (None, None))
            line = _new_line(pr, it, pct, s, e)
            new.append(line)
            have[key] = line
        pr.lines.extend(new)          # in the collection now, so the date step below sees them
        added += len(new)
        if new and not wh_err:
            try:
                _fill_avg_6wk(pr, new)
            except warehouse.WarehouseUnavailable:
                wh_err = True
    # Place products new to the promo: at the end (default), the top, or after one.
    new_keys = list(dict.fromkeys(it["code"].upper() for it, _ in found
                                  if it["code"].upper() not in known))
    if new_keys:
        place = form.get("place", "")
        after = place[6:].upper() if place.startswith("after:") else None
        if place == "top":
            order = new_keys + order_before
        elif after in order_before:
            i = order_before.index(after) + 1
            order = order_before[:i] + new_keys + order_before[i:]
            for sep in promo.separators:         # stay in that product's group, above its gap
                if sep.after_key == after:
                    sep.after_key = new_keys[-1]
        else:
            order = order_before + new_keys
        _renumber(promo, order)
    # Blank rows in the paste -> separators, under the last product found before each
    # (a gap after a code NetSuite doesn't know moves up to the product above it).
    have_sep = {sep.after_key for sep in promo.separators}
    last = None
    for c, _ in rows:
        if c.upper() in info:
            last = info[c.upper()]["code"].upper()
        if c.upper() in breaks and last and last not in have_sep:
            db.add(PromoSeparator(promo_id=promo_id, after_key=last))
            have_sep.add(last)
    db.flush()
    # Dates: a pasted row's own From / To win; the box's From / To cover the rest.
    windows = defaultdict(set)
    for it, _ in found:
        key = it["code"].upper()
        pasted = row_dates.get(key)
        if pasted:
            windows[pasted].add(key)
        elif start or end:
            windows[(start, end)].add(key)
    for (s_, e_), keys in windows.items():
        if (e_ or promo.end_date) < (s_ or promo.start_date):
            bad += sorted(keys)           # a lone From after the promo ends: dates left alone
            continue
        wh_err = not _set_product_dates(promo, keys, s_, e_) or wh_err
    db.commit()
    q = {"added": added, "updated": updated}
    if missing:
        q["missing"] = ",".join(missing[:20]) + ("…" if len(missing) > 20 else "")
    if bad:
        q["bad"] = len(bad)
    if wh_err:
        q["err"] = "warehouse"
    return RedirectResponse(f"/promo/{promo_id}?{urlencode(q)}", status_code=303)


# Grid cells typed in place: field -> how the typed value is stored.
_GRID_FIELDS = ("retailer_buy_ex", "pct_off", "avg_6wk", "actual_sales")


@app.post("/line/{line_id}/set")
async def set_line_field(line_id: int, request: Request, db: Session = Depends(get_db)):
    """Save one grid cell: {"field": ..., "value": ...}. % off is a percentage."""
    data = await request.json()
    line = db.get(LineItem, line_id)
    field = data.get("field")
    if not line or field not in _GRID_FIELDS:
        return JSONResponse({"error": "unknown line or field"}, status_code=400)
    raw = data.get("value")
    v = _parse_float(raw)
    if (raw not in (None, "") and v is None) or (v is not None and v < 0):
        return JSONResponse({"error": "enter a number, 0 or more"}, status_code=400)
    if field == "pct_off":
        if v is not None and v > 100:
            return JSONResponse({"error": "% off can't be over 100"}, status_code=400)
        line.pct_off = (v or 0.0) / 100.0
    elif field == "retailer_buy_ex":
        line.retailer_buy_ex = v or 0.0
    elif field == "avg_6wk":
        if v != line.avg_6wk:
            line.avg_6wk_source = HAND if v is not None else None
        line.avg_6wk = v
    else:
        line.actual_sales = v
    db.commit()
    return JSONResponse({"ok": True})


@app.post("/promo/{promo_id}/product_dates")
async def set_product_dates(promo_id: int, request: Request, db: Session = Depends(get_db)):
    """Set products' promo window across every retailer: {"key" or "keys": [...],
    "start", "end"}; blank = the promotion's date."""
    data = await request.json()
    promo = db.get(Promotion, promo_id)
    if not promo:
        return JSONResponse({"error": "no such promotion"}, status_code=404)
    start, end = _parse_date(data.get("start")), _parse_date(data.get("end"))
    if (end or promo.end_date) < (start or promo.start_date):
        return JSONResponse({"error": "the end date can't be before the start date"},
                            status_code=400)
    keys = {(k or "").upper() for k in (data.get("keys") or [data.get("key")]) if k}
    if not keys:
        return JSONResponse({"error": "no products given"}, status_code=400)
    ok = _set_product_dates(promo, keys, start, end)
    db.commit()
    return JSONResponse({"ok": True, **({} if ok else {
        "warning": "dates saved, but the 6wk avg couldn't be re-pulled (warehouse unreachable)"})})


@app.post("/promo/{promo_id}/product_delete")
async def delete_product(promo_id: int, request: Request, db: Session = Depends(get_db)):
    """Take products off the promo — their line on every retailer. One "key" per
    product (the row ✕), or many (the grid's tick boxes + "Remove selected")."""
    form = await request.form()
    promo = db.get(Promotion, promo_id)
    if not promo:
        return RedirectResponse("/promos", status_code=303)
    keys = {k.upper() for k in form.getlist("key") if k}
    order = [row.key for row in build_promo_view(promo).products]
    removed = set()
    for pr in promo.retailers:
        for l in list(pr.lines):
            if _product_key(l) in keys:
                removed.add(_product_key(l))
                db.delete(l)
    _repoint_separators(promo, order, removed, db)
    db.commit()
    return RedirectResponse(f"/promo/{promo_id}?removed={len(removed)}", status_code=303)


def _product_order(promo):
    """The promo's product keys in grid order."""
    return [row.key for row in build_promo_view(promo).products]


def _renumber(promo, keys):
    """Store keys' order as each line's position (every line of a product alike)."""
    pos = {k: i for i, k in enumerate(keys)}
    for pr in promo.retailers:
        for l in pr.lines:
            l.position = float(pos.get(_product_key(l), len(keys) + (l.id or 0)))


@app.post("/promo/{promo_id}/order")
async def reorder_grid(promo_id: int, request: Request, db: Session = Depends(get_db)):
    """The grid after a drag: {"items": ["p:<product key>" | "s:<separator id>", ...]}
    top to bottom. Products take that order; each separator goes under the product
    just above it (one at the very top, or straight after another, is dropped)."""
    data = await request.json()
    promo = db.get(Promotion, promo_id)
    if not promo:
        return JSONResponse({"error": "no such promotion"}, status_code=404)
    items = [str(i) for i in data.get("items") or []]
    keys = [i[2:].upper() for i in items if i.startswith("p:")]
    known = set(_product_order(promo))
    if set(keys) != known:
        return JSONResponse({"error": "the grid changed meanwhile — reload and try again"},
                            status_code=409)
    _renumber(promo, keys)
    seps = {str(s.id): s for s in promo.separators}
    above, used = None, set()
    for i in items:
        if i.startswith("p:"):
            above = i[2:].upper()
        elif i.startswith("s:") and i[2:] in seps:
            sep = seps.pop(i[2:])
            if above is None or above in used:
                db.delete(sep)
            else:
                sep.after_key = above
                used.add(above)
    db.commit()
    return JSONResponse({"ok": True})


def _repoint_separators(promo, order, removed, db):
    """A separator under a product that's gone moves up to the nearest product above
    that's still there (or goes, if none is)."""
    for sep in list(promo.separators):
        if sep.after_key not in removed:
            continue
        i = order.index(sep.after_key) if sep.after_key in order else 0
        above = next((k for k in reversed(order[:i]) if k not in removed), None)
        if above is None or any(s.after_key == above for s in promo.separators if s is not sep):
            db.delete(sep)
        else:
            sep.after_key = above


@app.post("/promo/{promo_id}/separator")
async def add_separator(promo_id: int, request: Request, db: Session = Depends(get_db)):
    """Put a separator under a product row: {"key": product key}."""
    data = await request.json()
    promo = db.get(Promotion, promo_id)
    key = (data.get("key") or "").upper()
    if not promo or not key:
        return JSONResponse({"error": "no such product"}, status_code=400)
    if not any(s.after_key == key for s in promo.separators):
        db.add(PromoSeparator(promo_id=promo_id, after_key=key))
        db.commit()
    return JSONResponse({"ok": True})


@app.post("/promo/separator/{sep_id}")
async def set_separator(sep_id: int, request: Request, db: Session = Depends(get_db)):
    """Change a separator's heading: {"label": ...} (blank = a plain gap)."""
    data = await request.json()
    sep = db.get(PromoSeparator, sep_id)
    if not sep:
        return JSONResponse({"error": "no such separator"}, status_code=404)
    sep.label = (data.get("label") or "").strip()[:120]
    db.commit()
    return JSONResponse({"ok": True})


@app.post("/promo/separator/{sep_id}/delete")
def delete_separator(sep_id: int, db: Session = Depends(get_db)):
    sep = db.get(PromoSeparator, sep_id)
    if sep:
        db.delete(sep)
        db.commit()
    return JSONResponse({"ok": True})


@app.post("/retailer/{pr_id}/rebate")
async def set_rebate(pr_id: int, request: Request, db: Session = Depends(get_db)):
    """Change one customer's rebate on a promo: {"value": percent}. Net buy, support,
    margins and claims for its lines are derived from it, so they follow."""
    data = await request.json()
    pr = db.get(PromoRetailer, pr_id)
    if not pr:
        return JSONResponse({"error": "no such retailer"}, status_code=404)
    v = _parse_float(data.get("value"))
    if v is None and data.get("value") not in (None, ""):
        return JSONResponse({"error": "enter a number"}, status_code=400)
    if v is not None and not 0 <= v <= 100:
        return JSONResponse({"error": "the rebate must be 0–100%"}, status_code=400)
    pr.rebate = (v or 0.0) / 100.0
    db.commit()
    return JSONResponse({"ok": True})


@app.post("/retailer/{pr_id}/growth")
async def set_growth(pr_id: int, request: Request, db: Session = Depends(get_db)):
    """Change one customer's growth expectation: {"value": percent, blank = the
    promo's default}. Expected sales and claims for its lines follow (lines with
    their own growth keep it)."""
    data = await request.json()
    pr = db.get(PromoRetailer, pr_id)
    if not pr:
        return JSONResponse({"error": "no such retailer"}, status_code=404)
    raw = data.get("value")
    v = _parse_float(raw)
    if v is None and raw not in (None, ""):
        return JSONResponse({"error": "enter a number"}, status_code=400)
    if v is not None and not -100 <= v <= 1000:
        return JSONResponse({"error": "growth must be between -100% and 1000%"}, status_code=400)
    pr.growth = v / 100.0 if v is not None else None
    db.commit()
    return JSONResponse({"ok": True})


@app.post("/retailer/{pr_id}/split")
async def set_split(pr_id: int, request: Request, db: Session = Depends(get_db)):
    """Change one customer's funding split: {"supplier": %, "mg": %}; the retailer
    funds the rest. Both blank = back to the promo's default; one blank takes the
    promo's figure for it. Lines with their own split keep it."""
    data = await request.json()
    pr = db.get(PromoRetailer, pr_id)
    if not pr:
        return JSONResponse({"error": "no such retailer"}, status_code=404)
    promo = pr.promotion
    raw = [data.get("supplier"), data.get("mg")]
    vals = [_parse_float(v) for v in raw]
    if any(v is None and r not in (None, "") for v, r in zip(vals, raw)):
        return JSONResponse({"error": "enter a number"}, status_code=400)
    if vals == [None, None]:
        pr.ratio_supplier = pr.ratio_mg = pr.ratio_retailer = None
    else:
        s = vals[0] / 100.0 if vals[0] is not None else promo.ratio_supplier
        m = vals[1] / 100.0 if vals[1] is not None else promo.ratio_mg
        r = round(1.0 - s - m, 6)
        if s < 0 or m < 0 or r < -1e-9:
            return JSONResponse({"error": "supplier + MacGear must each be 0 or more and "
                                          "add up to no more than 100%"}, status_code=400)
        pr.ratio_supplier, pr.ratio_mg, pr.ratio_retailer = s, m, max(r, 0.0)
    db.commit()
    return JSONResponse({"ok": True})


@app.post("/retailer/{pr_id}/refresh_avg")
def refresh_avg(pr_id: int, db: Session = Depends(get_db)):
    """Re-pull every line's 6wk avg in this block from sell-through (overwrites)."""
    pr = db.get(PromoRetailer, pr_id)
    if not pr:
        return RedirectResponse("/promos", status_code=303)
    try:
        ok = _fill_avg_6wk(pr, pr.lines)
    except warehouse.WarehouseUnavailable:
        return RedirectResponse(f"/promo/{pr.promo_id}?err=warehouse", status_code=303)
    db.commit()
    return RedirectResponse(f"/promo/{pr.promo_id}" + ("" if ok else "?err=no_st")
                            + f"#pr{pr.id}", status_code=303)


@app.post("/line/{line_id}/edit")
async def edit_line(line_id: int, request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    line = db.get(LineItem, line_id)
    if not line:
        return RedirectResponse("/promos", status_code=303)
    line.product_code = form.get("product_code", "").strip()
    line.description = form.get("description", "").strip()
    line.rrp_inc = _parse_float(form.get("rrp_inc"))
    line.retailer_buy_ex = _parse_float(form.get("retailer_buy_ex")) or 0.0
    promo_id = line.promo_retailer.promo_id
    # funding split: validate first so a bad split rejects the whole save
    if form.get("override_split"):
        s = _parse_float(form.get("ratio_supplier")) or 0.0
        m = _parse_float(form.get("ratio_mg")) or 0.0
        r = round(1.0 - s - m, 6)
        if s < 0 or m < 0 or r < -1e-9:
            return RedirectResponse(f"/promo/{promo_id}?err=split", status_code=303)
        line.ratio_supplier, line.ratio_mg, line.ratio_retailer = s, m, r
    else:
        line.ratio_supplier = line.ratio_mg = line.ratio_retailer = None
    line.pct_off = (_parse_float(form.get("pct_off")) or 0.0) / 100.0
    avg_6wk = _parse_float(form.get("avg_6wk"))
    if avg_6wk != line.avg_6wk:
        line.avg_6wk_source = "Entered by hand" if avg_6wk is not None else None
    line.avg_6wk = avg_6wk
    line.actual_sales = _parse_float(form.get("actual_sales"))
    line.growth = _parse_float(form.get("growth"))
    line.support_basis = form.get("support_basis") or "pct_off"
    tgt = _parse_float(form.get("target_margin"))
    line.target_margin = (tgt / 100.0) if tgt is not None else None
    csp = _parse_float(form.get("cogs_supplier_pct"))
    cmp = _parse_float(form.get("cogs_mg_pct"))
    line.cogs_supplier_pct = (csp / 100.0) if csp is not None else None
    line.cogs_mg_pct = (cmp / 100.0) if cmp is not None else None
    db.commit()
    return RedirectResponse(f"/promo/{promo_id}", status_code=303)


@app.post("/line/{line_id}/delete")
def delete_line(line_id: int, db: Session = Depends(get_db)):
    line = db.get(LineItem, line_id)
    promo_id = line.promo_retailer.promo_id
    db.delete(line)
    db.commit()
    return RedirectResponse(f"/promo/{promo_id}", status_code=303)


# ---- add retailer block to existing promo -----------------------------------
@app.post("/promo/{promo_id}/retailer")
async def add_retailer(promo_id: int, request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    key = form.get("retailer_key", "").strip()
    promo = db.get(Promotion, promo_id)
    if key and promo:
        try:
            entry = promo_data.entry_by_key(promo.country, key)
        except warehouse.WarehouseUnavailable:
            return RedirectResponse(f"/promo/{promo_id}?err=warehouse", status_code=303)
        if entry:
            rebate = _parse_float(form.get("rebate"))
            if rebate is None:
                rebate = promo_data.default_rebate(entry, db.scalars(select(Retailer)).all())
            db.add(PromoRetailer(promo_id=promo_id, retailer_name=entry.name, rebate=rebate,
                                 price_level_id=entry.price_level_id,
                                 st_customer_key=entry.st_customer_key))
            db.commit()
    return RedirectResponse(f"/promo/{promo_id}", status_code=303)


def _remove_attachment_files(promo_retailers):
    """Best-effort delete of attachment files on disk for the given retailer blocks."""
    for pr in promo_retailers:
        for att in pr.attachments:
            path = os.path.join(UPLOAD_DIR, att.stored_name)
            if os.path.exists(path):
                os.remove(path)


@app.post("/retailer/{pr_id}/delete")
def delete_retailer(pr_id: int, db: Session = Depends(get_db)):
    pr = db.get(PromoRetailer, pr_id)
    promo_id = pr.promo_id
    _remove_attachment_files([pr])
    db.delete(pr)
    db.commit()
    return RedirectResponse(f"/promo/{promo_id}", status_code=303)


# ---- customer claim (inbound) -----------------------------------------------
@app.post("/retailer/{pr_id}/claim")
async def update_claim(pr_id: int, request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    pr = db.get(PromoRetailer, pr_id)
    cc = pr.customer_claim or CustomerClaim(promo_retailer_id=pr_id)
    cc.amount_claimed = _parse_float(form.get("amount_claimed"))
    cc.claim_date = _parse_date(form.get("claim_date"))
    cc.status = form.get("status", "Awaiting Claim")
    cc.notes = form.get("notes", "").strip()
    if cc.id is None:
        db.add(cc)
    db.commit()
    return RedirectResponse(f"/promo/{pr.promo_id}", status_code=303)


# ---- attachments (files against a customer block) ---------------------------
@app.post("/retailer/{pr_id}/attach")
async def upload_attachment(pr_id: int, file: UploadFile = File(...),
                            db: Session = Depends(get_db)):
    pr = db.get(PromoRetailer, pr_id)
    if pr and file and file.filename:
        stored, size = _save_upload(file)
        db.add(Attachment(
            promo_retailer_id=pr_id,
            filename=os.path.basename(file.filename),
            stored_name=stored,
            content_type=file.content_type or "",
            size=size,
        ))
        db.commit()
    return RedirectResponse(f"/promo/{pr.promo_id}", status_code=303)


@app.get("/attachment/{att_id}")
def download_attachment(att_id: int, db: Session = Depends(get_db)):
    att = db.get(Attachment, att_id)
    if not att:
        return RedirectResponse("/promos", status_code=303)
    path = os.path.join(UPLOAD_DIR, att.stored_name)
    if not os.path.exists(path):
        return RedirectResponse(f"/promo/{att.promo_retailer.promo_id}", status_code=303)
    return FileResponse(path, filename=att.filename,
                        media_type=att.content_type or "application/octet-stream")


# ---- promotion documents (vendor promo sheets, approvals, the claim as sent) ---
def _save_upload(file) -> tuple[str, int]:
    """Copy an uploaded file into UPLOAD_DIR under a fresh name; (stored name, size)."""
    stored = f"{uuid.uuid4().hex}{os.path.splitext(file.filename)[1]}"
    dest = os.path.join(UPLOAD_DIR, stored)
    with open(dest, "wb") as out:
        shutil.copyfileobj(file.file, out)
    return stored, os.path.getsize(dest)


@app.post("/promo/{promo_id}/documents")
async def upload_documents(promo_id: int, request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    promo = db.get(Promotion, promo_id)
    if not promo:
        return RedirectResponse("/promos", status_code=303)
    label = (form.get("label") or "").strip()
    for f in form.getlist("files"):
        if getattr(f, "filename", ""):
            stored, size = _save_upload(f)
            db.add(PromoDocument(promo_id=promo_id, label=label,
                                 filename=os.path.basename(f.filename), stored_name=stored,
                                 content_type=f.content_type or "", size=size))
    db.commit()
    return RedirectResponse(f"/promo/{promo_id}#documents", status_code=303)


@app.get("/promo/document/{doc_id}")
def download_document(doc_id: int, db: Session = Depends(get_db)):
    doc = db.get(PromoDocument, doc_id)
    if not doc:
        return RedirectResponse("/promos", status_code=303)
    path = os.path.join(UPLOAD_DIR, doc.stored_name)
    if not os.path.exists(path):
        return RedirectResponse(f"/promo/{doc.promo_id}", status_code=303)
    return FileResponse(path, filename=doc.filename,
                        media_type=doc.content_type or "application/octet-stream")


@app.post("/promo/document/{doc_id}/delete")
def delete_document(doc_id: int, db: Session = Depends(get_db)):
    doc = db.get(PromoDocument, doc_id)
    if not doc:
        return RedirectResponse("/promos", status_code=303)
    promo_id = doc.promo_id
    path = os.path.join(UPLOAD_DIR, doc.stored_name)
    if os.path.exists(path):
        os.remove(path)
    db.delete(doc)
    db.commit()
    return RedirectResponse(f"/promo/{promo_id}#documents", status_code=303)


@app.post("/attachment/{att_id}/delete")
def delete_attachment(att_id: int, db: Session = Depends(get_db)):
    att = db.get(Attachment, att_id)
    if not att:
        return RedirectResponse("/promos", status_code=303)
    promo_id = att.promo_retailer.promo_id
    path = os.path.join(UPLOAD_DIR, att.stored_name)
    if os.path.exists(path):
        os.remove(path)
    db.delete(att)
    db.commit()
    return RedirectResponse(f"/promo/{promo_id}", status_code=303)


# ---- vendor request (outbound) ----------------------------------------------
@app.post("/promo/{promo_id}/vendor")
async def update_vendor(promo_id: int, request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    promo = db.get(Promotion, promo_id)
    vr = promo.vendor_request or VendorRequest(promo_id=promo_id)
    # Blank amounts are stored blank, so the claim keeps following the calculation
    # (actual sales once entered) — service.build_promo_view. "Use calculated" clears.
    if form.get("use_calc"):
        vr.amount_aud = vr.amount_usd = None
    else:
        vr.amount_aud = _parse_float(form.get("amount_aud"))
        vr.amount_usd = _parse_float(form.get("amount_usd")) if vr.amount_aud is not None else None
    vr.status = form.get("status", "Not Sent")
    vr.claim_date = _parse_date(form.get("claim_date"))
    vr.notes = form.get("notes", "").strip()
    if vr.id is None:
        db.add(vr)
    db.commit()
    return RedirectResponse(f"/promo/{promo_id}", status_code=303)


# ---- promo workflow status (setup / approval track) -------------------------
@app.post("/promo/{promo_id}/status")
async def update_promo_status(promo_id: int, request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    promo = db.get(Promotion, promo_id)
    if promo:
        promo.status = form.get("status", promo.status)
        db.commit()
    return RedirectResponse(f"/promo/{promo_id}", status_code=303)


@app.post("/promo/{promo_id}/details")
async def update_details(promo_id: int, request: Request, db: Session = Depends(get_db)):
    """Edit promo header fields after creation (name, claim #, brand, date range)."""
    form = await request.form()
    promo = db.get(Promotion, promo_id)
    if not promo:
        return RedirectResponse("/promos", status_code=303)
    promo.name = form.get("name", "").strip()
    promo.claim_number = form.get("claim_number", "").strip()
    promo.vendor_reference = form.get("vendor_reference", "").strip()
    promo.brand = form.get("brand", "").strip()
    sd = _parse_date(form.get("start_date")) or promo.start_date
    ed = _parse_date(form.get("end_date")) or promo.end_date
    if ed < sd:
        return RedirectResponse(f"/promo/{promo_id}?err=dates", status_code=303)
    start_moved = sd != promo.start_date
    promo.start_date = sd
    promo.end_date = ed
    if start_moved:                  # products on the promo's dates: new 6wk window
        try:
            for pr in promo.retailers:
                _fill_avg_6wk(pr, [l for l in pr.lines if l.start_date is None], keep_hand=True)
        except warehouse.WarehouseUnavailable:
            pass                     # keep the old figures; "refresh 6wk avg" re-pulls later
    rate = _parse_float(form.get("aud_usd_rate"))
    if rate is not None:
        promo.aud_usd_rate = rate
    if form.get("support_basis_default"):
        promo.support_basis_default = form.get("support_basis_default")
    tgt_default = _parse_float(form.get("target_margin_default"))
    promo.target_margin_default = (tgt_default / 100.0) if tgt_default is not None else None
    csp_default = _parse_float(form.get("cogs_supplier_pct_default"))
    promo.cogs_supplier_pct_default = (csp_default / 100.0) if csp_default is not None else None
    cmp_default = _parse_float(form.get("cogs_mg_pct_default"))
    promo.cogs_mg_pct_default = (cmp_default / 100.0) if cmp_default is not None else None
    db.commit()
    return RedirectResponse(f"/promo/{promo_id}", status_code=303)


@app.post("/promo/{promo_id}/delete")
def delete_promo(promo_id: int, db: Session = Depends(get_db)):
    promo = db.get(Promotion, promo_id)
    if promo:
        _remove_attachment_files(promo.retailers)
        for doc in promo.documents:
            path = os.path.join(UPLOAD_DIR, doc.stored_name)
            if os.path.exists(path):
                os.remove(path)
        db.delete(promo)
        db.commit()
    return RedirectResponse("/promos", status_code=303)


# ---- excel export ------------------------------------------------------------
@app.get("/promo/{promo_id}/export/{view}")
def export_promo(promo_id: int, view: str, db: Session = Depends(get_db)):
    promo = db.get(Promotion, promo_id)
    if not promo:
        return RedirectResponse("/promos", status_code=303)
    pv = build_promo_view(promo)
    if view not in ("internal", "sales", "vendor", "claim"):
        view = "internal"
    buf = build_claim_workbook(pv) if view == "claim" else build_workbook(pv, view)
    fname = f"{(promo.name or 'promo').replace(' ', '_')}_{view}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'})


# ==============================================================================
# Vendor Bill Importer  —  Amazon Advertising PDFs -> NetSuite import CSV
# ==============================================================================
# Nothing here touches the promo tables. The flow is upload -> review -> download,
# with the download logging each invoice number so the same bill can't quietly be
# imported twice (NetSuite keys on External ID and would reject it anyway, but a
# warning here is cheaper than a failed import job).

@app.get("/vendor-bills", response_class=HTMLResponse)
def vendor_bills(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse(request, "bills.html", {
        "run": None, "payload": "", "history": bill_service.history(db)})


@app.post("/vendor-bills", response_class=HTMLResponse)
async def vendor_bills_upload(request: Request, files: list[UploadFile] = File(default=[]),
                              db: Session = Depends(get_db)):
    uploads = [(f.filename, await f.read()) for f in files if f and f.filename]

    if not uploads:
        return templates.TemplateResponse(request, "bills.html", {
            "run": None, "payload": "", "history": bill_service.history(db),
            "error": "Choose at least one PDF or a .zip of PDFs."})

    run = bill_service.analyse(uploads, db)
    payload = ""
    if run.rows:
        payload = bill_service.payload_for(run, bill_export.csv_text(run.rows))
    return templates.TemplateResponse(request, "bills.html", {
        "run": run, "payload": payload, "history": bill_service.history(db)})


@app.post("/vendor-bills/download")
async def vendor_bills_download(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    try:
        payload = bill_service.read_payload(form.get("payload", ""))
    except Exception:
        return RedirectResponse("/vendor-bills", status_code=303)

    bill_service.record_export(payload, db)
    numbers = [i["number"] for i in payload.get("invoices", [])]
    fname = bill_export.filename_for(numbers)
    return Response(
        content=payload["csv"],
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@app.post("/vendor-bills/{invoice_number}/imported")
def vendor_bill_mark_imported(invoice_number: str, db: Session = Depends(get_db)):
    """Tick an invoice off once its CSV has actually gone into NetSuite."""
    row = db.scalar(select(ProcessedInvoice)
                    .where(ProcessedInvoice.invoice_number == invoice_number))
    if row:
        row.imported = not row.imported
        db.commit()
    return RedirectResponse("/vendor-bills", status_code=303)


# ==============================================================================
# User management  —  /admin/users  (admin only; enforced in the middleware)
# ==============================================================================

@app.get("/admin/activity", response_class=HTMLResponse)
def admin_activity(request: Request, days: int = 30, event: str = "", who: str = "",
                   db: Session = Depends(get_db)):
    """Sign-in and account log + report usage. Admin only (middleware: /admin/...)."""
    days = days if days in (1, 7, 30, 90, 365) else 30
    event = event if event in audit.EVENTS or event == "account" else ""
    data = audit.overview(db, days, event, who.strip()[:100])
    return templates.TemplateResponse(request, "admin_activity.html", {
        **data, "days": days, "event": event, "who": who, "event_labels": audit.EVENTS,
        "area_label": _area_label, "ago": audit.ago})


@app.get("/admin/portfolios", response_class=HTMLResponse)
def admin_portfolios(request: Request, ok: str = "", err: str = ""):
    """PM teams and account managers (portfolio.py). Admin only (middleware: /admin/...)."""
    ctx = {"ok": ok, "err": err, "v": None}
    try:
        ctx["v"] = portfolio.page(sales_today())
    except bp_data.db.NotConfigured:
        ctx["err"] = "The settings database isn't configured (BRAND_PROFIT_DB_URL / TARGETS_DB_URL)."
    return templates.TemplateResponse(request, "admin_portfolios.html", ctx)


def _area_label(key: str) -> str:
    return {"home": "Home page", "admin": "Admin pages", "other": "Other pages"}.get(
        key, perms.AREA_LABELS.get(key, key).split(" (")[0])


# ---- User groups (user, 2026-12-04) --------------------------------------------
# A group holds the same access settings as an account; members follow it section by
# section unless that section is set on their own account (perms.py). Admin only (the
# middleware guards /admin/...). Changes are logged as group_* events.
def _group_ctx(g: UserGroup | None, error: str = "", db: Session | None = None) -> dict:
    brand_choices, brand_warn = _brand_choices(g)
    members = []
    if g is not None and getattr(g, "id", None) and db is not None:
        members = db.scalars(select(User).where(User.group_id == g.id).order_by(User.name, User.email)).unique().all()
    role = g.role if g is not None else "user"
    tools = (perms._json_list(g.allowed_tools) if g is not None else None) or []
    return {"g": g, "error": error, "members": members, "follow": {
                m.id: [n for a, n in _GROUP_ATTRS if perms.follows_group(m, a)] for m in members},
            "report_keys": perms.REPORT_KEYS, "tool_keys": perms.TOOL_KEYS,
            "area_labels": perms.AREA_LABELS, "vendor_areas": perms.VENDOR_AREAS,
            "cap_keys": perms.CAP_KEYS, "cap_labels": perms.CAP_LABELS, "vendor_caps": perms.VENDOR_CAPS,
            "selected": [k for k in perms.AREA_KEYS if k in tools],
            "sel_caps": [c for c in perms.CAP_KEYS if c in tools],
            "brand_choices": brand_choices, "brand_warn": brand_warn,
            "sel_brands": (perms._json_list(g.allowed_brands) if g is not None else None) or [],
            "regions": perms.REGIONS,
            "sel_regions": (perms._json_list(g.allowed_regions) if g is not None else None) or list(perms.REGIONS),
            "role": role}


@app.get("/admin/groups", response_class=HTMLResponse)
def admin_groups(request: Request, db: Session = Depends(get_db)):
    groups = db.scalars(select(UserGroup).order_by(UserGroup.name)).all()
    members = {}
    for u in db.scalars(select(User).where(User.group_id.is_not(None))).unique():
        members.setdefault(u.group_id, []).append(u)
    rows = []
    for g in groups:
        tools = perms._json_list(g.allowed_tools) or []
        rows.append({"g": g, "members": sorted(members.get(g.id, []), key=lambda m: (m.name or m.email).lower()),
                     "areas": [perms.AREA_LABELS[k].split(" (")[0] for k in perms.AREA_KEYS if k in tools],
                     "caps": [c for c in perms.CAP_KEYS if c in tools],
                     "brands": perms._json_list(g.allowed_brands) or [],
                     "regions": perms._json_list(g.allowed_regions) or list(perms.REGIONS)})
    return templates.TemplateResponse(request, "admin_groups.html", {"rows": rows})


@app.get("/admin/groups/new", response_class=HTMLResponse)
def admin_group_new(request: Request):
    return templates.TemplateResponse(request, "admin_group_form.html", _group_ctx(None))


@app.get("/admin/groups/{group_id}", response_class=HTMLResponse)
def admin_group_edit(group_id: int, request: Request, db: Session = Depends(get_db)):
    g = db.get(UserGroup, group_id)
    if not g:
        return RedirectResponse("/admin/groups", status_code=303)
    return templates.TemplateResponse(request, "admin_group_form.html", _group_ctx(g, db=db))


# literal /new LOWER, as for users
@app.post("/admin/groups/{group_id}", response_class=HTMLResponse)
@app.post("/admin/groups/new", response_class=HTMLResponse)
async def admin_group_save(request: Request, group_id: int | None = None, db: Session = Depends(get_db)):
    form = await request.form()
    name = (form.get("name", "") or "").strip()[:80]
    role = form.get("role", "user")
    role = role if role in ("user", "vendor") else "user"
    g = db.get(UserGroup, group_id) if group_id else None

    def fail(msg):
        return templates.TemplateResponse(request, "admin_group_form.html",
                                          _group_ctx(g, error=msg, db=db), status_code=400)

    if not name:
        return fail("Give the group a name.")
    clash = db.scalar(select(UserGroup).where(func.lower(UserGroup.name) == name.lower(),
                                              UserGroup.id != (g.id if g else -1)))
    if clash:
        return fail(f"There's already a group called {clash.name}.")
    if g is not None and role != g.role:
        n = db.scalar(select(func.count()).select_from(User).where(User.group_id == g.id))
        if n:
            return fail("This group has members, so it can't switch between staff and vendors. "
                        "Make a new group instead.")
    before = audit.group_snapshot(g, perms) if g is not None else None
    if g is None:
        g = UserGroup(name=name)
        db.add(g)
    g.name = name
    g.description = (form.get("description", "") or "").strip()[:300]
    g.role = role
    g.allowed_tools = perms.normalize_allowed(role, form.getlist("tools"))
    g.allowed_brands = perms.normalize_brands(form.getlist("brands"))
    g.allowed_regions = perms.normalize_regions(form.getlist("regions"))
    db.commit()
    after = audit.group_snapshot(g, perms)
    me = current_user(request)
    n = db.scalar(select(func.count()).select_from(User).where(User.group_id == g.id)) or 0
    if before is None:
        audit.log(db, "group_created", request, email=f"group: {g.name}", actor=me, detail=audit.changes({}, after))
    else:
        diff = audit.changes(before, after)
        if diff:
            audit.log(db, "group_changed", request, email=f"group: {g.name}", actor=me,
                      detail=f"{diff} ({n} member{'' if n == 1 else 's'})")
    return RedirectResponse("/admin/groups", status_code=303)


@app.post("/admin/groups/{group_id}/delete")
def admin_group_delete(group_id: int, request: Request, db: Session = Depends(get_db)):
    g = db.get(UserGroup, group_id)
    if g is None:
        return RedirectResponse("/admin/groups", status_code=303)
    if db.scalar(select(func.count()).select_from(User).where(User.group_id == g.id)):
        return templates.TemplateResponse(request, "admin_group_form.html", _group_ctx(
            g, error="Move everyone out of this group first — deleting it would change what they can see.",
            db=db), status_code=400)
    audit.log(db, "group_deleted", request, email=f"group: {g.name}", actor=current_user(request),
              detail="; ".join(f"{k}: {v}" for k, v in audit.group_snapshot(g, perms).items() if v), commit=False)
    db.delete(g)
    db.commit()
    return RedirectResponse("/admin/groups", status_code=303)


_GROUP_ATTRS = (("allowed_tools", "access"), ("allowed_brands", "brands"), ("allowed_regions", "regions"))


# ---- View as a vendor: start / stop (user, 2026-12-05) -------------------------------------
def _preview_ctx(request: Request, db: Session, error: str = "") -> dict:
    try:
        brands, warn = warehouse.brand_names(), ""
    except warehouse.WarehouseUnavailable as e:
        brands, warn = [], _warehouse_error(e)
    vendors = db.scalars(select(User).where(User.role == "vendor").order_by(User.company, User.email)).all()
    groups = db.scalars(select(UserGroup).where(UserGroup.role == "vendor").order_by(UserGroup.name)).all()
    return {"brands": brands, "brand_warn": warn, "error": error, "vendors": vendors, "groups": groups,
            "areas": [(k, perms.AREA_LABELS[k]) for k in perms.VENDOR_AREAS],
            "caps": [(k, perms.CAP_LABELS[k]) for k in perms.VENDOR_CAPS], "regions": perms.REGIONS,
            "vendor_brands": {v.id: perms.effective_brands(v) for v in vendors}}


@app.get("/admin/preview-vendor", response_class=HTMLResponse)
def preview_vendor_form(request: Request, db: Session = Depends(get_db)):
    """Admin only (middleware: /admin/...). Pick what the vendor would have, or copy a vendor
    account / vendor group, then browse the site as them."""
    return templates.TemplateResponse(request, "admin_preview_vendor.html", _preview_ctx(request, db))


@app.post("/admin/preview-vendor")
async def preview_vendor_start(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    of_user = None
    uid, gid = (form.get("user_id") or "").strip(), (form.get("group_id") or "").strip()
    if uid.isdigit() or gid.isdigit():
        # copy an existing vendor account / group exactly as perms resolves it
        if uid.isdigit():
            src = db.get(User, int(uid))
            if src is None or src.role != "vendor":
                return RedirectResponse("/admin/preview-vendor", status_code=303)
            of_user, label = src.id, src.company or src.name or src.email
        else:
            g = db.get(UserGroup, int(gid))
            if g is None or g.role != "vendor":
                return RedirectResponse("/admin/preview-vendor", status_code=303)
            src = SimpleNamespace(role="vendor", group=g, allowed_tools=None,     # resolves like a member
                                  allowed_brands=None, allowed_regions=None)
            label = f"group: {g.name}"
        tools = perms.effective_access(src) + sorted(perms.effective_caps(src))
        brands = perms.effective_brands(src) or []
        regions = perms.effective_regions(src)
    else:
        label = (form.get("label") or "").strip()[:60]
        tools = [k for k in form.getlist("tools") if k in perms.VENDOR_AREAS + perms.VENDOR_CAPS]
        brands = [b for b in form.getlist("brands") if b]
        regions = [r for r in form.getlist("regions") if r in perms.REGIONS]
        if not brands or not tools:
            return templates.TemplateResponse(request, "admin_preview_vendor.html", _preview_ctx(
                request, db, "Tick at least one brand and one report."), status_code=400)
        label = label or ", ".join(brands)
    regions = regions if set(regions) != set(perms.REGIONS) else []
    audit.log(db, "vendor_preview", request, actor=current_user(request), email=f"preview: {label}",
              detail=f"brands {', '.join(brands) or 'none'} · {', '.join(tools)}"
                     f" · regions {', '.join(regions) or 'all'}")
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(PREVIEW_COOKIE, _preview_token(label, tools, brands, regions, of_user),
                    max_age=PREVIEW_MAX_AGE, httponly=True, samesite="lax", secure=_is_https(request))
    return resp


@app.post(_PREVIEW_STOP)
def preview_stop(request: Request):
    """Reached while previewing (the middleware lets it through for the admin behind it)."""
    p = previewing(request) or _preview_from_cookie(request)
    back = f"/admin/users/{p.of_user}" if p is not None and p.of_user else "/admin/preview-vendor"
    resp = RedirectResponse(back, status_code=303)
    resp.delete_cookie(PREVIEW_COOKIE)
    return resp


def _rep_names() -> dict:
    """NetSuite account manager id -> name, for the users list (empty if the warehouse is down)."""
    out = {}
    try:
        for r in perms.REGIONS:
            for p in sales_explorer.options(r, sales_today())["reps"]:
                out[p["id"]] = p["name"]
    except Exception:
        pass
    return out


@app.get("/admin/users", response_class=HTMLResponse)
def admin_users(request: Request, db: Session = Depends(get_db)):
    """Users list (user, 2026-12-04: sortable columns, group and sales role shown, find box)."""
    users = db.scalars(select(User).order_by(User.role, User.email)).unique().all()
    failed = audit.failed_since_success(db)
    reps = _rep_names() if any(u.ns_rep_id for u in users) else {}
    rows = [{"u": u, "failed": failed.get(u.id, 0), "ago": audit.ago(u.last_login),
             "seen_ago": audit.ago(u.last_seen_at),
             "areas": [perms.AREA_LABELS[t] for t in perms.effective_access(u)],
             "caps": sorted(perms.effective_caps(u)),
             "brands": perms.effective_brands(u),
             "regions": perms.effective_regions(u),
             "group": perms.user_group(u),
             "own": [n for a, n in _GROUP_ATTRS if not perms.follows_group(u, a)] if perms.user_group(u) else [],
             "am": (reps.get(u.ns_rep_id) or f"NetSuite rep #{u.ns_rep_id}") if u.ns_rep_id else "",
             "pm": u.pm_name or "",
             "status": user_status(u)} for u in users]
    groups = db.scalars(select(UserGroup).order_by(UserGroup.name)).all()
    return templates.TemplateResponse(request, "admin_users.html", {"rows": rows, "groups": groups})


def _brand_choices(u: User | None) -> tuple[list[str], str]:
    """Every NetSuite brand from the warehouse, plus any already ticked on the
    account (so a brand renamed in NetSuite can still be unticked)."""
    stored = (perms._json_list(u.allowed_brands) if u else None) or []
    try:
        names, warn = warehouse.brand_names(), ""
    except warehouse.WarehouseUnavailable as e:
        names, warn = [], f"Brand list unavailable — the warehouse could not be reached ({e})."
    return sorted(set(names) | set(stored)), warn


def _people_choices(u: User | None) -> dict:
    """Account managers and product managers for the user form's "who are they in the sales
    data" pickers. Pre-selects the exact name match for an unlinked account (a suggestion,
    saved only with the form)."""
    out = {"rep_choices": [], "pm_choices": [], "people_warn": "", "sel_rep": None, "sel_pm": None,
           "rep_guess": False, "pm_guess": False}
    try:
        reps, pms = {}, set()
        for r in perms.REGIONS:
            o = sales_explorer.options(r, sales_today())
            for p in o["reps"]:
                reps[p["id"]] = p["name"]
            pms |= {p for p in o["pms"] if p and p != sales_explorer.NO_PM and p != "Unmanaged"}
        out["rep_choices"] = [{"id": i, "name": n} for i, n in sorted(reps.items(), key=lambda x: x[1])]
        out["pm_choices"] = sorted(pms)
    except Exception as e:                                   # warehouse or settings DB down
        out["people_warn"] = f"Account manager / PM lists unavailable ({e})."
    if u is not None:
        out["sel_rep"], out["sel_pm"] = u.ns_rep_id, u.pm_name
        name = (u.name or "").strip().lower()
        if u.ns_rep_id is None and name:
            hit = [p["id"] for p in out["rep_choices"] if p["name"].strip().lower() == name]
            if len(hit) == 1:
                out["sel_rep"], out["rep_guess"] = hit[0], True
        if not u.pm_name and name:
            hit = [p for p in out["pm_choices"] if p.strip().lower() == name]
            if len(hit) == 1:
                out["sel_pm"], out["pm_guess"] = hit[0], True
    return out


def _user_form_ctx(u: User | None, notice: str = "", link: str = "",
                   error: str = "", emailed: bool | None = None) -> dict:
    brand_choices, brand_warn = _brand_choices(u)
    return {"u": u, **_people_choices(u), **_group_choices(u),
            "roles": perms.ROLES, "role_labels": perms.ROLE_LABELS,
            "report_keys": perms.REPORT_KEYS, "tool_keys": perms.TOOL_KEYS,
            "area_labels": perms.AREA_LABELS, "vendor_areas": perms.VENDOR_AREAS,
            "cap_keys": perms.CAP_KEYS, "cap_labels": perms.CAP_LABELS, "vendor_caps": perms.VENDOR_CAPS,
            "sel_caps": sorted(perms.effective_caps(u)) if u else [],
            "selected": perms.effective_access(u) if u else [],
            "brand_choices": brand_choices, "brand_warn": brand_warn,
            "sel_brands": (perms._json_list(u.allowed_brands) if u else None) or [],
            "regions": perms.REGIONS,
            "sel_regions": perms.effective_regions(u) if u else list(perms.REGIONS),
            "notice": notice, "set_link": link, "error": error, "emailed": emailed,
            "email_on": bool(notify.WEBHOOK_URL),
            "invite_ttl": notify.in_words(INVITE_TOKEN_TTL_MIN),
            "reset_ttl": notify.in_words(RESET_TOKEN_TTL_MIN),
            "history": _history(u), "event_labels": audit.EVENTS, "area_label": _area_label,
            "ago": audit.ago}


def _group_choices(u: User | None) -> dict:
    """Groups for the user form: the list, each one's settings for the page's script, and
    which of this person's sections are their own rather than the group's."""
    db = SessionLocal()
    try:
        gs = db.scalars(select(UserGroup).order_by(UserGroup.name)).all()
        data = {g.id: {"role": g.role, "name": g.name,
                       "tools": perms._json_list(g.allowed_tools) or [],
                       "brands": perms._json_list(g.allowed_brands) or [],
                       "regions": perms._json_list(g.allowed_regions) or list(perms.REGIONS)} for g in gs}
        groups = [{"id": g.id, "name": g.name, "role": g.role} for g in gs]
    finally:
        db.close()
    gid = getattr(u, "group_id", None) if u is not None else None
    return {"groups": groups, "group_data": data, "sel_group": gid if gid in data else None,
            "own": {n: (gid is None or getattr(u, a, None) is not None) for a, n in _GROUP_ATTRS}}


def _history(u: User | None):
    if u is None or getattr(u, "id", None) is None:
        return None
    db = SessionLocal()
    try:
        return audit.user_history(db, u)
    finally:
        db.close()


@app.get("/admin/users/new", response_class=HTMLResponse)
def admin_user_new(request: Request):
    return templates.TemplateResponse(request, "admin_user_form.html", _user_form_ctx(None))


@app.get("/admin/users/{user_id}", response_class=HTMLResponse)
def admin_user_edit(user_id: int, request: Request, db: Session = Depends(get_db)):
    u = db.get(User, user_id)
    if not u:
        return RedirectResponse("/admin/users", status_code=303)
    return templates.TemplateResponse(request, "admin_user_form.html", _user_form_ctx(u))


# Order matters: decorators apply bottom-up, so the literal /new must be the
# LOWER one or "{user_id}" is registered first and tries to parse "new" as an int.
@app.post("/admin/users/{user_id}", response_class=HTMLResponse)
@app.post("/admin/users/new", response_class=HTMLResponse)
async def admin_user_save(request: Request, user_id: int | None = None,
                          db: Session = Depends(get_db)):
    form = await request.form()
    email = (form.get("email", "") or "").strip().lower()
    name = (form.get("name", "") or "").strip()
    role = form.get("role", "user")
    if role not in perms.ROLES:
        role = "user"
    # Group (user, 2026-12-04): a section the admin leaves on "same as the group" is stored
    # NULL so it follows later changes to the group; one set for this person is stored
    # explicitly (even empty), because NULL would mean the group's.
    gid_raw = (form.get("group_id", "") or "").strip()
    group = db.get(UserGroup, int(gid_raw)) if gid_raw.isdigit() else None
    if group is not None and (role == "admin" or group.role != role):
        group = None
    in_group = group is not None

    def own(section: str) -> bool:
        return not in_group or form.get("own_" + section) == "on"

    allowed = perms.normalize_allowed(role, form.getlist("tools"), explicit=in_group) if own("access") else None
    brands = perms.normalize_brands(form.getlist("brands"), explicit=in_group) if own("brands") else None
    regions = perms.normalize_regions(form.getlist("regions"), explicit=in_group) if own("regions") else None
    company = (form.get("company", "") or "").strip()
    active = form.get("active") == "on"

    u = db.get(User, user_id) if user_id else None
    before = audit.snapshot(u, perms) if u is not None else None

    if u is None:
        if not email:
            return templates.TemplateResponse(
                request, "admin_user_form.html",
                _user_form_ctx(None, error="An email address is required."),
                status_code=400)
        if db.scalar(select(User).where(User.email == email)):
            return templates.TemplateResponse(
                request, "admin_user_form.html",
                _user_form_ctx(None, error=f"{email} already has an account."),
                status_code=400)
        # No password is set here. The user chooses their own via the link below,
        # so nobody — including whoever creates the account — ever knows it.
        u = User(email=email, password_hash="")
        db.add(u)
        new_account = True
    else:
        if email and email != u.email:
            clash = db.scalar(select(User).where(User.email == email, User.id != u.id))
            if clash:
                return templates.TemplateResponse(
                    request, "admin_user_form.html",
                    _user_form_ctx(u, error=f"{email} already has an account."),
                    status_code=400)
            u.email = email
        new_account = False

    # Guard against removing the last way in: the final active admin must stay
    # an active admin, or the next deploy with APP_PASSWORD blank locks everyone out.
    if not new_account and u.role == "admin" and (role != "admin" or not active):
        others = db.scalar(select(func.count()).select_from(User).where(
            User.role == "admin", User.active.is_(True), User.id != u.id))
        if not others:
            return templates.TemplateResponse(
                request, "admin_user_form.html",
                _user_form_ctx(u, error="This is the only active admin — promote "
                                        "someone else before changing this account."),
                status_code=400)

    u.name = name
    u.role = role
    u.group_id = group.id if in_group else None
    u.allowed_tools = allowed
    u.allowed_brands = brands
    u.allowed_regions = regions
    u.company = company if role == "vendor" else ""
    rep_raw = (form.get("ns_rep_id", "") or "").strip()
    u.ns_rep_id = int(rep_raw) if rep_raw.isdigit() and role != "vendor" else None
    u.pm_name = ((form.get("pm_name", "") or "").strip() or None) if role != "vendor" else None
    u.active = active
    db.commit()
    db.refresh(u)                     # reload .group for the snapshot
    me = current_user(request)
    after = audit.snapshot(u, perms)
    if before is None:
        audit.log(db, "account_created", request, user=u, actor=me, detail=audit.changes({}, after))
    else:
        diff = audit.changes(before, after)
        if before["Active"] != after["Active"]:
            audit.log(db, "account_enabled" if u.active else "account_disabled", request, user=u,
                      actor=me, detail=diff)
        elif diff:
            audit.log(db, "account_changed", request, user=u, actor=me, detail=diff)

    if new_account:
        # Creating emails nothing: check the access you've just set, then send the
        # invite from the "Sign-in" box (with a note, if you like). Same as 3PL Portal.
        return templates.TemplateResponse(request, "admin_user_form.html", _user_form_ctx(
            u, notice="Account created. Check their access, then send the invite below."))
    return RedirectResponse("/admin/users", status_code=303)


@app.post("/admin/users/{user_id}/send-link", response_class=HTMLResponse)
@app.post("/admin/users/{user_id}/set-password-link", response_class=HTMLResponse)
async def admin_user_send_link(user_id: int, request: Request, db: Session = Depends(get_db)):
    """Email an invite (no password yet) or a password reset, and show the link too."""
    u = db.get(User, user_id)
    if not u:
        return RedirectResponse("/admin/users", status_code=303)
    if not u.active:
        return templates.TemplateResponse(request, "admin_user_form.html", _user_form_ctx(
            u, error="This account is disabled — enable it before sending a link."), status_code=400)
    form = await request.form()
    note = (form.get("note", "") or "").strip()[:1000]
    send = form.get("send", "email") == "email"
    me = current_user(request)
    purpose = notify.RESET if u.password_hash else notify.INVITE
    link, emailed = _issue_link(db, u, request, purpose=purpose, note=note, send=send,
                                invited_by=(getattr(me, "email", "") if me is not None
                                            and getattr(me, "id", None) else ""))
    what = "invite" if purpose == notify.INVITE else "password reset"
    audit.log(db, "link_sent", request, user=u, actor=me,
              detail=f"{what} " + ("emailed" if emailed else "link copied by the admin" if not send
                                   else "email failed, link copied"))
    if not send:
        msg = f"New {what} link below — copy it to them yourself. Any earlier link is now dead."
    elif emailed:
        msg = (f"{what.capitalize()} emailed to {u.email}. The link is below too, in case it's slow "
               "to arrive (first emails can take a few minutes, or land in Junk).")
    elif notify.WEBHOOK_URL:
        msg = f"The email couldn't be handed to the mail service — copy the {what} link below to them."
    else:
        msg = f"Email isn't set up on this server — copy the {what} link below to them."
    return templates.TemplateResponse(request, "admin_user_form.html",
                                      _user_form_ctx(u, notice=msg, link=link, emailed=emailed))


@app.post("/admin/users/{user_id}/delete")
def admin_user_delete(user_id: int, request: Request, db: Session = Depends(get_db)):
    u = db.get(User, user_id)
    if u:
        others = db.scalar(select(func.count()).select_from(User).where(
            User.role == "admin", User.active.is_(True), User.id != u.id))
        if u.role == "admin" and not others:
            return templates.TemplateResponse(
                request, "admin_user_form.html",
                _user_form_ctx(u, error="This is the only active admin — it cannot be deleted."),
                status_code=400)
        audit.log(db, "account_deleted", request, user=u, actor=current_user(request), commit=False,
                  detail=f"{u.name or u.email} ({u.role}); sign-ins {u.login_count or 0}")
        db.delete(u)
        db.commit()
    return RedirectResponse("/admin/users", status_code=303)
