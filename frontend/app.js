/* 週期排班推薦：前端
 * 畫面：#/ 路線列表、#/new 新增路線、#/route/{id}/{data|forecast|interval|overview|schedule}
 * 圖表：ECharts（從 CDN 載入，電腦需連網）
 */
"use strict";

const DAY_TYPES = { weekday: "平日", saturday: "週六", sunday: "週日" };
const TABS = [
  { key: "data", no: "2.0", label: "資料" },
  { key: "forecast", no: "3.0", label: "預測曲線" },
  { key: "interval", no: "4.0", label: "排班區間" },
  { key: "overview", no: "3.0＋4.0", label: "排班對照" },
  { key: "schedule", no: "5.0", label: "週期班表" },
];
const PWD_KEY = "bus_schedule_admin_pwd";
const app = document.getElementById("app");
const ui = {};            // 每條路線的畫面狀態：選的站、日期類型、方案
const routeCache = {};    // 快取路線基本資料，切換分頁免重抓
let charts = [];          // 目前畫面上的圖表，換頁時釋放
let liveTimer = null;     // 即時車輛監看定時器，離開分頁時清除
let authState = { protected: false, unlocked: true };
let authChecked = false;
let navSeq = 0;           // 每次換頁遞增序號，防止慢速舊請求覆蓋新畫面
let navAbort = null;      // 換頁時自動取消上一頁尚未完成的 GET 請求

// ---------- 小工具 ----------

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (n, d = 0) => (n == null ? "—" : Number(n).toLocaleString("zh-TW", { maximumFractionDigits: d, minimumFractionDigits: d }));
const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

function h(html) {
  const t = document.createElement("template");
  t.innerHTML = html.trim();
  return t.content;
}

const MSG_MAP = [
  [/^Field required$/, "必填"],
  [/^String should have at least 1 character/, "不能空白"],
  [/^Input should be greater than 0$/, "必須大於 0"],
  [/^Input should be greater than or equal to (\S+)$/, "必須大於或等於 $1"],
  [/^Input should be less than or equal to (\S+)$/, "必須小於或等於 $1"],
  [/^String should match pattern/, "只能用英文字母、數字、- 或 _"],
  [/^List should have at least 2 items.*$/, "至少要有 2 站"],
  [/^Input should be a valid integer.*/, "必須是整數"],
  [/^Input should be a valid number.*/, "必須是數字"],
  [/^Value error, /, ""],
];
const FIELD_NAMES = {
  route_id: "路線代碼", route_name: "路線名稱", direction: "方向", stops: "站點",
  stop_id: "站點代碼", stop_name: "站名", seat_capacity: "每車可載人數", fleet_size: "可用車輛數",
  one_way_minutes: "單程時間", layover_minutes: "端點休息時間", target_load_factor: "目標滿載率",
  max_headway_minutes: "最長班距",
};

function errorText(data, status) {
  if (data && data.detail) {
    if (!Array.isArray(data.detail)) return data.detail;
    return data.detail.map((d) => {
      let msg = d.msg || "";
      for (const [re, rep] of MSG_MAP) msg = msg.replace(re, rep);
      const loc = (d.loc || []).filter((x) => x !== "body" && x !== "params")
        .map((x) => (typeof x === "number" ? `第 ${x + 1} 項` : FIELD_NAMES[x] || x)).join(" ");
      return loc ? `${loc}：${msg}` : msg;
    }).join("\n");
  }
  return `伺服器回應錯誤（${status}）`;
}

function getSavedPwd() {
  try { return localStorage.getItem(PWD_KEY) || ""; } catch { return ""; }
}
function setSavedPwd(v) {
  try {
    if (v) localStorage.setItem(PWD_KEY, v);
    else localStorage.removeItem(PWD_KEY);
  } catch { /* ignore */ }
}

async function api(path, opts = {}) {
  const method = (opts.method || "GET").toUpperCase();
  const headers = { ...(opts.headers || {}) };
  const pwd = getSavedPwd();
  if (pwd && !headers["X-Admin-Password"]) headers["X-Admin-Password"] = pwd;
  const signal = opts.signal !== undefined ? opts.signal : (method === "GET" && navAbort ? navAbort.signal : undefined);
  let res;
  try {
    res = await fetch(path, { ...opts, method, headers, signal });
  } catch (err) {
    if (err && err.name === "AbortError") {
      const ab = new Error("aborted");
      ab.aborted = true;
      throw ab;
    }
    throw new Error("連不上伺服器，請確認網路或伺服器狀態");
  }
  const type = res.headers.get("content-type") || "";
  const data = type.includes("json") ? await res.json() : await res.text();
  if (res.status === 401 && path !== "/api/auth/verify") {
    authState.unlocked = false;
    updateAuthButton();
  }
  if (!res.ok) throw new Error(errorText(data, res.status));
  return data;
}
const postJSON = (path, body) => api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

let toastTimer;
function toast(text, bad = false) {
  const el = document.getElementById("toast");
  el.textContent = text;
  el.className = "toast" + (bad ? " bad" : "");
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, bad ? 6000 : 3000);
}

// ---------- 管理員解鎖對話框 ----------

function updateAuthButton() {
  const btn = document.getElementById("nav-auth");
  if (!authState.protected) {
    btn.hidden = true;
    return;
  }
  btn.hidden = true;  // 先隱藏：需要管理權限時會自動跳出解鎖視窗
  btn.innerHTML = authState.unlocked
    ? `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 7.5-1.5"/></svg><span class="lbl">管理已解鎖</span>`
    : `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg><span class="lbl">管理解鎖</span>`;
  btn.title = authState.unlocked ? "管理已解鎖" : "管理解鎖";
  btn.setAttribute("aria-label", btn.title);
}

async function refreshAuth(force = false) {
  if (authChecked && !force) return;
  try {
    authState = await api("/api/auth/status", { signal: null });
    authChecked = true;
  } catch {
    authState = { protected: false, unlocked: true };
  }
  updateAuthButton();
}

async function getRouteCached(routeId, force = false) {
  if (!force && routeCache[routeId]) return routeCache[routeId];
  const r = await api(`/api/routes/${encodeURIComponent(routeId)}`);
  routeCache[routeId] = r;
  return r;
}

let unlockResolver = null;
function promptUnlock() {
  const dlg = document.getElementById("auth-dialog");
  const pwdEl = document.getElementById("auth-pwd");
  const errEl = document.getElementById("auth-err");
  errEl.replaceChildren();
  pwdEl.value = "";
  if (!dlg.open) dlg.showModal();
  setTimeout(() => pwdEl.focus(), 30);
  return new Promise((resolve) => { unlockResolver = resolve; });
}

async function ensureAdmin() {
  if (!authState.protected || authState.unlocked) return true;
  return await promptUnlock();
}

(function setupAuthUI() {
  const dlg = document.getElementById("auth-dialog");
  const form = document.getElementById("auth-form");
  const pwdEl = document.getElementById("auth-pwd");
  const errEl = document.getElementById("auth-err");
  const submitBtn = document.getElementById("auth-submit");

  const closeWith = (ok) => {
    if (dlg.open) dlg.close();
    if (unlockResolver) {
      const fn = unlockResolver;
      unlockResolver = null;
      fn(ok);
    }
  };

  document.getElementById("auth-cancel").addEventListener("click", () => closeWith(false));
  dlg.addEventListener("cancel", () => closeWith(false));

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const val = pwdEl.value.trim();
    if (!val) {
      errEl.replaceChildren(h(`<div class="msg bad">請輸入管理密碼</div>`));
      return;
    }
    submitBtn.disabled = true;
    try {
      await postJSON("/api/auth/verify", { password: val });
      setSavedPwd(val);
      authState.unlocked = true;
      updateAuthButton();
      toast("已解鎖管理功能");
      closeWith(true);
    } catch (err) {
      errEl.replaceChildren(h(`<div class="msg bad">${esc(err.message)}</div>`));
    } finally {
      submitBtn.disabled = false;
    }
  });

  document.getElementById("nav-auth").addEventListener("click", async () => {
    if (authState.unlocked) {
      setSavedPwd("");
      authState.unlocked = false;
      updateAuthButton();
      toast("已切換為唯讀瀏覽模式");
    } else {
      await promptUnlock();
    }
  });

  document.getElementById("nav-new").addEventListener("click", async (e) => {
    if (authState.protected && !authState.unlocked) {
      e.preventDefault();
      if (await ensureAdmin()) location.hash = "#/new";
    }
  });
})();

function disposeCharts() {
  charts.forEach((c) => c.dispose());
  charts = [];
}
function clearLiveTimer() {
  if (liveTimer) {
    clearInterval(liveTimer);
    liveTimer = null;
  }
}
window.addEventListener("resize", () => charts.forEach((c) => c.resize()));

// 手機上把長說明文字收進「說明」，點開才顯示
function foldNotes(root = document) {
  if (!window.matchMedia("(max-width: 600px)").matches) return;
  root.querySelectorAll(".note:not(.note-folded)").forEach((el) => {
    if (!el.textContent.trim()) return;
    el.classList.add("note-folded");
    const d = document.createElement("details");
    d.className = "note-fold";
    d.innerHTML = "<summary>說明</summary>";
    el.replaceWith(d);
    d.appendChild(el);
  });
}
new MutationObserver(() => foldNotes()).observe(document.getElementById("app"), { childList: true, subtree: true, characterData: true });

function makeChart(el) {
  if (!window.echarts) {
    el.replaceChildren(h(`<div class="msg warn">圖表套件沒有載入。這台電腦需要連上網路才能顯示圖表，請確認網路後重新整理。</div>`));
    el.style.height = "auto";
    return null;
  }
  const c = echarts.init(el);
  charts.push(c);
  return c;
}

const isNarrow = () => window.matchMedia("(max-width: 600px)").matches;
function chartBase() {
  const n = isNarrow();
  return {
    textStyle: { fontFamily: css("--f-body"), color: css("--ink"), fontSize: n ? 11 : 12 },
    grid: { left: n ? 44 : 56, right: n ? 12 : 24, top: 56, bottom: 64 },
    legend: n
      ? { top: 0, type: "scroll", itemWidth: 16, itemHeight: 8, itemGap: 12, pageIconSize: 10, textStyle: { color: css("--muted"), fontSize: 11 }, pageTextStyle: { color: css("--muted") } }
      : { top: 0, textStyle: { color: css("--muted") } },
    tooltip: { trigger: "axis", backgroundColor: css("--panel"), borderColor: css("--line"), textStyle: { color: css("--ink") } },
  };
}
function axisStyle(extra = {}) {
  return {
    axisLine: { lineStyle: { color: css("--line") } },
    axisLabel: { color: css("--muted") },
    splitLine: { lineStyle: { color: css("--line"), opacity: 0.6 } },
    nameTextStyle: { color: css("--muted") },
    ...extra,
  };
}

function segHTML(name, options, current) {
  return `<div class="seg" role="group" data-seg="${name}">` +
    Object.entries(options).map(([k, v]) => `<button type="button" data-value="${k}" aria-pressed="${k === current}">${esc(v)}</button>`).join("") +
    `</div>`;
}
function onSeg(root, name, fn) {
  root.querySelector(`[data-seg="${name}"]`).addEventListener("click", (e) => {
    const b = e.target.closest("button[data-value]");
    if (b) fn(b.dataset.value);
  });
}

// ---------- 路由 ----------

async function render() {
  const seq = ++navSeq;
  if (navAbort) navAbort.abort();
  navAbort = new AbortController();
  disposeCharts();
  clearLiveTimer();
  const parts = location.hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  document.getElementById("nav-routes").classList.toggle("active", parts.length === 0);

  // 同路線切換分頁且已有快取時，保留標題列只將內容區顯示載入中，畫面不閃爍
  const existingBody = parts[0] === "route" && parts[1] && routeCache[decodeURIComponent(parts[1])]
    ? document.getElementById("tab-body")
    : null;
  if (!existingBody) app.replaceChildren(h(`<p class="muted">載入中…</p>`));

  try {
    const authP = refreshAuth();
    if (parts[0] === "new") {
      await authP;
      if (seq !== navSeq) return;
      await renderNew(seq);
    } else if (parts[0] === "route" && parts[1]) {
      await renderRoute(decodeURIComponent(parts[1]), parts[2] || "data", seq);
    } else {
      await renderList(seq);
    }
  } catch (err) {
    if (err?.aborted || seq !== navSeq) return;
    app.replaceChildren(h(`<div class="card"><h2>無法顯示這個畫面</h2><div class="msg bad" style="white-space:pre-line">${esc(err.message)}</div><a class="btn" href="#/">回路線列表</a></div>`));
  }
  if (seq === navSeq && !existingBody) window.scrollTo(0, 0);
}
window.addEventListener("hashchange", render);

// ---------- 路線列表 ----------

const STATE_VIEW = {
  running: ["ok", "蒐集中"],
  starting: ["warn", "啟動中"],
  sleeping: ["muted", "收班休眠中（00:40～05:00）"],
  idle: ["muted", "待命（尚無啟用蒐集的路線）"],
  disabled: ["muted", "已停用背景蒐集"],
  stopped: ["muted", "未啟動"],
};

async function renderList(seq) {
  const [routes, col] = await Promise.all([api("/api/routes"), api("/api/collector/status")]);
  if (seq !== navSeq) return;
  const [stCls, stText] = STATE_VIEW[col.state] || ["muted", col.state];

  const collectorBar = `
    <div class="collector-bar">
      <div class="row" style="align-items:center;gap:10px">
        <span class="pill ${stCls}">自動蒐集：${esc(stText)}</span>
        <span class="muted">資料庫：<b class="mono">${col.db_mode === "turso" ? "Turso 雲端" : "本機 SQLite"}</b></span>
        <span class="muted">監聽路線：<b class="mono">${col.enabled_routes}</b> 條</span>
        <span class="muted">線上追蹤：<b class="mono">${col.active_buses}</b> 輛</span>
        <span class="muted">今日完跑入庫：<b class="mono">${col.saved_trips_today}</b> 班</span>
        ${col.last_poll_at ? `<span class="hint">最後更新 ${esc(col.last_poll_at.slice(11, 19))}</span>` : ""}
      </div>
      ${col.enabled_routes ? `<button type="button" class="btn btn-sm" id="poll-now-btn">立即抓取</button>` : ""}
    </div>
    ${col.last_error ? `<div class="msg warn">最近一次抓取提醒：${esc(col.last_error)}</div>` : ""}
  `;

  const cards = routes.map((r) => {
    let badge = "";
    if (r.collector_enabled === true) {
      badge = `<span class="pill ok">自動蒐集中${r.live_bus_count ? ` · 線上 ${r.live_bus_count} 輛` : ""}</span>`;
    } else if (r.collector_enabled === false) {
      badge = `<span class="pill muted">已暫停蒐集</span>`;
    }
    return `
    <a class="card route-card" href="#/route/${encodeURIComponent(r.route_id)}/${r.record_count ? "forecast" : "data"}">
      <div class="spread"><h2>${esc(r.route_name)}</h2><span class="id">${esc(r.route_id)}</span></div>
      <div class="spread"><p class="muted">${esc(r.direction)}｜${r.stop_count} 站</p>${badge}</div>
      <div class="facts">
        <div class="fact"><b>${fmt(r.record_count)}</b><span>上下車紀錄</span></div>
        <div class="fact"><b>${r.first_date ? Math.round((new Date(r.last_date) - new Date(r.first_date)) / 864e5) + 1 : 0}</b><span>資料天數</span></div>
        <div class="fact"><b>${r.plan_count}</b><span>排班方案</span></div>
      </div>
      <p class="hint">${r.first_date ? `資料期間 ${r.first_date} ～ ${r.last_date}` : (r.collector_enabled ? "等待公車完跑入庫中（點進可看即時車輛）" : "還沒有上下車資料")}</p>
    </a>`;
  }).join("");

  app.replaceChildren(h(`
    <div class="spread">
      <div><h1>路線列表</h1></div>
      <div class="row">
        <button class="btn" id="demo-btn" type="button">載入範例資料</button>
        <a class="btn btn-primary" href="#/new" id="list-new-btn">新增路線</a>
      </div>
    </div>
    ${collectorBar}
    ${routes.length ? `<div class="route-list">${cards}</div>` : `
      <div class="card empty">
        <h2>還沒有任何路線</h2>
        <p class="muted">可以從「新增路線」直接匯入真實臺北市公車開啟自動蒐集，或先載入 8 週範例資料看看完整預測與排班效果。</p>
        <div class="row"><a class="btn btn-primary" href="#/new" id="empty-new-btn">新增臺北公車路線</a><button class="btn" id="demo-btn2" type="button">載入範例資料</button></div>
      </div>`}
    <p class="hint note">「載入範例資料」會建立 R001、R002 兩條 8 週示範路線；不會影響你另外新增的真實公車路線。</p>
  `));

  for (const id of ["demo-btn", "demo-btn2"]) {
    const b = document.getElementById(id);
    if (b) b.addEventListener("click", () => loadDemo(b));
  }
  for (const id of ["list-new-btn", "empty-new-btn"]) {
    const a = document.getElementById(id);
    if (a) a.addEventListener("click", async (e) => {
      if (authState.protected && !authState.unlocked) {
        e.preventDefault();
        if (await ensureAdmin()) location.hash = "#/new";
      }
    });
  }
  const pollBtn = document.getElementById("poll-now-btn");
  if (pollBtn) {
    pollBtn.addEventListener("click", async () => {
      if (!(await ensureAdmin())) return;
      pollBtn.disabled = true;
      pollBtn.textContent = "抓取中…";
      try {
        const res = await api("/api/collector/poll", { method: "POST" });
        toast(`已更新即時公車狀態${res.saved_trips ? `（新入庫 ${res.saved_trips} 班）` : ""}`);
        render();
      } catch (err) {
        toast(err.message, true);
        pollBtn.disabled = false;
        pollBtn.textContent = "立即抓取";
      }
    });
  }
}

async function loadDemo(btn) {
  if (!(await ensureAdmin())) return;
  btn.disabled = true;
  btn.textContent = "載入中…";
  try {
    const res = await api("/api/demo/load", { method: "POST" });
    for (const r of res) delete routeCache[r.route_id];
    toast(`已載入 ${res.map((r) => r.route_id).join("、")} 的範例資料`);
    render();
  } catch (err) {
    toast(err.message, true);
    btn.disabled = false;
    btn.textContent = "載入範例資料";
  }
}

// ---------- 新增路線 ----------

const DEFAULT_PARAMS = { seat_capacity: 60, fleet_size: 10, one_way_minutes: 40, layover_minutes: 10, target_load_factor: 0.8, max_headway_minutes: 30 };
const PARAM_FORM = [
  ["seat_capacity", "每車可載人數", "人", 1, 1],
  ["fleet_size", "可用車輛數", "輛", 1, 1],
  ["one_way_minutes", "單程行駛時間", "分鐘", 1, 1],
  ["layover_minutes", "端點休息時間", "分鐘", 0, 1],
  ["target_load_factor", "目標滿載率", "0～1，例如 0.8", 0.1, 0.05],
  ["max_headway_minutes", "最長班距", "分鐘，離峰最久多久要有一班", 5, 1],
];

async function renderNew() {
  if (!(await ensureAdmin())) {
    location.hash = "#/";
    return;
  }
  let pendingCollector = null;

  app.replaceChildren(h(`
    <div><h1>新增路線</h1></div>

    <div class="card">
      <div class="spread">
        <div>
          <h2>從臺北市公車匯入（自動蒐集車上人數 RemainingNum）</h2>
          <p class="muted">搜尋真實公車路線，一鍵帶入全部站牌與預估營運參數，建立後自動每 20 秒追蹤線上車輛。</p>
        </div>
        <button type="button" class="btn btn-sm" id="tp-hot">瀏覽目前線上熱門路線</button>
      </div>
      <div class="row">
        <input id="tp-q" style="flex:1;min-width:220px" placeholder="輸入路線名稱或起訖站，例如：羅斯福路幹線、棕6、307">
        <button type="button" class="btn btn-primary" id="tp-search">搜尋路線</button>
      </div>
      <div id="tp-results"></div>
    </div>

    <form class="card" id="route-form" novalidate>
      <div class="spread">
        <h2>① 基本資料</h2>
        <label class="btn btn-sm">從 route.json 匯入<input type="file" id="json-file" accept=".json,application/json" hidden></label>
      </div>
      <div id="collector-banner" hidden></div>
      <div class="grid-form">
        <label class="field">路線代碼<input id="f-route_id" required placeholder="例如 R003" pattern="[A-Za-z0-9_-]+"></label>
        <label class="field">路線名稱<input id="f-route_name" required placeholder="例如 試辦 C 線"></label>
        <label class="field">方向<select id="f-direction"><option>去程</option><option>返程</option></select></label>
      </div>
      <h2>② 站點（依行駛順序）</h2>
      <div class="stops-editor" id="stops"></div>
      <div class="row"><button type="button" class="btn btn-sm" id="add-stop">加一站</button>
        <span class="hint">站點代碼要和資料蒐集系統輸出的 stop_id 一致（從臺北公車匯入時會自動填好）。</span></div>
      <h2>③ 營運參數</h2>
      <div class="grid-form">
        ${PARAM_FORM.map(([k, label, hint, min, step]) => `
          <label class="field">${label}<input id="f-${k}" type="number" min="${min}" step="${step}" value="${DEFAULT_PARAMS[k]}" required><span class="hint">${hint}</span></label>`).join("")}
      </div>
      <div id="form-msg"></div>
      <div class="row"><button class="btn btn-primary" type="submit">建立路線</button><a class="btn" href="#/">取消</a></div>
    </form>
  `));

  const stopsEl = document.getElementById("stops");
  const bannerEl = document.getElementById("collector-banner");

  const addStop = (id = "", name = "") => {
    const item = h(`<div class="stop-item"><span class="seq"></span>
      <input aria-label="站點代碼" placeholder="S01" value="${esc(id)}">
      <input aria-label="站名" placeholder="站名" value="${esc(name)}">
      <button type="button" class="btn btn-sm btn-danger" aria-label="刪除這一站">刪除</button></div>`);
    item.querySelector("button").addEventListener("click", (e) => { e.target.closest(".stop-item").remove(); renumber(); });
    stopsEl.append(item);
    renumber();
  };
  const renumber = () => [...stopsEl.children].forEach((el, i) => {
    el.querySelector(".seq").textContent = i + 1;
    const idInput = el.querySelectorAll("input")[0];
    idInput.placeholder = `S${String(i + 1).padStart(2, "0")}`;
  });
  addStop(); addStop(); addStop();
  document.getElementById("add-stop").addEventListener("click", () => addStop());

  const applyTemplate = (tpl) => {
    document.getElementById("f-route_id").value = tpl.route_id ?? "";
    document.getElementById("f-route_name").value = tpl.route_name ?? "";
    document.getElementById("f-direction").value = tpl.direction || "去程";
    stopsEl.replaceChildren();
    (tpl.stops || []).sort((a, b) => a.seq - b.seq).forEach((s) => addStop(s.stop_id, s.stop_name));
    for (const [k] of PARAM_FORM) {
      if (tpl.params && tpl.params[k] != null) document.getElementById(`f-${k}`).value = tpl.params[k];
    }
    if (tpl.collector) {
      pendingCollector = tpl.collector;
      bannerEl.hidden = false;
      bannerEl.replaceChildren(h(`
        <div class="msg ok spread">
          <label class="row" style="align-items:center;gap:8px;cursor:pointer">
            <input type="checkbox" id="f-enable-collector" checked>
            <span><b>建立後開啟背景自動蒐集</b>（綁定臺北市公車「${esc(tpl.collector.tp_route_name)}」${tpl.collector.go_back === "0" ? "去程" : "返程"}，每 20 秒自動抓取車上人數）</span>
          </label>
          <span class="hint">${tpl.meta ? `目前線上 ${tpl.meta.live_buses_now} 輛車有訊號` : ""}</span>
        </div>
      `));
    } else {
      pendingCollector = null;
      bannerEl.hidden = true;
      bannerEl.replaceChildren();
    }
  };

  // 臺北市公車路線搜尋
  const tpResEl = document.getElementById("tp-results");
  const tpInput = document.getElementById("tp-q");
  const doSearch = async (q) => {
    tpResEl.replaceChildren(h(`<p class="muted">正在讀取臺北市公車路線與即時車輛訊號…</p>`));
    try {
      const items = await api(`/api/taipei/routes?q=${encodeURIComponent(q)}&limit=25`);
      if (!items.length) {
        tpResEl.replaceChildren(h(`<div class="msg warn">找不到符合「${esc(q)}」的臺北市公車路線。</div>`));
        return;
      }
      const listHTML = items.map((it) => `
        <div class="tp-item">
          <div style="display:flex;flex-direction:column;gap:2px">
            <div class="row" style="align-items:center;gap:8px">
              <b>${esc(it.route_name)}</b>
              <span class="muted">${esc(it.departure_zh)} ↔ ${esc(it.destination_zh)}</span>
              ${it.live_buses_total
                ? `<span class="pill ok">線上 ${it.live_buses_total} 輛有人數訊號</span>`
                : `<span class="pill muted">目前線上無人數訊號</span>`}
            </div>
            <span class="hint">${esc(it.providers.join("、"))}｜代碼 ${esc(it.tp_route_id)}</span>
          </div>
          <div class="row">
            ${it.stops_go >= 2 ? `<button type="button" class="btn btn-sm" data-tp="${esc(it.tp_route_id)}" data-gb="0">帶入去程（${it.stops_go} 站）</button>` : ""}
            ${it.stops_back >= 2 ? `<button type="button" class="btn btn-sm" data-tp="${esc(it.tp_route_id)}" data-gb="1">帶入返程（${it.stops_back} 站）</button>` : ""}
          </div>
        </div>`).join("");
      tpResEl.replaceChildren(h(`<div class="tp-list">${listHTML}</div>`));
    } catch (err) {
      tpResEl.replaceChildren(h(`<div class="msg bad">${esc(err.message)}</div>`));
    }
  };

  document.getElementById("tp-search").addEventListener("click", () => doSearch(tpInput.value));
  document.getElementById("tp-hot").addEventListener("click", () => { tpInput.value = ""; doSearch(""); });
  tpInput.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); doSearch(tpInput.value); } });

  tpResEl.addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-tp]");
    if (!btn) return;
    btn.disabled = true;
    try {
      const tpl = await api(`/api/taipei/routes/${encodeURIComponent(btn.dataset.tp)}?go_back=${btn.dataset.gb}`);
      applyTemplate(tpl);
      toast(`已帶入「${tpl.route_name}（${tpl.direction}）」共 ${tpl.stops.length} 站，確認參數後按底部「建立路線」`);
      document.getElementById("route-form").scrollIntoView({ behavior: "smooth" });
    } catch (err) {
      toast(err.message, true);
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById("json-file").addEventListener("change", async (e) => {
    const file = e.target.files[0];
    if (!file) return;
    try {
      const r = JSON.parse(await file.text());
      applyTemplate(r);
      toast(`已讀入 ${file.name}，確認後按「建立路線」`);
    } catch {
      toast("這個檔案不是正確的 route.json", true);
    }
    e.target.value = "";
  });

  document.getElementById("route-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!(await ensureAdmin())) return;
    const msg = document.getElementById("form-msg");
    const stops = [...stopsEl.children].map((el, i) => {
      const [idEl, nameEl] = el.querySelectorAll("input");
      return { seq: i + 1, stop_id: idEl.value.trim() || idEl.placeholder, stop_name: nameEl.value.trim() };
    }).filter((s) => s.stop_name);
    const params = Object.fromEntries(PARAM_FORM.map(([k]) => [k, Number(document.getElementById(`f-${k}`).value)]));
    const body = {
      schema_version: "1.0",
      route_id: document.getElementById("f-route_id").value.trim(),
      route_name: document.getElementById("f-route_name").value.trim(),
      direction: document.getElementById("f-direction").value,
      stops, params,
    };
    if (pendingCollector) {
      const chk = document.getElementById("f-enable-collector");
      body.collector = { ...pendingCollector, enabled: chk ? chk.checked : true };
    }
    try {
      await postJSON("/api/routes", body);
      delete routeCache[body.route_id];
      toast(`已建立路線 ${body.route_id}`);
      location.hash = `#/route/${encodeURIComponent(body.route_id)}/data`;
    } catch (err) {
      msg.replaceChildren(h(`<div class="msg bad" style="white-space:pre-line">${esc(err.message)}</div>`));
    }
  });
}

// ---------- 路線詳細 ----------

let activeParamsRouteId = null;

(function setupParamsDialog() {
  const dlg = document.getElementById("params-dialog");
  const form = document.getElementById("params-form");
  const fieldsEl = document.getElementById("params-fields");
  const errEl = document.getElementById("params-err");
  const submitBtn = document.getElementById("params-submit");

  fieldsEl.replaceChildren(h(PARAM_FORM.map(([k, label, hint, min, step]) => `
    <label class="field">${label}
      <input id="ep-${k}" type="number" min="${min}" step="${step}" required>
      <span class="hint">${hint}</span>
    </label>`).join("")));

  document.getElementById("params-cancel").addEventListener("click", () => dlg.close());

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!activeParamsRouteId) return;
    if (!(await ensureAdmin())) return;
    const body = Object.fromEntries(PARAM_FORM.map(([k]) => [k, Number(document.getElementById(`ep-${k}`).value)]));
    submitBtn.disabled = true;
    try {
      const updated = await api(`/api/routes/${encodeURIComponent(activeParamsRouteId)}/params`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      routeCache[activeParamsRouteId] = updated;
      dlg.close();
      toast("已更新營運參數");
      render();
    } catch (err) {
      errEl.replaceChildren(h(`<div class="msg bad" style="white-space:pre-line">${esc(err.message)}</div>`));
    } finally {
      submitBtn.disabled = false;
    }
  });
})();

function openParamsDialog(route) {
  activeParamsRouteId = route.route_id;
  document.getElementById("params-err").replaceChildren();
  for (const [k] of PARAM_FORM) {
    document.getElementById(`ep-${k}`).value = route.params[k];
  }
  const dlg = document.getElementById("params-dialog");
  if (!dlg.open) dlg.showModal();
}

async function renderRoute(routeId, tab, seq) {
  if (!TABS.some((t) => t.key === tab)) tab = "data";
  const rid = encodeURIComponent(routeId);
  const prevSt = ui[routeId];

  // 首次點入路線時，將「路線基本資料」與「該分頁首屏資料」並行發出，省下一整輪網路等待
  let prefetched = null;
  if (!routeCache[routeId]) {
    if (tab === "data") {
      prefetched = Promise.all([api(`/api/routes/${rid}/records/summary`), api(`/api/routes/${rid}/live`)]);
    } else if (tab === "forecast") {
      prefetched = api(`/api/routes/${rid}/forecast?stop_seq=${prevSt?.stop || 1}&day_type=${prevSt?.dayType || "weekday"}`);
    } else if (tab === "interval") {
      const rf = prevSt?.refDate ? `&ref_date=${encodeURIComponent(prevSt.refDate)}` : "";
      prefetched = api(`/api/routes/${rid}/interval?day_type=${prevSt?.dayType || "weekday"}${rf}`);
    } else if (tab === "overview") {
      prefetched = api(`/api/routes/${rid}/overview?day_type=${prevSt?.dayType || "weekday"}`);
    } else if (tab === "schedule") {
      prefetched = api(`/api/routes/${rid}/plans`);
    }
  }

  const route = await getRouteCached(routeId);
  if (seq !== navSeq) return;

  const st = (ui[routeId] ||= {
    stop: 1,
    dayType: "weekday",
    refDate: "",
    showOnboard: Boolean(route.collector),
    onboardTouched: false,
    planId: null,
    ttDay: "weekday",
  });
  const p = route.params;
  app.replaceChildren(h(`
    <div class="route-head">
      <div style="display:flex;flex-direction:column;gap:6px;min-width:0">
        <p class="eyebrow"><span class="mono">${esc(route.route_id)}</span> · ${esc(route.direction)}</p>
        <h1>${esc(route.route_name)}</h1>
        <details class="stops-fold"${route.stops.length <= 12 && !isNarrow() ? " open" : ""}>
          <summary>${esc(route.stops[0]?.stop_name || "")} → ${esc(route.stops[route.stops.length - 1]?.stop_name || "")}<span class="hint">　共 ${route.stops.length} 站</span></summary>
          <div class="stopline">${route.stops.map((s) => `<span>${esc(s.stop_name)}</span>`).join("")}</div>
        </details>
      </div>
      <div class="row route-actions">
        <button class="btn btn-sm" id="edit-params" type="button">編輯參數</button>
        <button class="btn btn-sm btn-danger" id="del-route" type="button">刪除路線</button>
      </div>
    </div>
    <dl class="specs">
      <div><dt>每車載客</dt><dd>${p.seat_capacity}<small>人</small></dd></div>
      <div><dt>可用車輛</dt><dd>${p.fleet_size}<small>輛</small></dd></div>
      <div><dt>單程</dt><dd>${p.one_way_minutes}<small>分</small></dd></div>
      <div><dt>端點休息</dt><dd>${p.layover_minutes}<small>分</small></dd></div>
      <div><dt>目標滿載率</dt><dd>${Math.round(p.target_load_factor * 100)}<small>%</small></dd></div>
      <div><dt>最長班距</dt><dd>${p.max_headway_minutes}<small>分</small></dd></div>
    </dl>
    <nav class="tabs" role="tablist">
      ${TABS.map((t) => `<a class="tab" role="tab" href="#/route/${encodeURIComponent(routeId)}/${t.key}" aria-selected="${t.key === tab}">${t.label}</a>`).join("")}
    </nav>
    <section id="tab-body" style="display:flex;flex-direction:column;gap:16px"><p class="muted">載入中…</p></section>
  `));

  document.getElementById("edit-params").addEventListener("click", async () => {
    if (!(await ensureAdmin())) return;
    openParamsDialog(route);
  });

  const del = document.getElementById("del-route");
  del.addEventListener("click", async () => {
    if (!(await ensureAdmin())) return;
    if (!del.dataset.armed) {
      del.dataset.armed = "1";
      del.textContent = "確定刪除？資料與方案都會一起刪除";
      setTimeout(() => { if (del.isConnected) { delete del.dataset.armed; del.textContent = "刪除路線"; } }, 5000);
      return;
    }
    try {
      await api(`/api/routes/${encodeURIComponent(routeId)}`, { method: "DELETE" });
      delete routeCache[routeId];
      toast(`已刪除路線 ${routeId}`);
      location.hash = "#/";
    } catch (err) { toast(err.message, true); }
  });

  const body = document.getElementById("tab-body");
  const views = { data: tabData, forecast: tabForecast, interval: tabInterval, overview: tabOverview, schedule: tabSchedule };
  await views[tab](body, route, st, seq, prefetched);
}

// ---------- 2.0 資料 ----------

const CSV_EXAMPLE = `route_id,direction,service_date,trip_id,stop_seq,stop_id,arrival_time,boarding,alighting,source
R001,去程,2026-11-03,T0712,1,S01,2026-11-03T07:12:00+08:00,18,0,auto
R001,去程,2026-11-03,T0712,2,S02,2026-11-03T07:16:30+08:00,7,2,auto`;

const LEVEL_PILL = { 0: "ok", 1: "warn", 2: "bad" };

async function tabData(body, route, _st, seq, prefetched = null) {
  const rid = encodeURIComponent(route.route_id);
  const [s, live] = await (prefetched || Promise.all([
    api(`/api/routes/${rid}/records/summary`),
    api(`/api/routes/${rid}/live`),
  ]));
  if (seq !== navSeq || !body.isConnected) return;
  const typeRows = Object.values(s.by_day_type).map((t) =>
    `<tr><td>${t.label}</td><td class="num">${t.days}</td><td class="num">${fmt(t.avg_trips, 1)}</td><td class="num">${fmt(t.avg_boarding)}</td></tr>`).join("");

  const origin = location.origin;
  body.replaceChildren(h(`
    ${live.bound ? `<div class="card" id="live-card"></div>` : ""}
    <div class="card">
      <div class="spread"><h2>目前的上下車資料</h2><span class="hint desk-only">資料儲存 D2</span></div>
      ${s.record_count ? "" : `<div class="msg warn">${live.bound
        ? "這條路線已開啟自動蒐集。公車跑完全程抵達終點後會自動寫入下方統計，先看看上方「即時線上車輛監看」確認追蹤進度。"
        : "這條路線還沒有資料。請在下方上傳 records.csv，或回路線列表載入範例資料。"}</div>`}
      <div class="grid-3">
        <div class="stat"><b>${fmt(s.valid_record_count ?? s.record_count)}</b><span>筆有效紀錄${s.missing_record_count ? `（另有 ${fmt(s.missing_record_count)} 筆缺站不納入預測）` : "（每班每站一筆）"}</span></div>
        <div class="stat"><b>${fmt(s.trip_count)}</b><span>個已收錄班次${s.partial_trip_count ? `（完整 ${fmt(s.full_trip_count)} · 區段 ${fmt(s.partial_trip_count)}）` : ""}</span></div>
        <div class="stat"><b>${s.day_count}</b><span>天｜${s.first_date ? `${s.first_date} ～ ${s.last_date}` : "—"}</span></div>
      </div>
      <div class="table-wrap"><table>
        <tr><th>日期類型</th><th class="num">天數</th><th class="num">平均每日班次</th><th class="num">${s.has_live_source ? "平均每日淨上車人次" : "平均每日上車人次"}</th></tr>${typeRows}
      </table></div>
    </div>
    <div class="grid-2">
      <div class="card">
        <h2>上傳 records.csv</h2>
        <p class="muted note">同一班車、同一站重複上傳時，以新資料為準。不合格的班次會整班退回，並列出原因。</p>
        <div class="row"><input type="file" id="csv-file" accept=".csv,text/csv"><button class="btn btn-primary" id="csv-upload" type="button" disabled>匯入</button></div>
        <div id="upload-result"></div>
      </div>
      <div class="card">
        <h2>給資料蒐集系統的 API</h2>
        <p class="muted note">外部蒐集系統也可把資料送到下面的網址（JSON 陣列，欄位與 CSV 相同）。</p>
        <pre class="code">POST ${esc(origin)}/api/v1/routes/${esc(route.route_id)}/records</pre>
        <details><summary class="hint">CSV 格式範例</summary><pre class="code">${esc(CSV_EXAMPLE)}</pre></details>
        <a class="btn btn-sm" href="/docs" target="_blank" rel="noopener">開啟 API 說明頁</a>
      </div>
    </div>
  `));

  if (live.bound) {
    const liveCard = document.getElementById("live-card");
    const renderLiveBox = (lv) => {
      const busRows = lv.live_buses.map((b) => `
        <tr>
          <td class="mono"><b>${esc(b.bus_id)}</b></td>
          <td class="mono">${esc(b.trip_id)}</td>
          <td>第 <span class="mono">${b.last_seq}/${b.total_stops}</span> 站 · ${esc(b.last_stop_name)} <span class="hint">（${b.car_on_stop}）</span></td>
          <td class="num"><b>${b.onboard}</b> 人</td>
          <td><span class="pill ${LEVEL_PILL[b.level] || "ok"}">${esc(b.level_label)}</span></td>
          <td class="num">${b.observed_stops} 站</td>
          <td class="mono">${esc(b.updated_at)}</td>
        </tr>`).join("");
      liveCard.replaceChildren(h(`
        <div class="spread">
          <div class="row" style="align-items:center;gap:10px">
            <h2>臺北市公車即時車上人數監看（Live）</h2>
            <span class="pill ${lv.enabled ? "ok" : "muted"}">${lv.enabled ? "自動蒐集中（每 20 秒）" : "已暫停蒐集"}</span>
          </div>
          <div class="row">
            <button type="button" class="btn btn-sm" id="live-refresh">立即更新</button>
            <button type="button" class="btn btn-sm ${lv.enabled ? "btn-danger" : "btn-primary"}" id="live-toggle">
              ${lv.enabled ? "暫停自動蒐集" : "恢復自動蒐集"}
            </button>
          </div>
        </div>
        <p class="muted">綁定路線：<b>${esc(lv.tp_route_name)}</b>（${lv.go_back === "0" ? "去程" : "返程"}）｜線上追蹤中 <b>${lv.live_buses.length}</b> 輛｜今日完跑入庫 <b>${lv.saved_trips_today}</b> 班（累計 ${lv.saved_trips_total} 班）${lv.last_trip_at ? `｜最近入庫 ${esc(lv.last_trip_at)}` : ""}</p>
        ${lv.live_buses.length ? `
          <div class="table-wrap">
            <table>
              <tr><th>車牌</th><th>班次代碼</th><th>目前位置</th><th class="num">當下車上人數</th><th>擁擠度</th><th class="num">本趟已記錄</th><th>更新時間</th></tr>
              ${busRows}
            </table>
          </div>
          <p class="hint note">說明：每台公車觀測滿 3 站以上並抵達終點（或收班折返）即會存檔入庫；半途才開始記錄或斷訊過久的站點會自動標記為「缺站」，保留紀錄但不納入預測計算。</p>
        ` : `<div class="msg muted" style="background:var(--soft)">目前這個方向暫時沒有回傳車上人數的線上車輛（若剛建立路線，幾秒後按「立即更新」即可看到）。</div>`}
      `));

      document.getElementById("live-refresh").addEventListener("click", async (e) => {
        e.target.disabled = true;
        try {
          if (!authState.protected || authState.unlocked) {
            await api("/api/collector/poll", { method: "POST" });
          }
          const fresh = await api(`/api/routes/${rid}/live`);
          renderLiveBox(fresh);
        } catch (err) {
          toast(err.message, true);
          e.target.disabled = false;
        }
      });

      document.getElementById("live-toggle").addEventListener("click", async (e) => {
        if (!(await ensureAdmin())) return;
        e.target.disabled = true;
        try {
          const fresh = await postJSON(`/api/routes/${rid}/collector`, { enabled: !lv.enabled });
          delete routeCache[route.route_id];
          toast(fresh.enabled ? "已恢復自動蒐集" : "已暫停自動蒐集");
          if (liveCard.isConnected) renderLiveBox(fresh);
        } catch (err) {
          toast(err.message, true);
          e.target.disabled = false;
        }
      });
    };

    renderLiveBox(live);
    liveTimer = setInterval(async () => {
      if (!document.getElementById("live-card")) { clearLiveTimer(); return; }
      try {
        const fresh = await api(`/api/routes/${rid}/live`);
        if (document.getElementById("live-card")) renderLiveBox(fresh);
      } catch { /* ignore transient error */ }
    }, 20000);
  }

  const fileEl = document.getElementById("csv-file");
  const btn = document.getElementById("csv-upload");
  fileEl.addEventListener("change", () => { btn.disabled = !fileEl.files.length; });
  btn.addEventListener("click", async () => {
    if (!(await ensureAdmin())) return;
    const out = document.getElementById("upload-result");
    btn.disabled = true;
    btn.textContent = "匯入中…";
    try {
      const text = await fileEl.files[0].text();
      const r = await api(`/api/routes/${rid}/records/csv`, { method: "POST", headers: { "Content-Type": "text/csv" }, body: text });
      const errs = r.errors.map((e) => `<tr><td class="num">${e.line}</td><td>${esc(e.trip)}</td><td style="white-space:normal">${esc(e.message)}</td></tr>`).join("");
      out.replaceChildren(h(`
        <div class="msg ${r.rejected_rows ? (r.accepted_rows ? "warn" : "bad") : "ok"}">
          共 ${fmt(r.total_rows)} 筆：成功 ${fmt(r.accepted_rows)} 筆（${fmt(r.accepted_trips)} 班），退回 ${fmt(r.rejected_rows)} 筆（${fmt(r.rejected_trips)} 班）。
        </div>
        ${errs ? `<div class="table-wrap scroll-y"><table><tr><th class="num">行號</th><th>班次</th><th>原因</th></tr>${errs}</table></div>
          ${r.error_count > r.errors.length ? `<p class="hint">只列出前 ${r.errors.length} 個錯誤，共 ${r.error_count} 個。</p>` : ""}` : ""}
      `));
      if (r.accepted_rows) {
        toast("匯入完成，預測會用新資料重算");
        setTimeout(render, 1500);
      }
    } catch (err) {
      out.replaceChildren(h(`<div class="msg bad" style="white-space:pre-line">${esc(err.message)}</div>`));
    } finally {
      btn.disabled = false;
      btn.textContent = "匯入";
    }
  });
}

// ---------- 3.0 預測曲線 ----------

async function tabForecast(body, route, st, seq, prefetched = null) {
  const rid = encodeURIComponent(route.route_id);
  body.replaceChildren(h(`
    <div class="card">
      <div class="spread">
        <div class="row">
          <label class="field">站點<select id="stop-sel">${route.stops.map((s) => `<option value="${s.seq}" ${s.seq === st.stop ? "selected" : ""}>${s.seq}. ${esc(s.stop_name)}</option>`).join("")}</select></label>
          <div class="field">日期類型${segHTML("day", DAY_TYPES, st.dayType)}</div>
        </div>
        <label class="row" style="align-items:center;gap:6px"><input type="checkbox" id="show-onboard" ${st.showOnboard ? "checked" : ""}> 顯示離站時車上人數</label>
      </div>
      <div id="fc-note"></div>
      <div class="chart" id="fc-chart"></div>
      <p class="hint note" id="fc-hint"></p>
    </div>
  `));
  const chart = makeChart(document.getElementById("fc-chart"));
  let drawId = 0;
  let subAbort = null;
  let firstP = prefetched;

  const draw = async () => {
    const myId = ++drawId;
    const p = firstP;
    firstP = null;
    if (!p) {
      if (subAbort) subAbort.abort();
      subAbort = new AbortController();
    }
    const d = await (p || api(`/api/routes/${rid}/forecast?stop_seq=${st.stop}&day_type=${st.dayType}`, { signal: subAbort.signal }));
    if (seq !== navSeq || myId !== drawId || !body.isConnected) return;

    const chkEl = body.querySelector("#show-onboard");
    if (d.is_net_flow && !st.onboardTouched && !st.showOnboard) {
      st.showOnboard = true;
      if (chkEl) chkEl.checked = true;
    }
    const bLabel = d.is_net_flow ? "預測淨上車" : "預測上車";
    const aLabel = d.is_net_flow ? "預測淨下車" : "預測下車";
    const actLabel = d.is_net_flow ? "過去實際淨上車" : "過去實際上車";

    const hintEl = body.querySelector("#fc-hint");
    if (hintEl) {
      hintEl.textContent =
        "預測方法：依公車到站時間每 15 分鐘一格，同一日期類型、同一時段取最近的資料（平日 20 天、週六日各 6 天）做加權平均（越近權重越高）再加上線性趨勢，兩者各占一半；最後與前後兩格做 1:2:1 加權平滑，避免班次多寡造成鋸齒。" +
        (d.is_net_flow ? "此路線資料來自車上即時人數（RemainingNum），「離站時車上人數」為實際觀測值，上下車為相鄰站人數差換算之淨值。" : "淡色帶是約 80% 的預測區間，灰點是過去每天的實際上車人數。");
    }

    const note = body.querySelector("#fc-note");
    if (note) {
      note.replaceChildren(h(d.dates_used.length
        ? `<p class="muted">${esc(d.stop_name)}｜${d.day_type_label}｜使用 ${d.dates_used.length} 天資料（${d.dates_used[0]} ～ ${d.dates_used.at(-1)}）｜單位：每 ${d.slot_minutes || 30} 分鐘人數（已做前後時段平滑）</p>` +
          (d.anomaly?.some(Boolean) ? `<div class="msg warn">數據異常時段：${esc(anomalyText(d.slots, d.anomaly, d.slot_minutes))}。這段時間所有${d.day_type_label}都沒有有效的車上人數（來源斷訊），圖中灰底區塊為前後時段內插的估計值；之後有正常資料的${d.day_type_label}入庫後會自動改用實測值。</div>` : "")
        : `<div class="msg warn">這條路線還沒有${d.day_type_label}的完跑資料，預測值暫時為 0。請等待自動蒐集完跑入庫，或到「資料」分頁上傳。</div>`));
    }
    if (!chart) return;
    const accent = css("--accent"), navy = css("--navy"), muted = css("--muted"), ok = css("--ok");
    const band = d.boarding_hi.map((v, i) => +(v - d.boarding_lo[i]).toFixed(2));
    const series = [
      { name: "_lo", type: "line", data: d.boarding_lo, stack: "band", symbol: "none", lineStyle: { opacity: 0 }, silent: true, tooltip: { show: false } },
      { name: "預測區間（80%）", type: "line", data: band, stack: "band", symbol: "none", lineStyle: { opacity: 0 }, areaStyle: { color: accent, opacity: 0.18 }, silent: true },
      { name: actLabel, type: "scatter", data: d.actuals.map((a) => [a.slot, a.boarding]), symbolSize: 5, itemStyle: { color: muted, opacity: 0.45 }, tooltip: { show: false } },
      { name: bLabel, type: "line", data: d.boarding, smooth: true, symbol: "circle", symbolSize: 5, lineStyle: { width: 3, color: accent }, itemStyle: { color: accent },
        markArea: anomalyMarkArea(d.slots, d.anomaly) },
      { name: aLabel, type: "line", data: d.alighting, smooth: true, symbol: "none", lineStyle: { width: 2, type: "dashed", color: navy }, itemStyle: { color: navy } },
    ];
    if (st.showOnboard) series.push({ name: "離站時車上人數", type: "line", data: d.onboard, smooth: true, symbol: "none", lineStyle: { width: 2.5, color: ok }, itemStyle: { color: ok } });
    chart.setOption({
      ...chartBase(),
      legend: { ...chartBase().legend, data: series.map((s) => s.name).filter((n) => !n.startsWith("_")) },
      tooltip: {
        ...chartBase().tooltip,
        formatter: (ps) => {
          const i = ps[0].dataIndex;
          let s = `<b>抵達本站 ${d.slots[i]}</b>｜起站約 ${esc(d.departure_time?.[i] ?? "—")} 發車` +
            (d.travel_minutes?.[i] ? `（行駛約 ${fmt(d.travel_minutes[i], 0)} 分）` : "") + `<br>${bLabel}：${fmt(d.boarding[i], 1)}（${fmt(d.boarding_lo[i], 1)}～${fmt(d.boarding_hi[i], 1)}）<br>${aLabel}：${fmt(d.alighting[i], 1)}`;
          if (st.showOnboard) s += `<br>離站時車上：<b>${fmt(d.onboard[i], 1)}</b>`;
          if (d.anomaly?.[i]) s += anomalyLine();
          return s;
        },
      },
      grid: { ...chartBase().grid, top: 84 },
      xAxis: [
        axisStyle({ type: "category", data: d.slots, boundaryGap: false, name: "抵達本站時間", nameLocation: "middle", nameGap: 32, splitLine: { show: false } }),
        topTimeAxis(d.departure_time || d.slots, "起站發車時間", { boundaryGap: false }),
      ],
      yAxis: axisStyle({ type: "value", name: `人數（每 ${d.slot_minutes || 30} 分鐘）`, min: 0, nameLocation: "middle", nameRotate: 90, nameGap: 36 }),
      series,
    }, true);
  };

  const safeDraw = () => draw().catch((err) => { if (!err?.aborted) toast(err.message, true); });
  body.querySelector("#stop-sel").addEventListener("change", (e) => { st.stop = Number(e.target.value); safeDraw(); });
  body.querySelector("#show-onboard").addEventListener("change", (e) => {
    st.onboardTouched = true;
    st.showOnboard = e.target.checked;
    safeDraw();
  });
  onSeg(body, "day", (v) => {
    st.dayType = v;
    body.querySelectorAll('[data-seg="day"] button').forEach((b) => b.setAttribute("aria-pressed", b.dataset.value === v));
    safeDraw();
  });
  await draw();
}

// ---------- 第二條時間線（上方時間軸）----------

/* 上方第二條時間軸：labels 是每個時段對應的另一個時間（發車 ↔ 抵達） */
function topTimeAxis(labels, name, { boundaryGap = true, show = true, fontSize = 11 } = {}) {
  return axisStyle({
    type: "category", position: "top", data: labels, boundaryGap,
    name, nameLocation: "end", nameGap: 8, nameTextStyle: { color: css("--muted"), fontSize: 11, align: "right", verticalAlign: "bottom", padding: [0, 0, 18, 0] },
    axisLabel: { color: css("--muted"), fontSize, show }, axisTick: { show }, splitLine: { show: false },
  });
}

// ---------- 數據異常標記（所有同類型日期在該時段都缺有效人數，數值為前後時段內插） ----------

const ANOMALY_TIP = "數據異常：所有同類型日期在此時段都缺有效人數，數值為前後時段內插估計";
const anomalyLine = () => `<br><span style="color:${css("--bad")}">⚠ ${ANOMALY_TIP}</span>`;

/* 把連續的異常時段合併成區段，回傳 [[起, 迄], ...]（時段索引） */
function anomalyRuns(flags) {
  const runs = [];
  (flags || []).forEach((f, i) => {
    if (!f) return;
    const last = runs.at(-1);
    if (last && last[1] === i - 1) last[1] = i; else runs.push([i, i]);
  });
  return runs;
}

/* 時段標籤列成文字，例如「17:30～18:29」 */
function anomalyText(labels, flags, slotMin = 15) {
  return anomalyRuns(flags).map(([a, b]) => {
    const [hh, mm] = labels[b].split(":").map(Number);
    const end = hh * 60 + mm + slotMin - 1;
    return `${labels[a]}～${String(Math.floor(end / 60) % 24).padStart(2, "0")}:${String(end % 60).padStart(2, "0")}`;
  }).join("、");
}

/* 折線圖（boundaryGap:false，x 為時段起點）用的灰底區塊：時段 i 涵蓋 labels[i]～labels[i+1] */
function anomalyMarkArea(labels, flags) {
  const runs = anomalyRuns(flags);
  if (!runs.length) return undefined;
  return {
    silent: true,
    itemStyle: { color: css("--muted"), opacity: 0.16 },
    label: { show: true, position: "insideTop", color: css("--bad"), fontSize: 11 },
    data: runs.map(([a, b]) => [{ xAxis: labels[a], name: "數據異常" }, { xAxis: labels[Math.min(b + 1, labels.length - 1)] }]),
  };
}

// ---------- 4.0 排班區間 ----------

const GRID_X = { left: 64, right: 28 };   // 排班對照頁的每張圖用同樣的左右邊界，時段才會上下對齊

/* 排班區間圖（「排班區間」與「排班對照」兩個分頁共用） */
function intervalOption(d, { compact = false } = {}) {
  const accent = css("--accent"), navy = css("--navy"), bad = css("--bad"), ok = css("--ok");
  const labels = d.slots.map((s) => s.label);
  const maxAct = Math.max(0, ...d.slots.map((s) => s.actual_headway || 0));
  const yMax = Math.max(d.params.max_headway_minutes + 5, Math.min(90, Math.ceil(maxAct / 5) * 5 + 5));
  const hasActual = d.slots.some((s) => s.actual_headway != null);
  const actName = d.ref_date ? `現行班距（${d.ref_date}）` : "現行平均班距";
  const legendItems = ["可行班距區間", "最短班距（車輛限制）", "推薦班距"];
  if (hasActual) legendItems.push(actName);
  legendItems.push("車輛不足");
  const hasAnomaly = d.slots.some((s) => s.anomaly);
  if (hasAnomaly) legendItems.push("數據異常");

  const series = [
    // 車輛不足的時段：整欄塗紅
    { name: "車輛不足", type: "bar", data: d.slots.map((s) => (s.feasible ? null : yMax)), barWidth: "100%", itemStyle: { color: bad, opacity: 0.14 }, silent: true, tooltip: { show: false } },
    // 數據異常的時段：整欄灰底
    { name: "數據異常", type: "bar", data: d.slots.map((s) => (s.anomaly ? yMax : null)), barWidth: "100%", barGap: "-100%", itemStyle: { color: css("--muted"), opacity: 0.2 }, silent: true, tooltip: { show: false } },
    { name: "_base", type: "line", stack: "iv", data: d.slots.map((s) => (s.feasible ? s.min_headway : null)), symbol: "none", lineStyle: { opacity: 0 }, silent: true },
    { name: "可行班距區間", type: "line", stack: "iv", data: d.slots.map((s) => (s.feasible ? +(s.max_headway - s.min_headway).toFixed(1) : null)), symbol: "none", lineStyle: { opacity: 0 }, areaStyle: { color: accent, opacity: 0.2 }, itemStyle: { color: accent }, silent: true },
    { name: "最短班距（車輛限制）", type: "line", data: d.slots.map((s) => s.min_headway), symbol: "none", lineStyle: { type: "dashed", width: 2, color: navy }, itemStyle: { color: navy } },
    { name: "推薦班距", type: "line", step: "middle", data: d.slots.map((s) => s.recommended), symbol: "none", lineStyle: { width: 3, color: accent }, itemStyle: { color: accent } },
    { name: "_need", type: "scatter", data: d.slots.map((s, i) => (s.feasible ? null : [i, s.max_headway])), symbolSize: 8, itemStyle: { color: bad }, tooltip: { show: false } },
  ];
  if (hasActual) {
    series.push({
      name: actName,
      type: "line",
      data: d.slots.map((s) => s.actual_headway),
      connectNulls: false,
      symbol: "circle",
      symbolSize: 5,
      lineStyle: { width: 2, type: "dashed", color: ok },
      itemStyle: { color: ok },
    });
  }

  return {
    ...chartBase(),
    grid: compact ? { ...GRID_X, top: 76, bottom: 24 } : { ...chartBase().grid, top: 84 },
    legend: { ...chartBase().legend, data: legendItems },
    tooltip: {
      ...chartBase().tooltip,
      formatter: (ps) => {
        const s = d.slots[ps[0].dataIndex];
        const actLine = s.actual_headway != null
          ? `<br>${esc(actName)}：<b>${fmt(s.actual_headway, 1)} 分</b>（每小時 ${fmt(s.actual_trips_per_hour, 1)} 班）`
          : "";
        return `<b>${s.label} 起站發車</b>｜${s.feasible ? "可行" : "車輛不足"}` +
          (s.peak_arrival ? `<br>預計 ${esc(s.peak_arrival)} 抵達最擠站（${esc(s.peak_stop_name)}，行駛約 ${fmt(s.peak_travel_minutes, 0)} 分）` : "") + `<br>尖峰載客：${fmt(s.peak_load_per_hour)} 人/時（${esc(s.peak_stop_name)}）<br>單程行駛：${fmt(s.one_way_minutes, 0)} 分（${esc(s.run_time_source || "路線設定")}）<br>可行區間：${fmt(s.min_headway, 1)}～${fmt(s.max_headway, 1)} 分${actLine}<br>推薦班距：<b>${s.recommended} 分</b>（每小時 ${fmt(s.trips_per_hour, 1)} 班）` + (s.anomaly ? anomalyLine() : "");
      },
    },
    xAxis: [
      axisStyle({ type: "category", data: labels, boundaryGap: true, splitLine: { show: false },
        ...(compact ? { axisLabel: { show: false }, axisTick: { show: false } } : { name: "起站發車時間", nameLocation: "middle", nameGap: 32 }) }),
      topTimeAxis(d.slots.map((s) => s.peak_arrival || s.label), "預計抵達最擠站"),
    ],
    yAxis: axisStyle({ type: "value", name: "班距（分鐘）", min: 0, max: yMax, nameLocation: "middle", nameRotate: 90, nameGap: 36 }),
    series,
  };
}

function renderSimpleTimetable(byHour) {
  if (!byHour || !byHour.length) {
    return `<div class="empty muted" style="padding:24px 12px">尚無發車紀錄</div>`;
  }
  const rows = byHour.map((r) =>
    `<div class="hr"><div class="h">${esc(r.hour)}</div><div class="m">${r.minutes.map((x) =>
      x.inferred ? `<span class="inf" title="半途收錄反推之起站發車時刻">${esc(x.m)}*</span>` : `<span>${esc(x.m)}</span>`
    ).join("")}</div></div>`
  ).join("");
  return `<div class="table-wrap timetable">${rows}</div>`;
}

async function tabInterval(body, route, st, seq, prefetched = null) {
  const rid = encodeURIComponent(route.route_id);
  body.replaceChildren(h(`
    <div class="card">
      <div class="spread">
        <div class="row">
          <div class="field">日期類型${segHTML("day", DAY_TYPES, st.dayType)}</div>
          <label class="field">現行班表對照
            <select id="iv-ref-date"><option value="">時段內平均</option></select>
          </label>
        </div>
        <button class="btn btn-primary" id="save-plan" type="button">存成排班方案（平日＋週六＋週日）</button>
      </div>
      <div id="iv-note"></div>
      <div class="grid-3" id="iv-stats"></div>
      <div class="chart" id="iv-chart"></div>
      <p class="hint note">班距越高，代表隔越久才一班。橘色實線是系統推薦班距，綠色虛線是從現有資料算出的現行班距；淡色帶為可行班距範圍，紅色時段代表車輛不足。</p>
    </div>
    <div class="card" id="iv-tt-card">
      <div class="spread">
        <h2>現行班表 vs 系統推薦班表</h2>
        <span class="hint">${esc(route.stops[0].stop_name)} 發車時刻（小時｜分鐘）</span>
      </div>
      <div class="grid-2" id="iv-tt-compare"></div>
    </div>
    <div class="card">
      <div class="spread"><h2>各時段計算結果</h2><span class="hint desk-only">尖峰載客量取預測區間上緣，比較保守</span></div>
      <div class="table-wrap scroll-y" id="iv-table"></div>
    </div>
    <details class="card">
      <summary><b>計算方式</b></summary>
      <ul class="muted" style="margin:0;padding-left:20px">
        <li>時段以「班次從起站發車的時間」每 15 分鐘一格：某時段的載客量＝這段時間發出的車，沿途最擠那一站的車上人數，已含行駛到該站所需時間</li>
        <li>來回一趟時間 ＝ 單程 × 2 ＋ 端點休息 × 2；單程時間優先取該時段前後 30 分鐘內實際跑完全程的班次中位數，不足 3 班改用全日中位數，再沒有才用路線設定值：<span id="cycle"></span></li>
        <li>最短班距 ＝ 來回一趟時間 ÷ 可用車輛數</li>
        <li>最長班距 ＝ min（60 × 每車可載人數 × 目標滿載率 ÷ 每小時尖峰載客量，最長班距上限）</li>
        <li>推薦班距：在區間內取 5、6、8、10、12、15、20、30 分這類好記的值，並讓相鄰時段的班距最多差 2 倍</li>
        <li>車輛不足時：推薦現有車輛能做到的最短班距，並算出要再加幾輛車</li>
      </ul>
    </details>
  `));
  const chart = makeChart(document.getElementById("iv-chart"));
  const refSel = body.querySelector("#iv-ref-date");
  let drawId = 0;
  let subAbort = null;
  let firstP = prefetched;

  const draw = async () => {
    const myId = ++drawId;
    const p = firstP;
    firstP = null;
    if (!p) {
      if (subAbort) subAbort.abort();
      subAbort = new AbortController();
    }
    const rf = st.refDate ? `&ref_date=${encodeURIComponent(st.refDate)}` : "";
    const d = await (p || api(`/api/routes/${rid}/interval?day_type=${st.dayType}${rf}`, { signal: subAbort.signal }));
    if (seq !== navSeq || myId !== drawId || !body.isConnected) return;

    // 同步校正下拉選單日期清單
    st.refDate = d.ref_date || "";
    if (refSel) {
      const avgText = d.dates_used.length ? `時段內平均（最近 ${d.dates_used.length} 天）` : "時段內平均";
      const opts = [`<option value="">${esc(avgText)}</option>`]
        .concat((d.available_dates || []).map((x) =>
          `<option value="${esc(x.date)}" ${x.date === st.refDate ? "selected" : ""}>${esc(x.date)}（實測 ${x.trips} 班）</option>`
        ));
      refSel.replaceChildren(h(opts.join("")));
      refSel.value = st.refDate;
      refSel.disabled = !(d.available_dates && d.available_dates.length);
    }

    const sm = d.summary;
    const cycleEl = body.querySelector("#cycle");
    if (cycleEl) {
      const rt = d.run_time || {};
      cycleEl.textContent = rt.median_one_way != null
        ? `實測單程 ${fmt(rt.min_one_way, 0)}～${fmt(rt.max_one_way, 0)} 分（全日中位數 ${fmt(rt.median_one_way, 0)} 分，${rt.trips} 班完整班次；路線設定 ${rt.param_one_way} 分）`
        : `尚無完整班次，使用路線設定單程 ${rt.param_one_way ?? d.params.one_way_minutes} 分（來回 ${d.cycle_minutes} 分）`;
    }
    const noteEl = body.querySelector("#iv-note");
    if (noteEl) {
      noteEl.replaceChildren(h((d.has_data
        ? `<p class="muted">${d.day_type_label}｜預測使用 ${d.dates_used.length} 天資料（${d.dates_used[0]} ～ ${d.dates_used.at(-1)}）｜現行班距對照：<b>${esc(d.ref_date ? `${d.ref_date} 單日實際` : "同類型日各時段平均")}</b></p>`
        : `<div class="msg warn">沒有${d.day_type_label}的資料，所以全天都只套用最長班距 ${d.params.max_headway_minutes} 分鐘。</div>`) +
        (d.anomaly_slots?.length ? `<div class="msg warn">數據異常時段：${esc(anomalyText(d.slots.map((s) => s.label), d.slots.map((s) => s.anomaly), d.slot_minutes))}（灰底）。這段時間所有${d.day_type_label}都缺有效人數，推薦班距是用前後時段內插的估計人數算出來的。</div>` : "")));
    }
    const statsEl = body.querySelector("#iv-stats");
    if (statsEl) {
      statsEl.replaceChildren(h(`
        <div class="stat"><b>${sm.recommended_trips_per_day} 班</b><span>推薦每日班次（現行平均 ${sm.current_trips_per_day ?? "—"} 班）</span></div>
        <div class="stat ${sm.infeasible_slots ? "bad" : ""}"><b>${sm.infeasible_slots} 個時段</b><span>車輛不足</span></div>
        <div class="stat ${sm.max_extra_vehicles ? "bad" : ""}"><b>${sm.max_extra_vehicles ? "＋" + sm.max_extra_vehicles + " 輛" : "不用加車"}</b><span>尖峰最多需增加車輛</span></div>`));
    }

    // 現行班表 vs 推薦班表並排對照
    const ttEl = body.querySelector("#iv-tt-compare");
    if (ttEl) {
      const actTT = d.actual_timetable;
      const recTT = d.recommended_timetable;
      ttEl.replaceChildren(h(`
        <div style="display:flex;flex-direction:column;gap:8px;min-width:0">
          <div class="spread">
            <b style="color:var(--ok)">${esc(actTT.label)}</b>
            <span class="pill muted">共 ${actTT.trip_count} 班</span>
          </div>
          ${renderSimpleTimetable(actTT.by_hour)}
          ${actTT.mode === "avg" && actTT.trip_count
            ? `<p class="hint note">依各時段實際觀測到的平均班距排出之代表性班表（未蒐集時段自動略過）。</p>`
            : ""}
          ${actTT.has_inferred
            ? `<p class="hint note">標示 * 的時刻為半途開始追蹤之班次，依平均站間時間反推回起站的發車時刻。</p>`
            : ""}
        </div>
        <div style="display:flex;flex-direction:column;gap:8px;min-width:0">
          <div class="spread">
            <b style="color:var(--accent)">系統推薦${esc(d.day_type_label)}班表</b>
            <span class="pill ok">共 ${recTT.trip_count} 班</span>
          </div>
          ${renderSimpleTimetable(recTT.by_hour)}
          <p class="hint note">依上方各時段「推薦班距」自動排出的循環發車時刻，滿意可按右上角存成方案。</p>
        </div>
      `));
    }

    const rows = d.slots.map((s) => `
      <tr class="${s.feasible ? "" : "is-bad"}">
        <td class="mono">${s.label}</td>
        <td class="num">${fmt(s.peak_load_per_hour)}</td>
        <td>${esc(s.peak_stop_name)}</td>
        <td class="mono">${esc(s.peak_arrival || "—")}</td>
        <td class="num" title="${esc(s.run_time_source || "")}">${fmt(s.one_way_minutes, 0)}${s.run_time_source && s.run_time_source !== "實測" ? `<span class="muted">*</span>` : ""}</td>
        <td class="num">${fmt(s.min_headway, 1)}</td>
        <td class="num">${fmt(s.max_headway, 1)}</td>
        <td class="num">${s.actual_headway != null ? fmt(s.actual_headway, 1) : "—"}</td>
        <td class="num"><b>${s.recommended}</b></td>
        <td class="num">${fmt(s.trips_per_hour, 1)}</td>
        <td class="num">${Math.round(s.expected_load_factor * 100)}%</td>
        <td>${s.feasible ? `<span class="pill ok">可行</span>` : `<span class="pill bad">車輛不足，需＋${s.extra_vehicles} 輛</span>`}${s.anomaly ? ` <span class="pill muted" title="${esc(ANOMALY_TIP)}">數據異常</span>` : ""}</td>
      </tr>`).join("");
    const tblEl = body.querySelector("#iv-table");
    if (tblEl) {
      tblEl.replaceChildren(h(`<table>
        <tr><th>發車時段</th><th class="num">尖峰載客（人/時）</th><th>最擠的站</th><th title="這個時段發的車預計抵達最擠那一站的時間">預計抵達最擠站</th><th class="num" title="* 表示該時段實測班次不足，改用全日中位數或路線設定值">單程（分）</th><th class="num">最短班距</th><th class="num">最長班距</th><th class="num">現行班距</th><th class="num">推薦班距</th><th class="num">推薦班次/時</th><th class="num">預估滿載率</th><th>狀態</th></tr>${rows}</table>`));
    }

    if (chart) chart.setOption(intervalOption(d), true);
  };

  onSeg(body, "day", (v) => {
    st.dayType = v;
    st.refDate = "";
    body.querySelectorAll('[data-seg="day"] button').forEach((b) => b.setAttribute("aria-pressed", b.dataset.value === v));
    draw().catch((err) => { if (!err?.aborted) toast(err.message, true); });
  });
  refSel.addEventListener("change", () => {
    st.refDate = refSel.value;
    draw().catch((err) => { if (!err?.aborted) toast(err.message, true); });
  });
  body.querySelector("#save-plan").addEventListener("click", async (e) => {
    if (!(await ensureAdmin())) return;
    e.target.disabled = true;
    try {
      const plan = await api(`/api/routes/${rid}/plans`, { method: "POST" });
      st.planId = plan.plan_id;
      toast(`已存成排班方案 #${plan.plan_id}，等待主管核定`);
      location.hash = `#/route/${rid}/schedule`;
    } catch (err) {
      toast(err.message, true);
      e.target.disabled = false;
    }
  });
  await draw();
}

// ---------- 排班對照：上面排班區間，下面每一站的預測曲線 ----------

async function tabOverview(body, route, st, seq, prefetched = null) {
  const rid = encodeURIComponent(route.route_id);
  body.replaceChildren(h(`
    <div class="card">
      <div class="spread">
        <div class="field">日期類型${segHTML("day", DAY_TYPES, st.dayType)}</div>
        <p class="hint note">下方時間軸是起站發車時間，上方是預計抵達時間（排班圖：抵達最擠站；各站圖：抵達本站）。滑鼠移到任一張圖，所有圖會對齊同一個發車時段</p>
      </div>
      <div id="ov-note"></div>
      <div>
        <h3>排班區間與推薦班距</h3>
        <div id="ov-interval" class="chart" style="height:324px"></div>
      </div>
      <div>
        <h3>推薦每小時班次</h3>
        <div id="ov-freq" class="chart" style="height:150px"></div>
      </div>
      <div>
        <div class="spread">
          <h3>各站預測曲線</h3>
          <div class="chips">
            <span class="chip"><b style="color:var(--accent)">━</b> 預測上車</span>
            <span class="chip"><b style="color:var(--navy)">▇</b> 離站時車上人數</span>
            <span class="chip"><b style="color:var(--accent);opacity:.5">▇</b> 這個時段全線最擠的站</span>
            <span class="chip"><b style="color:var(--muted);opacity:.5">▇</b> 數據異常（內插估計）</span>
          </div>
        </div>
        <p class="hint note">這裡的時間軸是「班次從起站發車的時間」：例如 17:00 那一格，是 17:00～17:14 發出的車開到各站時的人數（已含行駛時間），所以和上方排班同一條時間軸。每站的縱軸刻度相同；排班看的是「全線最擠那一站的車上人數」，班次會跟著橘色底那幾段的曲線高低變化。</p>
        <div id="ov-stops"></div>
      </div>
    </div>
  `));

  let drawId = 0;
  let subAbort = null;
  let firstP = prefetched;

  const draw = async () => {
    const myId = ++drawId;
    const p = firstP;
    firstP = null;
    if (!p) {
      if (subAbort) subAbort.abort();
      subAbort = new AbortController();
    }
    const { interval: d, curves } = await (p || api(`/api/routes/${rid}/overview?day_type=${st.dayType}`, { signal: subAbort.signal }));
    if (seq !== navSeq || myId !== drawId || !body.isConnected) return;

    disposeCharts();
    const noteEl = body.querySelector("#ov-note");
    if (noteEl) {
      noteEl.replaceChildren(h((d.has_data
        ? `<p class="muted">${d.day_type_label}｜使用 ${d.dates_used.length} 天資料｜推薦每日 ${d.summary.recommended_trips_per_day} 班（現行平均 ${d.summary.current_trips_per_day ?? "—"} 班）${d.summary.infeasible_slots ? `｜<span style="color:var(--bad)">${d.summary.infeasible_slots} 個時段車輛不足</span>` : ""}</p>`
        : `<div class="msg warn">沒有${d.day_type_label}的資料，請先到「資料」分頁上傳或等待自動蒐集入庫。</div>`) +
        (d.anomaly_slots?.length ? `<div class="msg warn">數據異常時段：${esc(anomalyText(d.slots.map((s) => s.label), d.slots.map((s) => s.anomaly), d.slot_minutes))}（灰底，數值為前後時段內插估計）</div>` : "")));
    }

    const stopsEl = body.querySelector("#ov-stops");
    if (!stopsEl) return;
    stopsEl.replaceChildren(...curves.stops.map((s, i) => {
      const el = document.createElement("div");
      el.className = "chart";
      el.style.height = (i === curves.stops.length - 1 ? 166 : 128) + "px";
      return el;
    }));

    const topEl = body.querySelector("#ov-interval");
    const freqEl = body.querySelector("#ov-freq");
    if (!topEl || !freqEl) return;
    const top = makeChart(topEl);
    if (!top) { freqEl.remove(); stopsEl.replaceChildren(); return; }
    top.setOption(intervalOption(d, { compact: true }), true);

    const accent = css("--accent"), navy = css("--navy"), bad = css("--bad"), ink = css("--ink"), muted = css("--muted");
    const labels = d.slots.map((s) => s.label);
    const hiddenX = { axisLabel: { show: false }, axisTick: { show: false } };

    const freq = makeChart(freqEl);
    freq.setOption({
      ...chartBase(),
      grid: { ...GRID_X, top: 16, bottom: 12 },
      legend: { show: false },
      tooltip: { ...chartBase().tooltip, formatter: (ps) => { const s = d.slots[ps[0].dataIndex]; return `<b>${s.label}</b><br>每小時 ${fmt(s.trips_per_hour, 1)} 班（每 ${s.recommended} 分一班）`; } },
      xAxis: axisStyle({ type: "category", data: labels, boundaryGap: true, splitLine: { show: false }, ...hiddenX }),
      yAxis: axisStyle({ type: "value", name: "班／時", min: 0, splitNumber: 2 }),
      series: [{
        name: "每小時班次", type: "bar", barWidth: "70%",
        data: d.slots.map((s) => ({ value: s.trips_per_hour, itemStyle: { color: s.feasible ? accent : bad, opacity: s.feasible ? 0.85 : 1 } })),
      }],
    }, true);

    const yMax = Math.ceil(Math.max(1, ...curves.stops.flatMap((s) => [...s.onboard, ...s.boarding])) * 1.1 / 10) * 10;
    const linked = [top, freq];
    curves.stops.forEach((s, i) => {
      const last = i === curves.stops.length - 1;
      const c = makeChart(stopsEl.children[i]);
      linked.push(c);
      c.setOption({
        textStyle: { fontFamily: css("--f-body"), color: ink },
        grid: { ...GRID_X, top: 40, bottom: last ? 40 : 8 },
        title: { text: `${s.seq}. ${s.stop_name}`, left: GRID_X.left + 4, top: 0, textStyle: { fontSize: 13, fontWeight: 700, color: ink } },
        tooltip: {
          ...chartBase().tooltip,
          formatter: (ps) => {
            const k = ps[0].dataIndex, slot = d.slots[k];
            return `<b>${labels[k]} 起站發車 → 約 ${esc(s.other_time?.[k] ?? "—")} 抵達 ${esc(s.stop_name)}</b><br>預測上車：${fmt(s.boarding[k], 1)}<br>離站時車上：${fmt(s.onboard[k], 1)}` +
              (slot.peak_stop_seq === s.seq ? `<br><span style="color:${accent}">全線最擠的站，決定這個時段的班距</span>` : "") +
              (slot.anomaly ? anomalyLine() : "");
          },
        },
        xAxis: [
          axisStyle({ type: "category", data: labels, boundaryGap: true, splitLine: { show: false },
            ...(last ? { name: "起站發車時間", nameLocation: "middle", nameGap: 28 } : hiddenX) }),
          topTimeAxis(s.other_time || labels, "抵達本站", { fontSize: 10 }),
        ],
        yAxis: axisStyle({ type: "value", min: 0, max: yMax, splitNumber: 2, axisLabel: { color: muted, fontSize: 11 } }),
        series: [
          { name: "_peak", type: "bar", barWidth: "100%", silent: true, tooltip: { show: false },
            data: d.slots.map((slot) => (slot.peak_stop_seq === s.seq ? yMax : null)), itemStyle: { color: accent, opacity: 0.16 } },
          { name: "_anomaly", type: "bar", barWidth: "100%", barGap: "-100%", silent: true, tooltip: { show: false },
            data: d.slots.map((slot) => (slot.anomaly ? yMax : null)), itemStyle: { color: muted, opacity: 0.2 } },
          { name: "離站時車上人數", type: "line", data: s.onboard, smooth: true, symbol: "none", lineStyle: { width: 1.5, color: navy }, areaStyle: { color: navy, opacity: 0.14 } },
          { name: "預測上車", type: "line", data: s.boarding, smooth: true, symbol: "none", lineStyle: { width: 2, color: accent } },
        ],
      }, true);
    });

    linked.forEach((c) => { c.group = "overview"; });
    echarts.connect("overview");
  };

  onSeg(body, "day", (v) => {
    st.dayType = v;
    body.querySelectorAll('[data-seg="day"] button').forEach((b) => b.setAttribute("aria-pressed", b.dataset.value === v));
    draw().catch((err) => { if (!err?.aborted) toast(err.message, true); });
  });
  await draw();
}

// ---------- 5.0 週期班表 ----------

const STATUS_CLASS = { "待審核": "warn", "已核定": "ok", "已被取代": "muted" };

async function tabSchedule(body, route, st, seq, prefetched = null) {
  const rid = encodeURIComponent(route.route_id);
  const plans = await (prefetched || api(`/api/routes/${rid}/plans`));
  if (seq !== navSeq || !body.isConnected) return;
  if (!plans.length) {
    body.replaceChildren(h(`<div class="card empty"><h2>還沒有排班方案</h2>
      <p class="muted">先到「排班區間」檢查推薦班距，再按「存成排班方案」。</p>
      <a class="btn btn-primary" href="#/route/${rid}/interval">前往排班區間</a></div>`));
    return;
  }
  if (!plans.some((p) => p.plan_id === st.planId)) {
    st.planId = (plans.find((p) => p.status === "已核定") || plans[0]).plan_id;
  }

  const planRows = plans.map((p) => `
    <div class="plan-row ${p.plan_id === st.planId ? "selected" : ""}">
      <div style="display:flex;flex-direction:column;gap:2px">
        <div class="row" style="align-items:center"><b>方案 #${p.plan_id}</b><span class="pill ${STATUS_CLASS[p.status] || "muted"}">${esc(p.status)}</span></div>
        <span class="hint">建立 ${esc(p.created_at)}${p.approved_at ? `｜核定 ${esc(p.approved_at)}` : ""}</span>
      </div>
      <div class="row" style="align-items:center">
        <span class="muted">每日班次：${Object.entries(DAY_TYPES).map(([k, v]) => `${v} ${p.summary[k].recommended_trips_per_day}`).join("、")}</span>
        <button class="btn btn-sm" data-view="${p.plan_id}" type="button">查看</button>
        ${p.status === "待審核" ? `<button class="btn btn-sm btn-primary" data-approve="${p.plan_id}" type="button">核定</button>` : ""}
      </div>
    </div>`).join("");

  body.replaceChildren(h(`
    <div class="card">
      <div class="spread"><h2>排班方案</h2><span class="hint desk-only">資料儲存 D4｜主管核定後才是正式班表</span></div>
      <div style="display:flex;flex-direction:column;gap:8px" id="plan-list">${planRows}</div>
    </div>
    <div class="card" id="tt-card">
      <div class="spread">
        <div class="field">日期類型${segHTML("tt", DAY_TYPES, st.ttDay)}</div>
        <a class="btn" id="tt-csv" href="#">下載班表 CSV</a>
      </div>
      <div id="tt-body"></div>
    </div>
  `));

  body.querySelector("#plan-list").addEventListener("click", async (e) => {
    const view = e.target.closest("[data-view]");
    const approve = e.target.closest("[data-approve]");
    if (view) { st.planId = Number(view.dataset.view); tabSchedule(body, route, st, seq); }
    if (approve) {
      if (!(await ensureAdmin())) return;
      approve.disabled = true;
      try {
        await api(`/api/plans/${approve.dataset.approve}/approve`, { method: "POST" });
        st.planId = Number(approve.dataset.approve);
        toast(`方案 #${approve.dataset.approve} 已核定`);
        tabSchedule(body, route, st, seq);
      } catch (err) { toast(err.message, true); approve.disabled = false; }
    }
  });

  let drawId = 0;
  let subAbort = null;
  const drawTT = async () => {
    const myId = ++drawId;
    if (subAbort) subAbort.abort();
    subAbort = new AbortController();
    const t = await api(`/api/plans/${st.planId}/timetable?day_type=${st.ttDay}`, { signal: subAbort.signal });
    if (seq !== navSeq || myId !== drawId || !body.isConnected) return;
    const csvEl = body.querySelector("#tt-csv");
    if (csvEl) csvEl.href = `/api/plans/${st.planId}/timetable.csv?day_type=${st.ttDay}`;
    const hourRows = (byHour) => byHour.map((r) => `<div class="hr"><div class="h">${r.hour}</div><div class="m">${r.minutes.map((m) => `<span>${m}</span>`).join("")}</div></div>`).join("");
    const hours = hourRows(t.by_hour);
    // 預計抵達某站：取各班次在該站的預估時刻，依時間排序後按小時分組（凌晨 00～03 點排在 23 點之後）
    const arrivalByHour = (idx) => {
      const mins = t.trips.map((row) => { const [hh, mm] = row[idx].split(":").map(Number); return (hh < 4 ? hh + 24 : hh) * 60 + mm; }).sort((a, b) => a - b);
      const groups = new Map();
      mins.forEach((m) => {
        const hh = String(Math.floor(m / 60) % 24).padStart(2, "0");
        if (!groups.has(hh)) groups.set(hh, []);
        groups.get(hh).push(String(m % 60).padStart(2, "0"));
      });
      return [...groups].map(([hour, minutes]) => ({ hour, minutes }));
    };
    if (st.ttArrStop == null || st.ttArrStop >= t.stops.length) st.ttArrStop = t.stops.length - 1;
    const trips = t.trips.map((row, i) => `<tr><td class="num">${i + 1}</td>${row.map((x) => `<td class="num">${x}</td>`).join("")}</tr>`).join("");
    const ttBody = body.querySelector("#tt-body");
    if (ttBody) {
      ttBody.replaceChildren(h(`
        <div class="spread">
          <div><h2>方案 #${t.plan_id}｜${t.day_type_label}班表</h2>
            <p class="muted">${esc(t.first_stop)} 發車，往 ${esc(t.last_stop)}｜共 ${t.trip_count} 班｜<span class="pill ${STATUS_CLASS[t.status] || "muted"}">${esc(t.status)}</span></p></div>
        </div>
        <div class="grid-2">
          <div style="display:flex;flex-direction:column;gap:8px;min-width:0">
            <div class="spread"><b>起站發車時間</b><span class="hint">${esc(t.first_stop)}</span></div>
            <div class="table-wrap timetable">${hours}</div>
          </div>
          <div style="display:flex;flex-direction:column;gap:8px;min-width:0">
            <div class="spread"><b>預計抵達時間</b>
              <select id="tt-arr-stop">${t.stops.map((name, i) => `<option value="${i}" ${i === st.ttArrStop ? "selected" : ""}>${i + 1}. ${esc(name)}</option>`).join("")}</select>
            </div>
            <div class="table-wrap timetable" id="tt-arr"></div>
          </div>
        </div>
        <p class="hint note">預計抵達時間依${esc(t.travel_source || "單程時間按站序平均分配")}推算${t.travel_source === "實測行駛時間" ? "（各時段分別計算，尖峰較慢、離峰較快）" : "；重新存一次方案即可改用實測行駛時間"}。</p>
        <details><summary class="muted">各站預估到站時間（${esc(t.travel_source || "依單程時間平均分配")}）</summary>
          <div class="table-wrap scroll-y" style="margin-top:10px"><table>
            <tr><th class="num">班次</th>${t.stops.map((s) => `<th class="num">${esc(s)}</th>`).join("")}</tr>${trips}
          </table></div>
        </details>
      `));
      const arrEl = ttBody.querySelector("#tt-arr");
      const drawArr = () => { if (arrEl) arrEl.replaceChildren(h(hourRows(arrivalByHour(st.ttArrStop)))); };
      drawArr();
      ttBody.querySelector("#tt-arr-stop")?.addEventListener("change", (e) => { st.ttArrStop = Number(e.target.value); drawArr(); });
    }
  };
  onSeg(body, "tt", (v) => {
    st.ttDay = v;
    body.querySelectorAll('[data-seg="tt"] button').forEach((b) => b.setAttribute("aria-pressed", b.dataset.value === v));
    drawTT().catch((err) => { if (!err?.aborted) toast(err.message, true); });
  });
  await drawTT();
}

render();
