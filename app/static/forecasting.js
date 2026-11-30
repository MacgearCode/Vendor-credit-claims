"use strict";
/* Forecasting (Reporting Site /forecasting) — the standalone Forecasting app's front end,
   API under /forecasting/api (app/forecasting/routes.py). The site shell supplies the
   header, side menu, light/dark and palette; this file no longer touches the theme. */

// ---------- tiny helpers ----------
const $ = (s, r = document) => r.querySelector(s);
const el = (t, cls, txt) => { const e = document.createElement(t); if (cls) e.className = cls; if (txt != null) e.textContent = txt; return e; };
const api = async (url, opts) => {
  const r = await fetch(url, opts);
  if (!r.ok) { let m; try { m = (await r.json()).detail; } catch { m = r.statusText; } throw new Error(m || "Request failed"); }
  return r.status === 204 ? null : r.json();
};
const jpost = (url, body) => api(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
const jput = (url, body) => api(url, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

// One formatter each, built once: toLocaleString(…, options) constructs a new
// Intl formatter per call, which costs ~1s over a full weekly grid.
const NF0 = new Intl.NumberFormat(undefined, { maximumFractionDigits: 0 });
const NF1 = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });
const fInt = n => (n == null ? "" : NF0.format(Math.round(n)));
const f1 = n => (n == null ? "" : NF1.format(Math.round(n * 10) / 10));
const fMoney = n => (n == null ? "" : "$" + NF0.format(Math.round(n)));
// Carton rounding mirrors calc._round_carton: a small overage (<=20% of a carton
// beyond a full carton) rounds down; otherwise up; sub-carton needs -> one carton.
const CARTON_ROUNDDOWN = 0.20;
function roundCarton(short, carton) {
  if (short <= 0) return 0;
  if (!carton || carton <= 0) return Math.ceil(short);
  const ratio = short / carton, full = Math.floor(ratio), frac = ratio - full;
  const cartons = full === 0 ? 1 : (frac <= CARTON_ROUNDDOWN ? full : full + 1);
  return cartons * carton;
}
// demand over a fractional number of leading months (mirrors calc._lead_demand)
function leadDemand(months, cover) {
  const whole = Math.floor(cover);
  let sum = 0;
  for (let i = 0; i < whole && i < months.length; i++) sum += months[i];
  const frac = cover - whole;
  if (frac > 0 && whole < months.length) sum += months[whole] * frac;
  return sum;
}

function toast(msg) {
  const t = $("#toast"); t.textContent = msg; t.classList.remove("hidden");
  clearTimeout(toast._t); toast._t = setTimeout(() => t.classList.add("hidden"), 1800);
}

// A cycle's periods are months or weeks depending on its grain; the word shows
// up in stat cards and dialog labels.
const grainOf = () => (S.cycle && S.cycle.grain) || "month";
const periodWord = (n, g) => {
  g = g || grainOf();
  return n === 1 ? (g === "week" ? "week" : "month") : (g === "week" ? "weeks" : "months");
};
// Abbreviated column header. The backend supplies these because there's no safe
// way to shorten a label here — chopping at the first space turns 'w/e 16 Aug'
// into 'w/e'.
const shortLabel = (payload, i) =>
  (payload.short_labels && payload.short_labels[i]) || payload.labels[i];

// ---------- state ----------
const S = {
  cycles: [], cycle: null, grid: null, feeds: null,
  view: "sku",                               // 'sku' | 'customer'
  byCustomer: null,                          // by-customer payload
  expanded: new Set(), details: {},         // sku -> detail payload
  chanExpanded: new Set(),                   // "sku|customer" -> level-3 open
  custExpanded: new Set(),                    // customer -> open (by-customer view)
  custSkuExpanded: new Set(),                 // "customer|sku" -> detail open
  filters: { search: "", category: "", brand: "", pm: "", status: "", buyOnly: false, customer: "" },
  sort: { key: "name", dir: 1 },
  pending: {},                              // "sku|cust|idx" -> {sku,customer,month_idx,units}
  pendingOrders: {},                         // sku -> {sku, units|null}
  projection: null,                          // replenishment payload
  rFilters: { search: "", category: "", brand: "", demand: "runrate", weeks: 26, orderOnly: true },
};

// ---------- boot ----------

$("#newCycleBtn").onclick = () => cycleDialog();
$("#editCycleBtn").onclick = () => { if (S.cycle) cycleDialog(S.cycle); };
$("#deleteCycleBtn").onclick = deleteCycle;
$("#leadsBtn").onclick = leadsModal;
$("#feedsBtn").onclick = feedsModal;
$("#exportBtn").onclick = exportMenu;
$("#cycleSelect").onchange = e => loadCycle(+e.target.value);

document.querySelectorAll(".tabs button").forEach(b => b.onclick = () => switchTab(b.dataset.tab));

// Debounced: each redraw lays out the whole grid, so don't do it per keystroke.
let searchTimer = null;
$("#search").oninput = e => {
  S.filters.search = e.target.value.toLowerCase();
  clearTimeout(searchTimer); searchTimer = setTimeout(renderCurrent, 180);
};
$("#categoryFilter").onchange = e => { S.filters.category = e.target.value; renderCurrent(); };
$("#brandFilter").onchange = e => { S.filters.brand = e.target.value; renderCurrent(); };
$("#pmFilter").onchange = e => { S.filters.pm = e.target.value; renderCurrent(); };
$("#statusFilter").onchange = e => { S.filters.status = e.target.value; renderCurrent(); };
$("#buyOnly").onchange = e => { S.filters.buyOnly = e.target.checked; renderCurrent(); };
$("#customerFilter").onchange = e => { S.filters.customer = e.target.value; renderCurrent(); };
document.querySelectorAll("#viewToggle button").forEach(b => b.onclick = () => setView(b.dataset.view));

// Replenishment filters. Search / brand / order-only are client-side; demand and
// week count change what the server projects, so they refetch.
$("#rSearch").oninput = e => {
  S.rFilters.search = e.target.value.toLowerCase();
  clearTimeout(searchTimer); searchTimer = setTimeout(renderReplenish, 180);
};

// Size each big table to its scroll box in pixels. A percentage width makes the
// browser re-run the auto table algorithm across every cell on any change —
// toggling one row's class cost >1s on a full weekly grid; a px width doesn't.
const fitWrap = w => { if (w.clientWidth) w.style.setProperty("--wrap-w", w.clientWidth + "px"); };
const fitObserver = new ResizeObserver(entries => entries.forEach(e => fitWrap(e.target)));
document.querySelectorAll(".grid-wrap").forEach(w => { fitWrap(w); fitObserver.observe(w); });
// Category and brand are applied by the server (the cards above are its totals), so
// they refetch rather than filter the loaded rows.
$("#rCategoryFilter").onchange = e => { S.rFilters.category = e.target.value; loadProjection(); };
$("#rBrandFilter").onchange = e => { S.rFilters.brand = e.target.value; loadProjection(); };
$("#rOrderOnly").onchange = e => { S.rFilters.orderOnly = e.target.checked; renderReplenish(); };
$("#rDemand").onchange = e => { S.rFilters.demand = e.target.value; loadProjection(); };
$("#rWeeks").onchange = e => { S.rFilters.weeks = +e.target.value; loadProjection(); };
$("#rExportBtn").onclick = () => {
  if (S.cycle) location = `/forecasting/api/cycles/${S.cycle.id}/export/replenishment.csv?${projectionQuery()}`;
};

function renderCurrent() { S.view === "sku" ? renderGrid() : renderCustomerGrid(); }

async function setView(view) {
  if (S.view === view || !S.cycle) return;
  await flushSave(); await flushSaveOrders();
  S.view = view;
  document.querySelectorAll("#viewToggle button").forEach(b => b.classList.toggle("active", b.dataset.view === view));
  $("#customerFilter").classList.toggle("hidden", view !== "customer");
  $("#buyOnlyWrap").classList.toggle("hidden", view !== "sku");
  await loadForView();
}

// Fetch the dataset the current view needs, then render. (Refetch on switch keeps
// the two views consistent after edits made in the other.)
async function loadForView() {
  if (S.view === "sku") {
    S.grid = await api(`/forecasting/api/cycles/${S.cycle.id}/grid`);
    renderGrid();
  } else {
    S.byCustomer = await api(`/forecasting/api/cycles/${S.cycle.id}/by-customer`);
    renderCustomerGrid();
  }
}

init();

async function init() {
  await refreshFeeds();
  await refreshCycles();
}

// Feeds the app works fine without — they shouldn't raise the "empty feed" banner.
const OPTIONAL_FEEDS = new Set(["inbound", "open_order"]);

async function refreshFeeds() {
  S.feeds = await api("/forecasting/api/feeds");
  const missing = S.feeds.feeds
    .filter(f => f.rows === 0 && !OPTIONAL_FEEDS.has(f.feed))
    .map(f => f.feed);
  const banner = $("#banner");
  if (missing.includes("product")) {
    banner.textContent = "No product data yet — it loads from NetSuite within a few minutes of the site starting. Reload shortly.";
    banner.classList.remove("hidden");
  } else if (missing.length) {
    banner.textContent = "Still loading from the database: " + missing.join(", ") + ". Reload in a few minutes.";
    banner.classList.remove("hidden");
  } else banner.classList.add("hidden");
}

async function refreshCycles() {
  S.cycles = await api("/forecasting/api/cycles");
  const sel = $("#cycleSelect"); sel.innerHTML = "";
  if (!S.cycles.length) {
    sel.innerHTML = "<option>No cycles yet</option>";
    S.cycle = null; renderEmpty(); return;
  }
  for (const c of S.cycles)
    sel.append(new Option(
      `${c.name} · ${c.horizon_start}${(c.grain || "month") === "week" ? " · weekly" : ""}`, c.id));
  const keep = S.cycle && S.cycles.some(c => c.id === S.cycle.id) ? S.cycle.id : S.cycles[0].id;
  sel.value = keep; await loadCycle(keep);
}

function renderEmpty() {
  $("#totals").innerHTML = "";
  $("#gridBody").innerHTML = "";
  $("#gridHead").innerHTML = "";
  $("#gridFoot").innerHTML = "";
  const wrap = $(".grid-wrap");
  wrap.querySelector(".empty")?.remove();
  const e = el("div", "empty");
  e.innerHTML = "<b>No planning cycle yet</b>Create a cycle to start forecasting. A cycle is one planning run over a chosen horizon.";
  const btn = el("button", "btn btn-primary", "+ New cycle"); btn.style.marginTop = "14px";
  btn.onclick = () => cycleDialog(); e.append(btn); wrap.append(e);
}

// ---------- load a cycle ----------
async function loadCycle(cid) {
  S.cycle = await api(`/forecasting/api/cycles/${cid}`);
  S.expanded.clear(); S.chanExpanded.clear(); S.custExpanded.clear(); S.custSkuExpanded.clear();
  S.details = {}; S.pending = {}; S.pendingOrders = {}; S.byCustomer = null;
  S.projection = null;
  $(".grid-wrap .empty")?.remove();
  S.grid = await api(`/forecasting/api/cycles/${cid}/grid`);   // always loaded (filter options + SKU view)
  populateFilters();
  if (S.view === "customer") S.byCustomer = await api(`/forecasting/api/cycles/${cid}/by-customer`);
  renderCurrent();
  if (!$("#tab-summary").classList.contains("hidden")) renderSummary();
  if (!$("#tab-replenish").classList.contains("hidden")) loadProjection();
}

function populateFilters() {
  const brands = [...new Set(S.grid.rows.map(r => r.brand).filter(Boolean))].sort();
  const cats = catOrder([...new Set(S.grid.rows.map(r => catName(r)))]);
  const pms = [...new Set(S.grid.rows.map(r => r.product_manager).filter(Boolean))].sort();
  const sts = [...new Set(S.grid.rows.map(r => r.status).filter(Boolean))].sort();
  const fill = (sel, vals, cur, all) => {
    sel.innerHTML = ""; sel.append(new Option(all, ""));
    vals.forEach(v => sel.append(new Option(v, v)));
    sel.value = vals.includes(cur) ? cur : "";
  };
  fill($("#categoryFilter"), cats, S.filters.category, "All categories");
  fill($("#brandFilter"), brands, S.filters.brand, "All brands");
  fill($("#pmFilter"), pms, S.filters.pm, "All PMs");
  fill($("#statusFilter"), sts, S.filters.status, "All statuses");
  fill($("#customerFilter"), S.feeds ? S.feeds.channels : [], S.filters.customer, "All customers");
  fill($("#rCategoryFilter"), cats, S.rFilters.category, "All categories");
  fill($("#rBrandFilter"), brands, S.rFilters.brand, "All brands");
}

// Sum the summary columns over an arbitrary row set (the filtered view).
function totalsFor(rows) {
  const n = S.grid.labels.length;
  const m = Array(n).fill(0);
  let units = 0, sales = 0, ounits = 0, oval = 0, cbm = 0, open = 0;
  for (const r of rows) {
    r.months.forEach((x, i) => m[i] += x);
    units += r.total_units; sales += r.sales_value; open += r.open_orders || 0;
    ounits += r.order_units; oval += r.order_value_usd; cbm += r.order_cbm;
  }
  return {
    months: m.map(x => Math.round(x * 10) / 10),
    total_units: units, sales_value: sales, open_orders: open, order_units: ounits,
    order_value_usd: oval, order_cbm: cbm,
    container_equiv: Math.round((cbm / (S.cycle.container_cbm || 28)) * 100) / 100,
  };
}

function renderTotalsCards(cards) {
  $("#totals").innerHTML = "";
  for (const [label, val, sub] of cards) {
    const s = el("div", "stat");
    s.append(el("div", "label", label), el("div", "val", val), el("div", "sub", sub));
    $("#totals").append(s);
  }
}

function renderTotals(t, count, filtered) {
  renderTotalsCards([
    ["Forecast units", fInt(t.total_units), `${count} SKUs${filtered ? " (filtered)" : ""} · ${S.grid.labels.length} ${periodWord(S.grid.labels.length)}`],
    ["Forecast sales", fMoney(t.sales_value), "AUD over horizon"],
    ["Suggested buy", fMoney(t.order_value_usd), "AUD @ landed cost"],
    ["Order volume", f1(t.order_cbm) + " m³", `${t.container_equiv} × 20ft container`],
  ]);
}

// ---------- grid ----------
const SUM_COLS = [
  { key: "total_units", label: "Total", fmt: f1, sep: true },
  { key: "sales_value", label: "Sales $", fmt: fMoney },
  { key: "soh", label: "SOH", fmt: f1, sep: true },
  { key: "available", label: "Avail", fmt: f1 },
  { key: "open_orders", label: "Cust open", fmt: n => n ? f1(n) : "·", cls: r => r.open_orders ? "" : "muted", title: () => "Open customer orders (booked, unfulfilled)" },
  { key: "requirement", label: "Req", fmt: f1, cls: r => r.requirement < 0 ? "neg" : "" },
  // the buy-cover window is counted in the cycle's own grain, so the header follows it
  { key: "cover_months", label: () => grainOf() === "week" ? "Lead wk" : "Lead mo", fmt: n => n ? f1(n) : "—", cls: r => r.lead_days ? "" : "muted", title: r => r.lead_days ? `${r.brand} lead ${fInt(r.lead_days)} days` : "no brand lead set — using cycle default" },
  { key: "order_units", label: "Order", editable: true },
  { key: "order_cbm", label: "CBM", fmt: n => f1(n) },
  { key: "cover_weeks", label: "Cover wk", fmt: n => n == null ? "—" : f1(n), cls: r => r.cover_weeks != null && r.cover_weeks < 4 ? "warn-cell" : "" },
];

// A summary column's header may depend on the cycle's grain, so it can be a fn.
const colLabel = c => (typeof c.label === "function" ? c.label() : c.label);

function filteredRows() {
  const f = S.filters;
  return S.grid.rows.filter(r => {
    if (f.category && catName(r) !== f.category) return false;
    if (f.brand && r.brand !== f.brand) return false;
    if (f.pm && r.product_manager !== f.pm) return false;
    if (f.status && r.status !== f.status) return false;
    if (f.buyOnly && !(r.order_units > 0)) return false;
    if (f.search) {
      const hay = (r.sku + " " + r.description).toLowerCase();
      if (!hay.includes(f.search)) return false;
    }
    return true;
  });
}

function sortRows(rows) {
  const { key, dir } = S.sort;
  return rows.sort((a, b) => {
    if (key === "name") return dir * ((a.brand + a.description).localeCompare(b.brand + b.description));
    return dir * (((a[key] ?? 0)) - ((b[key] ?? 0)));
  });
}

function renderGrid() {
  if (!S.grid) return;
  const labels = S.grid.labels;
  $("#grid").classList.toggle("grain-week", grainOf() === "week");
  // header
  const head = $("#gridHead"); head.innerHTML = "";
  const hr = el("tr");
  const nameTh = el("th", "name sortable", "SKU / Description"); nameTh.onclick = () => setSort("name");
  hr.append(nameTh);
  labels.forEach((l, i) => {
    const th = el("th", i === 0 ? "col-sep" : "", shortLabel(S.grid, i));
    th.title = i < S.grid.lead_cover_months ? `${l} — within the buy-cover window` : l;
    hr.append(th);
  });
  SUM_COLS.forEach(c => {
    const th = el("th", "sortable" + (c.sep ? " col-sep" : ""), colLabel(c));
    th.onclick = () => setSort(c.key); hr.append(th);
  });
  head.append(hr);

  // body: grouped by NetSuite item category, each group under a header line
  const rows = sortRows(filteredRows());
  const groups = new Map();
  for (const r of rows) {
    const c = catName(r);
    if (!groups.has(c)) groups.set(c, []);
    groups.get(c).push(r);
  }
  const items = [];
  for (const c of catOrder([...groups.keys()])) items.push({ cat: c, rows: groups.get(c) }, ...groups.get(c));
  S.shownRows = items.filter(x => x.sku);                 // SKU rows, in display order
  const body = $("#gridBody"); body.innerHTML = "";
  pagedRender(body, items, x => (x.rows && !x.sku) ? [catRow(x)] : skuBlock(x));
  renderGridTotals();
}

// Category = the NetSuite item category; items with none set group last.
const UNCAT = "Uncategorised";
const catName = r => r.category || UNCAT;
const catOrder = cats => cats.sort((a, b) => (a === UNCAT) - (b === UNCAT) || a.localeCompare(b));

// A category's header line: name, SKU count, and the group's subtotals in the
// same columns as the footer.
function catRow(g) {
  const t = totalsFor(g.rows);
  const tr = el("tr", "row-cat");
  tr.dataset.cat = g.cat;
  const name = el("td", "name");
  name.append(el("span", "cat-name", g.cat), el("span", "cat-count", `${g.rows.length} SKU${g.rows.length === 1 ? "" : "s"}`));
  tr.append(name);
  t.months.forEach((m, i) => tr.append(el("td", i === 0 ? "col-sep" : "", m ? f1(m) : "·")));
  const vals = {
    total_units: f1(t.total_units), sales_value: fMoney(t.sales_value),
    open_orders: t.open_orders ? f1(t.open_orders) : "",
    order_units: t.order_units ? f1(t.order_units) : "", order_cbm: t.order_cbm ? f1(t.order_cbm) : "",
  };
  SUM_COLS.forEach(c => tr.append(el("td", c.sep ? "col-sep" : "", vals[c.key] || "")));
  return tr;
}

// After an edit, bring the drawn category header lines up to date (a dozen rows at most).
function refreshCatRows() {
  const byCat = new Map();
  for (const r of S.shownRows || []) {
    const c = catName(r);
    if (!byCat.has(c)) byCat.set(c, []);
    byCat.get(c).push(r);
  }
  $("#gridBody").querySelectorAll("tr.row-cat").forEach(tr => {
    const rows = byCat.get(tr.dataset.cat);
    if (rows) tr.replaceWith(catRow({ cat: tr.dataset.cat, rows }));
  });
}

// Progressive rendering: draw the first PAGE_ROWS items and append the next page
// as the scroll box nears the bottom. Layout cost scales with rows in the DOM —
// all 864 SKUs at once took ~1.8s per redraw — and most are off-screen anyway.
// Totals are computed from the data, so they always cover every filtered row.
const PAGE_ROWS = 150;
function pagedRender(tbody, items, build) {
  const wrap = tbody.closest(".grid-wrap");   // tbody must already be in the page
  let i = 0;
  const more = () => {
    const frag = document.createDocumentFragment();
    for (const end = Math.min(items.length, i + PAGE_ROWS); i < end; i++) frag.append(...build(items[i]));
    tbody.append(frag);
  };
  more();
  wrap._more = () => {
    if (i < items.length && wrap.scrollTop + wrap.clientHeight > wrap.scrollHeight - 1200) more();
  };
}
document.querySelectorAll(".grid-wrap").forEach(w =>
  w.addEventListener("scroll", () => w._more && w._more(), { passive: true }));

// A SKU's top-level rows: the SKU row, plus its channel detail when expanded.
function skuBlock(r) {
  return S.expanded.has(r.sku) ? [skuRow(r), detailRow(r)] : [skuRow(r)];
}

// Redraw one SKU in place instead of the whole grid — a full redraw lays out
// every cell. rowOnly leaves the detail row alone, so an input being edited
// (or tabbed into) there keeps focus.
function refreshSku(sku, rowOnly) {
  const tr = [...$("#gridBody").children].find(x => x.dataset.sku === sku);
  if (!tr) return;
  const r = S.grid.rows.find(x => x.sku === sku);
  if (rowOnly) { tr.replaceWith(skuRow(r)); return; }
  const next = tr.nextElementSibling;
  if (next && next.classList.contains("detail-row")) next.remove();
  tr.replaceWith(...skuBlock(r));
}

// Stat cards + footer over the rows currently shown (falls back to all when no
// filter). Cheap: data only, a handful of cells.
function renderGridTotals() {
  const labels = S.grid.labels, rows = S.shownRows;
  refreshCatRows();
  $("#filterCount").textContent = `${rows.length} of ${S.grid.rows.length} SKUs`;
  const filtered = rows.length !== S.grid.rows.length;
  const t = totalsFor(rows);
  renderTotals(t, rows.length, filtered);

  // footer totals — align with SUM_COLS
  const foot = $("#gridFoot"); foot.innerHTML = "";
  const fr = el("tr", "tfoot");
  fr.append(el("td", "name", filtered ? `Total (${rows.length} filtered)` : "Total (all SKUs)"));
  t.months.forEach((m, i) => fr.append(el("td", i === 0 ? "col-sep" : "", f1(m))));
  const footVals = {
    total_units: f1(t.total_units), sales_value: fMoney(t.sales_value),
    open_orders: f1(t.open_orders),
    order_units: f1(t.order_units), order_value_usd: fMoney(t.order_value_usd),
    order_cbm: f1(t.order_cbm) + " m³",
  };
  SUM_COLS.forEach(c => fr.append(el("td", c.sep ? "col-sep" : "", footVals[c.key] || "")));
  foot.append(fr);
}

function setSort(key) {
  if (S.sort.key === key) S.sort.dir *= -1; else S.sort = { key, dir: key === "name" ? 1 : -1 };
  renderGrid();
}

function skuRow(r) {
  const eol = (r.status || "").toUpperCase() === "EOL";
  const tr = el("tr", "row-sku" + (S.expanded.has(r.sku) ? " open" : ""));
  tr.dataset.sku = r.sku;
  const name = el("td", "name" + (eol ? " eol" : ""));
  const inner = el("div", "name-inner");
  inner.append(el("span", "caret", "▸"));
  const skuEl = el("span", "sku-main", r.sku);
  if (eol) skuEl.title = "End of life";
  inner.append(skuEl);
  inner.append(el("span", "desc", r.description || ""));
  if (r.is_new) inner.append(el("span", "pill pill-new", "NEW"));
  if (eol) inner.append(el("span", "pill pill-eol", "EOL"));
  if (r.order_units > 0) inner.append(el("span", "pill pill-buy", "BUY"));
  name.append(inner);
  name.title = r.sku + (r.description ? " — " + r.description : "");
  name.onclick = () => toggleSku(r.sku);
  tr.append(name);
  r.months.forEach((m, i) => tr.append(cell(m ? f1(m) : "·", i === 0 ? "col-sep" : "", m ? "" : "muted")));
  SUM_COLS.forEach(c => {
    if (c.editable) { tr.append(orderCell(r)); return; }
    const cls = (c.cls ? c.cls(r) : "") + (c.sep ? " col-sep" : "");
    const td = cell(c.fmt(r[c.key]), cls);
    if (c.title) td.title = c.title(r);
    tr.append(td);
  });
  return tr;
}

function cell(txt, cls, extra) { const td = el("td", ((cls || "") + " " + (extra || "")).trim(), txt); return td; }

// Editable order-qty cell: shows the effective order, styled when manually
// overridden; tooltip carries the calculated suggestion. Blank = revert to auto.
function orderCell(r) {
  const td = el("td", r.order_overridden ? "ov-cell" : "");
  const inp = el("input", "order-input" + (r.order_overridden ? " ov" : ""));
  inp.type = "text";
  inp.value = r.order_units ? f1(r.order_units) : "";
  inp.title = r.order_overridden
    ? `Manual override · calculated ${f1(r.suggested_order)} (clear to revert)`
    : `Calculated from requirement — type to override`;
  inp.onclick = e => e.stopPropagation();
  inp.onchange = () => editOrder(r.sku, inp);
  inp.onkeydown = e => { if (e.key === "Enter") inp.blur(); };
  td.append(inp);
  return td;
}

function editOrder(sku, inp) {
  const r = S.grid.rows.find(x => x.sku === sku);
  let v = parseFloat(inp.value.replace(/,/g, ""));
  const blank = inp.value.trim() === "" || isNaN(v);
  let override;                       // value to persist (null = clear)
  if (blank || v === r.suggested_order) {
    override = null; r.order_overridden = false; r.order_units = r.suggested_order;
  } else {
    override = v; r.order_overridden = true; r.order_units = v;
  }
  r.order_value_usd = r.order_units * r.buy_price_usd;
  r.order_cbm = r.order_units * (r.item_cubic || 0);
  S.pendingOrders[sku] = { sku, units: override };
  // restyle the row + refresh totals. Deferred: this runs on change, i.e. while
  // the input is blurring, and replacing its row then would drop the Tab target.
  setTimeout(() => { refreshSku(sku, true); renderGridTotals(); }, 0);
  scheduleSaveOrders();
}

let orderTimer = null;
function scheduleSaveOrders() { clearTimeout(orderTimer); orderTimer = setTimeout(flushSaveOrders, 700); }
async function flushSaveOrders() {
  const overrides = Object.values(S.pendingOrders);
  if (!overrides.length) return;
  S.pendingOrders = {};
  try { await jpost(`/forecasting/api/cycles/${S.cycle.id}/orders`, { overrides }); toast("Order saved"); }
  catch (e) { toast("Save failed: " + e.message); }
}

// ---------- by-customer view ----------
function renderCustomerGrid() {
  if (!S.byCustomer) return;
  const labels = S.byCustomer.labels, n = labels.length, f = S.filters;

  // header
  $("#grid").classList.toggle("grain-week", grainOf() === "week");
  const head = $("#gridHead"); head.innerHTML = "";
  const hr = el("tr");
  hr.append(el("th", "name", "Customer / SKU"));
  labels.forEach((l, i) => {
    const th = el("th", i === 0 ? "col-sep" : "", shortLabel(S.byCustomer, i));
    th.title = l;
    hr.append(th);
  });
  hr.append(el("th", "col-sep", "Total"), el("th", "", "Open"), el("th", "", "Sales $"));
  head.append(hr);

  const frag = document.createDocumentFragment();
  for (const c of S.byCustomer.customers) {
    const a = customerAgg(c);
    if (a) frag.append(...customerBlock(a));
  }
  const body = $("#gridBody"); body.innerHTML = ""; body.append(frag);
  body.closest(".grid-wrap")._more = null;   // drop the SKU view's pager
  renderCustomerTotals();
}

// One customer's roll-up over the SKUs passing the filters; null when the
// customer is filtered out entirely.
function customerAgg(c) {
  const f = S.filters, n = S.byCustomer.labels.length;
  if (f.customer && c.customer !== f.customer) return null;
  const skus = c.skus.filter(s =>
    (!f.category || catName(s) === f.category) &&
    (!f.brand || s.brand === f.brand) && (!f.pm || s.product_manager === f.pm) &&
    (!f.status || s.status === f.status) &&
    (!f.search || (s.sku + " " + s.description).toLowerCase().includes(f.search)));
  if ((f.category || f.brand || f.pm || f.status || f.search) && !skus.length) return null;
  const months = Array(n).fill(0); let units = 0, sales = 0, open = 0;
  for (const s of skus) { s.months.forEach((x, i) => months[i] += x); units += s.total_units; sales += s.sales_value; open += s.open_orders || 0; }
  return { c, skus, months, units, sales, open };
}

// A customer's top-level rows: its header, plus SKU (and detail) rows when open.
function customerBlock(a) {
  const trs = [customerRow(a.c, a.months, a.units, a.sales, a.open)];
  if (S.custExpanded.has(a.c.customer))
    for (const s of a.skus) {
      trs.push(custSkuRow(a.c.customer, s));
      if (S.custSkuExpanded.has(a.c.customer + "|" + s.sku))
        trs.push(custSkuDetailRow(a.c.customer, s));
    }
  return trs;
}

// Redraw one customer in place (see refreshSku). headerOnly leaves its SKU rows
// alone so an input being edited there keeps focus.
function refreshCustomer(customer, headerOnly) {
  const tr = [...$("#gridBody").children].find(x => x.dataset.customer === customer);
  if (!tr) return;
  const a = customerAgg(S.byCustomer.customers.find(x => x.customer === customer));
  if (!a) return;
  if (headerOnly) { tr.replaceWith(customerRow(a.c, a.months, a.units, a.sales, a.open)); return; }
  while (tr.nextElementSibling && !tr.nextElementSibling.classList.contains("row-customer"))
    tr.nextElementSibling.remove();
  tr.replaceWith(...customerBlock(a));
}

// Stat cards + footer over the customers currently shown. Data only — cheap.
function renderCustomerTotals() {
  const n = S.byCustomer.labels.length;
  const gm = Array(n).fill(0); let gUnits = 0, gSales = 0, gOpen = 0, shownC = 0, shownS = 0;
  for (const c of S.byCustomer.customers) {
    const a = customerAgg(c);
    if (!a) continue;
    shownC++; shownS += a.skus.length;
    a.months.forEach((x, i) => gm[i] += x); gUnits += a.units; gSales += a.sales; gOpen += a.open;
  }
  $("#filterCount").textContent = `${shownC} customers · ${shownS} SKU lines`;

  // footer
  const foot = $("#gridFoot"); foot.innerHTML = "";
  const fr = el("tr", "tfoot");
  fr.append(el("td", "name", "Total"));
  gm.forEach((x, i) => fr.append(el("td", i === 0 ? "col-sep" : "", f1(x))));
  fr.append(el("td", "col-sep", f1(gUnits)), el("td", "", f1(gOpen)), el("td", "", fMoney(gSales)));
  foot.append(fr);

  renderTotalsCards([
    ["Forecast units", fInt(gUnits), `${shownC} customers · ${n} ${periodWord(n)}`],
    ["Forecast sales", fMoney(gSales), "AUD over horizon"],
  ]);
}

function customerRow(c, months, units, sales, openQty) {
  const open = S.custExpanded.has(c.customer);
  const tr = el("tr", "row-customer" + (open ? " open" : ""));
  tr.dataset.customer = c.customer;
  const name = el("td", "name");
  const inner = el("div", "name-inner");
  inner.append(el("span", "caret", "▸"),
    el("span", "cust-name", c.customer),
    el("span", "desc", `${c.sku_count} SKUs`));
  name.append(inner);
  name.onclick = () => { open ? S.custExpanded.delete(c.customer) : S.custExpanded.add(c.customer); refreshCustomer(c.customer); };
  tr.append(name);
  months.forEach((m, i) => tr.append(cell(m ? f1(m) : "·", i === 0 ? "col-sep" : "", m ? "" : "muted")));
  tr.append(cell(f1(units), "col-sep"), cell(openQty ? f1(openQty) : "·", openQty ? "" : "muted"), cell(fMoney(sales), ""));
  return tr;
}

function custSkuRow(customer, s) {
  const eol = (s.status || "").toUpperCase() === "EOL";
  const open = S.custSkuExpanded.has(customer + "|" + s.sku);
  const tr = el("tr", "row-custsku" + (open ? " open" : ""));
  tr.dataset.key = customer + "|" + s.sku;
  const name = el("td", "name" + (eol ? " eol" : ""));
  const inner = el("div", "name-inner cust-indent");
  inner.append(el("span", "caret", "▸"), el("span", "sku-main", s.sku), el("span", "desc", s.description || ""));
  if (s.is_new) inner.append(el("span", "pill pill-new", "NEW"));
  if (eol) inner.append(el("span", "pill pill-eol", "EOL"));
  name.append(inner);
  name.title = "Show sell-through & sales-out for " + s.sku + " at " + customer;
  name.style.cursor = "pointer";
  name.onclick = () => toggleCustSku(customer, s.sku);
  tr.append(name);
  s.months.forEach((u, i) => {
    const td = el("td", i === 0 ? "col-sep" : "");
    const inp = el("input", "fc-input"); inp.type = "text"; inp.value = u ? f1(u) : "";
    inp.onchange = () => editCustomerCell(customer, s.sku, i, inp);
    inp.onkeydown = e => { if (e.key === "Enter") inp.blur(); };
    td.append(inp); tr.append(td);
  });
  tr.append(cell(f1(s.total_units), "col-sep cs-total"),
    cell(s.open_orders ? f1(s.open_orders) : "·", s.open_orders ? "" : "muted"),
    cell(fMoney(s.sales_value), "cs-sales"));
  return tr;
}

function editCustomerCell(customer, sku, i, inp) {
  let v = parseFloat(inp.value.replace(/,/g, "")); if (isNaN(v)) v = 0;
  inp.value = v ? f1(v) : "";
  const c = S.byCustomer.customers.find(x => x.customer === customer);
  const s = c.skus.find(x => x.sku === sku);
  s.months[i] = v;
  s.total_units = s.months.reduce((a, b) => a + b, 0);
  s.sales_value = s.total_units * s.sell_price;
  S.pending[`${sku}|${customer}|${i}`] = { sku, customer, month_idx: i, units: v };
  // update this row's totals in place (it holds the inputs, so it isn't
  // replaced), then the customer header and the grand totals
  const tr = inp.closest("tr");
  tr.querySelector(".cs-total").textContent = f1(s.total_units);
  tr.querySelector(".cs-sales").textContent = fMoney(s.sales_value);
  refreshCustomer(customer, true);
  renderCustomerTotals();
  scheduleSave();
}

async function toggleCustSku(customer, sku) {
  const key = customer + "|" + sku;
  if (S.custSkuExpanded.has(key)) { S.custSkuExpanded.delete(key); refreshCustSku(customer, sku); return; }
  S.custSkuExpanded.add(key);
  refreshCustSku(customer, sku);           // opens at once, showing "Loading…" if needed
  if (!S.details[sku]) {
    S.details[sku] = await api(`/forecasting/api/cycles/${S.cycle.id}/sku/${encodeURIComponent(sku)}`);
    refreshCustSku(customer, sku);
  }
}

// Redraw one customer-SKU row and its detail panel in place.
function refreshCustSku(customer, sku) {
  const key = customer + "|" + sku;
  const tr = [...$("#gridBody").children].find(x => x.dataset.key === key);
  if (!tr) return;
  const s = S.byCustomer.customers.find(x => x.customer === customer).skus.find(x => x.sku === sku);
  const next = tr.nextElementSibling;
  if (next && next.classList.contains("chan-detail-row")) next.remove();
  const trs = [custSkuRow(customer, s)];
  if (S.custSkuExpanded.has(key)) trs.push(custSkuDetailRow(customer, s));
  tr.replaceWith(...trs);
}

// This (customer, SKU)'s sell-through + sales-out — same panel as the SKU view.
function custSkuDetailRow(customer, s) {
  const tr = el("tr", "chan-detail-row");
  const td = el("td"); td.colSpan = 1 + S.byCustomer.labels.length + 3;
  const d = S.details[s.sku];
  const ch = d && d.channels.find(c => c.customer === customer);
  td.append(ch ? channelDetailBox(d, ch) : el("div", "detail-note", "Loading…"));
  tr.append(td); return tr;
}

// ---------- expand / edit ----------
async function toggleSku(sku) {
  if (S.expanded.has(sku)) { S.expanded.delete(sku); refreshSku(sku); return; }
  S.expanded.add(sku);
  if (!S.details[sku]) S.details[sku] = await api(`/forecasting/api/cycles/${S.cycle.id}/sku/${encodeURIComponent(sku)}`);
  refreshSku(sku);
}

function detailRow(r) {
  const tr = el("tr", "detail-row");
  const td = el("td"); td.colSpan = 1 + S.grid.labels.length + SUM_COLS.length;
  const d = S.details[r.sku];
  const wrap = el("div", "detail-wrap");
  const tbl = el("table", "detail-table");

  const thead = el("thead"); const hr = el("tr");
  hr.append(el("th", "chan", "Channel — edit forecast units"));
  d.labels.forEach((l, i) => {
    const th = el("th", "", shortLabel(d, i));
    th.title = l;
    hr.append(th);
  });
  hr.append(el("th", "", "Total"), el("th", "", "Open"), el("th", "", "Price"),
    el("th", "", "Cust SOH"), el("th", "", "Wk rate"), el("th", "", "Cover"));
  thead.append(hr); tbl.append(thead);

  const tb = el("tbody");
  for (const ch of d.channels) {
    const key = r.sku + "|" + ch.customer;
    const open = S.chanExpanded.has(key);
    const crow = el("tr", "chan-row" + (open ? " open" : ""));
    const chTd = el("td", "chan");
    if (ch.has_data) {
      const caret = el("span", "caret", "▸"); chTd.append(caret);
      chTd.style.cursor = "pointer";
      chTd.onclick = () => { open ? S.chanExpanded.delete(key) : S.chanExpanded.add(key); refreshSku(r.sku); };
    } else chTd.style.paddingLeft = "17px";
    chTd.append(document.createTextNode(ch.customer));
    crow.append(chTd);
    ch.months.forEach((u, i) => {
      const ctd = el("td");
      const inp = el("input", "fc-input"); inp.type = "text"; inp.value = u ? f1(u) : "";
      inp.onchange = () => editCell(r.sku, ch.customer, i, inp);
      inp.onkeydown = e => { if (e.key === "Enter") inp.blur(); };
      ctd.append(inp); crow.append(ctd);
    });
    crow.append(el("td", "chan-total", f1(ch.total)));
    crow.append(el("td", ch.open_orders ? "" : "muted", ch.open_orders ? f1(ch.open_orders) : "—"));
    crow.append(el("td", "muted", ch.sell_price ? "$" + f1(ch.sell_price) : "—"));
    crow.append(el("td", "muted", ch.customer_soh ? f1(ch.customer_soh) : "—"));
    crow.append(el("td", "muted", ch.avg_weekly ? f1(ch.avg_weekly) : "—"));
    crow.append(el("td", ch.cover_weeks != null && ch.cover_weeks < 4 ? "warn-cell" : "muted",
      ch.cover_weeks == null ? "—" : f1(ch.cover_weeks)));
    tb.append(crow);
    if (open) tb.append(channelDetailRow(d, ch));
  }
  tbl.append(tb); wrap.append(tbl);
  if (!d.channels.some(c => c.has_data)) {
    wrap.append(el("div", "detail-note", "No sell-through or sales history loaded for this SKU yet."));
  } else {
    wrap.append(el("div", "detail-note", `Click a channel to see its weekly sell-through and ${grainOf() === "week" ? "weekly" : "monthly"} sales-out.`));
  }
  td.append(wrap); tr.append(td); return tr;
}

// One channel's weekly sell-through + monthly sales-out actuals (shared by both
// views). Returns the content box; callers wrap it in a full-width row.
function channelDetailBox(d, ch) {
  const box = el("div", "chan-detail");
  if (d.week_labels.length && ch.sellthru.some(x => x)) {
    const b = el("div", "mini-block");
    b.append(el("div", "mini-title", `Sell-through units / week · SOH ${f1(ch.customer_soh)} · ${ch.cover_weeks != null ? f1(ch.cover_weeks) + " wks cover" : "cover n/a"}`));
    b.append(sparkTable(d.week_labels, ch.sellthru));
    box.append(b);
  }
  if (d.history_labels.length && ch.history.some(x => x)) {
    const b = el("div", "mini-block");
    const weekly = d.history_grain === "week";      // weekly cycles: weeks ending Sunday, newest first
    b.append(el("div", "mini-title", weekly ? "Sales-out units / week (actual)" : "Sales-out units / month (actual)"));
    b.append(sparkTable(weekly ? d.history_labels : d.history_labels.map(m => m.slice(2)), ch.history));
    box.append(b);
  }
  if (!box.children.length) box.append(el("div", "detail-note", "No sell-through or sales-out loaded for this channel."));
  return box;
}

// Level 3 in the SKU view.
function channelDetailRow(d, ch) {
  const tr = el("tr", "chan-detail-row");
  const td = el("td"); td.colSpan = 1 + d.labels.length + 6;
  td.append(channelDetailBox(d, ch));
  tr.append(td); return tr;
}

// A compact label row + value row with inline bar backgrounds.
function sparkTable(labels, values) {
  const max = Math.max(1, ...values);
  const t = el("table", "spark");
  const lr = el("tr"); const vr = el("tr");
  labels.forEach((l, i) => {
    lr.append(el("td", "spark-lab", l));
    const v = values[i];
    const cell = el("td", "spark-val" + (v ? "" : " muted"), v ? f1(v) : "·");
    if (v) cell.style.setProperty("--h", Math.round((v / max) * 100) + "%");
    vr.append(cell);
  });
  t.append(lr, vr); return t;
}

function editCell(sku, customer, i, inp) {
  let v = parseFloat(inp.value.replace(/,/g, ""));
  if (isNaN(v)) v = 0;
  inp.value = v ? f1(v) : "";
  // update detail + queue save
  const ch = S.details[sku].channels.find(c => c.customer === customer);
  ch.months[i] = v;
  ch.total = ch.months.reduce((a, b) => a + b, 0);
  const totTd = inp.closest("tr").querySelector(".chan-total");
  if (totTd) totTd.textContent = f1(ch.total);
  S.pending[`${sku}|${customer}|${i}`] = { sku, customer, month_idx: i, units: v };
  recomputeSku(sku);
  scheduleSave();
}

// Recompute one SKU's rolled row from its (edited) channel detail, mirroring the
// backend maths so the grid updates instantly without a round-trip.
function recomputeSku(sku) {
  const r = S.grid.rows.find(x => x.sku === sku);
  const d = S.details[sku];
  const n = S.grid.labels.length;
  const months = Array(n).fill(0);
  let sales = 0;
  for (const ch of d.channels) {
    ch.months.forEach((u, i) => months[i] += u);
    sales += ch.months.reduce((a, b) => a + b, 0) * (ch.sell_price || 0);
  }
  r.months = months.map(x => Math.round(x * 10) / 10);
  r.total_units = months.reduce((a, b) => a + b, 0);
  r.sales_value = sales;                    // per-channel prices
  r.purchase_value = r.total_units * r.buy_price_usd;
  r.requirement = r.available - leadDemand(months, r.cover_months ?? S.grid.lead_cover_months);
  r.suggested_order = roundCarton(-r.requirement, r.carton_master);
  if (!r.order_overridden) r.order_units = r.suggested_order;   // keep manual buys fixed
  r.order_value_usd = r.order_units * r.buy_price_usd;
  r.order_cbm = r.order_units * (r.item_cubic || 0);
  // Redraw just this SKU's row + the totals; the channel inputs stay put so
  // focus survives. Sort / filters are re-applied on the next full render.
  refreshSku(sku, true);
  renderGridTotals();
}

let saveTimer = null;
function scheduleSave() {
  clearTimeout(saveTimer);
  saveTimer = setTimeout(flushSave, 700);
}
async function flushSave() {
  const cells = Object.values(S.pending);
  if (!cells.length) return;
  S.pending = {};
  try { await jpost(`/forecasting/api/cycles/${S.cycle.id}/forecast`, { cells }); toast("Saved"); }
  catch (e) { toast("Save failed: " + e.message); }
}
window.addEventListener("beforeunload", () => {
  if (!S.cycle || !navigator.sendBeacon) return;
  const cells = Object.values(S.pending);
  if (cells.length) navigator.sendBeacon(`/forecasting/api/cycles/${S.cycle.id}/forecast`,
    new Blob([JSON.stringify({ cells })], { type: "application/json" }));
  const overrides = Object.values(S.pendingOrders);
  if (overrides.length) navigator.sendBeacon(`/forecasting/api/cycles/${S.cycle.id}/orders`,
    new Blob([JSON.stringify({ overrides })], { type: "application/json" }));
});

// ---------- replenishment ----------
function projectionQuery() {
  const f = S.rFilters;
  const p = new URLSearchParams({ weeks: f.weeks, demand: f.demand });
  if (f.brand) p.set("brand", f.brand);
  if (f.category) p.set("category", f.category);
  return p.toString();
}

async function loadProjection() {
  if (!S.cycle) return;
  await flushSave(); await flushSaveOrders();
  const wrap = $("#replenishWrap");
  wrap.innerHTML = "";
  wrap.append(el("div", "detail-note", "Projecting…"));
  try {
    S.projection = await api(`/forecasting/api/cycles/${S.cycle.id}/projection?${projectionQuery()}`);
  } catch (e) {
    wrap.innerHTML = ""; wrap.append(el("div", "detail-note", "Could not project: " + e.message));
    return;
  }
  renderReplenish();
}

function replenishRows() {
  const f = S.rFilters;
  return S.projection.rows.filter(r => {
    if (f.brand && r.brand !== f.brand) return false;
    if (f.orderOnly && !(r.suggested_qty > 0)) return false;
    if (f.search && !(r.sku + " " + r.description).toLowerCase().includes(f.search)) return false;
    return true;
  });
}

// Status pill wording. The projection reports the week you had to order by; a
// negative index means that week is already behind us.
function orderPill(r, labels) {
  if (r.order_status === "late") {
    const n = Math.abs(r.order_by_week);
    return { cls: "pill-late", text: `ORDER NOW · ${n} wk${n === 1 ? "" : "s"} overdue` };
  }
  if (r.order_status === "now") return { cls: "pill-late", text: "ORDER THIS WEEK" };
  if (r.order_status === "scheduled")
    return { cls: "pill-order", text: `Order by ${labels[r.order_by_week]}` };
  return { cls: "pill-ok", text: "Covered" };
}

function renderReplenish() {
  const wrap = $("#replenishWrap");
  wrap.innerHTML = "";
  if (!S.projection) { wrap.append(el("div", "detail-note", "No projection loaded.")); return; }
  const p = S.projection, labels = p.labels, n = p.weeks;
  const rows = replenishRows();
  $("#rFilterCount").textContent =
    `${rows.length} of ${p.rows.length} SKUs · from ${labels[0]}`;

  renderTotalsCards([
    ["Needs an order", fInt(p.totals.needs_order), `${p.totals.order_now} due now or overdue`],
    ["Suggested buy", fMoney(p.totals.suggested_value_usd), `${fInt(p.totals.suggested_units)} units`],
    ["Order volume", f1(p.totals.suggested_cbm) + " m³", `${p.totals.container_equiv} × 20ft container`],
    ["Demand basis", p.demand_source === "runrate" ? "Sell-through" : "Forecast",
      p.demand_source === "runrate" ? "13-week run-rate" : "entered forecast, spread to weeks"],
  ]);

  if (p.late_inbound) {
    wrap.append(el("div", "detail-note",
      `${fInt(p.late_inbound)} inbound units have an ETA beyond this ${n}-week window and are not shown.`));
  }
  if (!rows.length) {
    wrap.append(el("div", "detail-note",
      S.rFilters.orderOnly ? "Nothing needs ordering in this window. Untick “Needs an order only” to see every SKU."
        : "No SKUs match these filters."));
    return;
  }

  const t = el("table", "grid replenish grain-week");
  const thead = el("thead"); const hr = el("tr");
  hr.append(el("th", "name", "SKU / line"));
  labels.forEach((l, i) => {
    const th = el("th", i === 0 ? "col-sep" : "", p.short_labels[i]);
    th.title = l; hr.append(th);
  });
  hr.append(el("th", "col-sep", "Order by"), el("th", "", "Qty"), el("th", "", "Value AUD"));
  thead.append(hr); t.append(thead);

  const tb = el("tbody");
  t.append(tb);
  wrap.append(t);
  pagedRender(tb, rows, r => replenishBlock(r, labels, n));
}

// One SKU = a header row naming it plus four aligned lines of the roll-forward.
function replenishBlock(r, labels, n) {
  const out = [];
  const pill = orderPill(r, labels);

  const head = el("tr", "row-sku repl-head");
  const name = el("td", "name");
  const inner = el("div", "name-inner");
  inner.append(el("span", "sku-main", r.sku), el("span", "desc", r.description || ""));
  inner.append(el("span", "pill " + pill.cls, pill.text));
  name.append(inner);
  name.title = `${r.brand} · lead ${fInt(r.lead_days)} days (${r.lead_weeks} wks) · `
    + `run-rate ${r.weekly_rate}/wk · carton ${fInt(r.carton_master)}`;
  head.append(name);
  // the header row spans the week columns with a compact recap
  const spacer = el("td", "col-sep repl-recap"); spacer.colSpan = n;
  spacer.textContent = `${r.brand} · lead ${fInt(r.lead_days)}d · ${r.weekly_rate}/wk`
    + (r.stockout_week != null ? ` · runs out ${labels[r.stockout_week]}` : " · no stockout in window");
  head.append(spacer);
  head.append(el("td", "col-sep", r.order_by_week == null ? "—"
    : r.order_by_week < 0 ? "overdue" : labels[r.order_by_week]));
  head.append(el("td", "", r.suggested_qty ? fInt(r.suggested_qty) : "—"));
  head.append(el("td", "", r.suggested_qty ? fMoney(r.suggested_value_usd) : "—"));
  out.push(head);

  const line = (label, vals, fmt, clsFor) => {
    const tr = el("tr", "repl-line");
    const td = el("td", "name");
    const d = el("div", "name-inner cust-indent"); d.append(el("span", "desc", label));
    td.append(d); tr.append(td);
    vals.forEach((v, i) => {
      const cls = [i === 0 ? "col-sep" : "", clsFor ? clsFor(v, i) : ""].filter(Boolean).join(" ");
      const cell = el("td", cls, fmt(v, i));
      if (label === "Inbound" && v) {
        const ls = r.inbound_lines.filter(x => x.week === i);
        if (ls.length) cell.title = ls.map(x => `${x.reference || "PO"} · ${fInt(x.units)} units`
          + (x.eta ? ` · ETA ${x.eta}` : "")).join("\n");
      }
      tr.append(cell);
    });
    tr.append(el("td", "col-sep"), el("td"), el("td"));
    return tr;
  };

  out.push(line("Opening", r.opening, v => (v ? f1(v) : "·"), v => (v < 0 ? "neg" : "")));
  out.push(line("Demand", r.demand, v => (v ? f1(v) : "·"), v => (v ? "" : "muted")));
  out.push(line("Inbound", r.inbound, v => (v ? f1(v) : "·"), v => (v ? "pos" : "muted")));
  out.push(line("Closing", r.closing, v => f1(v),
    (v, i) => (v < 0 ? "neg" : (r.cover_weeks[i] != null && r.cover_weeks[i] < 4 ? "warn-cell" : ""))));
  return out;
}

// ---------- tabs ----------
function switchTab(tab) {
  document.querySelectorAll(".tabs button").forEach(b => b.classList.toggle("active", b.dataset.tab === tab));
  $("#tab-forecast").classList.toggle("hidden", tab !== "forecast");
  $("#tab-replenish").classList.toggle("hidden", tab !== "replenish");
  $("#tab-summary").classList.toggle("hidden", tab !== "summary");
  if (tab === "summary") renderSummary();
  if (tab === "replenish") loadProjection();
}

async function renderSummary() {
  if (!S.cycle) return;
  await flushSave(); await flushSaveOrders();
  const s = await api(`/forecasting/api/cycles/${S.cycle.id}/summary`);
  const wrap = $("#summaryWrap"); wrap.innerHTML = "";

  const section = (title, sub) => {
    const d = el("div", "summary-section");
    const h = el("h3", null, title); if (sub) h.append(el("span", "sub", sub));
    d.append(h); wrap.append(d); return d;
  };
  const valTable = (rows, labels) => {
    const t = el("table", "grid"); const thead = el("thead"); const hr = el("tr");
    hr.append(el("th", "name", "Name"));
    labels.forEach((l, i) => {
      const th = el("th", i === 0 ? "col-sep" : "", shortLabel(s, i));
      th.title = l;
      hr.append(th);
    });
    hr.append(el("th", "col-sep", "Total")); thead.append(hr); t.append(thead);
    const tb = el("tbody");
    for (const r of rows) {
      const tr = el("tr");
      tr.append(el("td", "name", r.name));
      r.months.forEach((m, i) => tr.append(el("td", i === 0 ? "col-sep" : "", fMoney(m))));
      tr.append(el("td", "col-sep", fMoney(r.total)));
      tb.append(tr);
    }
    if (!rows.length) { const tr = el("tr"); tr.append(el("td", "muted", "No data.")); tb.append(tr); }
    t.append(tb); return t;
  };

  section("Sales forecast by customer", "AUD").append(valTable(s.by_channel, s.labels));
  section("Sales forecast by brand", "AUD").append(valTable(s.by_brand, s.labels));
  section("Purchase requirement by brand", "AUD @ landed cost").append(valTable(s.purchase_by_brand, s.labels));

  const os = section("Order summary by supplier", `suggested buy · ${s.container_cbm} m³ per 20ft container`);
  const t = el("table", "grid"); const thead = el("thead"); const hr = el("tr");
  ["Supplier", "Order units", "Order value AUD", "CBM", "% container", "Avg lead days"].forEach((h, i) =>
    hr.append(el("th", i === 0 ? "name" : "", h)));
  thead.append(hr); t.append(thead);
  const tb = el("tbody");
  for (const r of s.order_summary) {
    const tr = el("tr");
    tr.append(el("td", "name", r.brand));
    tr.append(el("td", "", fInt(r.order_units)));
    tr.append(el("td", "", fMoney(r.order_value_usd)));
    tr.append(el("td", "", f1(r.cbm)));
    tr.append(el("td", r.container_pct > 1 ? "pos" : "", (r.container_pct * 100).toFixed(0) + "%"));
    tr.append(el("td", "muted", r.avg_lead_days ?? "—"));
    tb.append(tr);
  }
  t.append(tb); os.append(t);
  if (!s.order_summary.length) os.append(el("div", "muted", "No purchases required for the current forecast."));
}

// ---------- cycle dialog ----------
// The next week-ending Sunday, as 'YYYY-MM-DD' — the default start for a weekly
// cycle (mirrors calc.next_sunday on the backend).
function nextSunday() {
  const d = new Date();
  d.setDate(d.getDate() + ((7 - d.getDay()) % 7));
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

function cycleDialog(existing) {
  const isEdit = !!existing;
  const now = new Date();
  const defStart = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}`;
  const c = existing || { name: "", grain: "month", horizon_start: defStart, horizon_months: 13, container_cbm: 28, lead_cover_months: 3 };
  const grain = c.grain || "month";
  // Carry-forward copies cells by period index, so only same-grain cycles qualify.
  const opts = S.cycles.filter(x => (!existing || x.id !== existing.id) && (x.grain || "month") === grain)
    .map(x => `<option value="${x.id}">${x.name}</option>`).join("");
  const carry = isEdit ? "" : `
    <div class="field"><label>Carry forward forecast from (optional)</label>
      <select id="d_base"><option value="">— start blank —</option>${opts}</select>
      <div class="hint" id="d_carryhint">Only ${grain === "week" ? "weekly" : "monthly"} cycles can be carried forward into this one.</div></div>`;
  const grainField = isEdit
    ? `<div class="field"><label>Grain</label><input type="text" value="${grain === "week" ? "Weekly" : "Monthly"}" disabled title="Grain is fixed at creation — it defines what a saved forecast cell means"></div>`
    : `<div class="field"><label>Grain</label><select id="d_grain">
         <option value="month"${grain === "month" ? " selected" : ""}>Monthly</option>
         <option value="week"${grain === "week" ? " selected" : ""}>Weekly</option>
       </select></div>`;
  openModal(`
    <h3>${isEdit ? "Cycle settings" : "New planning cycle"}</h3>
    <p class="hint">A cycle is one planning run over a chosen horizon. ${isEdit ? "" : "Weekly cycles suit high-volume brands you reorder every week. "}${isEdit ? "" : "Carry forward copies another cycle’s forecast as your starting point."}</p>
    <div class="field-row">
      <div class="field" style="flex:2"><label>Name</label><input type="text" id="d_name" value="${c.name}" placeholder="e.g. June 2026 – AU"></div>
      ${grainField}
    </div>
    <div class="field-row">
      <div class="field"><label id="d_startlab">Horizon start</label><span id="d_startwrap"></span></div>
      <div class="field"><label id="d_monthslab">Horizon length</label><input type="number" id="d_months" value="${c.horizon_months}" min="1" max="104"></div>
    </div>
    <div class="field-row">
      <div class="field"><label id="d_leadlab">Default buy-cover</label><input type="number" id="d_lead" value="${c.lead_cover_months}" min="1" max="52" title="Used for brands with no lead time set in Lead times"></div>
      <div class="field"><label>Container size (m³)</label><input type="number" id="d_cbm" value="${c.container_cbm}" step="0.5"></div>
    </div>
    ${carry}
    <div class="field-error" id="d_err"></div>
    <div class="modal-actions">
      <button class="btn btn-primary" id="d_save">${isEdit ? "Save" : "Create"}</button>
      <button class="btn" id="d_cancel">Cancel</button>
    </div>`);

  // The start field is a month picker or a date picker depending on the grain,
  // so it's rebuilt rather than restyled when the grain changes.
  const currentGrain = () => (isEdit ? grain : $("#d_grain").value);
  function paintGrain(keepValue) {
    const g = currentGrain();
    const wk = g === "week";
    const val = keepValue != null ? keepValue
      : (isEdit ? c.horizon_start : (wk ? nextSunday() : defStart));
    $("#d_startwrap").innerHTML = wk
      ? `<input type="date" id="d_start" value="${val}">`
      : `<input type="month" id="d_start" value="${val}">`;
    $("#d_startlab").textContent = wk ? "Horizon start (week ending Sunday)" : "Horizon start (month)";
    $("#d_monthslab").textContent = wk ? "Horizon length (weeks)" : "Horizon length (months)";
    $("#d_leadlab").textContent = wk ? "Default buy-cover (weeks)" : "Default buy-cover (months)";
    $("#d_months").max = wk ? 104 : 24;
    $("#d_lead").max = wk ? 52 : 12;
    const hint = $("#d_carryhint");
    if (hint) hint.textContent = `Only ${wk ? "weekly" : "monthly"} cycles can be carried forward into this one.`;
  }
  paintGrain(isEdit ? c.horizon_start : null);

  if (!isEdit) $("#d_grain").onchange = () => {
    const g = $("#d_grain").value, wk = g === "week";
    // sensible defaults for the new grain rather than a stale month/week count
    $("#d_months").value = wk ? 26 : 13;
    $("#d_lead").value = wk ? 13 : 3;
    paintGrain();
    // the carry-forward list only offers same-grain cycles
    const sel = $("#d_base");
    if (sel) {
      sel.innerHTML = `<option value="">— start blank —</option>` + S.cycles
        .filter(x => (x.grain || "month") === g)
        .map(x => `<option value="${x.id}">${x.name}</option>`).join("");
    }
  };

  $("#d_cancel").onclick = closeModal;
  $("#d_save").onclick = async () => {
    const body = {
      name: $("#d_name").value.trim(),
      horizon_start: $("#d_start").value,
      horizon_months: +$("#d_months").value || (currentGrain() === "week" ? 26 : 13),
      lead_cover_months: +$("#d_lead").value || (currentGrain() === "week" ? 13 : 3),
      container_cbm: +$("#d_cbm").value || 28,
    };
    if (!isEdit) body.grain = currentGrain();
    if (!body.name) { $("#d_err").textContent = "Name is required."; return; }
    if (!body.horizon_start) { $("#d_err").textContent = "Horizon start is required."; return; }
    if (currentGrain() === "week" && new Date(body.horizon_start + "T00:00:00").getDay() !== 0) {
      $("#d_err").textContent = "A weekly cycle must start on a Sunday (weeks run Mon–Sun).";
      return;
    }
    try {
      if (isEdit) { await jput(`/forecasting/api/cycles/${existing.id}`, body); }
      else { const b = $("#d_base").value; if (b) body.based_on_cycle_id = +b; const nc = await jpost("/forecasting/api/cycles", body); S.cycle = nc; }
      closeModal(); await refreshCycles();
      toast(isEdit ? "Cycle updated" : "Cycle created");
    } catch (e) { $("#d_err").textContent = e.message; }
  };
}

async function deleteCycle() {
  if (!S.cycle) return;
  if (!confirm(`Delete cycle “${S.cycle.name}” and its forecast? This cannot be undone.`)) return;
  await api(`/forecasting/api/cycles/${S.cycle.id}`, { method: "DELETE" });
  S.cycle = null; await refreshCycles(); toast("Cycle deleted");
}

// ---------- data sources dialog (read-only: everything syncs from the warehouse) ----------
const FEED_META = {
  product: ["Product master", "NetSuite item master — inventory items that are AU Active / EOL, hold AU stock, or sold through in the last 26 weeks: description, brand, PM, status, cartons, cubic, RRP. Cost = NetSuite average landed cost (AUD)."],
  stock: ["Stock position", "NetSuite stock, latest snapshot — AU saleable locations summed per SKU: on hand, committed, back ordered, on order (→ On PO)."],
  price: ["Price levels", "NetSuite price list (AUD) at each channel's price level — the level most of that channel's sales are on. SKUs without a price there use RRP."],
  sellthru: ["Sell-through (weekly)", "Retailer sell-through from the weekly files: units sold + retailer SOH per SKU × channel × week, latest 26 weeks."],
  actuals: ["Sales history", "NetSuite sales (net units, intercompany excluded) per SKU × channel × month, last 24 months."],
  actuals_week: ["Sales history (weekly)", "The same NetSuite sales per SKU × channel × week (Mon–Sun, ending Sunday), last 26 complete weeks. Weekly cycles show these."],
  open_order: ["Open orders", "NetSuite open customer sales orders (not holding / internal) per SKU × channel. Shown as booked demand, not added to the buy calc."],
};
const escH = t => String(t).replace(/[&<>]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" })[c]);

async function feedsModal() {
  await refreshFeeds();
  const sync = S.feeds.sellthru_sync || {};
  const cards = S.feeds.feeds.map(f => {
    const [title, desc] = FEED_META[f.feed] || [f.feed, ""];
    const loaded = f.rows > 0;
    const status = loaded ? `${f.rows.toLocaleString()} rows` : "not loaded yet";
    const lines = [desc];
    const st = f.feed === "sellthru" ? sync : (sync[f.feed] || {});
    if (f.feed === "sellthru" && sync.latest_week) lines.push(`Latest week: WE ${escH(sync.latest_week)} · ${escH((sync.channels || []).join(", "))}`);
    if (f.feed === "sellthru" && (sync.skipped_customers || []).length) lines.push(`Not a channel here: ${escH(sync.skipped_customers.join(", "))}`);
    if (f.feed === "price" && st.levels && Object.keys(st.levels).length)
      lines.push("Levels: " + Object.entries(st.levels).map(([c, l]) => `${escH(c)} → ${escH(l)}`).join(" · "));
    if (f.feed === "open_order" && st.unmapped_units) lines.push(`${fInt(st.unmapped_units)} open units are for customers outside these channels (not shown).`);
    if (st.last_sync) lines.push(`Updated ${escH(st.last_sync)}`);
    else if (loaded && f.imported_at) lines.push(`Last loaded ${escH(f.imported_at)} UTC`);
    else if (!st.error) lines.push(S.feeds.synced.length ? "First sync in progress…" : "The warehouse sync isn't configured here.");
    if (st.error) lines.push(`<span class="neg">Last check failed: ${escH(st.error)} — showing the last good data.</span>`);
    return `<div class="feed-card">
      <div class="feed-head"><b>${title}</b><span class="feed-status ${loaded ? "loaded" : ""}">${status}</span></div>
      <div class="feed-desc">${lines.join("<br>")}</div></div>`;
  }).join("");
  const unm = (sync.mapping && sync.mapping.unmapped) || [];
  openModal(`
    <h3>Data sources</h3>
    <p class="hint">Everything here comes from NetSuite and the retailer sell-through files, through the reporting database, and refreshes by itself every 15 minutes — nothing to upload. Saved forecasts are never touched by a refresh.</p>
    ${cards}
    <div class="chan-list"><b>Channels:</b> ${S.feeds.channels.map(escH).join(" · ")}<br>
      NetSuite customers map to a channel by their customer group (Modern Teaching Aids → MTA, The School Locker, Lagardere/AWPL → LS Travel),
      then their sell-through retailer, then their NetSuite category (Amazon, DTC → D2C, Education → EDU, Corporate → Corp, Online / Independent → IndyOnline).
      ${unm.length ? `<br><b>Not in any channel</b> (sales and open orders left out, last 12 months $): ${unm.slice(0, 12).map(([g, a]) => `${escH(g)} ${fMoney(a)}`).join(" · ")}` : ""}</div>
    <div class="modal-actions"><button class="btn" id="f_close">Close</button></div>`, true);
  $("#f_close").onclick = closeModal;
}

// ---------- lead times modal ----------
async function leadsModal() {
  const leads = await api("/forecasting/api/brand-leads");
  const rows = leads.map(l => `
    <tr>
      <td class="lt-brand">${l.brand}</td>
      <td><input type="number" class="lt-input" data-brand="${encodeURIComponent(l.brand)}"
                 value="${l.lead_days || ""}" min="0" step="1" placeholder="0"></td>
      <td class="lt-mo muted"></td>
    </tr>`).join("");
  openModal(`
    <h3>Supplier lead times</h3>
    <p class="hint">Lead time per brand, in days. This drives how much demand each SKU must have covered by stock on hand + on order — months on a monthly cycle, weeks on a weekly one. Brands left blank use the cycle's default buy-cover window.</p>
    <div class="lt-wrap"><table class="lt-table">
      <thead><tr><th>Brand</th><th>Lead (days)</th><th>≈ months / weeks</th></tr></thead>
      <tbody>${rows}</tbody></table></div>
    <div class="field-error" id="lt_err"></div>
    <div class="modal-actions">
      <button class="btn btn-primary" id="lt_save">Save</button>
      <button class="btn" id="lt_close">Cancel</button>
    </div>`, true);
  const paint = inp => {
    const mo = inp.parentElement.nextElementSibling;
    const d = parseFloat(inp.value);
    mo.textContent = d ? `${(d / 30.44).toFixed(1)} mo · ${(d / 7).toFixed(1)} wk` : "—";
  };
  document.querySelectorAll(".lt-input").forEach(inp => { paint(inp); inp.oninput = () => paint(inp); });
  $("#lt_close").onclick = closeModal;
  $("#lt_save").onclick = async () => {
    const payload = [...document.querySelectorAll(".lt-input")].map(inp => ({
      brand: decodeURIComponent(inp.dataset.brand),
      lead_days: parseFloat(inp.value) || 0,
    }));
    try {
      await jput("/forecasting/api/brand-leads", { leads: payload });
      closeModal(); toast("Lead times saved");
      if (S.cycle) await loadCycle(S.cycle.id);   // recompute requirements
    } catch (e) { $("#lt_err").textContent = e.message; }
  };
}

// ---------- export menu ----------
function exportMenu() {
  if (!S.cycle) return;
  document.querySelector(".menu")?.remove();
  const b = $("#exportBtn").getBoundingClientRect();
  const m = el("div", "menu"); m.style.top = b.bottom + 4 + "px"; m.style.right = (innerWidth - b.right) + "px";
  const f = el("button", null, "Forecast (full grid) CSV");
  f.onclick = () => { location = `/forecasting/api/cycles/${S.cycle.id}/export/forecast.csv`; m.remove(); };
  const o = el("button", null, "Order summary CSV");
  o.onclick = () => { location = `/forecasting/api/cycles/${S.cycle.id}/export/orders.csv`; m.remove(); };
  const rp = el("button", null, "Weekly replenishment CSV");
  rp.onclick = () => {
    location = `/forecasting/api/cycles/${S.cycle.id}/export/replenishment.csv?${projectionQuery()}`;
    m.remove();
  };
  m.append(f, o, rp); document.body.append(m);
  setTimeout(() => document.addEventListener("click", function h(e) {
    if (!m.contains(e.target)) { m.remove(); document.removeEventListener("click", h); }
  }), 0);
}

// ---------- modal plumbing ----------
function openModal(html, wide) {
  closeModal();
  const overlay = el("div", "modal");
  const card = el("div", "modal-card" + (wide ? " modal-wide" : ""));
  card.innerHTML = html; overlay.append(card);
  overlay.onclick = e => { if (e.target === overlay) closeModal(); };
  $("#modalRoot").append(overlay);
}
function closeModal() { $("#modalRoot").innerHTML = ""; }
document.addEventListener("keydown", e => { if (e.key === "Escape") closeModal(); });
