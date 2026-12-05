# Reporting Site — Macgear Reporting (reports + internal tools, one login)

**Vision (user, 2026-10-15):** this site becomes Macgear's central reporting hub
and **replaces Power BI** — revenue / sales reporting, sell-through for staff and
vendors, and **KPI tracking** to come. Build new reporting here rather than in a
.pbix.

**Moved here from `Vendor Credit Claims/` on 2026-10-15** (user's decision): the
apps.macgeargroup.com site is becoming **reporting.macgeargroup.com** — one site
for staff AND vendors, reports first, the two original tools under a Tools menu.
This supersedes the 2026-09-30 design of a *separate* reporting app with identity
handed off from apps (`Sell Through/CLAUDE.md`, "Reporting site"); the rest of that
design (vendor isolation, 2FA, server-side filtering, audit) still applies.

The folder was copied with its git history; `Vendor Credit Claims/` is left in
place until the user confirms it can go. The GitHub repo
(`MacgearCode/Vendor-credit-claims`), docker service `claims` and droplet clone
path are unchanged. **LIVE at https://reporting.macgeargroup.com since 2026-10-15**
(commit d5acda1); apps.macgeargroup.com and promos.macgeargroup.com 301 to it with the
path kept. Runbook: `deploy/DEPLOY-BASIC.md` "Going live as reporting…". Go-live notes:
the `reporting` DNS A record was added late, so Caddy's first certificate attempts hit
NXDOMAIN and some resolvers cached "not found" for the SOA's 30 min; and a mistyped
warehouse host in the droplet `.env` broke the warm-up — compare the host, not the whole URL.

| Path | What | Audience |
|---|---|---|
| `/` | Home — internal sales (sell-in $ tick only), sell-through snapshot, report + tool cards | everyone |
| `/reports/sales` | Sales Explorer — Macgear revenue, any FY period vs LY, build-your-own matrix, Excel | staff with Sell-in $ |
| `/reports/items` | Item Explorer — search + leaderboards; `/reports/items/i/<code>` = one item | staff, vendors |
| `/reports/table` | Sell-Through Table — the weekly workbook live; `/reports/table/export.xlsx` | staff, vendors |
| `/reports/sell-through` | Sell-Through Dashboard (from `Sell Through/prototype/`) | staff, vendors |
| `/reports/weekly` | Weekly Sell-Through — the consolidated weekly report, full screen | staff, vendors (2026-12-04) |
| `/reports/field` | Field Activity — Mova reps from Repsly: dashboard, display compliance, feed, schedule, visits, reps, photos | staff only |
| `/reports/ageing` | Inventory Ageing — NetSuite ageing report history; brand → product → location tree | staff; vendors units only (2026-12-05) |
| `/updates` | What's new — the site's update log (`app/updates.md`) | everyone, filtered by area |
| `/tools` | Tools landing (tools are also listed in the side menu) | staff |
| `/promos` | Vendor Promos — promotional credit claims | sales, finance |
| `/targets` | Targets — build sales targets on NetSuite actuals, commit the official set (Postgres `targets` schema) | staff with the area |
| `/forecasting` | Forecasting — demand forecast per SKU × channel, buy suggestions, weekly replenishment (Postgres `forecasting` schema; LOCAL only, 2026-11-30) | staff with the area |
| `/vendor-bills` | PDF Bill Upload — Amazon Advertising → NetSuite CSV | accounts |
| `/reports/open-orders` | Open Orders — open sales order lines: value, picking lines, age, Top 10s, order / product list (LOCAL only) | staff with the area ($ needs Sell-in $); vendors: unit totals by retailer × product |
| `/reports/gl/mova`, `/reports/gl/anker` | GL Accounts — every posting on the PMs' balance-sheet accounts, balances + lines (live 2026-11-20) | staff with that group's area |
| `/reports/brand-profit` | Brand Profitability — NP by PM / brand after rebates, freight, vendor rebates, MDF (LOCAL only) | staff with the area + Margin |
| `/brand-profit/settings` | Brand Profitability settings — rates by month, PMs, freight / VR uploads, change log (LOCAL only) | staff with the area |
| `/admin/users` | User management | admins |
| `/admin/portfolios` | Portfolios — PM teams (senior PM ← PMs) and account managers by retailer × brand, overriding NetSuite's rep (LIVE 2026-11-24, commit 5c3cd08; seeded on the cluster) | admins |

**Adding a report or tool** takes three edits: a tile in `REPORTS` or `TOOLS`
(`app/main.py`), its key in `perms.REPORT_KEYS` / `TOOL_KEYS` + `AREA_LABELS`
(and `VENDOR_AREAS` if vendors may have it), and its URL prefix in `_TOOL_PATHS`.
Miss the last one and staff can reach it by typing the URL (vendors can't — see below).
Give a report a `group` (`sales` / `sell_through` / `product` / `field`, `main.NAV_GROUPS`) so
it lands in the right menu section — the floating rail (`_sidenav.html`, user 2026-12-04; ☰
drawer under 700px). Ungrouped reports fall into "More reports"; `tests/test_nav_groups.py`
fails until one is given. An Apple-style dock was tried and parked: `docs/parked/dock_nav.html`.

**What's new / update log (2026-10-21).** `/updates` lists `app/updates.md`, newest first
(`app/updates.py`). **With every commit people would notice, add an entry there in the same
commit**: `## YYYY-MM-DD | Title | area keys` + `- ` lines in plain words for site users. Area
keys hide an entry from anyone who can't open that area (same rule as the side menu, so `sales`
needs Sell-in $; `admin` = admins); **no keys = everyone, vendors included** — keep internal
detail out of those. Vendors may open `/updates` (`_VENDOR_OPEN_PATHS`). The side menu's
"What's new" (and the ☰ button) carry a dot until this browser has opened the page since the
newest entry (`localStorage.updates_seen`). Tests: `tests/test_updates.py`.

## Access control

Roles: `admin` (everything + user management), `user` (staff — only the
reports/tools ticked), `vendor` (only the reports ticked, only the brands ticked).
Resolution lives in `app/perms.py` and is **default deny**: a report or tool added
later appears for nobody until ticked.

Two independent controls per user:
- **Areas** (`allowed_tools` — the column name predates reports; it holds report
  AND tool keys). NULL = role default. Vendors can only ever hold `VENDOR_AREAS`;
  a tool key stored on a vendor grants nothing.
- **Data scope** — `allowed_brands` (NetSuite class names, = `dim_item.brand`) and
  `allowed_regions` (AU/NZ). Staff: NULL brands = all brands. **Vendor: NULL or
  empty = NO brands** (fail closed). Regions: NULL = both, for everyone.
  `company` is display-only.

Enforcement is in the `require_login` middleware, matched on URL prefix, not on
handlers. **Vendors are allow-listed**: `/` plus the areas ticked; any path no
area claims (`/tools`, `/api/...`, a tool missing from `_TOOL_PATHS`) is 403 for
them. Reports apply the data scope **in SQL** (`sell_through._FACT_SQL` takes the
brand/region lists), so other brands' rows never leave the warehouse; the report
cache key includes the scope. Hiding a tile or menu item is presentation only.
`tests/test_access.py` drives the real middleware for these rules.

**Capabilities** widen what a report shows, not which pages open — ticked per
user under "Extra data in reports", stored in the same `allowed_tools` list:
`sell_in` (sell-in UNITS + Macgear warehouse stock quantities), `sell_in_value`
(Macgear's sales $; needs `sell_in`) and `margin` (est. GP; needs
`sell_in_value`). Default-deny for everyone but admins. **User decision
2026-10-15: vendors may see sell-in quantity; Macgear's sales $ amounts stay
hidden from them** — a vendor can hold `sell_in` only (`perms.VENDOR_CAPS`).
Enforced in SQL: without `sell_in_value` the item query selects NULL for the $
columns (`%(money)s`), so the amounts never leave the database; a test checks
nothing $-shaped reaches the page. "Retail value" (units × public RRP) is not
Macgear's sales $ and shows for everyone.

`allowed_tools` stores NULL when the selection equals the role default, so
defaults keep flowing as areas are added. Don't "helpfully" expand it.

Passwords: PBKDF2-SHA256 via `app/security.py` (copied from 3PL Portal so both
apps behave the same). An admin never sets another person's password. Only the
token's SHA-256 digest is stored, with its expiry and purpose.

**Invites and resets (2026-10-15, same design as 3PL Portal).** Creating a user emails
nothing; the user form's **Sign-in** box then sends an **invite** (no password yet, 7-day
link) or a **password reset** (45 min), with an optional personal note, Reply-To = the
admin — or "Just give me the link". The link is always shown too ("the webhook accepted
it" ≠ "it arrived"). **Forgot password?** on `/login` → `/forgot`: identical response
whether or not the address exists, and throttled (3 per address / 10 per IP per 15 min,
in-process). Disabled accounts get no link and their old links die. Status per user:
active / invited · link expires … / not invited yet / disabled. Email goes through the
**3PL Portal's n8n workflow** (`app/notify.py`, payload `app: "reporting"`) →
Graph app-only → noreply@ — env `N8N_RESET_WEBHOOK_URL`, `N8N_WEBHOOK_TOKEN` (same token
as 3PL). Unset = nothing sent, the email is logged, admins copy the link. Everything
about that mailbox (Junk on first sends, the client-secret expiry, IT-only Exchange
steps) is in `3PL Portal/docs/email_delivery.md`. Tests: `tests/test_account_email.py`.

The app refuses to demote, disable or delete the last active admin.

**Sign-in hardening (2026-12-05, user's request — "quick wins" before quoting security to management).**
`tests/test_security.py`.
- **Throttle:** 5 failed sign-ins for one email in 15 min → that email gets 429 "Too many sign-in attempts"
  (even with the right password) until the window passes; 30 failures from one IP likewise. In-process
  (`_login_fails`; single uvicorn worker), cleared by a success or a restart; logged as `sign_in_failed`
  "too many attempts".
- **Session cookie = `<user id>.<16-hex fingerprint of the password hash>`** (`session_token`,
  `_password_fp`), so ANY new password (Settings, reset link, invite) ends every other session; Settings
  re-issues the changer's own cookie. Bare-id cookies (before this change) are refused — everyone signed in
  once more after the deploy. Tests sign in with `main.session_token(uid)`.
- **Cookies are `Secure` behind Caddy:** `_is_https()` reads `X-Forwarded-Proto` (uvicorn has no
  --proxy-headers, so `request.url.scheme` is always http in production — the old `scheme == "https"`
  checks on the home_view / preview cookies were never true there).
- **Headers on every response** (`security_headers` middleware, outermost): X-Frame-Options SAMEORIGIN,
  X-Content-Type-Options nosniff, Referrer-Policy strict-origin-when-cross-origin, HSTS 1 year over
  HTTPS. No CSP yet (pages rely on inline scripts and cdnjs).

**User groups (2026-12-04, user's request: 14 users, heading past 50)** — `UserGroup` (table
`user_groups`: name, description, role user|vendor, allowed_tools / allowed_brands / allowed_regions),
`User.group_id` (additive column; relationship `lazy="joined"` so the middleware's detached user keeps
it). `perms._raw`: each of the three settings = the person's own column if NOT NULL, else the group's
(only if `group.role == user.role`; admins ignore groups), else the role default. So in a group, NULL
means "same as the group" and a section set for the person is stored explicitly even when empty
(`normalize_*(…, explicit=True)`; `"[]"` brands = all brands for staff, nothing for a vendor). User form:
Group picker (only the role's groups) + a "Set differently for this person" switch per section
(access / brands / regions) — off = ticks show the group's, locked, and save as NULL; picking a group
resets the switches. Shared ticks partial `_access_fields.html` (user + group forms). `/admin/groups`
list / new / edit / delete: delete refused while it has members, staff ↔ vendor switch refused with
members; `group_created / changed / deleted` in the activity log (detail = before → after + member
count), the account diff has "Group". Users list (`admin_users.html`): sortable headings (`data-v`
per cell, blanks last), Group + Sales role (AM = `ns_rep_id` → name via `sales_explorer.options`, PM =
`pm_name`) columns, find box + role / group / AM-PM filters (sort + filters in `localStorage
admin_users_view`). Tests: `tests/test_groups.py`.

**View as a vendor (2026-12-05, user's request: see what a vendor sees without a fake account)** —
`/admin/preview-vendor` (side menu Admin → "View as vendor"; also "View as this vendor" on a vendor's user
page): pick brands / reports / sell_in / regions, or copy a vendor account or vendor group as perms
resolves it. Sets signed cookie `mg_vendor_preview` (base64 JSON, 8 h); the middleware, for an ADMIN only
(or local auth-off), swaps in `main.VendorPreview` (role vendor, id None) as `request.state.user`, so the
real vendor rules, SQL scope and page code run; the admin is `request.state.real_user`. Read-only: any
non-GET is 403 while previewing except `POST /preview/stop` (clears the cookie → back to the form or the
vendor's page). Admin pages are 403 during a preview. Orange bar at the bottom of every page
(`_sidenav.html`, `previewing()`). Start is logged (`vendor_preview` in the activity log). No usage is
recorded for the preview (id None). Tests: `tests/test_preview.py`.

**Activity logging (2026-11-19, user's request; admin only)** — `app/audit.py`, `tests/test_audit.py`,
pages `/admin/activity` (`admin_activity.html`, also in the side menu) and an Activity card on
`/admin/users/<id>`; the users list shows last sign-in (ago + date, count, IP on hover), last active
and failed sign-ins since the last success. Stored in the app's SQLite: `users.last_login` (existed) +
`last_login_ip`, `login_count`, `last_seen_at` (written at most every 5 min per user); table
`auth_events` (sign_in, sign_in_failed with the reason, sign_out, password_set, reset_requested,
link_sent, account_created / changed / disabled / enabled / deleted with a before → after diff and
the admin who did it; user_id is not a FK so history survives a deleted account; pruned after 400
days at startup); table `usage_days` (user × Sydney day × area: page opens counted in the auth
middleware for GET 200 text/html only — not JSON, assets or denied pages; area = the `_TOOL_PATHS`
key, else home / admin / other). **The whole `/admin/...` prefix is admin-only in the middleware**
(was `/admin/users`; `/admin/sync-pricing` stays token-exempt). Client IP = the LAST
`X-Forwarded-For` entry (Caddy's; uvicorn runs without --proxy-headers). The visitor still gets one
generic failure message — the reason is only in the admin log. Logging never raises into a request.

### Before the first real vendor account (from the 2026-09-30 design — NOT done)

1. Retire the legacy `APP_PASSWORD` admin login, and make "no users + no
   APP_PASSWORD" refuse to start instead of disabling auth.
2. 2FA (TOTP) at login, recovery codes, admin can reset a user's 2FA (`segno` is
   already in requirements for the QR).
3. Audit log of vendor access (page views / exports).
4. Postgres-side isolation: a `reporting_vendor` role with SELECT only on a
   `vendor` schema of views + RLS on brand; today the app uses `reporting_read`
   and filters in its SQL.
5. Decide whether pre-Macgear Eufy history (`customer_department = 'EUFY
   Historical'`) is shown to vendors — the report currently includes it, as the
   prototype did.

## Reports

Data comes from the warehouse (`macgear_reporting` on the DO cluster) through
`REPORTING_DB_URL` = the read-only `reporting_read` role (`app/warehouse.py`;
connection per query, results cached 10 min per scope). Locally `.env` holds it
(gitignored; copied from `Sell Through/.env` `REPORTING_READ_DB_URL`) and
`run.ps1` loads it. Without it, reports show "warehouse could not be reached"
and the tools still work. The droplet will need the variable (already wired in
`deploy/docker-compose.basic.yml`) and to be a trusted source on the cluster.

**Sell-Through** (`app/sell_through.py` + `templates/report_sell_through.html`):
the prototype's builder and page, with the JSON built per request and scoped.
Checked 2026-10-15 against `build_prototype.build(26, 10)` on live data: units,
SOH, on order, SKU counts, retailer lists and product picks identical; retail
value differs only where a sum lands on exactly $x.50 (exact Decimal + round
half-up here vs pandas float rounding). Vendor scope ANKER+EUFY WE 2026-10-11 =
AU 6,312 / NZ 878 units = direct SQL. The page is self-styled (not `base.html`)
because its class names collide with `style.css`. Light + dark (2026-10-15): same
rule as the other report pages — dark unless the viewer chose light in the side
menu; colours are CSS variables (`[data-theme="dark"]` block), the SVG charts
read them at draw time and redraw when the theme flips (MutationObserver).

**Home page — "My sales" and the previous month (2026-12-01, user).** `users.ns_rep_id` (NetSuite
rep id) / `users.pm_name` are set by an admin on /admin/users (pickers; an exact name match is only
pre-selected). A linked person opens on My accounts (`{"rep": id}`) and/or My brands (`{"pm": name}`,
own brands only, not the team - user's choice) or All Macgear; `?view=am|pm|all`, remembered in the
`home_view` cookie. `sales.summary(today, margin, f)` then takes days / targets / Who's driving from
`sales_explorer.home_days / home_targets / home_tops` - the explorer's own rep / PM filter over one
shared day x customer x brand cube per region (`sx_home`, last FY start -> today, deductions +
category split), so the home page and Sales Explorer agree (checked: Deborah AU Nov 400,503 / target
381,983; Rachel Harris AU 1,325,161 / 1,119,709, NZ 488,534 / 580,957). Unallocated freight and
intercompany belong to nobody. A region with no FY sales and < $1,000 target is hidden. `?m=prev` =
the panel as at last month's last day (finished month: no pace / Today pills, "Target missed"). Admins
(and sign-in-off local runs) get "View as..." (`?who=rep:<id>|pm:<name>`), never remembered.

**Home page** (`app/sales.py`, `templates/home.html`, built 2026-10-15). For users
with `sell_in_value` (never vendors — the route doesn't even build it): AU and NZ
side by side, never summed — month-to-date revenue vs the same dates last year,
"on pace for" (MTD ÷ weekdays so far × weekdays in month), today, FY quarter- and
year-to-date vs LY, est. GP (margin tick), a cumulative-by-day chart (this month,
last month, same month LY, target line when loaded), and top customers / brands /
reps / items this month. Everyone with a sell-through report also gets a
sell-through snapshot (last week's units, WoW, top 5) in their scope.
- Revenue = `fact_sales_line.net_sales` by `date_key`. **Periods use Macgear's FY,
  April–March (FY27 = Apr 2026–Mar 2027), Q1 = Apr–Jun.** "Today" is Sydney's
  date (`sales_today()`).
- **Two calendars, by subject (user, 2026-10-15; root CLAUDE.md "Which calendar
  where"):** internal revenue → financial year (Apr–Mar); sell-through, and sell-in
  shown next to sell-through (always for vendors) → calendar year. Today the
  sell-through pages use rolling weeks (4/13/26/52), so no conflict yet — any
  YTD / quarter added to Item Explorer, the table or the dashboard must be
  CALENDAR; anything added to the revenue side must be FY. Label every period.
- Checked 2026-10-15 vs independent SQL: AU MTD $8,485,109 (LY $1,944,926), FY27
  YTD $63,432,141 (LY $27,713,755), GP MTD $2,583,861; NZ MTD $1,749,081, YTD
  $14,643,586 — equal.
- **Targets:** `sales.targets()` reads `reporting.sales_target` (country_code,
  month_start, amount — finer rows summed) if the table exists; until then tiles
  say "No target loaded". The Targets app (`Targets/targets.db`) holds FY27
  targets by country × brand × customer × month — the natural source to export.
- Daily series ~6 s to build; cached + warmed like every report.
- **Revenue vs a NetSuite figure (2026-10-15).** `net_sales` already = invoices +
  credit memos on the Sales account (all of them inventory items — "inventory
  credits"); freight / rebate / misc credits post to other accounts and aren't
  revenue. AU Oct-to-date at the 3:32pm (Brisbane) data: invoices $8,905,740 −
  credits $304,207 = **$8,601,533**. The user's NetSuite figure $9,103,960 ≈ that
  + **AU→NZ intercompany $506,110** ($9,107,643) — so their search includes
  intercompany, which the warehouse rule (2026-10-14) excludes. Asked the user
  which the site should show; don't change `net_sales` without that answer.
- **How fresh (measured 2026-10-16):** NetSuite → Zone export → S3 lands **every
  30 min, at :17 and :47** (the runbook's "15 min" isn't what Zone is set to) →
  Windmill load every 15 min (:05/:20/:35/:50, all OK, <8 s) picks each file up ~3 min
  later → site. The site no longer waits on a TTL: `sales.data_version()` (newest Last
  Modified + recent line count, ~0.1 s) is a **warehouse watch** checked every minute;
  when it changes every sales/stock cache entry (`SALES_CACHE_PREFIXES`) is expired
  and the used ones rebuilt at once ⇒ invoice → home page ≈ Zone wait (≤30 min) + ~3
  + ~1–2 min. Setting the Zone sales export to 15 min is the remaining big lever
  (user's change in Zone).
- **The recurring "NetSuite says more" question = intercompany.** AU Oct-to-date
  2026-10-16: site $8,774,786 + AU→NZ intercompany $506,110 = $9,280,896 = the user's
  NetSuite figure. The home tiles now show "Excl. $… intercompany to NZ"
  (`sales.intercompany()`); revenue still excludes it (warehouse rule) until the user
  decides otherwise. The "latest
  change" chip is the newest NetSuite Last Modified in the data, read as
  **Brisbane** time (scheduled exports) and shown in Sydney time.

**Morning sales post to Teams** (`app/teams.py` + `app/teams_chart.py`, route
`POST /internal/teams/daily-sales`, `tests/test_teams.py`; built 2026-11-16, card redesigned and
live 2026-12-01, user's requests). The home page's AU / NZ figures as an Adaptive Card posted to a
Teams **Workflows** webhook (old Incoming Webhook connectors are retired). Windmill
`f/sellthrough/teams_daily_sales` (`Sell Through/windmill/`, schedule `teams_daily_sales_0700`,
every day 07:00 Sydney = 9am NZ — after the :47 Zone export / :50 load) calls the route with
`Authorization: Bearer <TEAMS_SALES_TOKEN>`; the route is in `_AUTH_EXEMPT_PREFIXES`
(`/internal/teams`) and checks the token itself (constant-time; unset = always 401). It builds
`sales.summary(as_of, margin=False)` — the home page's own code — and posts to
`TEAMS_SALES_WEBHOOK_URL`. `?dry_run=true` returns the card, `?day=YYYY-MM-DD` reports another day.
Errors are non-2xx (401 / 400 / 502 webhook / 503 warehouse or no URL) so the job emails aaron@.
- **Where it posts (user, 2026-12-01):** the company group chat **Daily Sales Report (ANZ)**, LIVE
  from 2026-12-01 (first post run by hand; schedule enabled at 07:00 Sydney / 9am NZ, user). The
  Workflow is Aaron's ("Send webhook alerts to a chat"): trigger → For each attachment → "Post card
  in a chat or channel" (Flow bot, Adaptive Card = `items('For_each')?['content']`). Changing the
  destination = that step's Post in, in Power Automate; the URL stays. Workflows can NOT post to the
  notes-to-self chat (`48:notes` → Graph "not a ChatThread"); test in "Chat with Flow bot".
- **The card (user, 2026-12-01):** one AU | NZ row per section so the countries line up — month
  (headline, vs LY, target line + bar, chart), FQ to date, FY to date (vs the target to the same day
  + "x% of the full …, on pace for …"), Yesterday. Target status colours: Good ≥ 100%, Warning
  ≥ 90%, Attention below; bars are coloured block-character TextRuns (coloured Columns rendered as
  tall padded blocks). A finished month = actual vs target, a running month = pace vs target.
  **Chart** = `teams_chart.month_chart`: the home page's cumulative month chart (this month area,
  last month / same month LY dashed, straight target line) drawn with the stdlib only (3×
  supersampled masks → RGBA PNG via zlib, transparent background), embedded as a `data:` URI,
  legend as card text. ~5 KB per region; the whole card ~22 KB — Teams' card limit is ~28 KB, so no
  more than one chart per region (a test checks the size).
- **User decisions 2026-11-16:** figures as at the **end of yesterday** (a morning post would
  otherwise show a near-empty "today" and ~$0 MTD on the 1st); "Yesterday" replaces "Today";
  **Monday = Fri–Sun** in one figure; **no GP anywhere** (margin off, so it never enters the card);
  every day. On the day after month end the month block reads "<Month> — full month". AU and NZ
  never summed.
- The webhook URL is a secret (anyone with it can post). It posts as the Workflow's Flow bot.
  Only a chat whose members already have Sell-in $ should receive it.

**Sales Explorer** (`app/sales_explorer.py`, `templates/sales_explorer.html`, built
2026-10-15 to carry the core of the Power BI sales report). Revenue = home-page
definition; **financial-year periods** (Apr–Mar): quick (today / yesterday / this week /
MTD / QTD / YTD), full year, Q1–Q4, months; FY selector FY23→; filters account manager,
brand, retailer (customer group); every figure vs the **same dates LY**
(to-date vs to-date while a period runs). Matrix: up to 3 row levels from Retailer,
Account (store), Brand, Account manager, Item, Month — expandable tree, sortable,
share bars, GP only with `margin`; Excel = the matrix flattened. Needs the `sales`
area AND `sell_in_value` (route-checked; not listed in menus without it); never vendors.
- **Portfolios override NetSuite (2026-11-24, user):** `app/portfolio.py` + `/admin/portfolios`
  (admin only — edits stay with admins, user). Tables `pm_team` and `am_assignment` in the brand_profit
  settings schema. A sale's manager = the Portfolios row for its region × retailer (customer group) ×
  brand, else × every brand, else NetSuite's customer rep below; still the CURRENT assignment over all
  history. Everything resolves through `portfolio.am_map()` (Sales Explorer `names()` → `_am(c, b, nm)`,
  home `tops`, Sales Explorer targets per retailer × brand). Seeded from the user's `AM PM Assignment.xlsx`
  (`python -m app.portfolio <xlsx>`: AU key accounts; JB HIFI / TGG split by brand; Harvey Norman + Costco
  AU → Samantha Musson though NetSuite says Jeremy Sedley). A row can also name an ITEM CATEGORY
  (`am_assignment.category`, `dim_item.category`) within the brand — AU The Good Guys EUFY: Security →
  Chris O'Donohue, Appliances (= the sheet's "Floorcare") + Baby → Mike Bihary (user, 2026-11-24). Those
  customer × brand pairs' Sales Explorer summary rows are split by category from the line facts
  (`portfolio.split_rows`; the category id rides in the cube's rep column, deductions/rebates shared by
  revenue), home `tops` re-reads them by category. Targets are set by retailer × brand only, so such a
  target is split by the last 12 months' category sales mix (`sales_explorer.category_mix`, moves with
  sales — user's choice over freezing it). Verified locally 2026-11-24: TGG EUFY FY27 YTD Chris 2,322,081 /
  Mike 1,247,623 = the warehouse by category; AU total unchanged (106,612,537). FY27 targets reconciliation
  decisions (user, 2026-11-24): PMs follow the site, not PBI_TARGETS.xlsx; Amazon VC AU = Mike Bihary
  (NetSuite already); NZ account managers stay per NetSuite (no NZ Portfolios rows).
  **OPEN (2026-11-27, user will come back to it):** Deborah Clucas AU FY27 Q3 target = 597,796 in
  PBI_TARGETS.xlsx but 819,955 on the site (+222,159). Same committed cells; only the owner differs. The site
  follows NetSuite's rep, which is Deborah for retailers the file gives to others: JB HiFi Commercial
  104,084 (file Chris/Mike), Computers Now 47,144 (Kristy Bowes), Digidirect 24,568 + WINC 1,101 (Jeremy
  Sedley), file "Customer Service" accounts 57,695 (ASI Solution, The Brainary, Sphero Website, Pakronics,
  Solutions IT, Education Advantage, Queensland Computers), TK Maxx 9,752 (file "CHECK"); less Scorptec
  21,864 + Ethan Group 321 (file Deborah, NetSuite Customer Service). Explorer confirms 819,955 (rep 619).
  Decision pending: keep NetSuite, or add AU Portfolios retailer rows to follow the file (or fix the reps in
  NetSuite). Scripts: scratchpad `tg_recon.py` + `deb2.py`. FY27 targets LOADED to the
  cluster 2026-11-24: local commit 2 copied as cluster `targets.target_commit` id 1 (5,279 cells, identical
  to the cent: AU 120,854,795.52, NZ 41,085,533.21); scenarios were not copied (none on the cluster). PM teams (user
  2026-11-24): David ← Prasanna (Oct 2026), Rachel ← Jeffrey, Mia (assumed Apr 2026), Dale ← Charles,
  Carlo (Sep 2026); Brand Profitability's PM filter has "<senior> (team)" = brands whose PM that month
  is the senior or reports to them (`data.report(pm="team:…")`). Reassigning ends the old row the month
  before. Writes drop `portfolio.CACHE_PREFIXES`. Tests: `tests/test_portfolio.py`.
- **Account manager = the CURRENT account rep on the customer record**
  (`dim_ns_customer.account_rep_id`), applied to all history — the manager's whole
  portfolio (user, 2026-10-15). NOT the rep on each invoice (`fact_sales_line.rep_id`,
  which matched ~94%). The summary therefore has no rep column; the manager is looked
  up per customer. The home page "Account managers" list uses the same rule.
  Checked: FY27 YTD per manager = SQL grouped by `dim_ns_customer.account_rep` exactly.
- **Targets (2026-10-23):** the official committed targets (`sales.target_lines()` →
  `targets.sales_target`, cache key `sales_targets_lines`, dropped on every commit by the
  `sales_targets` prefix). Set per country × brand × retailer × month. **A retailer's
  target belongs to its NetSuite account manager** (user, 2026-10-23: NetSuite/the
  database is the source of truth — NOT Power BI's "Sales Rep Cust" on each target row,
  which split some retailers by brand, e.g. NZ JB HIFI/HN Dale vs Catherine, Amazon
  Kristy vs Mike). `retailer_ams()`: the manager on the retailer's customer records; where
  they differ, the one with most sales this + last FY (cache `sx_ram`). So Target / % of
  target columns show on Retailer, Brand, Month and Account manager rows and follow the
  manager filter; Account and Item rows show the total only. Target retailers with no
  NetSuite customer (the PBI file's "Other" catch-all, ~$2.6M AU FY27) land under
  "(no account manager)". A month the period covers partly counts by its
  share of weekdays (home page pace rule). KPI card: target for the dates shown + the
  whole period's; trend: a target line; Excel: Target + % of target. A target with no
  sales still gets a row.
- **Speed:** per-click warehouse queries took ~6 s, so each region's sales live in memory
  as a sorted columnar summary — monthly (month × customer × brand, all history,
  AU ~183k rows) + daily (this & last month and the same span LY). A range is answered
  from whole months plus days at the partial edges (`_parts`, bisect). Slices 0.02–0.06 s;
  build ~15–19 s, warmed at startup, monthly TTL 30 min, daily 5 min. **Item** isn't in
  the summary (~1M rows): Item matrices query the warehouse grouped by only the needed
  ids (0.2–3.3 s, cached).
- ⚠️ **Never filter `reporting.fact_sales_line` on `brand_id` in SQL** — the planner
  takes a path that ran past 80 s (0.13 s without it). Brand is grouped on and filtered
  in Python; rep_id / customer_id filters are fine in SQL. All warehouse connections now
  carry `statement_timeout` 60 s (`warehouse.STATEMENT_TIMEOUT_MS`).
- Growth % only off a positive LY (a net-negative LY day from credits made "+166%");
  very large growth shows as a multiple ("404×").
- Checked 2026-10-15: NZ FY27 YTD, FY26 and FY27 Q2 — every brand = independent SQL
  to $1; item-path totals = summary totals (rep / retailer / brand filters).
- Targets: columns/cards say "not loaded" until `reporting.sales_target` exists (see
  home page note).

**Field Activity** (`app/field.py`, `templates/field_*.html` + `_field_head.html` /
`_field_macros.html`, `static/field.css`; built 2026-10-17). Mova field reps from
**Repsly**, replacing the Repsly Power BI report and replicating the Field Reps
prototype's manager pages over real data. Data = `reporting.field_*` views, loaded by
`Sell Through/repsly_intake.py` (Windmill every 30 min once published — see
`Sell Through/CLAUDE.md`, "Repsly layer"). Area key `field`, **staff only** (not in
`VENDOR_AREAS`; rep GPS, notes and photos are internal — Mova vendor access is a later
decision about what they may see). Pages under `/reports/field`: dashboard, `/compliance`,
`/feed?day=` (Leaflet map from cdnjs, OSM tiles), `/schedule?week=`, `/visits` +
`/visits/{id}`, `/activity` (reps), `/photos`. Everything is cached whole (≈5k visits,
22k display answers) and expired by a warehouse watch on `field.data_version`.
- **Display compliance is what reps are measured on — rules in `field.py`'s docstring,
  tested in `tests/test_field.py`** (user, 2026-10-17): one count per store × product per
  period using the LATEST answer; blank = No; rep credited = rep on that answer;
  **Harvey Norman is the measure**: only HN grades **A–D** (column E "Core Range" of HN's
  weekly Mova file → `field.hn_product_grade`) at stores whose tier ranges the grade
  (`field.hn_store_tier`, from HN's "Store Site Group Tiering" PDF — the PDF says
  Floorcare but **the same tier applies to Outdoor Living and Personal Care too**, user
  confirmed 2026-10-18; HN stores not on the list don't count). Other grades E/F/O/S/Z
  never count. **JB / TGG** = a separate "merchandising" measure (reps can't influence
  ranging there): everything asked except a No whose follow-up says "not ranged". "Still
  on display" questions (clearance) are never compliance. Target line 80% (placeholder).
- Checked 2026-10-17 on the full history: HN floorcare last 90 days 75.5% every-answer →
  91.2% ranged-only; rep answers agree with HN's own Display SOH 83% (92% for V70 once
  the "V70 Ultra Complete" questions were mapped to the V70 Ultra SKU — reps answer them
  about the V70 Ultra).
- **Repsly times are the rep's LOCAL wall-clock time** (the API labels them +0000), so
  they're shown as they are (`hm` filter), never converted.
- A new or reworded Repsly question shows on the dashboard / compliance page as "not in
  the question map" until a row is added to `Sell Through/reference/field/question_map.csv`
  and `repsly_intake.py --reference` is run.
- Local check against the LOCAL warehouse copy: launch config `reporting-site-localdb`
  (port 8031, throwaway SQLite in %TEMP% so auth is off; the real `data/app.db` untouched).

**Weekly Sell-Through** (`app/st_weekly.py`, `templates/st_weekly.html`, `static/stw.js` +
`stw.css`; built 2026-10-20). The LAYOUT of a staff member's dashboard over the "Consolidated
Sell Through ANZ" workbook (their build guide's file-drop / IndexedDB / live-NetSuite parts were
deliberately dropped — data comes from the warehouse). Full width, sticky filter bar (market AU / NZ —
AU first, no ANZ, user 2026-10-20; brand, customer, period 13/26/52/All, sell-in reporting retailers vs all channels), headings
pinned under it, tabs Overview / Brands / Customers / Stores / Products (+ side panel) / Stock watch / How it
works, a Full screen button (F).
- One dataset per scope from `/reports/weekly/data.json` (104 weeks, ~440 KB gzipped, ~18 s to
  build, cached + warmed, expired by the sales watch); the browser does every filter and total.
  Area key `st_weekly`, **staff only** for now (not in `VENDOR_AREAS`). Sell-in, Macgear stock and
  ETAs are the `sell_in` capability — not queried without it.
- **Stores** (2026-10-20): only some retailers send stores (AU: HN, Bunnings, Bing Lee, Retravision;
  NZ: JB HI-FI, PB Tech, HN, Bunnings — `st_weekly.store_retailers`). Loaded on demand from
  `/reports/weekly/stores.json?region=&retailer=` (one retailer's stores × products; HN AU ≈ 194 stores,
  ~24k lines, ~180 KB gz, ~20 s cold — warmed last at startup) or `&code=` (one product's stores, for
  the product panel's "By store"). Picking a retailer on the Stores tab selects it as the customer,
  so the rest of the page stays retailer-safe. Per store: units, vs 6-wk / LY, SOH, cover, products
  selling, "out of stock" = sold in the last 6 weeks with SOH ≤ 0 now; a store opens its product list.
  Checked: HN AU store rows w/e 18 Oct = 2,247 = the retailer total.
- **Selecting a customer limits every number on every tab and the product panel to that customer**
  (the guide's "retailer-safe view"); Macgear open orders (all customers) are hidden then.
- Rules: 6-wk avg incl. this week; cover = retail SOH ÷ 6-wk avg (SOH ≤ 0 = 0 cover); vs LY = 364
  days earlier; **YTD is CALENDAR** (the guide said FY from 1 April — sell-through is calendar here);
  sell-in → retailer by `map_retailer`, else by normalised name (case, punctuation, "(NZ)",
  Limited/Ltd, Computers ignored). Macgear totals cover the SKUs on the page.
- **PO ETAs are a placeholder**: `reporting.fact_open_po` over `netsuite_raw.dw_open_po_line`
  (`Sell Through/db/11_open_po.sql`, written 2026-10-20, NOT applied to the cluster). Until it
  exists the page says "PO ETAs not loaded yet"; once loaded, Next ETA / the stock-watch pill /
  the panel's "Incoming Macgear stock" fill in with no code change.
- Checked 2026-10-20 vs independent SQL (w/e 18 Oct): NZ 3,214 units, 13 wks 43,011, SOH 74,466,
  sell-in (reporting retailers) 7,855; AU 20,323 / 252,466 / 292,961 / 23,803 — equal.
- Local preview without sign-in: launch config `reporting-site-preview` (port 8032, live
  warehouse via `.env`, throwaway SQLite in %TEMP%).

**Inventory Ageing** (`app/ageing.py`, `templates/ageing.html`, `tests/test_ageing.py`; built
2026-10-23, **local only** — not committed or deployed). Replaces the `Inventory Ageing/` HTML
dashboard + claude.ai artifact. Data = `reporting.fact_inventory_ageing` (`Sell Through/db/
12_inventory_ageing.sql`, loaded by `Sell Through/ageing_intake.py` from the daily NetSuite report
CSVs; rules in both files' docstrings: owned stock only — 3PL apart in units, consignment nowhere,
split by LOCATION; AU / NZ never summed; mutually exclusive bands). Area key `ageing`, **staff
only** (Macgear's stock at cost; not in `VENDOR_AREAS`); brand / region scope in SQL. One cached
payload per scope (~1.4 s, ~630 KB JSON for both regions): series per day, every item × location
line at the latest snapshot + 30 days earlier + the first snapshot, "aged since" runs; the
browser builds the tree.
- Page: region switch (one region at a time), lede + tiles vs 30 days, stacked 91–180 / 181–370 /
  370+ bars (one slot per calendar day, so the sparse Jan–Apr points sit to scale), aged-share
  lines AU vs NZ, then the **brand → product → location table** (user's request: sortable, brand
  level expanding to products) with List products (all / over 90 / 180 / 370), Value / Units,
  Location, Find, Expand / Collapse, CSV of what's listed; 3PL + consignment units card (every
  region side by side, not following the region switch — user 2026-11-10; consignment is $0 on the
  NetSuite report too, so units only); method notes.
- **Six bands + a selectable line (user, 2026-11-10):** 0–90 / 91–120 / 121–180 / 181–240 /
  241–370 / 370+ (all NetSuite bucket edges — view columns added by `Sell Through/db/14_ageing_bands.sql`),
  List products = all / over 90 / 120 / 180 / 240 / 370, and **the chosen line drives the whole
  page**: Over / % over / vs 30d columns, lede, tiles (plus up to two older lines), band chart
  (bands past the line), aged-share chart, flow text, CSV. "All stock" measures at 90. Payload
  lines are `[code, loc, 6 value + 6 unit bands now, the same 30 days ago]`; `skus[code][2:7]` =
  aged since 90 / 120 / 180 / 240 / 370. Checked on local 8 Nov: each line = the sum of its bands,
  six bands = the old four on all 401,600 rows, view and summary give identical figures.
  **The code needs db/14 on the warehouse first** (missing columns = a page error, not "not loaded")
  — applied to the cluster 2026-11-10, so it can deploy.
- **Vendors: units only (user, 2026-12-05 — company policy, no stock value to vendors; aged stock is a vendor
  issue too).** `ageing` is in `VENDOR_AREAS`; for a vendor the route passes the payload through
  `ageing.units_only` (every value slot overwritten with the matching units, ccy "units", 3PL / consignment
  zeroed) so no $ leaves the server, and the page (`units_only` → JS `UNITS`) only changes wording: no
  Measure switch, "units" everywhere, a units-only CSV (`csvUnits`). Brand scope in SQL as before.
  Tests: `test_units_only_replaces_every_value_with_units`, `test_vendor_gets_units_only`.
- **Brand and total rows are always the whole brand / region at the chosen location**; the
  List / Find filters only choose which products are listed. A product's location rows include any
  location it has left since 30 days ago, so they add up to the product (value, over 90, vs 30d).
- Checked 2026-10-23 on the local copy (22 Oct snapshot): AU A$19,831,895 / over 90 A$3,108,910 /
  vs 30d −A$544,607, NZ NZ$3,935,427 / NZ$683,688 / +NZ$135,672, AU units 264,381, brands (MOVA
  A$1,912,598, BONELK A$599,091 …), aged-in / cleared flows = the old dashboard; QA Melb and BONELK
  370+ = independent SQL; brand rows sum to the total and location rows to each product.
- Missing table (the live warehouse today) → the page says it isn't loaded; nothing else breaks.
- **Before going live** (not done): apply `12_inventory_ageing.sql` to the cluster as the owner,
  run `ageing_intake.py` (cluster) to load the history, deploy. Then a daily feed: today the CSVs
  come from Outlook by hand (`Inventory Ageing/run.ps1`); a Zone export of the same saved search
  to S3 + a loader in `netsuite_intake.py` would make it automatic. Local preview: launch config
  `reporting-site-localdb-2` (port 8033 — 8031 was in use by another session).

**Open Orders** (`app/open_orders.py`, `templates/open_orders.html`, `tests/test_open_orders.py`;
built 2026-11-19, user's request, **local only**). Data = `reporting.fact_open_so` (`Sell Through/
db/15_open_so.sql`; Zone export `dw_open_sales_orders.csv`, a whole snapshot each run, loaded by
`netsuite_intake.py` — live on the cluster since 2026-11-19). Area key `open_orders`, **staff only**
(Macgear's customers' orders; not in `VENDOR_AREAS`); brand scope = line class else item brand, in
SQL; **$ only with `sell_in_value`** (the SQL selects NULL otherwise). One cached payload per scope
(TTL 10 min; orders + lines pointing at a per-region item list; ~0.3 s), warmed at startup.
- Headline figures = `order_class = 'customer'`. Holding Orders (6870, forward orders — A$9.99m on
  19 Nov), intercompany (6871 / 9459) and samples (6889) are out unless ticked on the page; the home
  card shows Holding apart. A **picking line** = one open order line. Age = days since the order date
  (Ship Date is NetSuite's default rolling forward — shown, never used to call an order late).
  Retailer = Sales Explorer's (customer group → head office → account).
- **Vendors (user, 2026-12-04, Bonelk test account):** `open_orders` and `st_weekly` are in `VENDOR_AREAS`.
  A vendor's Open Orders is its own page (`open_orders_vendor.html`, `open_orders.vendor_view`): customer
  orders only, unit totals per retailer × product (open / ready to ship / back-ordered) — built server-side
  from the money=False payload, so order numbers, accounts, POs, dates, holding / intercompany orders and $
  never reach the browser. Item page card = `item_open_vendor` (by retailer); home card = `customer_only`;
  the item header drops the PM name for vendors. Weekly: brand scope in SQL as before; sell-in units, Macgear
  stock and PO ETAs only with the vendor's `sell_in` tick. Tests in `test_open_orders.py` / `test_st_weekly.py`.
- **Ready to ship vs back-ordered (user, 2026-11-19 — "what can we invoice NOW", and don't prioritise a
  customer that is mostly back-ordered):** every open unit is committed (stock allocated: pickable /
  invoiceable now) or back-ordered — `quantity_committed + quantity_backordered = open_qty` on every
  line (checked on the cluster). Ready value = committed × rate (`r_value`; back-ordered = open − ready);
  a ready line = committed > 0. Top 10 bars are split (solid = ready, faded = back-ordered) with a
  "Rank Top 10 by: All open / Ready to ship now" switch; Ready tile, Ready column in both lists, CSV has
  committed / back-ordered values; home card + item page show it. 19 Nov: AU customer A$2.60m of A$5.88m
  ready (44%), NZ NZ$0.24m of NZ$3.07m (8%); **Holding Orders hold A$8.99m of committed stock**.
- Page: region switch, include toggles, tiles (value, lines, units with committed / back-ordered,
  waiting > 7 days, Holding apart), **Top 10 open value and Top 10 picking lines** by retailer /
  account / brand (user), age profile chart (lines / units / value), Orders or Products list (find,
  sort, click an order for its lines, 400 rows shown, CSV = every line).
- **Home:** "Open orders" card per region (customer value or lines, lines / units / > 7 days, top 5
  retailers, Holding apart) for users with the area. **Item Explorer:** an Open orders card on the item
  page (customer figures, every line listed incl. Holding) for users with the area.
- Checked 2026-11-19 on the local copy of the 19 Nov 07:49 export: AU customer A$5,875,744.45 / 10,617
  lines / 2,155 orders, NZ NZ$3,070,458.66 / 4,764 = the loader's figures (which equal NetSuite's
  status counts on the 13 Nov sample).

**GL Accounts** (`app/gl_accounts.py`, `templates/gl_accounts.html`, `tests/test_gl_accounts.py`; built
2026-11-20, CFO Jonathan Lee's request "GL access" 2026-11-11; **LIVE 2026-11-20**, commit 1dadd62). PMs see the transactions on
the balance-sheet accounts they manage during the month instead of asking finance (a NetSuite role can't be
limited to some accounts, so it's here). Data = `reporting.fact_gl_line` (`Sell Through/db/16_gl_lines.sql`;
Zone export `DW_gl_lines`, a whole snapshot of ALL dates each run, loaded by `netsuite_intake.py`). **Two
reports, two area keys** (Jonathan: one for Mova, one for Eufy / Anker): `gl_mova` → `/reports/gl/mova`
(Rachel, Jeffrey: 11546 / 11547 recoverables, 22195 / 22196 MDF accruals) and `gl_anker` →
`/reports/gl/anker` (David, Kenneth, Dale: 11540–11545, 22191 / 22192 / 22193 CMF accruals with every
per-retailer sub-account, 22194 EUFY MDF buffer). Staff only (not in `VENDOR_AREAS`); region scope applies,
brand scope doesn't (the accounts are the scope). The account list (internal id, number, name, parent) lives
in `GROUPS` — DW_dim_account has no account numbers. A new account = a row there AND in the saved search.
- **Amounts are in the account's natural sign** (NetSuite transaction-search Amount): receivable positive =
  vendor owes Macgear, accrual positive = Macgear has accrued / owes it. Receivables and accruals are never
  added together; a parent (22191…) = the sum of its sub-accounts. AU / NZ never summed.
- Opening = all lines before the first month shown, closing = to the end of the last (the export carries all
  history since 2019, so closing = NetSuite's balance). Month = posting period. Lines with a running balance;
  Excel = Summary + Transactions. "Open in NetSuite" links only when `NETSUITE_ACCOUNT_ID` is set (env; not
  a credential). Cached 10 min per group × regions.
- Checked 2026-11-20 on the local copy of the 20 Nov sample (`DWGLLinesResults608.csv`, 9,303 lines): every
  account × region closing (62, incl. parents) = the raw file's sum; AU 22195 MDF Accrual – Mova Spacewalker
  A$2,897,112.68. Not yet compared with a NetSuite balance (asked the user for 22195).
- **Went live 2026-11-20:** `16_gl_lines.sql` applied to the cluster, `netsuite_intake` published to Windmill
  (one script; user's OK), Zone writes `DW_GL_Lines.csv` (that spelling, added to `EXPORTS`), first load 9,327
  lines (AU 5,225 / 3,322,866.04, NZ 4,102 / −1,408,766.38 = the S3 file), deployed, `NETSUITE_ACCOUNT_ID=840974`
  set (links checked). Checked live: AU 22195 closing 2,897,112.68. **Still to do:** tick `gl_mova` / `gl_anker`
  for the PMs. Between the sample and the first S3 file a reclass hit 637 / 953 / 11546 / 11547 (953 AU
  −1,654,355.53, NZ −324,638.03 — first postings).

**Receipt strip** (`app/receipts.py`, `templates/_st_status.html`, 2026-10-15) —
"who have we received" for sell-through, a one-line collapsible bar at the top
of home, Item Explorer (landing + item), the table and the dashboard: "w/e 11 Oct
· 15 / 15 in · waiting on …", expanding to every feed with ✓ in (Sydney load
time) / ◐ part in / ○ waiting (latest week received).
- Expected week = the most recent Sunday BEFORE today (Sydney): on Monday it
  shows last night's week with nothing in yet — that's the point.
- Feed = retailer × country; expected feeds = those that sent in the previous 4
  weeks. "Part in" = some of a feed's usual departments missing (Harvey Norman's
  IT and Small Appliances are separate files). 'EUFY Historical' isn't a feed.
- Vendors see only retailers that carried their brands in the last 8 weeks.
- Cached 5 min (files land through the day). Testing: `REPORT_TODAY=2026-10-19`
  pretends it's another day (e.g. a Monday with nothing in).
- To add it to a new sell-through page: `{% include "_st_status.html" %}`; it
  renders nothing for users without a sell-through report.

**Item Explorer** (`app/items.py`, `templates/items.html` + `item.html`). Landing
= a search box that **filters the tiles on the page** (user, 2026-10-15 — no jump
to the item page): every word must match code / name / brand, a "Matches" tab
appears (13-week units order), the other tabs and the summary cards work on the
narrowed set, `?q=` stays in the address for Back, Enter opens the item when one
tile is left. The server search (`/reports/items/search`, word-by-word + exact
UPC, ranked by lifetime units so dummy packs sort last) adds barcode matches and
items with no sell-through in the 13 weeks as plain tiles. The item page's top
search still drops down and jumps straight to an item. Plus tabbed leaderboards (top
sellers, value, risers, fallers, stock-out risk, new, a per-browser watchlist)
from one cached 13-week leaderboard per scope × region. Item page = header (image
slot, codes, RRP, status, rank in scope), KPI cards, a switchable chart (units,
value, retailer stock, sell-in vs sell-through, sell-in $, GP, cumulative),
retailer table, top stores (4 weeks), Macgear stock by location, and rule-based
plain-English insights. Rules worth knowing:
- **Pre-Macgear Eufy history** (`customer_department = 'EUFY Historical'`) counts
  as sell-through, but is its own series (`st_hist`): grey in the chart, and left
  out of the in-vs-out ratio and the trend insight. The ratio covers only weeks
  since the first sell-in week in the window.
- Sell-in = `fact_sales_line.net_sales*` (account 54, intercompany excluded),
  grouped by `dim_date.week_ending_date`; the current part-week shows as a faded
  bar. Retailer = `fact_sales_line.customer_key` (NOT `v_sell_in_vs_sell_through`,
  7 s per item). Macgear stock = `fact_inventory_daily.is_latest`, Saleable only;
  its cover = available ÷ 4-week average SELL-IN.
- Leaderboard totals exclude lines not on the item list (brand NULL), so they sit
  slightly under the dashboard: WE 2026-10-11 AU 20,953 + 254 unmatched = 21,207.
- Out-of-scope items are 404, never 403. Vendor ranks are within their own scope.
- Product images: `data/item_images/<code>.(jpg|png|webp)` (non-alphanumerics → `_`),
  uploaded by admins on the item page. No image → initials.
Checked 2026-10-15 vs independent SQL for E8173C22 AU 26 weeks: units 3,703
(2,860 history), SOH 2,324, on order 46, sell-in 624 / $627,064 / GP $126,486,
available 350 — all equal.

**Sell-Through Table** (`app/st_table.py`, `templates/st_table.html`). Same measures
and SQL shape as `Sell Through/db/export_matrix.py` (change both together).
Grains: product × retailer (the "All AU" tab), product total, product × store (one
retailer). Week columns come from the global loaded-week list via
`warehouse.recent_weeks` (date_key index; the same question through the dimension
joins took ~10 s). Checked 2026-10-15 against `export_matrix.fetch` for WE
2026-10-11, 12 prior weeks: AU 2,025 rows and NZ every cell identical (a NZ row
splits where a retailer sent two customer codes in one week — the workbook does
the same). ~3 s uncached. The Excel download is built server-side
(`st_table.to_xlsx`, workbook styling) from the same filters; the Find box filters
the screen only.

**Speed (2026-10-15).** Connecting costs ~70 ms and a round trip ~6 ms, so time
is in the queries. Two layers:
- *Queries are fact-first:* aggregate `fact_sell_through` on its own indexed keys
  (`region_key`, `date_key` ints — `warehouse.region_key()`, `recent_weeks()`),
  then join names. Table 2.5 → 1.4 s, filter options 3.3 → 0.4 s, leaderboard
  1.3 → 0.3 s. Sell-in filters `fact_sales_line` on `ns_item_id` as well as
  `item_key` (the view maps item_key, so only the NetSuite id hits the raw index;
  2x). Each rewrite was re-checked: same rows / totals as before.
- *Cache* (`warehouse.cached`): fresh → served; stale → served at once and rebuilt
  in a background thread; cold → built once even under concurrent requests. TTL
  30 min for sell-through results, 10 min for sell-in/stock. A refresher thread
  (`start_refresher`, started by the app lifespan when `REPORTING_DB_URL` is set)
  warms the all-brands views at startup (`_warm_reports`) and rebuilds anything
  used in the last 2 h just before it goes stale — vendor scopes included.
  Measured over HTTP after warm-up: landing pages 36–141 ms; a never-seen item
  ~0.7 s then 5 ms; an unusual table filter ~2.8 s the first time, then ~40 ms.
- *Where cold time goes (measured 2026-11-09):* 90–97% is the warehouse executing
  (home 3–6 s, Sales Explorer AU cubes 12–16 s, Ageing 7–14 s, Sell-Through 7–12 s,
  Weekly 20–33 s, varying with cluster load); Python ≤ 2 s, round trip 7 ms. The cluster
  has ~391 MB shared_buffers for a 1.6 GB DB, so big scans read from disk; more
  work_mem didn't help. **A bigger droplet won't speed fresh loads** — the fixes are
  summary tables in the warehouse (planned) and the app-side ones below.
- *Quick fixes (2026-11-09):* `jit=off` on the site's warehouse connections (JIT
  compile cost more than it saved, e.g. 0.5 s of 3.3 s); `_warm_tasks()` lists the
  warm-up in priority order (home, Sales cubes, Weekly, Ageing, Sell-Through, …, Field
  added, store data last) and `_warm_reports` builds 3 at a time (MAX_CONNECTIONS − 1,
  leaving a slot for users), a failed step no longer stopping the rest. Warm-up 232 s →
  98 s; Ageing ready at 33 s instead of 122 s.
- *Summary tables (2026-11-09)* — `Sell Through/db/13_summaries.sql`: `reporting.agg_sales_day`,
  `agg_sales_month`, `agg_sell_in_week`, `agg_sell_through_week`, `agg_inventory_ageing`
  (materialized, refreshed by the ETL). Builds read one ONLY when
  `warehouse.fresh_summaries(cur)` lists it (asked per build on the build's connection,
  never cached) — otherwise the original query runs, so a missed refresh is slower, never
  wrong. `warehouse.query_summary(name, fast, slow, params)` for single queries; Weekly,
  Sell-Through, tops and Ageing check `fresh_summaries` and swap SQL. Switched: home sales
  (daily, tops minus items, intercompany), item leaderboard + units-by-item, Sales
  Explorer cubes (monthly/daily), Targets actuals + years, Weekly (sell-through + sell-in),
  Sell-Through, Ageing. NOT switched (per-item / store-level / small): item page, store
  data, receipts, promo, Field. `REPORTING_SUMMARIES=0` turns them off. Verified: every
  switched builder's output JSON identical summary vs source, local and cluster (Weekly
  and Sell-Through needed ORDER BY on both versions — they list items in arrival order;
  sell-through counts are stored `integer` so sums return bigint like the fact). DB time
  per cold build, cluster: home sales 2.4 → 0.4 s, Sales Explorer 15.3 → 0.7 s, Targets 3.8
  → 0.1 s, Weekly 30 → 3.7 s (vendor 3-brand 32 → 3.8 s), Sell-Through 8.6 → 2.1 s, Ageing
  5.4 → 2.2 s, leaderboards 3.1 → 1.0 s. Timings measured from a PC are inflated by
  downloading 100k+ rows over the internet; the droplet is in SYD1 with the cluster.
  **Go-live 2026-11-09:** owner TEMP grant done, refresh tested, Windmill netsuite_sync
  publish done, commit 3ce95b9 pushed (droplet redeploy by the user — no SSH key from the PC) — see `Sell Through/CLAUDE.md`,
  "Summary tables". Until then the sales summaries go stale at the next NetSuite load and
  the site uses the original queries.
- *DB CPU alerts (2026-11-27):* DO alerted CPU > 90% on the cluster; Insights showed a ~20% floor and a spike
  every ~30 min (each NetSuite load → the sales watch rebuilds the site's caches), not user load. Two
  rebuilds trimmed: net-profit lines (`bp_np`) for a FINISHED FY are kept a day (`bp_closed`, `np.SALES_DROP`
  drops only the current FY; AU FY26 was ~3.3 s, NZ ~1.5 s per load), and the Portfolios category split
  keeps months before last month (`sx_split`, 24 h) and re-reads only last + this month (3.8 s → ~0.6 s;
  identical rows). Next steps if still tight: stagger post-load rebuilds, then a 2-vCPU cluster.
- Front end: GZip on responses; item links prefetch on hover/touch and the top
  search hit is prefetched as results appear; a thin progress bar shows while a
  page loads.
Tests: `tests/test_cache.py`.
- **Auto-reload on Windows can hang** ("Reloading..." then nothing; the old
  process keeps serving old code). Reproduced 2026-10-15 even with a 5-line
  FastAPI app, so it's uvicorn's Ctrl+C-based restart, not this app. If a change
  doesn't show, stop `run.ps1` (Ctrl+C) and start it again. The cache lives in the process — two uvicorn
workers would each warm their own (fine at this size).

**Report look** (`_rpt_base.html`, `static/report.css`, `static/rpt.js`): dark
by default (light if the viewer chose it in the side menu), `r-` prefixed
classes, a no-build SVG chart (`RPT.chart`, bars can `stack`), sparklines, the
search box. `asset_ver` is the newest mtime of any static file.
**Glass look (experimental, off by default; committed + pushed in ebed8a5; user happy with it 2026-11-17):** a
glass button beside the palette picker (`_theme_btn.html`) opens a popover — on/off, panel
opacity, blur, glow, shine, five backgrounds. `static/glass.css` + `static/glass.js` (sync in each
shell's head; `localStorage.glass` JSON → `html[data-glass]` + `--gl-*` vars); every rule hangs off
`html[data-glass]`, overriding surface tokens only (never accents). Sticky table cells, dropdowns and
inputs stay near-opaque. Not tuned: Targets, Field, item pages. To drop it: delete the two files,
the block in `_theme_btn.html`, and the two lines in `base.html` / `_rpt_base.html` /
`report_sell_through.html`.
**Every page is full width (user, 2026-10-21)** — no centred max-width container (`.r-wrap`,
`.r-top-in`, `style.css` `main`, the dashboard's `.wrap`); most use is on a computer. Phones keep
their own padding rules. Narrow measures stay only where they help reading (forms, help text).

## Run it

```powershell
.\run.ps1          # http://127.0.0.1:8030 — loads .env (REPORTING_DB_URL)
```

Local `data/app.db` has no user accounts, so auth is off locally (everything
visible). `APP_DB_PATH` points the app at another SQLite file — tests use it
(`tests/conftest.py`), and it's how to try a vendor login without adding test
accounts to the real `app.db`.

Port 8030 locally; the container still serves 8000 internally and the docker
service is still named `claims` — **do not change the Docker/Caddy/n8n
references.** n8n posts the nightly pricing sync to `http://claims:8000` on the
shared docker network, so it is unaffected by public hostname changes.

Deployment is `Dockerfile` + `deploy/` on the n8n droplet, behind the Caddy that
already serves n8n. Runbook: `deploy/DEPLOY-BASIC.md`.

Auth is in-app (styled `/login`, signed cookie). Accounts live in the `users`
table; `APP_USERNAME` / `APP_PASSWORD` remain as a **legacy shared login that
still signs in as admin** — the migration path and the way back in if the last
admin account is lost. `APP_SECRET` signs the cookie; changing it signs everyone
out.

**Auth is disabled entirely only when `APP_PASSWORD` is blank AND the users table
is empty.** That combination is local dev; it must never be the state of a
deployment. `PUBLIC_BASE_URL` must be set when deployed, or set-password links
are built from the container's internal address.

## File roles

Shared shell:

| File | |
|---|---|
| `app/main.py` | All routes, auth middleware, template filters, the `REPORTS` / `TOOLS` tile lists |
| `app/perms.py` | Roles, area keys, access + brand/region scope resolution — the unit-tested part |
| `app/warehouse.py` | Read-only warehouse connection + the scoped report cache |
| `app/sell_through.py` | Sell-Through report data (scoped SQL → page JSON) |
| `app/items.py` | Item Explorer data: search, leaderboard, one item (scoped, capability-gated) |
| `app/st_table.py` | Sell-Through Table data + Excel export |
| `app/notify.py` | Invite / password-reset email via the shared n8n webhook |
| `app/sales_explorer.py` | Sales Explorer: in-memory revenue summary, FY periods, matrix, Excel |
| `app/receipts.py` | Which retailers' sell-through is in for the latest week (the strip) |
| `app/sales.py` | Home page internal sales (FY periods, pace, targets hook) |
| `app/field.py` | Field Activity (Repsly): loads + the display-compliance rules |
| `app/ageing.py` | Inventory Ageing: scoped warehouse queries → the page's JSON |
| `app/open_orders.py` | Open Orders: scoped open SO lines → page JSON, home summary, item view |
| `app/gl_accounts.py` | GL Accounts: account groups, opening / movement / closing, Excel |
| `app/forecasting/` | Forecasting tool: `db.py` (schema + sqlite-style wrapper), `calc.py`, `sync.py` (warehouse → every feed, customer → channel map), `feeds.py` (import_log status), `routes.py` |
| `app/security.py` | PBKDF2 hashing, cookie signing, set-password tokens |
| `app/db.py` | Engine, session, additive column migrations |
| `app/models.py` | SQLAlchemy models for both tools, plus `User` |
| `app/templates/base.html` | Shell for every page — `{% block nav %}` and `{% block brandword %}` |
| `app/static/style.css` | All CSS, light + dark. No framework, no build step |

Vendor Promos: `calc.py`, `service.py`, `export.py`, `workflow.py`,
`promo_data.py`, `pricing_sync.py`, `seed.py`, templates `promo_base.html` / `dashboard.html` /
`promo_detail.html` / `promo_new.html` / `help.html`.

**Promo reference data comes from the warehouse (2026-10-21, user's request)** —
`app/promo_data.py`, not the `products` table. Item = `dim_item` (case-insensitive
code), buy price = `dim_item_price` for the block's price level, RRP = level 1.
- **Retailer picker** = NetSuite price levels with prices in the promo's currency,
  except a level used by sell-through retailers is listed as those retailers
  (`dim_ns_customer.customer_key`; a retailer's level = the one most of its accounts
  are on). NZ level 28 → "Noel Leeming" and "Warehouse Stationery", separately
  (user). `promo_retailers.price_level_id` / `st_customer_key` store the pick; blocks
  made earlier hold only a name and are matched by `norm_name` once, then remember.
- **Rebates stay the tool's own list** (`retailers` table, user — NOT NetSuite's
  `base_rebate_pct`, which differs: Bunnings 8% vs 15%), matched by the entry's name
  only (a shared price level must not pass NL's rebate to Warehouse Stationery).
  Retailers with no row default to 0 (Retravision, NZ Bunnings, Warehouse Stationery).
- **6wk avg = sell-through only (user):** sum of `fact_sell_through.qty_sold` over the
  retailer's last six LOADED weeks with week-ending before the promo start, ÷ weeks
  found (zero weeks count) — a late file never blanks it. Filled on add / copy, stored
  with `line_items.avg_6wk_source` (tooltip; "Entered by hand" when typed over);
  "refresh 6wk avg" per block overwrites. No sell-through feed → blank, typed by hand.
  Checked 2026-10-21 vs independent SQL (HN AU / JB AU / NL NZ E8173C22, OW A1902T11):
  averages and buy prices equal.
- `/api/product` is now under the promos area in `_TOOL_PATHS` (it returns buy prices
  and sell-through; before, any staff login could call it).
- **The promo page is a grid (user, 2026-10-21, from their Excel promo form):** products
  = rows (`service.ProductRow`, keyed by upper(code)), each retailer block = a column group
  (`templates/_promo_grid.html`), collapsible per browser (`localStorage promo-open-<id>`).
  Buy ex / % off / 6wk avg / actual sales are typed in the grid → `POST /line/{id}/set`
  (JSON), then the page re-fetches itself and swaps `#promo-live` (totals, grid, customer
  cards, vendor request) keeping focus — numbers are only ever computed server-side.
  ✎ = the old line form in a `<dialog>`. Products are added by paste
  (`POST /promo/{id}/products`, `promo_data.parse_paste` + `items()` — two queries for
  the whole paste) to the ticked blocks; codes not in NetSuite are skipped and listed.
  The old one-line add form, `/api/product` and copy-from are gone.
- **Per-product dates:** `line_items.start_date/end_date` (NULL = the promo's), kept
  equal on every line of a code (`_set_product_dates`); a line's weeks = its own window
  (`service.line_dates`) and its 6wk-avg window ends before its own start. Moving a
  product's or the promo's start re-pulls sell-through avgs, never hand-typed ones.
  The export has From / To columns.
- **Vendor claim (user, 2026-11-12):** `PromoView.claim_aud/claim_usd/claim_basis` is the
  one figure for the vendor — a typed `vendor_requests.amount_aud` (override) wins, else
  the actual-sales claim once ANY line has actual sales (lines without count 0 and are
  flagged, `lines_without_actuals`), else the expected claim. The vendor request stores
  blank amounts as NULL so the claim keeps following the calculation (it used to save
  the expected figure, so actual sales never reached it); "Use the calculated amount"
  clears. Tiles, the dashboard and the Claim export all use it.
- **Claim view** (`?view=claim`, `export.build_claim_workbook`): support / unit × actual
  qty per line, subtotal per customer, vendor reference, nothing internal; lines with no
  actual sales left off. `promotions.vendor_reference` = the vendor's own promo id.
- **Promotion documents** (`promo_documents`, `/promo/{id}/documents`,
  `/promo/document/{id}`): files for the whole promo (vendor promo sheet, approvals, claim
  sent), stored in `data/uploads` like the per-retailer `attachments`; deleted with the promo.
- **Not yet removed:** the n8n nightly pricing push → `/admin/sync-pricing` →
  `products` still runs but nothing reads `products` any more. Retire the n8n
  workflow, then the endpoint, `pricing_sync.py`, the product seed and the
  `products` table.

Vendor Bill Importer: `bill_calc.py`, `bill_pdf.py`, `bill_export.py`,
`bill_service.py`, template `bills.html`.

Landing pages: `home.html` (reports), `tools.html`. Reports: `report_sell_through.html`.

**Loading bar + warming (2026-12-04, user's request).** `.pg-bar` (sidenav.css) + script in
`_sidenav.html`, on every page: starts 120 ms after a same-site link click or form submit, creeps to
90 %, finishes on `pageshow`, gives up after 25 s; skips new tabs, modifier clicks, downloads, anchors,
`.xlsx/.xls/.csv/.pdf/.zip` links / form actions, `defaultPrevented` clicks and `form[data-no-busy]`
(it replaced rpt.js's `r-busy`). `warehouse.expire()` now marks entries just past their TTL instead
of `built=0` — 0 counted as older than `MAX_STALE_SEC`, i.e. missing, so the first visitor after every
NetSuite load waited for the rebuild. `_warm_people_tasks` warms each active person's home page
(their scope, saved home view, money / margin, leaderboards, open orders), one task per distinct
combination. Tests: `test_cache.py`, `test_warm.py`.

**My settings (2026-12-04, user's request)** — `/settings` (`settings.html`), opened from the profile
button at the foot of the rail (and the phone drawer). `User.prefs` JSON (additive column):
`region` (default country) and `home_view`; `main.user_prefs` / `_save_prefs` (None / "" removes a
key). `_region()` = requested region → saved default → first allowed, so every server-side report
follows it; brand-profit routes default `region=""` for that. Browser-built pages read
`window.MG_REGION` (set in `_sidenav.html` from `pref_region(request)`): sell-through dashboard,
Weekly (`stw.js`), Ageing. Home view: `?view=` > saved > old cookie > default; clicking a home tab
saves it. Appearance switches are per browser (same localStorage / `hide_margin` cookie as the top
bar). Password change needs the current one, ≥ 10 chars, logged (`password_changed` /
`password_change_failed`). `/settings` + `/settings/password` are in `_VENDOR_OPEN_PATHS`. Locally
(auth off) only Appearance shows. Tests: `test_settings.py`.

**Navigation is a left fly-out menu** (`_sidenav.html` + `static/sidenav.css`,
2026-10-15, built for phones first): a ☰ button in each page's top bar opens a
drawer listing the current tool's own links, Reports, Tools, Admin, then the
user and sign-out. The light / dark switch is a sun/moon button at the top right of every top bar (`_theme_btn.html`, included by `base.html`, `_rpt_base.html` and the dashboard; moved out of the menu 2026-10-21). Beside it, a **colour palette** picker
(Blue = default, Teal, Violet; user 2026-10-21): `html[data-palette]` overrides only the accent
family in each stylesheet (`--r-accent*`, `style.css --brand`, the dashboard's `--accent*`,
`--sn-*`) — defined once at the end of `sidenav.css`, never the up/down / warning / sell-in
colours. Saved per browser (`localStorage.palette`), applied pre-paint in each shell's head;
`RPT.chart` redraws on a theme or palette change. **Glass look (experimental, 2026-11-10, user's request):** a third top-bar button (`_theme_btn.html`) opens a popover — on/off, panel opacity, blur, glow, shine, five backgrounds. `static/glass.js` (loaded without defer in each shell's head, so it applies pre-paint) keeps `localStorage.glass` JSON and sets `html[data-glass=<bg>]` + CSS variables; `static/glass.css` restyles `base.html`, `_rpt_base.html` and the sell-through dashboard. Off by default. **Every page's top bar is the solid `--hdr-bg` colour** (Blue #2f5496 / Teal / Violet, set in `sidenav.css`; user 2026-10-22) with a white logo pill and white buttons — report pages, tool pages and the dashboard alike. A new colour should use the accent tokens,
not a hard-coded blue, or it won't follow the palette. `base.html` includes the drawer and also shows the
current tool's `{% block nav %}` links in the top bar on screens wider than
760px; the self-styled report pages include the same partial. The drawer lists
only what `nav_reports` / `nav_tools` allow — presentation only.

Auth and admin templates: `login.html`, `set_password.html`, `denied.html`,
`admin_users.html`, `admin_user_form.html`. The first two are standalone pages
(no `base.html`) because they render before there is a session to build a nav from.

Promo pages extend `promo_base.html` (which supplies the promo nav), not
`base.html` directly. Everything else extends `base.html` and fills
`{% block nav %}` — don't add a "Users" link there, the side menu already has it
for admins.

## Targets — the parts worth knowing (rebuilt on Postgres 2026-10-22, LOCAL ONLY so far)

The standalone `Targets/` app moved in as a tool and was then **rebuilt so everything lives in the
database** (user, 2026-10-22: Power BI is being deprecated, the site is the one front end, no
per-app SQLite). Area key `targets`, staff only. `/targets` (page in `main.py`,
`templates/targets.html` on `_rpt_base`) + `/targets/api/...` (`app/targets/routes.py`). The
planning engine `app/targets/calc.py` is the old app's (growth cascade, pacing, annualize,
projection, manual lines — see memory `project_targets_budget`); front end `static/targets.js` /
`targets.css` = the old app's with its own title / theme button removed (site shell provides them).
- **Actuals = NetSuite sales from the warehouse** (`app/targets/actuals.py`), no uploads: home-page
  revenue (`fact_sales_line.net_sales`, account 54, intercompany out, ex-GST, own currency) by
  country (Australia / New Zealand) × brand (`dim_brand`, none = "(no brand)") × retailer
  (`coalesce(customer_group, parent_name, customer_name)` — Sales Explorer's Retailer) × fiscal
  month. A scenario's "dataset" = one FY by its **end year** (2026 = FY26). The open year loads
  **complete months only** (the current month waits until it closes); projection fills the rest
  from a reference year. Cached 30 min per year, expired by the sales watch. FY26 = AU $66,455,126
  / NZ $15,498,069 (the old xlsx said AU $68.5M — different extract).
- **Storage: the `targets` schema** (`app/targets/db.py`: scenario, growth_override,
  pacing_override, brand_exclusion, annualize, manual_line, target_commit, committed_target +
  view **`targets.sales_target`**). Connection **`TARGETS_DB_URL`** (a role that can write that
  schema — `reporting_read` can't); search_path = `TARGETS_SCHEMA` (default `targets`), so SQL
  is unqualified. Tables/view are created on the first connection (`CREATE … IF NOT EXISTS`) and
  `reporting_read` is granted USAGE + SELECT on the view. Unset URL → API 503 "isn't configured".
- **Commit** freezes a scenario's computed grid (exactly what's on screen) into `committed_target`
  (country × brand × customer × calendar `month_start`); never edited; **the newest commit per
  target FY is official** = `targets.sales_target` (country_code AU/NZ, month_start, brand,
  customer, amount). The home page's `sales.targets()` reads that view through the
  Targets connection (`TARGETS_DB_URL` — where the commits are; locally the 8030 site reads the
  live warehouse but keeps Targets in the local Postgres); a commit drops the `sales_targets` cache so it shows at once. The old
  `reporting.sales_target` placeholder idea (Power BI era) is gone.
- **Periods (2026-10-22):** a scenario plans a span of fiscal months (`scenario.period_start/end`,
  0 = Apr … 11 = Mar: full year, H1/H2, Q1–Q4 or custom; set at creation or with the "Period"
  button). The grid fades other months and adds a period-total column; **a commit writes only its
  period's months** (`target_commit.period_start/end`) and `sales_target` takes, per FY and month,
  the newest commit covering that month — so a Q4 commit replaces Jan–Mar and H1/Q3 stay as they
  were. "Committed" shows which months each commit is still official for. Use case (user): H1 done,
  Q3 released, Q4 to be set/updated mid-year.
- **Planning-first redesign (2026-10-23, after the user found it unintuitive):** "New scenario" asks
  the YEAR being planned (target_fy, chosen — no longer base year + 1), the PERIOD, and a STARTING
  POINT (`scenario.start_from`, `base_kind`, `base_label`; `app/targets/base.py`): **last_year**
  (T-1 sales; while T-1 runs its unfinished months come from T-2, `actuals.cells_filled`),
  **this_year** (T so far + the rest projected from T-1, flat or tracking — the old Projection),
  **official** (a frozen copy of T's official targets in `base_line`; growth applies on top),
  **blank**; imports are `start_from='import'` snapshots too. The grid shows only the period's
  months ("Show full year" toggle) then Plan · last year same months · vs LY · Official now ·
  this year's trend (finished months vs the same months LY), from `payload.compare` / row `cmp`;
  cards are per country for the period (AU and NZ never summed — the old grand total is gone).
  **Commits are per country** (`target_commit.countries`; `sales_target` picks the newest commit
  per FY × month × country) and the Commit dialog shows a now → after preview
  (`/commit-preview`) with a warning before a country's official targets go to $0. Toolbar =
  Scenario menu (New, Rename, Duplicate, Delete), Period, Growth, Pacing, Add brand, status chip
  ("Draft" / "Committed Q4 · date" / "changed since", from `payload.status`), More menu, Commit.
  Re-imported 2026-10-23 as "FY27 released targets (PBI_TARGETS 13 Oct)" (snapshot, Apr–Dec) in
  the LOCAL Postgres; the earlier manual-lines import ("FY27 current targets…", which the user
  had switched to Q4) is left for the user to delete. 2026-10-23: re-seeded from the user's updated file
  (`OneDrive - MacGearGroup/PBI_TARGETS.xlsx`, saved 22 Oct; NZ now full year, AU still Apr–Dec) as
  "FY27 targets (PBI_TARGETS 22 Oct)", full-year period: AU $120,854,796 / NZ $41,085,533 (= file
  less $1,219,091 intercompany). The importer now merges spelling variants NetSuite has no sales
  for (Rivacase/RIVACASE) and, where NetSuite itself has two spellings of a customer group
  (MWAVE/Mwave), maps to the one with the most sales — before, that pick was random between runs. User manual: the Claude Docs doc
  "Targets tool — how to use".
- **Blank scenarios** (no actuals base; manual lines only) and **`app/targets/importer.py`** — seeds a
  blank scenario from a targets workbook (the PBI_TARGETS.xlsx layout): drops AU→NZ intercompany,
  matches brand / retailer spellings to NetSuite's (warehouse actuals), sums duplicates; every
  retailer × brand becomes a manual line with fixed months. Run 2026-10-22 against the LOCAL
  Postgres: "FY27 current targets (PBI_TARGETS 13 Oct)", period Apr–Dec, 660 lines, AU
  $120,854,796 (Apr–Dec) / NZ $11,752,106 (Apr–Sep; the file has no NZ Q3) = the file less
  $1,218,887 intercompany. Not committed — the user decides.
- **"Shown on the site" (user, 2026-11-27):** `targets.site_visibility` (target_fy → `show_through` month),
  set by ADMINS on the Targets page strip (`/targets/api/visibility`, GET/POST; non-admins see it read-only).
  The site's readers (`sales.SHOWN_TARGETS` in `sales.targets()` / `target_lines()`) drop later months; the
  Targets tool itself (official base, compare, commit preview) still sees every month. No row = all months.
  Use: commit targets ahead, release them later. FY27 is meant to show only to Dec 2026 (AU Q4 not set yet).
  The home chart's target line also stops after the last month with a positive target.
- New scenarios target the year after their actuals (FY26 → "FY27"); `target_fy` must look like
  FYnn for a commit (fiscal month 0 = April of the year before: FY27 → Apr 2026).
- **Local:** `run.ps1` (8030) takes `TARGETS_DB_URL` from `.env` = the local Postgres (added
  2026-10-22; reports still read the live warehouse, so actuals are live). Launch config
  `reporting-site-localdb` (port 8031) sets REPORTING_DB_URL and TARGETS_DB_URL to the local Postgres (`SELLTHROUGH_LOCAL_DB_URL`, superuser), whose sales run
  to 2026-10-14. The local `targets` schema was left empty after checking (2026-10-22).
- **Before going live** (not done): on the cluster, as doadmin — `CREATE ROLE reporting_app LOGIN
  PASSWORD …; CREATE SCHEMA targets AUTHORIZATION reporting_app;` (or GRANT CREATE on the
  database), put its URL in the droplet's `deploy/.env` as `TARGETS_DB_URL`, redeploy; the app
  creates the tables and grants `reporting_read` the view. Nothing on the droplet's disk to copy.
- Tests: `tests/test_targets.py` — run against the LOCAL Postgres in a throwaway schema
  (dropped after), actuals faked; skipped if that database isn't reachable.
- The old `Targets/` folder + `targets.db` are untouched and now unused by the site; the user
  will recreate FY27 in the tool.

## Forecasting — the parts worth knowing (moved in 2026-11-30, LOCAL ONLY so far)

The standalone `Forecasting/` app (:8020, SQLite) moved in as a tool, storage rebuilt on Postgres.
User decisions 2026-11-30: Postgres schema; **start fresh** (no cycles / forecasts carried over);
**no data feeds — everything from the database** ("no datafeed option if everything can come from
the database"). Area key `forecasting`, staff only. `/forecasting` (page in `main.py`,
`templates/forecasting.html` on `_rpt_base`) + `/forecasting/api/...` (`app/forecasting/routes.py`).
The engine `app/forecasting/calc.py`, `csv_export.py` and the front end (`static/forecasting.js` /
`.css`) are the old app's — **its `Forecasting/CLAUDE.md` is still the reference for the maths**
(periods and grain, the Replenishment view and the on-PO precedence rule, carton rounding mirrored in
JS, front-end performance rules). Changes: API prefix, theme left to the site shell, the upload
dialog replaced by a read-only **Data sources** dialog, the CSV parser removed (`feeds.py` now only
stamps `import_log` and reports status).
- **Storage: the `forecasting` schema** (`app/forecasting/db.py`). Connection `FORECAST_DB_URL`, else
  `TARGETS_DB_URL` (same writable role; search_path = `FORECAST_SCHEMA`, default `forecasting`). Tables
  create themselves on the first connection. `db.connect()` returns a thin wrapper so calc's
  sqlite-style SQL (`?`, `datetime('now')`, dict rows) runs unchanged on psycopg; upserts are
  `ON CONFLICT` (`db.upsert_sql`). Postgres enforces `forecast → cycle` (sqlite didn't). Unset URL →
  API 503.
- **Every feed syncs from the warehouse (`app/forecasting/sync.py`)** — a background thread started in
  `_lifespan` when `REPORTING_DB_URL` and the forecasting DB are set, every `FORECAST_SYNC_MINUTES` (15);
  each feed rewritten only when the fetched rows change (digest; sell-through on its own signature);
  failures keep the last good data and show in the dialog; writes hold `pg_try_advisory_xact_lock`.
  - `product` ← `reporting.dim_item`: Inventory Items that are AU Active/EOL (not inactive), or hold AU
    saleable stock, or sold through in AU in 26 weeks — 2,206 SKUs (July CSV had 864). status =
    `au_status`, sell_price = `aud_rrp`, cartons, cube. **Cost:** `buy_price_usd` (old name kept, like
    `horizon_months`) = NetSuite **average landed cost in AUD** — on-hand-weighted `avg_cost` over AU
    locations, else any AU location's, else 12 months' `net_sales_est_cost / net_sales_qty`, else 0.
    NetSuite exports no USD buy price. The JSON / JS `*_usd` names are historical too; every label says
    "AUD @ landed cost", CSV headers "… AUD (cost)". 929 SKUs have a cost; in-stock SKUs without one are
    $0-cost cartons / demo units (`CTN-COL-…`, `BENQ-1`). An SKU leaving the list is deleted unless a
    cycle has forecast cells / an override for it — then status `Not in NetSuite list`.
  - `stock` ← `fact_inventory_daily` `is_latest`, AU, `stock_class = 'Saleable'`, summed per item.
  - `sellthru` — the old app's warehouse sync unchanged (AU, 26 weeks, zero-fill, owned channels only).
  - `actuals` ← `fact_sales_line` net_sales_qty, AU, intercompany out, item × channel × month, 24 months.
  - `actuals_week` ← the same sales lines per week ending Sunday (Mon–Sun, `date_trunc('week')` + 6),
    last 26 COMPLETE weeks (the current week waits until it ends). **Weekly cycles show these** in the
    drill-in ("Sales-out units / week", 18 weeks newest first, zero weeks as ·; user 2026-11-30);
    monthly cycles keep the monthly panel. Reconciled: JB HiFi 259,399 / Officeworks 186,095 / HN
    58,433 units over WE 2026-06-07 → 11-29 = warehouse.
  - `open_order` ← `fact_open_so`, AU, `order_class = 'customer'`, intercompany out. Uses
    `o.item_code`, **not a join to `dim_item`** — it's a view and that join planned at >60 s.
  - `price` ← `dim_item_price` (AUD) at each channel's level = the level most of the channel's
    12-month sales are on (customer with no level = 1). Missing price → RRP in calc. Local 2026-11-30:
    JB HiFi → JBHiFi, HN → Harvey Norman, Good Guys → AU - The Good Guys, Officeworks, Bunnings, Bing
    Lee, Amazon → their AU levels, EDU / MTA → Education, IndyOnline / Corp / The School Locker →
    Dealer 1, D2C → "Clearance - MacGear + Brand Sites", LS Travel → LS Travel. **Caveat:** some level
    prices are stale in NetSuite — e.g. Mova S70 Pro (010201AA001014) Good Guys level $773.90 vs $1,161.75
    actually invoiced; the Good Guys level is >20% under JB's for 72 of 1,748 items. Using the average
    invoiced price per SKU × channel instead is the obvious alternative if the PMs see odd sales $.
  - `inbound` — no source (the warehouse has no PO ETAs); table empty, so Replenishment lands all of
    `stock.on_po` in week 0, as the old app did with no ETA file. Not listed in the dialog.
- **Categories (user, 2026-11-30):** `product.category` = `dim_item.category`. The SKU grid is grouped
  by it — a header line per category (name, SKU count, that group's subtotals; `catRow`, refreshed with
  the totals after an edit) in A–Z order, items with none last as "Uncategorised" — and there's a
  Category filter (SKU and by-customer views). The forecast CSV has a Category column. **NetSuite has
  categories only for some brands** (Anker, Eufy, Bonelk, Mova, some Withings): locally 824 of 2,206
  products have one; Garmin, Satechi, Nanoleaf, Sphero, Twelve South… have none, so 1,382 sit under
  Uncategorised until categories are set in NetSuite (they then flow through on the next sync).
  Replenishment has the Category filter too, applied server-side (`calc.projection(category=…)`,
  "Uncategorised" = none) like brand, because its stat cards are server totals; changing category or
  brand there refetches (before, brand only re-filtered the loaded rows, so brand A → brand B showed none).
- **NetSuite customer → channel** (`sync.channel_for`, pure, tested): customer group first (Modern
  Teaching Aids → MTA, The School Locker, Lagardere/AWPL → LS Travel), then the customer's sell-through
  retailer (`dim_ns_customer.customer_key` → JB HIFI / Officeworks / The Good Guys / Harvey Norman /
  Bing Lee / Bunnings / Amazon), then NetSuite category (Amazon, DTC → D2C, Education → EDU, Corporate →
  Corp, Online / Independent → IndyOnline). The rest map to no channel and are listed with 12-month $
  in the dialog: JB HIFI Commercial $340k, Baby Bunting $324k, Costco $260k, Retravision $233k, Telstra
  $201k, TK Maxx, Collinson… = 28,928 of 1,938,819 units since Dec 2024.
- **Eufy cycle seeded on the cluster (2026-11-30, user's request):** cycle id 2 "EUFY wk49 (from MG Forecast
  workbook)", weekly, w/e 2026-12-06 + 28 weeks, from David's `MG Forecast Eufy AU_Weekly_49.xlsx` customer
  tabs (cols L..AM = W49..W23; I..K are past weeks). 3,549 cells, 114,167 units = the Master Sheet per SKU ×
  week. Channels **Baby Bunting, Retravision, Costco** added (user) — the first two map by sell-through
  retailer name; Costco via `GROUP_CHANNELS["costco wholesale"]` (needs that code deployed). The user's own
  empty cycle 1 "EUFY 49" was left alone. Script: scratchpad `eufy_seed.py` (not kept in the repo).
- **Reconciled 2026-11-30 (local schema vs independent warehouse SQL):** sell-through per channel over
  WE 2026-05-31 → 11-22 equal for all 7 retailer channels; stock 1,164 SKUs equal on every column;
  sales history equal for all 14 channels since 2024-12 (JB HiFi 749,559 … The School Locker 1,316);
  open orders 25,647 mapped + 155 unmapped = 25,802 = warehouse.
- **One-off carry-over:** `scripts/import_forecasting.py` (reads `../Forecasting/forecasting.db`
  read-only): brand lead times (ADONIT 90, BONELK 90) + the 14 channels, then one forced sync. Run
  LOCALLY 2026-11-30. A full sync takes ~2-4 min (sell-through and sales history are the big ones).
- **Product list is broad** — includes `3PL` / `Marketing` brands, "(Returns)" EOL codes and a NetSuite
  test item. Narrow `sync._PRODUCT_SQL` if the PMs find it noisy (the page's filters work meanwhile).
- **Going live** (not done): commit, redeploy — the droplet's `TARGETS_DB_URL` (`reporting_app`, CREATE
  on the database) creates the `forecasting` schema at first use and the sync fills it within minutes;
  nothing to do on the cluster. Then copy the lead times once, from this folder:
  `$env:FORECAST_DB_URL = <REPORTING_APP_DB_URL from Sell Through/.env>` then
  `.\.venv\Scripts\python.exe scripts\import_forecasting.py`. Tick "Forecasting" for the PMs in
  /admin/users.
- Tests: `tests/test_forecasting_calc.py` (the old app's calc tests), `test_forecasting_sync.py`
  (sell-through mapping, channel_for, mapping / price level choice, open orders, prices),
  `test_forecasting_routes.py` (API round trip, no upload routes, access) — throwaway schema in the
  LOCAL Postgres (`tests/forecasting_pg.py`), skipped if it isn't reachable.
- Local test: `reporting-site-preview` (8032, auth off; forecasting = local Postgres via
  `TARGETS_DB_URL`, warehouse live). The app's preview stops when a Claude turn ends — for a session
  the user drives, start the same command in a terminal instead. The old `Forecasting/` folder +
  `forecasting.db` are untouched.

## Brand Profitability — the parts worth knowing (built 2026-11-17, LOCAL ONLY)

Replaces the Excel chain `CYA Sales_AU_FY27.xlsb` → `MGAU ALL Brands Profitability FY27.xlsx`.
Full reverse-engineering, reconciliation and user decisions: `brand profitability/DERIVATION.md`.
Not committed or deployed.

- **Report** `/reports/brand-profit` (area `brand_profit` AND the `margin` capability, route-checked;
  staff only, brand scope applied): PM → brand → head-office customer, a month / FY quarter / year-to /
  full FY of the company financial year, region AU or NZ, Excel export, GL drill-down per brand
  (`/gl.json`). **Settings** `/brand-profit/settings` (area `brand_profit_settings`): customer rebates,
  brand (+ item-category) exceptions, store extras, MDF, GP targets, PM by brand, GL account mapping,
  freight / vendor-rebate uploads, change log.
- **Formulas** (`app/brand_profit/calc.py`, pure, tested): rebate % = base + brand exception +
  category exception + store extra; rebate $ and MDF $ are % × GROSS; GP = net − COGS − freight − VR;
  NP = GP − MDF. **The GP target is measured against NP % on gross** (user, 2026-11-17).
- **Site-wide net profit (2026-11-17, user: "the GP reporting on the rest of the site should come from
  here").** The `margin` capability now shows **net profit** on the home page, Sales Explorer and Item
  Explorer, with NP % on gross (revenue) and on net (revenue − customer rebates). `brand_profit/np.py`
  applies the CYA method to every sales line (account 54, intercompany out — the site's revenue
  definition): rebate + MDF per line, plus the line's **gross share** of its brand's freight + vendor
  rebates for the month. Callers add those deductions to their est-cost column, so the old
  `revenue − cost` code yields NP unchanged: Sales Explorer cubes (`adjust_cube_rows`, 4th column =
  rebates), `_items_sql`, `sales.daily` / `tops`, `items.item_detail` (weekly). Held at ≈ line grain
  (date × customer × brand_id × item_key, AU FY27 ~0.5M rows), cached per region × FY (`bp_np`),
  **dropped** (not just expired) by the sales watch (`warehouse.watch(..., drop_first=)`) and by every
  settings write, which also expires the pages built from it.
  - Checked Oct 2026: Sales Explorer NP by brand = Brand Profitability NP to the cent in AU and NZ,
    except "(no brand)". The CYA also counts other income lines that site revenue (account 54)
    leaves out: 3PL, customer freight, short supply, courier claims. Those were AU −$54,103 and NZ
    −$5,686 (incl. NZ "SAMPLES" freight, which has no brand to share it over).
  - Freight / vendor rebates no brand-month can take (no positive sales, or no brand) go in totals
    as a row with no customer / brand. A month with no GL lines loaded is flagged (* on the home NP
    chip, Sales Explorer card): the current month normally has none until month end.
  - Before Apr 2026 (no settings) NP = est. GP. With no settings DB configured the deductions are
    zero, so a deployment needs `TARGETS_DB_URL` / `BRAND_PROFIT_DB_URL` or the NP figures are just
    est. GP. Tests: `test_np_*`, `test_cube_rows_*`.
  **PM and total targets are sales-weighted** (user, 2026-11-17; the Excel showed the max of the
  brands', e.g. DV 32%): Σ(brand target × gross) ÷ Σ gross over brands that have a target. That's the
  NP % the portfolio makes if every brand hits its target, so it moves with the mix (DV Oct 2026 = 14.7%).
  "vs target $" = NP made on those brands − Σ(target × gross). Brands with no target are excluded and
  flagged (*). The roll-up lives in `calc.Totals` (target_np / target_gross / target_hit), test
  `test_pm_target_is_sales_weighted_not_the_max`. What the
  rest of the site called "GP" was NetSuite estimated GP; it now comes from here as net profit (below).
- **Sales** (`data.py`): `fact_sales_line`, accounts 54 / 108 / 957 / 866 / 867 / 869 / 902, by
  transaction month, head office = `dim_ns_customer.parent_id`, store = line customer, brand = line
  class else item brand, item category = `dim_item.category`. **AU→NZ intercompany excluded**
  (the CYA included it; the page states the amount). Grouped to rule keys, cached per region × FY
  (`bp_lines`, expired by the sales watch).
- **Storage** (`db.py`): Postgres schema `brand_profit` via `BRAND_PROFIT_DB_URL`, else
  `TARGETS_DB_URL`. `rate_rule` (kinds base / brand / store / mdf / gp_target, fractions, months
  `valid_from`..`valid_to`, NULL = open), `brand_pm`, `gl_account`, `gl_batch` / `gl_line`,
  `change_log`. Same-key rules may never overlap (`settings.py` refuses). "New rate from" ends the old
  row the month before. Customers are NetSuite internal ids, so the later portfolio page (rep ↔
  customer ↔ brand, PM ↔ brand) can build on `brand_pm`.
- **NetSuite GL feed + manual adjustments (2026-11-20, LIVE the same day; `--move-non-gl` run on the cluster:
  the same 15 rows / three month totals as local):** freight / VR now come from
  `reporting.fact_gl_line` (the GL Accounts feed, `DW_gl_lines`) on accounts `data.GL_KIND` = 630 / 632 / 633
  freight, 637 / 953 VR (+ any mapped on the settings page, matched on id / name). A month the feed has
  replaces seeded / uploaded lines for that month (old rule). **`manual_adjustment`** (settings → Freight &
  vendor rebates → Manual adjustments, form row by row, logged) holds what finance adds that never posts in
  NetSuite — the CYA's "RPP only (Non-GL posting)" rows (user + accounts, 2026-11-20); always added on top,
  source "manual" in the drill-down. One-off `python -m app.brand_profit.seed --move-non-gl` moved the seeded
  Non-GL rows into it (local: AU Oct −323,704.92; NZ Sep −208,001.00, Oct −163,087.66 = NZ CYA rows 648–652).
  Checked on the local warehouse copy: freight and VR month totals = the CYA for Apr–Sep 2026 in AU and NZ to
  the cent; Oct differs only by later NetSuite postings (AU JE006811 amended 281,834 → 261,834 and a Withings
  credit −152,502.75; NZ a Withings credit −34,542.84). **Brand level differs** where the CYA re-branded GL
  lines by hand (AU ~$200k moved Apr–Sep, e.g. Apr: NetSuite has −$144,042 VR with no class that the CYA put
  on MOVA; NZ ~$47k) — the feed keeps NetSuite's line class; fix the class in NetSuite. JE006636 (NZ CMF pass
  through, 51080 ↔ 11541) posts normally and is in both. **Accounts now post some non-GL accruals in NetSuite
  later** (51085 Brand Rebate recovery = id 953; found 2026-11-20 when EUFY Oct showed −1,169,671.18 manual +
  −1,169,663.45 EUMG031126AU): the three duplicated manual rows (AU Oct EUFY / Anker, NZ Sep EUFY) were deleted on
  the cluster (logged, by "Aaron (via Claude)…") and locally. **Duplicate check** (`data.posted_matches`): a manual
  adjustment with a NetSuite line of the same month + brand + type within $10 or 0.1% is marked ⚠ on the settings
  page (banner + row) and in the report drill-down (`posted_as`); NetSuite lines cancelled by an exact opposite in
  the same month are ignored (JE006476 / JE006628). **Since 2026-11-30 a matched manual row is left out of the
  totals** (NetSuite wins; drill-down shows it struck through, `not_counted`): NZ Oct EUFY −131,510.18 / Anker
  −20,218.29 had been counted twice (+NZ$151.7k). **Brand split:** NetSuite renamed MOVA to "MOVA - Automax" and
  added "MOVA - Dreame" (all history follows dim_brand), so every MOVA rule and PM had stopped applying, AU and NZ.
  `calc.BRAND_PARENT` makes a brand with no setting of its own use its parent's (also Sales Explorer's PM map);
  AU Oct NP −200,754.71, YTD −707,004.55; NZ Oct −20,321.78 (NZ Mova NP now = the BP Excel, 74,447.81). Add any
  future NetSuite brand split there. AU Sep: JE006647 puts EUFY −436,653.60 / Anker −27,814.05 on
  953 with no CYA counterpart, so AU Sep VR is now ~−464k vs the CYA — asked the user to confirm with accounts.
  **Go-live order** (so no month loses its Non-GL
  rows): deploy this code → `--move-non-gl` on the cluster → apply `16_gl_lines.sql` + load the GL export.
- **Audit export + supporting PDFs (2026-11-20, user's request, LIVE the same day; bucket
  `macgear-reporting-docs` SYD1, private — anonymous GET 403 — SPACES_* in local `.env` and droplet `deploy/.env`).** Settings page → "Download all
  settings (Excel)" = `GET /brand-profit/settings/export.xlsx` (`brand_profit/settings_export.py`): About (how
  to read it, sheet counts), one sheet per rule kind (Rate, From, To, Months covered, Status as at this month
  — In force / Ended / Starts later, note, last changed by/at, supporting documents), PMs, GL accounts (built-in
  `GL_KIND` + mapped), Manual adjustments, Documents (rule as it read when attached, size, SHA-256, uploader)
  and the FULL change log (a readable "Changes" column: `pct: 19% → 17.5%`, plus raw before / after JSON);
  regions = the viewer's. `/brand-profit/settings/changelog.xlsx` = the log alone (button on the Change log
  tab). **PDFs** (≤ 10 MB, `%PDF-` header checked, not just the name) on "New rate from", Add, or "Attach PDF"
  on any rule row → DigitalOcean Spaces via `app/doc_store.py` (boto3 — added to requirements; env
  `SPACES_ENDPOINT / REGION / BUCKET / ACCESS_KEY / SECRET_KEY`, a PRIVATE bucket of its own with a key scoped
  to it; unset = the file inputs are hidden and a PDF post is refused), key `brand-profit/<region>/<sha16>_<name>`;
  table `document` (rule id, rule label snapshot, size, sha256, object key; no FK, never deleted) + a change-log
  "upload" row. The object is stored FIRST, then the rate change and the document row in one transaction; a
  refused change deletes the object again. `GET /brand-profit/document/{id}` streams it back (inline) — the
  `/brand-profit` prefix = settings users only. **To go live:** create the bucket + key (user), put the five
  values in the droplet `deploy/.env`.
- **Freight / vendor rebates**: NetSuite GL lines by brand and month (positive = cost). Shown with
  NetSuite's sign so they tie to the GL, **coloured by effect on profit** (user, 2026-11-17): red =
  reduces profit (freight, VR accruals), green = adds to it (negative VR = vendor credit). Same in the
  Excel (number-format colours) and the GL drill-down. Per month the
  NetSuite extract wins (`reporting.fact_gl_cost` when it exists: not built, the user is making
  the saved search), else seeded / uploaded lines. An upload takes the saved search's own CSV
  (`upload.py`) and replaces earlier lines for each month it contains (kept as `superseded_by`).
  Removing an upload restores what it replaced.
- **Seeded locally** 2026-11-17 into the LOCAL Postgres from `brand profitability/seed_fy27_au.json`
  (`python -m app.brand_profit.seed <file> [--replace]`): 163 AU rules, 52 PMs, 848 GL lines; then
  the 25 EOL brands' 0% GP targets were deleted (user: no target rather than 0%; the seed file now has
  138 rules). Every setting is per region, so a brand can have a different PM in NZ (e.g. EUFY).
  **NZ** seeded the same day from `seed_fy27_nz.json` (the NZ CYA: 177 rules incl. 24 `sku` rules, the
  NZ CYA's "SKU rebate" = customer × item code; 74 PMs; 651 GL lines). Account 836 Courier Claims (NZ)
  added to the sales accounts. Settings start Apr 2026 in both regions; earlier months show a warning
  (no rates / PMs) until earlier CYAs are loaded.
- Report filters: region, FY (the list is always the current FY and the two before), month / quarter /
  year-to / full year, **PM** (tiles, total and Excel follow it). Table buttons: Expand all / Brands
  only / PMs only. AU
  rates follow the CYA, not NetSuite's `base_rebate_pct` (user). Airport West removed from the
  store extras (user). NZ has no settings yet (the user has an NZ CYA, not yet supplied).
- **Reconciled** (`brand profitability/reconcile.py [AU|NZ]`, live warehouse; NZ details in DERIVATION.md): AU Apr–Oct gross, qty and COGS
  tie to the CYA every month. Rebate / NP tie on every brand except where lines move brand:
  **known gap**: 158 credit-memo lines (−$134.5k) on generic items ("Sales", "Sales short supply &
  damage", "Lost in Transit", freight credits) carry their brand only on the NetSuite line's
  Class, which `DW_fact_sales` leaves blank, so they sit under "- No Brand -". With those lines
  treated as unbranded, every month × brand cell equals the CYA to the cent, apart from one Sep
  EUFY credit memo ($445.40) that the CYA had unbranded and NetSuite now classes EUFY. Fix =
  the sales export's brandkey should be the line Class.
- Local preview: launch config `reporting-site-preview` (8032: live warehouse, `TARGETS_DB_URL` =
  local Postgres from `.env`, auth off). Tests: `tests/test_brand_profit.py`.
- **Cluster (2026-11-17):** role `reporting_app` created by doadmin (CONNECT + CREATE on
  `macgear_reporting`; its URL is `REPORTING_APP_DB_URL` in `Sell Through/.env`). `brand_profit` was
  created and seeded through it (AU 138 rules / 52 PMs / 848 GL lines, NZ 177 / 74 / 651). Checked:
  identical to the local copy, same Oct 2026 figures. **Still to do:** the droplet's `deploy/.env`
  `TARGETS_DB_URL=` that URL (brand_profit falls back to it; compose already passes it), redeploy,
  merge the PR, tick the two areas. The Targets schema will create itself empty on the cluster at first
  use. The local scenarios aren't copied.

## Vendor Bill Importer — the parts worth knowing

Upload PDFs (or a zip) → review table → download CSV → import into NetSuite by
hand. It does **not** post to NetSuite; the CSV import keeps a human checkpoint,
and the house rule is that apps don't call NetSuite at runtime.

`bill_calc.py` is pure — text in, numbers out — so the allocation and the GST
arithmetic are unit-tested in `tests/test_bill_calc.py` against the five July
2026 invoices that imported successfully on 2026-08-05. `bill_pdf.py` holds the
only I/O.

**The NetSuite reference values in `bill_calc.py` are hard-won.** Subsidiary,
location, department and tax code go as **internal IDs**; vendor, item and class
go as **names**; currency is left out entirely. The full reasoning — including
why the location name fails a Name lookup, and why there is no A/P line and no
GST line — is in `vendorbill/README.md`, which also documents the import mapping
in NetSuite. Read it before changing anything in the config block.

**Expect a 1c GST variance on some invoices.** Amazon rounds GST once on the
invoice total; NetSuite rounds per line and sums. Roughly two in five invoices
land a cent high. That is surfaced as a warning on the review page, not a bug.

**The duplicate guard** is the `processed_invoices` table. External ID on the
NetSuite import is the invoice number, so a second import of the same invoice is
rejected by NetSuite; the review page flags it first. "Mark imported" is manual —
the app has no way to know whether the CSV was actually run.

## Conventions

- Business logic in `calc.py` / `bill_calc.py`, never in a route handler. These
  are analysis tools; the numbers being right is the whole point.
- Server-rendered Jinja2. No SPA, no npm, no build step.
- Timestamps are stored UTC (SQLite `now()`, and the droplet runs UTC). Render
  them through the `sydney` filter or they read a day early all working morning.
- `data/app.db` is live local data. Don't delete, recreate or re-seed it without
  asking.
