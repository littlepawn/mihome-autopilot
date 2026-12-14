const $ = (s) => document.querySelector(s);
const $$ = (s) => [...document.querySelectorAll(s)];

let currentProfile = null;
let currentPlan = null;
let selectedPlacement = "auto";
let autoFilter = "all";
let overviewCache = { managed: [], gateway: [], mihome: [] };
let varsCache = [];
let hubsLoaded = false;
let homesLoaded = false;
let toastTimer = null;

const DEFAULT_AI_URLS = {
  openai: "https://api.openai.com/v1",
  anthropic: "https://api.anthropic.com/v1",
  gemini: "https://generativelanguage.googleapis.com/v1beta",
};

const PAGE_META = {
  dashboard: ["概览", "全屋设备、自动化运行与双边同步状态"],
  automations: ["自动化", "管理本工具托管、中枢极客版与米家云端全部自动化"],
  chat: ["问 AI", "用大白话排错、答疑、创建自动化 —— AI 能查你的真实设备和运行日志"],
  studio: ["新建自动化", "通过 AI 自然语言或可视化自由编排创建任意规模联动"],
  devices: ["设备与网关", "米家登录、中枢连接、家庭扫描与设备歧义校准"],
  variables: ["中枢变量", "查看中枢网关全局/局部变量值及自动化读写引用"],
  evolution: ["健康检查", "看看自动化跑得怎么样、哪些设备掉线、有什么需要你处理"],
  logs: ["智能日志", "米家 App 云端执行日志与中枢网关本地日志同屏对照"],
  settings: ["系统设置", "AI 协议与模型拉取、托管前缀隔离、桥接策略与备份"],
};

function toast(msg, type = "info") {
  const el = $("#toast");
  el.textContent = msg;
  el.className = `toast ${type}`;
  if (toastTimer) clearTimeout(toastTimer);
  if (type === "error") {
    // 错误**不自动消失**：5 秒不够看清，也不够拍照发给别人求助。
    // 用户自己关。改之前实测「设置填错 Key」弹一整段英文 5.5 秒就没了。
    el.title = "点击关闭";
    el.onclick = () => el.classList.add("hidden");
    el.classList.add("sticky");
    return;
  }
  toastTimer = setTimeout(() => el.classList.add("hidden"), 3000);
}

// ---------------------------------------------------------------- 访问口令
// 设了 AUTOPILOT_TOKEN 时所有 /api 都要求凭证。早期 api() 从不带凭证，
// 于是「按文档设了口令防局域网乱改」的结果是整个控制台 401 白屏 —— 防住了自己。
const TOKEN_KEY = "ap_token";
function accessToken() {
  const fromUrl = new URLSearchParams(location.search).get("k");
  if (fromUrl) {
    localStorage.setItem(TOKEN_KEY, fromUrl);
    // 从地址栏抹掉，别留在历史记录/截图里
    const u = new URL(location.href);
    u.searchParams.delete("k");
    history.replaceState(null, "", u.pathname + u.search + u.hash);
    return fromUrl;
  }
  return localStorage.getItem(TOKEN_KEY) || "";
}
function authHeaders(extra) {
  const t = accessToken();
  const h = { "Content-Type": "application/json", ...(extra || {}) };
  if (t) h["Authorization"] = "Bearer " + t;
  return h;
}
let _askTokenShown = false;
function askToken() {
  if (_askTokenShown) return;
  _askTokenShown = true;
  const t = window.prompt(
    "这台服务设置了访问口令。\n请输入口令（在 docker-compose.yml 或 .env 里的 AUTOPILOT_TOKEN）："
  );
  if (t && t.trim()) {
    localStorage.setItem(TOKEN_KEY, t.trim());
    location.reload();
  }
}

async function api(url, opts = {}) {
  const res = await fetch(url, { ...opts, headers: authHeaders(opts.headers) });
  if (res.status === 401) {
    askToken();
    throw new Error("需要访问口令才能操作");
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || data.error || `HTTP ${res.status}`);
  return data;
}

// 主题
const themeSel = $("#theme-select");
// 支持 ?theme=dark 强制指定（方便排错/截图/分享），否则用用户上次的选择
const _urlTheme = new URLSearchParams(location.search).get("theme");
if (_urlTheme && ["auto", "light", "dark"].includes(_urlTheme)) {
  localStorage.setItem("ap_theme", _urlTheme);
}
themeSel.value = localStorage.getItem("ap_theme") || "auto";
document.documentElement.setAttribute("data-theme", themeSel.value);
themeSel.addEventListener("change", () => {
  localStorage.setItem("ap_theme", themeSel.value);
  document.documentElement.setAttribute("data-theme", themeSel.value);
});

// 导航
window.navTo = (page) => {
  $$("#sb-nav .nav-item").forEach((b) => b.classList.toggle("active", b.dataset.page === page));
  $$(".page").forEach((p) => p.classList.toggle("active", p.id === `page-${page}`));
  const [title, desc] = PAGE_META[page] || [page, ""];
  $("#page-title").textContent = title;
  $("#page-desc").textContent = desc;
  if (page === "automations") loadOverview();
  if (page === "variables") loadVariables();
  if (page === "evolution") loadEvolution();
  if (page === "logs") loadSceneLogs(false);
  if (page === "settings") {
    loadBackups();
    loadMcp();
  }
  if (page === "chat") { chatLoadHistory().then(() => chatResumeIfAny()); }
  if (page === "dashboard") renderDashboard();
};

$$("#sb-nav .nav-item").forEach((btn) => {
  btn.addEventListener("click", () => navTo(btn.dataset.page));
});

// ---------------------------------------------------------------- 状态与连接
async function loadHomes(silent = false) {
  try {
    const res = await api("/api/xiaomi/homes");
    const items = res.items || [];
    // ⚠️ 家庭名来自云端，是不可信文本。属性值和文本节点都要转义 ——
    // 名字里一个引号就能逃逸出 data-name="" 并注入属性（例如 onerror=）。
    $("#home-select").innerHTML = items.map((h) => `<option value="${esc(h.id)}" data-name="${esc(h.name)}">${esc(h.name || h.id)} (${esc(h.id)})</option>`).join("") || `<option value="">未发现家庭</option>`;
    homesLoaded = true;
  } catch (e) { if (!silent) toast(e.message, "error"); }
}

async function loadHubs(silent = false) {
  try {
    const res = await api("/api/xiaomi/hubs");
    const items = res.items || [];
    // 网关名同样来自云端，属性值必须转义（理由同 loadHomes）
    $("#hub-select").innerHTML = items.map((h) => `<option value="${esc(h.did)}" data-ip="${esc(h.localip || "")}">${esc(h.name)} (${esc(h.did)})${h.localip ? " · " + esc(h.localip) : ""}</option>`).join("") || `<option value="">未发现中枢网关</option>`;
    if (items.length && !$("#gw-host").value.trim() && items[0].localip) {
      $("#gw-host").placeholder = `已自动识别：${items[0].localip}`;
    }
    hubsLoaded = true;
  } catch (e) { if (!silent) toast(e.message, "error"); }
}

async function refreshStatus() {
  try {
    const st = await api("/api/xiaomi/status");
    $("#sb-cloud-dot").className = `dot ${st.logged_in ? "ok" : ""}`;
    $("#sb-cloud-txt").textContent = st.logged_in ? `米家：${st.user_id}` : "米家：未登录";
    $("#sb-gw-dot").className = `dot ${st.gateway.connected ? "ok" : ""}`;
    $("#sb-gw-txt").textContent = st.gateway.connected ? `中枢：${st.gateway.host}` : "中枢：未连接";

    const cBanner = $("#cloud-login-state");
    if (st.logged_in) {
      cBanner.innerHTML = `${icon("check")}已登录米家账号（ID: ${esc(st.user_id)}）`;
      cBanner.className = "state-banner ok";
      $("#btn-qr").textContent = "重新扫码";
      $("#btn-qr").className = "btn";
      $("#btn-logout").classList.remove("hidden");
      if (!homesLoaded) loadHomes(true);
      if (!hubsLoaded) loadHubs(true);
    } else {
      cBanner.textContent = "尚未登录米家账号";
      cBanner.className = "state-banner muted";
      $("#btn-qr").textContent = "获取登录二维码";
      $("#btn-qr").className = "btn primary";
      $("#btn-logout").classList.add("hidden");
    }

    const gBanner = $("#gw-conn-state");
    if (st.gateway.connected) {
      gBanner.innerHTML = `${icon("check")}已连接中枢网关 ${esc(st.gateway.host)}:${esc(st.gateway.port)}（DID: ${esc(st.gateway.hub_did || "-")}）`;
      gBanner.className = "state-banner ok";
      $("#btn-connect-gw").textContent = "重新连接";
      $("#btn-connect-gw").className = "btn";
    } else {
      gBanner.textContent = st.gateway.detail || "中枢网关尚未连接";
      gBanner.className = "state-banner muted";
      $("#btn-connect-gw").textContent = "连接中枢网关";
      $("#btn-connect-gw").className = "btn primary";
    }

    $("#dash-setup-banner").classList.toggle("hidden", !!(st.logged_in && st.gateway.connected));
  } catch (e) { console.warn(e); }
}

// ---------------------------------------------------------------- 设备与校准
async function loadProfile() {
  const p = await api("/api/home/profile");
  currentProfile = p.scanned ? p : null;
  // 设备变了，可视化编排的能力目录得重新拉
  builderCatalog = null;
  renderDevicesTable();
  // 设备列表变了，可视化编排里的下拉要跟着刷新（目录变了，整行重绘更稳）
  if (typeof builderCatalog !== "undefined" && builderCatalog) {
    try {
      loadBuilderCatalog(true).then(() => {
        $$("#b-triggers .builder-row").forEach((r) => paintTriggerRow(r));
        $$("#b-conditions .builder-row").forEach((r) => paintConditionRow(r));
        $$("#b-actions .builder-row").forEach((r) => paintActionRow(r));
      });
    } catch (_) {}
  }
  renderDashboard();
}

function renderDevicesTable() {
  const wrap = $("#devices-table-wrap");
  if (!currentProfile) {
    wrap.innerHTML = `<p class="hint">尚未扫描设备，请先连接中枢网关或点击上方「扫描全屋设备」。</p>`;
    return;
  }
  const qs = currentProfile.calibration_questions || [];
  const calBanner = $("#cal-banner");
  if (qs.length) {
    calBanner.classList.remove("hidden");
    calBanner.innerHTML = `<div class="alert-banner" style="margin-bottom:0"><span>发现 <strong>${qs.length}</strong> 台设备可做用途校准（不校准也能创建自动化）</span><button class="btn" onclick="$('#cal-detail-list').classList.toggle('hidden')">展开/收起</button></div>
      <div id="cal-detail-list" class="list-stack hidden" style="margin-top:8px">${qs.map((q) => `
        <div class="item-row">
          <div><strong>${esc(q.room_name)} · ${esc(q.device_name)}</strong><div class="hint">${esc(q.question)}</div></div>
          <div class="actions">${q.options.map((o) => `<button class="btn" data-cal-did="${esc(q.did)}" data-cal-field="${esc(q.field)}" data-cal-val="${esc(o.value)}" onclick="submitCal(this.dataset.calDid,this.dataset.calField,this.dataset.calVal)">${esc(o.label)}</button>`).join("")}</div>
        </div>`).join("")}</div>`;
  } else {
    calBanner.classList.add("hidden");
  }

  const rooms = Object.keys(currentProfile.rooms || {});
  const rSel = $("#dev-room-filter");
  const curRoom = rSel.value || "all";
  rSel.innerHTML = `<option value="all">全部房间 (${rooms.length})</option>` + rooms.map((r) => `<option value="${esc(r)}">${esc(r)}</option>`).join("");
  rSel.value = curRoom;

  const kw = ($("#dev-search").value || "").trim().toLowerCase();
  const devs = (currentProfile.devices || []).filter((d) => {
    if (curRoom !== "all" && d.room_name !== curRoom) return false;
    if (kw && !`${d.name} ${d.model} ${d.did}`.toLowerCase().includes(kw)) return false;
    return true;
  });

  wrap.innerHTML = `
    <table class="data-table">
      <thead><tr><th>设备名称</th><th>房间</th><th>角色</th><th>接入侧</th><th>状态</th></tr></thead>
      <tbody>
        ${devs.map((d) => `
          <tr>
            <td><strong>${esc(d.name)}</strong><div class="muted" style="font-size:11px">${esc(d.model || d.did)}</div></td>
            <td>${esc(d.room_name)}</td>
            <td><span class="pill">${esc(roleZh(d.role))}</span></td>
            <td>${d.in_gateway && d.in_cloud ? "中枢 + 云端" : (d.in_gateway ? "中枢本地" : "仅云端")}</td>
            <td><span class="pill ${d.online ? "ok" : "muted"}">${d.online ? "在线" : "离线"}</span></td>
          </tr>`).join("")}
      </tbody>
    </table>`;
}

$("#dev-room-filter").addEventListener("change", renderDevicesTable);
$("#dev-search").addEventListener("input", renderDevicesTable);

window.submitCal = async (did, field, val) => {
  try {
    await api("/api/home/calibrate", { method: "POST", body: JSON.stringify({ did, [field]: val }) });
    toast("校准已保存", "ok");
    await loadProfile();
  } catch (e) { toast(e.message, "error"); }
};

$("#btn-qr").addEventListener("click", async () => {
  try {
    const res = await api("/api/xiaomi/qr", { method: "POST" });
    $("#qr-img").src = res.qr;
    $("#qr-box").classList.remove("hidden");
    toast("请用米家 App 扫码", "info");
    const waitRes = await api("/api/xiaomi/qr/wait", { method: "POST", body: JSON.stringify({ lp: res.lp, timeout: 120 }) });
    $("#qr-box").classList.add("hidden");
    toast(`登录成功：${waitRes.userId}`, "ok");
    // 后端在扫码成功时会顺手尝试接管中枢网关，结果在 auto_link 里。
    // 把这一步的结果明确讲出来 —— 静默成功或静默失败都会让用户不知道下一步做什么。
    const al = waitRes.auto_link || null;
    if (al) {
      if (al.connected) {
        toast(al.skipped ? al.message : "已自动连接中枢网关", "ok");
      } else if (al.skipped) {
        toast(al.message || "未自动连接中枢网关", "info");
      } else {
        toast(`登录成功，但中枢未连上：${al.message || "未知原因"}`, "error");
      }
    }
    hubsLoaded = false;
    await refreshStatus();
    await loadHubs(true);
    await loadOverview();
  } catch (e) { toast(e.message, "error"); }
});

$("#btn-logout").addEventListener("click", async () => {
  await api("/api/xiaomi/logout", { method: "POST" });
  hubsLoaded = false; homesLoaded = false;
  toast("已退出登录", "info");
  await refreshStatus();
});

$("#btn-load-hubs").addEventListener("click", () => { loadHomes(true); loadHubs(false); });

async function doScanHome() {
  const hSel = $("#home-select");
  const hOpt = hSel.options[hSel.selectedIndex];
  await api("/api/home/scan", { method: "POST", body: JSON.stringify({ home_id: hSel.value || "", home_name: hOpt ? (hOpt.dataset.name || "") : "" }) });
  await loadProfile();
}

$("#home-select").addEventListener("change", async () => {
  try { await doScanHome(); toast("已切换家庭并扫描", "ok"); } catch (e) { toast(e.message, "error"); }
});

$("#btn-connect-gw").addEventListener("click", async () => {
  const btn = $("#btn-connect-gw");
  btn.disabled = true; btn.textContent = "正在连接…";
  try {
    const sel = $("#hub-select");
    const opt = sel.options[sel.selectedIndex];
    const host = $("#gw-host").value.trim() || (opt ? opt.dataset.ip || "" : "");
    await api("/api/gateway/connect", { method: "POST", body: JSON.stringify({ hub_did: sel.value, host }) });
    await refreshStatus();
    await doScanHome();
    await loadOverview();
    toast("中枢连接与设备扫描完成", "ok");
  } catch (e) {
    toast(e.message, "error");
    await refreshStatus();
  } finally { btn.disabled = false; }
});

$("#btn-scan-home").addEventListener("click", async () => {
  try { await doScanHome(); toast("全屋设备扫描完成", "ok"); } catch (e) { toast(e.message, "error"); }
});

// ---------------------------------------------------------------- 新建自动化 Studio（AI 主导 + 无限扩展编排）
$$("#studio-mode-group .seg").forEach((btn) => {
  btn.addEventListener("click", () => {
    $$("#studio-mode-group .seg").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const isAi = btn.dataset.mode === "ai";
    $("#studio-ai-pane").classList.toggle("hidden", !isAi);
    $("#studio-builder-pane").classList.toggle("hidden", isAi);

    // 运行方式的两组按钮跟着切：
    // AI 模式可以「让它自己选」，可视化编排必须由用户明确指定落点 ——
    // 因为可视化编排的设备列表本身就是按落点过滤的，
    // 没有落点就不知道该列哪些设备。
    $("#placement-group").classList.toggle("hidden", !isAi);
    $("#placement-group-builder").classList.toggle("hidden", isAi);
    if (!isAi && selectedPlacement === "auto") {
      // 从 AI 模式带着 auto 切过来：auto 在可视化里没有对应项，
      // 默认落到中枢（最常见的场景），并同步按钮高亮。
      selectedPlacement = "gateway_only";
      $$("#placement-group-builder .seg").forEach((b) =>
        b.classList.toggle("active", b.dataset.val === "gateway_only"));
    }
    const h = $("#placement-hint");
    if (h) h.textContent = PLACEMENT_HINTS[selectedPlacement] || "";

    if (!isAi) {
      // 切到可视化编排：按当前落点重新拿设备目录，再重绘已有行。
      // force=true 是必须的 —— 落点变了，设备清单就变了。
      loadBuilderCatalog(true).then(() => {
        $$("#b-triggers .builder-row").forEach(paintTriggerRow);
        $$("#b-conditions .builder-row").forEach(paintConditionRow);
        $$("#b-actions .builder-row").forEach(paintActionRow);
      });
    }
  });
});

const PLACEMENT_HINTS = {
  auto: "系统会根据设备接在哪一侧，自动选最快最稳的方式。不懂就别改。",
  gateway_only: "全部在中枢网关本地跑，断网也能用。设备列表只显示中枢网关能探测到的设备；小爱播报、手机通知这类必须联网的动作做不到，会拦住并告诉你原因。",
  mihome_only: "全部走米家云端。能用手机定位和小爱播报，设备列表只显示米家云端能控的设备；比本地慢，且云端对触发频率有限制。",
};

// 两组按钮共用同一套逻辑（AI 模式 3 个、可视化模式 2 个）
function bindPlacementGroup(sel) {
  $$(`${sel} .seg`).forEach((btn) => {
    btn.addEventListener("click", () => {
      $$(`${sel} .seg`).forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      selectedPlacement = btn.dataset.val;
      const h = $("#placement-hint");
      if (h) h.textContent = PLACEMENT_HINTS[selectedPlacement] || "";
      // 可视化编排下改落点 = 换设备清单，必须重新拉目录
      const builderVisible = !$("#studio-builder-pane").classList.contains("hidden");
      if (builderVisible) {
        loadBuilderCatalog(true).then(() => {
          $$("#b-triggers .builder-row").forEach(paintTriggerRow);
          $$("#b-conditions .builder-row").forEach(paintConditionRow);
          $$("#b-actions .builder-row").forEach(paintActionRow);
        });
      }
    });
  });
}
bindPlacementGroup("#placement-group");
bindPlacementGroup("#placement-group-builder");

window.fillPrompt = (txt) => { $("#ai-prompt").value = txt; };

function deviceOptionsHtml(filterFn) {
  if (!currentProfile) return `<option value="">-- 请先扫描设备 --</option>`;
  const devs = (currentProfile.devices || []).filter(filterFn || (() => true));
  const list = devs.length ? devs : (currentProfile.devices || []);
  return list.map((d) => `<option value="${esc(d.did)}">${esc(d.room_name)} · ${esc(d.name)} (${esc(d.role)})</option>`).join("");
}

function globalVarOptionsHtml() {
  const gvars = varsCache.filter((v) => v.is_global);
  if (!gvars.length) return `<option value="">-- 暂无全局变量 --</option>`;
  return gvars.map((v) => `<option value="${esc(v.id)}" data-name="${esc(v.name)}">${esc(v.name)} (${esc(v.id)})</option>`).join("");
}

function parseVal(raw) {
  const s = String(raw ?? "").trim();
  if (s === "true") return true;
  if (s === "false") return false;
  if (s !== "" && !Number.isNaN(Number(s))) return Number(s);
  return s;
}

// ================================================================ 可视化自由编排（新版）
// 设计原则：普通人只知道「哪台设备」和「要它干什么」，不知道 siid/piid。
// 所以这里先拉 /api/builder/catalog 拿到「可触发设备」「可执行设备」两个清单，
// 每个设备都已经带好了人类语言的动作与状态（后端 capabilities.py 推导），
// 前端只负责「选设备 → 选动作 → 选值」。
let builderCatalog = null;

async function loadBuilderCatalog(force) {
  // 缓存要带上落点：换了运行方式设备清单就不同，不能复用旧缓存
  const want = selectedPlacement === "auto" ? "auto" : selectedPlacement;
  if (builderCatalog && !force && builderCatalog._placement === want) return builderCatalog;
  const hint = $("#builder-hint");
  const hintText = $("#builder-hint-text");
  try {
    const cat = await api(`/api/builder/catalog?placement=${encodeURIComponent(want)}`);
    if (!cat.ready) {
      builderCatalog = null;
      if (hint) { hint.classList.remove("hidden"); hintText.textContent = cat.message || "设备目录未就绪"; }
      return null;
    }
    cat._placement = want;
    builderCatalog = cat;
    if (hint) hint.classList.add("hidden");
    return cat;
  } catch (e) {
    builderCatalog = null;
    if (hint) { hint.classList.remove("hidden"); hintText.textContent = "加载设备目录失败：" + e.message; }
    return null;
  }
}

/* 设备下拉：按房间分组 */
function devOptions(list, placeholder) {
  if (!list || !list.length) return `<option value="">（没有可用设备）</option>`;
  const byRoom = {};
  for (const d of list) {
    const r = d.room || "未分配房间";
    (byRoom[r] = byRoom[r] || []).push(d);
  }
  let html = `<option value="">${placeholder || "选择设备…"}</option>`;
  for (const room of Object.keys(byRoom).sort()) {
    html += `<optgroup label="${esc(room)}">`;
    for (const d of byRoom[room]) {
      // 三种标记：不向中枢上报 / 离线 / 米家场景没开放它的某些能力
      let flag = d.unreported ? "（不上报）" : (d.online ? "" : "（离线）");
      if (!flag && (d.dropped_by_cloud || []).length) flag = "（能力受限）";
      html += `<option value="${esc(d.did)}">${esc(d.name)}${flag}</option>`;
    }
    html += `</optgroup>`;
  }
  return html;
}

function findDev(did, list) {
  return (list || []).find((d) => String(d.did) === String(did)) || null;
}

/* 值输入控件：按动作/状态的 kind 渲染，不再让人手填属性号 */
function valueControl(kind, options, valueMap, opts) {
  const o = opts || {};
  // 固定值动作（如窗帘「完全打开」=100）：没有可填的东西，直接只读展示。
  // 早期不给这条分支的话，会渲染成默认 0 的数字框 → 用户选「完全打开」实际下发 0（窗帘全关）。
  if (o.fixedValue !== undefined && o.fixedValue !== null) {
    return `<span class="f-fixed hint" data-fixed="${esc(String(o.fixedValue))}"
      style="padding:5px 9px;border:1px dashed var(--border);border-radius:7px">${esc(String(o.fixedValue))}（固定）</span>`;
  }
  if (kind === "bool") {
    let a = "打开", b = "关闭";
    if (valueMap && (valueMap["true"] || valueMap[true])) {
      a = valueMap["true"] || valueMap[true];
      b = valueMap["false"] || valueMap[false];
    }
    return `<select class="f-value" style="max-width:150px">
      <option value="true">${esc(a)}</option><option value="false">${esc(b)}</option></select>`;
  }
  if (kind === "enum" && options && options.length) {
    return `<select class="f-value" style="max-width:220px">${options
      .map((x) => `<option value="${esc(x.value)}">${esc(x.label)}</option>`).join("")}</select>`;
  }
  if (kind === "text") {
    return `<input class="f-value f-text" type="text" placeholder="要说的话" style="min-width:200px" />`;
  }
  // 事件型（遥控器按键）：没有值可填，按一下就是「发生了」。
  // 不给这条分支会掉进下面的 number，渲染成数字框让用户填 0/1，看不懂。
  if (kind === "event") {
    return `<span class="f-fixed hint" data-event="1"
      style="padding:5px 9px;border:1px dashed var(--border);border-radius:7px">按下即触发</span>`;
  }
  // number
  if (o.operator) {
    return `<select class="f-op" style="max-width:64px"><option value="=">=</option><option value="<">&lt;</option><option value=">">&gt;</option><option value="<=">&lt;=</option><option value=">=">&gt;=</option></select>
      <input class="f-value" type="number" value="${o.defaultVal ?? 0}" style="max-width:96px" />`;
  }
  return `<input class="f-value" type="number" value="${o.defaultVal ?? 0}" placeholder="数值" style="max-width:110px" />`;
}

/* 一行「触发」 */
function buildTriggerRow() {
  const row = document.createElement("div");
  row.className = "builder-row";
  row.innerHTML = `
    <div class="builder-fields">
      <select class="b-ttype" style="max-width:170px">
        <option value="device">设备状态变化</option>
        <option value="schedule">每天定时</option>
        <option value="var_change">中枢变量变化</option>
        <option value="geofence">手机离开/回家</option>
      </select>
      <div class="builder-fields b-sub" style="flex:1"></div>
    </div>
    <button class="btn ghost b-del" title="删除这行"><svg class="ic" viewBox="0 0 24 24"><use href="#i-x"/></svg></button>`;
  row.querySelector(".b-del").addEventListener("click", () => row.remove());
  const sel = row.querySelector(".b-ttype");
  sel.addEventListener("change", () => paintTriggerRow(row));
  $("#b-triggers").appendChild(row);
  paintTriggerRow(row);
}

function paintTriggerRow(row) {
  const cat = builderCatalog;
  const sub = row.querySelector(".b-sub");
  const t = row.querySelector(".b-ttype").value;
  if (!cat) { sub.innerHTML = `<span class="hint">设备目录未加载</span>`; return; }

  if (t === "schedule") {
    sub.innerHTML = `<span class="hint">每天</span>
      <input class="f-time" type="time" value="08:00" style="max-width:120px" />
      <span class="hint">触发</span>`;
    return;
  }
  if (t === "var_change") {
    sub.innerHTML = `<select class="f-vid" style="min-width:200px">${globalVarOptionsHtml()}</select>
      <span class="hint">的值发生变化</span>`;
    return;
  }
  if (t === "geofence") {
    sub.innerHTML = `<select class="f-mode" style="max-width:170px">
      <option value="away">手机离开家</option><option value="home">手机回到家</option></select>`;
    return;
  }
  // 设备
  sub.innerHTML = `
    <select class="f-did" style="min-width:180px">${devOptions(cat.trigger_devices, "选择设备…")}</select>
    <select class="f-cap" style="min-width:150px"><option value="">选择看什么…</option></select>
    <select class="f-cmp" style="max-width:64px"><option value="=">变成</option><option value="!=">不是</option></select>
    <span class="f-valwrap"></span>
    <span class="hint">并持续</span>
    <input class="f-last" type="number" min="0" value="0" style="max-width:80px" title="保持多少秒才算数，0 表示立即" />
    <span class="hint">秒</span>`;

  const didSel = sub.querySelector(".f-did");
  const capSel = sub.querySelector(".f-cap");
  const valWrap = sub.querySelector(".f-valwrap");
  const cmpSel = sub.querySelector(".f-cmp");

  const paintCaps = () => {
    const d = findDev(didSel.value, cat.trigger_devices);
    capSel.innerHTML = d
      ? d.triggers.map((x, i) => `<option value="${i}">${esc(x.label)}</option>`).join("")
      : `<option value="">选择看什么…</option>`;
    paintVal();
  };
  const paintVal = () => {
    const d = findDev(didSel.value, cat.trigger_devices);
    const cap = d && d.triggers[Number(capSel.value || 0)];
    if (!cap) { valWrap.innerHTML = ""; return; }
    const isNum = cap.kind === "number";
    const isEnum = cap.kind === "enum";
    cmpSel.style.display = (isNum || isEnum) ? "none" : "";
    valWrap.innerHTML = valueControl(cap.kind, cap.options, cap.value_map, {});
    // 离线设备能配出来，但真部署到云端时很可能建不成 ——
    // 当场提示，别等用户点完部署才看到一个英文报错。
    const offlineHint = d && !d.online
      ? `<div class="hint" style="color:var(--warn);margin-top:6px">⚠️ 「${esc(d.name)}」当前离线，自动化可以建，但触发要等它重新上线才会生效。</div>`
      : "";
    if (offlineHint) valWrap.insertAdjacentHTML("beforeend", offlineHint);
  };
  didSel.addEventListener("change", paintCaps);
  capSel.addEventListener("change", paintVal);
  paintCaps();
}

/* 一行「附加条件」 */
function buildConditionRow() {
  const row = document.createElement("div");
  row.className = "builder-row";
  row.innerHTML = `
    <div class="builder-fields">
      <select class="b-ctype" style="max-width:170px">
        <option value="device">设备当前状态</option>
        <option value="time_range">只在某个时间段内</option>
        <option value="var">中枢变量满足</option>
      </select>
      <div class="builder-fields b-sub" style="flex:1"></div>
    </div>
    <button class="btn ghost b-del"><svg class="ic" viewBox="0 0 24 24"><use href="#i-x"/></svg></button>`;
  row.querySelector(".b-del").addEventListener("click", () => row.remove());
  const sel = row.querySelector(".b-ctype");
  sel.addEventListener("change", () => paintConditionRow(row));
  $("#b-conditions").appendChild(row);
  paintConditionRow(row);
}

function paintConditionRow(row) {
  const cat = builderCatalog;
  const sub = row.querySelector(".b-sub");
  const t = row.querySelector(".b-ctype").value;
  if (!cat) { sub.innerHTML = `<span class="hint">设备目录未加载</span>`; return; }

  if (t === "time_range") {
    sub.innerHTML = `<span class="hint">从</span><input class="f-start" type="time" value="18:00" style="max-width:110px" />
      <span class="hint">到</span><input class="f-end" type="time" value="23:30" style="max-width:110px" />`;
    return;
  }
  if (t === "var") {
    sub.innerHTML = `<select class="f-vid" style="min-width:200px">${globalVarOptionsHtml()}</select>
      <select class="f-op" style="max-width:64px"><option value="=">=</option><option value="!=">!=</option></select>
      <input class="f-value" type="text" style="max-width:110px" />`;
    return;
  }
  sub.innerHTML = `
    <select class="f-did" style="min-width:180px">${devOptions(cat.trigger_devices, "选择设备…")}</select>
    <select class="f-cap" style="min-width:150px"></select>
    <span class="f-valwrap"></span>`;
  const didSel = sub.querySelector(".f-did");
  const capSel = sub.querySelector(".f-cap");
  const valWrap = sub.querySelector(".f-valwrap");
  const paint = () => {
    const d = findDev(didSel.value, cat.trigger_devices);
    capSel.innerHTML = d ? d.triggers.map((x, i) => `<option value="${i}">${esc(x.label)}</option>`).join("") : "";
    const cap = d && d.triggers[Number(capSel.value || 0)];
    valWrap.innerHTML = cap ? valueControl(cap.kind, cap.options, cap.value_map, { operator: cap.kind === "number" }) : "";
  };
  didSel.addEventListener("change", paint);
  capSel.addEventListener("change", paint);
  paint();
}

/* 一行「执行动作」 */
function buildActionRow() {
  const row = document.createElement("div");
  row.className = "builder-row";
  row.innerHTML = `
    <div class="builder-fields">
      <select class="b-atype" style="max-width:170px">
        <option value="device">控制设备</option>
        <option value="speaker_tts">让小爱说话</option>
        <option value="cloud_push">给手机发通知</option>
        <option value="var_set">设置中枢变量</option>
      </select>
      <div class="builder-fields b-sub" style="flex:1"></div>
    </div>
    <button class="btn ghost b-del"><svg class="ic" viewBox="0 0 24 24"><use href="#i-x"/></svg></button>`;
  row.querySelector(".b-del").addEventListener("click", () => row.remove());
  const sel = row.querySelector(".b-atype");
  sel.addEventListener("change", () => paintActionRow(row));
  $("#b-actions").appendChild(row);
  paintActionRow(row);
}

function paintActionRow(row) {
  const cat = builderCatalog;
  const sub = row.querySelector(".b-sub");
  const t = row.querySelector(".b-atype").value;
  if (!cat) { sub.innerHTML = `<span class="hint">设备目录未加载</span>`; return; }

  if (t === "speaker_tts") {
    sub.innerHTML = `<select class="f-did" style="min-width:170px">${devOptions(cat.action_devices.filter(d => d.role === "speaker"), "选择音箱…")}</select>
      <span class="hint">说：</span><input class="f-text" type="text" placeholder="例如：该关灯啦" style="min-width:220px" />`;
    return;
  }
  if (t === "cloud_push") {
    sub.innerHTML = `<span class="hint">通知内容：</span><input class="f-text" type="text" placeholder="例如：无人，已关灯" style="min-width:240px" />`;
    return;
  }
  if (t === "var_set") {
    sub.innerHTML = `<select class="f-vid" style="min-width:200px">${globalVarOptionsHtml()}</select>
      <span class="hint">设为</span><input class="f-value" type="text" style="max-width:120px" />`;
    return;
  }
  sub.innerHTML = `
    <select class="f-did" style="min-width:180px">${devOptions(cat.action_devices, "选择设备…")}</select>
    <select class="f-cap" style="min-width:150px"></select>
    <span class="f-valwrap"></span>
    <span class="hint">延时</span>
    <input class="f-delay" type="number" min="0" value="0" style="max-width:80px" />
    <span class="hint">秒</span>`;
  const didSel = sub.querySelector(".f-did");
  const capSel = sub.querySelector(".f-cap");
  const valWrap = sub.querySelector(".f-valwrap");
  const paint = () => {
    const d = findDev(didSel.value, cat.action_devices);
    capSel.innerHTML = d ? d.actions.map((x, i) => `<option value="${i}">${esc(x.label)}</option>`).join("") : "";
    const cap = d && d.actions[Number(capSel.value || 0)];
    valWrap.innerHTML = cap
      ? valueControl(cap.kind, cap.options, cap.value_map, { fixedValue: cap.fixed_value })
      : "";
  };
  didSel.addEventListener("change", paint);
  capSel.addEventListener("change", paint);
  paint();
}

window.addTriggerRow = buildTriggerRow;
window.addConditionRow = buildConditionRow;
window.addActionRow = buildActionRow;

/* 从新表单收集 spec */
function collectBuilderSpec() {
  const cat = builderCatalog;
  const name = $("#b-name").value.trim() || "自定义智能联动";
  const triggers = [];
  for (const r of $$("#b-triggers .builder-row")) {
    const t = r.querySelector(".b-ttype").value;
    if (t === "schedule") {
      triggers.push({ kind: "schedule", time_hhmm: r.querySelector(".f-time").value || "08:00" });
    } else if (t === "var_change") {
      const s = r.querySelector(".f-vid");
      triggers.push({ kind: "var_change", scope: "global", id: s.value, name: s.options[s.selectedIndex]?.dataset.name || s.value });
    } else if (t === "geofence") {
      triggers.push({ kind: "geofence", mode: r.querySelector(".f-mode").value });
    } else {
      const d = findDev(r.querySelector(".f-did").value, cat?.trigger_devices);
      const cap = d && d.triggers[Number(r.querySelector(".f-cap").value || 0)];
      if (!d || !cap) continue;
      const raw = r.querySelector(".f-value")?.value ?? "";
      const isBool = cap.kind === "bool";
      triggers.push({
        kind: "device_prop",
        did: d.did, siid: cap.siid, piid: cap.piid,
        operator: isBool ? "=" : (r.querySelector(".f-cmp")?.value || "="),
        value: isBool ? raw === "true" : parseVal(raw),
        last_sec: Number(r.querySelector(".f-last").value || 0),
      });
    }
  }

  const conditions = [];
  for (const r of $$("#b-conditions .builder-row")) {
    const t = r.querySelector(".b-ctype").value;
    if (t === "time_range") {
      conditions.push({ kind: "time_range", start_hhmm: r.querySelector(".f-start").value, end_hhmm: r.querySelector(".f-end").value });
    } else if (t === "var") {
      const s = r.querySelector(".f-vid");
      conditions.push({ kind: "var", scope: "global", id: s.value, name: s.options[s.selectedIndex]?.dataset.name || s.value,
                        operator: r.querySelector(".f-op").value, value: parseVal(r.querySelector(".f-value").value) });
    } else {
      const d = findDev(r.querySelector(".f-did").value, cat?.trigger_devices);
      const cap = d && d.triggers[Number(r.querySelector(".f-cap").value || 0)];
      if (!d || !cap) continue;
      const raw = r.querySelector(".f-value")?.value ?? "";
      conditions.push({
        kind: "device_prop", did: d.did, siid: cap.siid, piid: cap.piid,
        operator: cap.kind === "bool" ? "=" : (r.querySelector(".f-op")?.value || "="),
        value: cap.kind === "bool" ? raw === "true" : parseVal(raw),
      });
    }
  }

  const actions = [];
  for (const r of $$("#b-actions .builder-row")) {
    const t = r.querySelector(".b-atype").value;
    if (t === "speaker_tts") {
      actions.push({ kind: "speaker_tts", did: r.querySelector(".f-did").value, text: r.querySelector(".f-text").value.trim() || "提醒" });
    } else if (t === "cloud_push") {
      actions.push({ kind: "cloud_push", text: r.querySelector(".f-text").value.trim() || "自动化通知" });
    } else if (t === "var_set") {
      const s = r.querySelector(".f-vid");
      actions.push({ kind: "var_set", scope: "global", id: s.value, name: s.options[s.selectedIndex]?.dataset.name || s.value,
                     value: parseVal(r.querySelector(".f-value").value) });
    } else {
      const d = findDev(r.querySelector(".f-did").value, cat?.action_devices);
      const cap = d && d.actions[Number(r.querySelector(".f-cap").value || 0)];
      if (!d || !cap) continue;
      const fixedEl = r.querySelector(".f-fixed");
      const raw = fixedEl
        ? fixedEl.dataset.fixed
        : (r.querySelector(".f-value")?.value ?? "");
      const val = fixedEl
        ? parseVal(raw)
        : (cap.kind === "bool" ? raw === "true" : parseVal(raw));
      actions.push({
        kind: "device_prop", did: d.did, siid: cap.siid, piid: cap.piid,
        value: val,
        delay_sec: Number(r.querySelector(".f-delay")?.value || 0),
      });
    }
  }

  return {
    name,
    preferred_placement: selectedPlacement,
    trigger_logic: $("#b-trig-logic").value,
    condition_logic: $("#b-cond-logic").value,
    triggers, conditions, actions,
  };
}


$("#btn-builder-compile").addEventListener("click", async () => {
  try {
    // collectBuilderSpec() 里已经带了 preferred_placement（可视化编排的落点
    // 一定是明确值，不会是 auto），编译出的图和用户看到的设备清单一致。
    const spec = collectBuilderSpec();
    const res = await api("/api/plan/compile", { method: "POST", body: JSON.stringify(spec) });
    showPreview(res.plan, res.validation);
    toast("编排编译完成，请在右侧核对后部署", "ok");
  } catch (e) {
    showCreateFailure(e.message, "编排编译失败");
  }
});

$("#btn-ai-plan").addEventListener("click", async () => {
  const prompt = $("#ai-prompt").value.trim();
  if (!prompt) return toast("请输入自动化需求", "error");
  const btn = $("#btn-ai-plan");
  btn.disabled = true; btn.textContent = "AI 规划中…";
  try {
    const res = await api("/api/plan/generate", {
      method: "POST",
      body: JSON.stringify({ prompt, preferred_placement: selectedPlacement, use_variables: $("#use-vars-toggle").checked }),
    });
    const cBox = $("#clarify-box");
    if (res.status === "clarify") {
      // question / options 都是 AI 生成的**不可信文本**，绝不能拼进 innerHTML。
      // 早先用 `o.replace(/'/g,"")` 只挡了单引号，双引号能直接冲出 onclick 属性边界
      // 注入任意脚本。这里改成 DOM 构建 + addEventListener，从根上避免。
      cBox.classList.remove("hidden");
      cBox.innerHTML = "";
      const q = document.createElement("strong");
      q.textContent = res.question || "请确认以下细节：";
      cBox.appendChild(q);
      const acts = document.createElement("div");
      acts.className = "actions";
      for (const o of res.options || []) {
        const b = document.createElement("button");
        b.className = "btn";
        b.textContent = String(o);
        b.addEventListener("click", () => pickClarify(String(o)));
        acts.appendChild(b);
      }
      cBox.appendChild(acts);
      return;
    }
    cBox.classList.add("hidden");
    if (res.status === "ready") {
      showPreview(res.plan, res.validation);
      toast("AI 方案已生成", "ok");
    } else {
      showCreateFailure(res.error || "生成失败", "方案生成失败");
    }
  } catch (e) {
    showCreateFailure(e.message, "方案生成失败");
  }
  finally { btn.disabled = false; btn.textContent = "生成方案预览 →"; }
});

window.pickClarify = (opt) => {
  $("#ai-prompt").value = `${$("#ai-prompt").value.trim()}（补充：${opt}）`;
  $("#btn-ai-plan").click();
};

function showPreview(plan, val) {
  currentPlan = plan;
  const s = plan.human_summary || {};
  $("#preview-empty").classList.add("hidden");
  $("#preview-ready").classList.remove("hidden");
  const badge = $("#preview-badge");
  badge.textContent = val.ok ? "校验通过" : "校验未通过";
  badge.className = `pill ${val.ok ? "ok" : "warn"}`;

  // 变量名和 AI 的决策说明都是不可信文本（AI 会引用用户原话），必须转义
  const varsHtml = (s.variables || []).length
    ? `<div class="detail-sec"><h4>引用中枢变量</h4><div>${esc((s.variables || []).join("、"))}</div></div>`
    : "";
  const reasonHtml = (plan.blueprint || {}).reason
    ? `<div class="hint">决策说明：${esc(plan.blueprint.reason)}</div>`
    : "";

  // 新方案生成了，上一次的部署失败提示就不再适用
  const failBox = $("#deploy-fail");
  if (failBox) failBox.classList.add("hidden");

  $("#preview-body").innerHTML = `
    <div style="margin-bottom:10px">
      <strong style="font-size:15px">${esc(plan.name)}</strong>
      <span class="pill ok" style="margin-left:6px">${esc(s.placement_label || plan.placement)}</span>
    </div>
    <div class="detail-sec"><h4>触发条件</h4><div>${esc(s.trigger || "-")}</div></div>
    <div class="detail-sec"><h4>附加条件</h4><div>${esc(s.condition || "-")}</div></div>
    <div class="detail-sec"><h4>执行动作</h4><div>${esc(s.action || "-")}</div></div>
    ${varsHtml}
    ${reasonHtml}
    ${val.ok ? "" : `<div class="state-banner" style="border-color:var(--danger);color:var(--danger)">${icon("x")} ${esc((val.errors || []).join("；"))}</div>`}
    ${(val.warnings || []).length ? `<div class="state-banner" style="border-color:var(--warn);color:var(--warn)">${icon("sparkle")} ${esc((val.warnings || []).join("；"))}</div>` : ""}
    <details style="margin-top:8px">
      <summary class="hint" style="cursor:pointer">查看底层生成结构（中枢节点 / 米家场景 / 桥梁）</summary>
      <pre class="json-box">${esc(JSON.stringify({ gateway_graph: plan.gateway_graph, mihome_scene: plan.mihome_scene, bridge_binding: plan.bridge_binding }, null, 2))}</pre>
    </details>`;
}

$("#btn-deploy").addEventListener("click", async () => {
  if (!currentPlan) return;
  const btn = $("#btn-deploy");
  btn.disabled = true;
  const oldLabel = btn.textContent;
  btn.textContent = "部署中…";
  try {
    await api("/api/plan/deploy", { method: "POST", body: JSON.stringify({ plan: currentPlan, enable: $("#deploy-enable").checked }) });
    toast("部署成功！", "ok");
    $("#preview-ready").classList.add("hidden");
    $("#preview-empty").classList.remove("hidden");
    $("#preview-badge").textContent = "待生成";
    $("#preview-badge").className = "pill muted";
    await loadOverview();
    navTo("automations");
  } catch (e) {
    // 部署失败不能只弹个 toast 就完事 —— toast 几秒就没了，
    // 用户根本来不及看清原因。这里在预览区留下一条**常驻**的错误横幅，
    // 说清楚三件事：为什么失败、有没有回滚、下一步怎么办。
    showDeployFailure(e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = oldLabel;
  }
});

/**
 * 失败横幅的统一渲染。
 *
 * 为什么不用 toast：失败原因经常是一整句话（网关拒收哪个参数、
 * 哪台设备不支持、米家场景缺什么），toast 几秒就没、宽度也不够。
 * 用户的原话是「创建不了都要在页面进行提示说明原因和回滚」——
 * 所以必须**留在页面上**，直到他主动关掉或重新生成。
 */
function renderFailBanner(box, title, msg, extra) {
  const text = String(msg || "未知错误");
  box.className = "state-banner";
  box.style.borderColor = "var(--danger)";
  box.style.color = "var(--danger)";
  box.innerHTML =
    `<div style="font-weight:600;margin-bottom:6px">${icon("x")} ${esc(title)}</div>` +
    `<div style="margin-bottom:6px;line-height:1.6">${esc(text)}</div>` +
    (extra ? `<div class="muted" style="font-size:12px">${esc(extra)}</div>` : "") +
    `<div style="margin-top:8px"><button class="btn" data-dismiss>知道了</button></div>`;
  box.querySelector("[data-dismiss]").addEventListener("click", () => box.classList.add("hidden"));
  box.classList.remove("hidden");
}

/**
 * 部署失败：明确说清「回滚了没有」。
 *
 * 后端回滚是尽力而为的，所以不能一律说「已回滚」——
 * 得按后端返回的原文判断，否则用户会以为干净了，实际留了半条规则在跑。
 */
function showDeployFailure(msg) {
  const box = $("#deploy-fail");
  if (!box) { toast(msg, "error"); return; }
  const text = String(msg || "未知错误");
  const rollbackFailed = /回滚.*(失败|有问题)|rollback/i.test(text);
  const extra = rollbackFailed
    ? "⚠️ 回滚可能没完成，请到「自动化」页确认有没有残留，必要时手动删除。"
    : "已回滚：网关和米家两边都不会留下这条自动化，你的设备状态没有变化。";
  renderFailBanner(box, "部署失败", text, extra);
  // 部署失败时预览区可能还没展开（比如生成后直接部署），确保它可见
  $("#preview-empty")?.classList.add("hidden");
  $("#preview-ready")?.classList.remove("hidden");
  box.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

/**
 * 创建/生成阶段就失败（编译不过、设备不支持、AI 给不出方案）。
 *
 * 这个阶段还**没有任何东西被写到网关或米家**，所以要明确告诉用户
 * 「什么都没建」，避免他以为留了半条规则去手动排查。
 */
function showCreateFailure(msg, title) {
  let box = $("#deploy-fail");
  if (!box) { toast(msg, "error"); return; }
  renderFailBanner(
    box,
    title || "创建失败",
    msg,
    "没有写入任何地方：网关和米家都还是原样，不需要回滚。改完需求再试一次即可。",
  );
  $("#preview-empty")?.classList.add("hidden");
  $("#preview-ready")?.classList.remove("hidden");
  box.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

// ---------------------------------------------------------------- 自动化全景
$$("#auto-filter-group .seg").forEach((btn) => {
  btn.addEventListener("click", () => {
    $$("#auto-filter-group .seg").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    autoFilter = btn.dataset.filter;
    renderOverviewTable();
  });
});
$("#auto-search").addEventListener("input", renderOverviewTable);
$("#btn-refresh-autos").addEventListener("click", loadOverview);

async function loadOverview() {
  try {
    overviewCache = await api("/api/overview/automations");
    renderOverviewTable();
    renderDashboard();
  } catch (e) { toast(e.message, "error"); }
}

function renderOverviewTable() {
  const kw = ($("#auto-search").value || "").trim().toLowerCase();
  const rows = [];

  if (autoFilter === "all" || autoFilter === "managed") {
    for (const it of overviewCache.managed || []) {
      if (kw && !it.name.toLowerCase().includes(kw)) continue;
      const mid = esc(String(it.id)).replace(/[^\w-]/g, "");
      // 云端核对结果：gone = 用户在米家 App 里手动删了，本地记录还在。
      // 这种不能显示「已启用」，也不能让人点「停用/启用」——
      // 那些操作会去改一个已经不存在的场景，只会报错。
      const gone = it.verify_state === "gone" || it.status === "gone";
      const stateCell = gone
        ? `<span class="pill warn">米家里已删除</span>`
        : `<span class="pill ${it.enabled ? "ok" : "muted"}">${it.enabled ? "已启用" : "已停用"}</span>`;
      const opCell = gone
        ? `<span class="muted" style="font-size:11px">云端已无此场景，可删除本地记录</span>
           <div class="actions" style="margin-top:0">
             <button class="btn danger" onclick="deleteAuto('${mid}')">清理记录</button>
           </div>`
        : `<div class="actions" style="margin-top:0">
            ${it.gateway_gid ? `<button class="btn" onclick="openDetail('gateway','${String(it.gateway_gid).replace(/[^\w.-]/g, "")}')">中枢详情</button>` : ""}
            ${it.mihome_scene_id ? `<button class="btn" onclick="openDetail('mihome','${String(it.mihome_scene_id).replace(/[^\w.-]/g, "")}')">米家详情</button>` : ""}
            <button class="btn" onclick="toggleAuto('${mid}', ${!it.enabled})">${it.enabled ? "停用" : "启用"}</button>
            <button class="btn" onclick="rollbackAuto('${mid}')">回滚</button>
            <button class="btn danger" onclick="deleteAuto('${mid}')">删除</button>
          </div>`;
      rows.push(`<tr>
        <td><strong>${esc(it.name)}</strong><div class="muted" style="font-size:11px">${esc((it.human_summary || {}).action || "")}</div></td>
        <td><span class="pill ok">本工具托管</span> <span class="pill">${esc(it.placement)}</span></td>
        <td>${stateCell}</td>
        <td>${opCell}</td>
      </tr>`);
    }
  }
  if (autoFilter === "all" || autoFilter === "gateway") {
    for (const g of overviewCache.gateway || []) {
      if (kw && !g.name.toLowerCase().includes(kw)) continue;
      rows.push(`<tr>
        <td><strong>${esc(g.name)}</strong></td>
        <td><span class="pill">中枢极客版</span> ${g.is_managed ? '<span class="pill ok">托管</span>' : ""}</td>
        <td><span class="pill ${g.enable ? "ok" : "muted"}">${g.enable ? "已启用" : "已停用"}</span></td>
        <td><button class="btn" onclick="openDetail('gateway','${String(g.id).replace(/[^\w.-]/g, "")}')">查看详情</button></td>
      </tr>`);
    }
  }
  if (autoFilter === "all" || autoFilter === "mihome") {
    for (const m of overviewCache.mihome || []) {
      if (kw && !m.name.toLowerCase().includes(kw)) continue;
      // 米家的「场景」里混着碰碰贴(NFC)、手动场景、定时，它们不是自动化。
      // 以前一律当自动化列出来，用户会以为系统凭空多出一堆他没建过的东西。
      const cat = m.category || "automation";
      const CAT_LABEL = { automation: "自动化", nfc: "碰碰贴(NFC)", manual: "手动场景", timer: "定时" };
      const CAT_CLS = { automation: "", nfc: "warn", manual: "muted", timer: "" };
      const catPill = `<span class="pill ${CAT_CLS[cat] || ""}">${CAT_LABEL[cat] || "场景"}</span>`;
      const kindTxt = (m.trigger_kinds || []).join(" · ");
      rows.push(`<tr>
        <td><strong>${esc(m.name)}</strong><div class="muted" style="font-size:11px">${esc(kindTxt)}</div></td>
        <td><span class="pill">米家云端</span> ${catPill}${m.is_managed ? '<span class="pill ok">托管</span>' : ""}</td>
        <td><span class="pill ${m.enable ? "ok" : "muted"}">${m.enable ? "已启用" : "已停用"}</span></td>
        <td><button class="btn" onclick="openDetail('mihome','${esc(String(m.id)).replace(/[^\w-]/g, "")}')">查看详情</button></td>
      </tr>`);
    }
  }

  $("#autos-table-wrap").innerHTML = rows.length
    ? `<table class="data-table"><thead><tr><th>名称</th><th>来源</th><th>状态</th><th>操作</th></tr></thead><tbody>${rows.join("")}</tbody></table>`
    : `<p class="hint">当前筛选条件下暂无自动化。</p>`;
}

window.openDetail = async (source, id) => {
  try {
    const d = await api(`/api/overview/automations/${source}/${id}`);
    $("#detail-title").textContent = `${d.name} (${source === "gateway" ? "中枢极客版" : "米家云端"})`;
    const sec = (arr, label) => arr && arr.length ? `<div class="detail-sec"><h4>${label}</h4>${arr.map((x) => `<div>• ${esc(x.summary || x.name)}${x.detail ? "：" + esc(x.detail) : ""}</div>`).join("")}</div>` : "";
    const vars = (d.used_vars || []).length ? `<div class="detail-sec"><h4>引用的中枢变量</h4><div>${d.used_vars.map((v) => esc(v)).join("、")}</div></div>` : "";
    $("#detail-body").innerHTML = `
      <div class="actions" style="margin-top:0">
        <span class="pill ${d.enable ? "ok" : "muted"}">${d.enable ? "已启用" : "已停用"}</span>
        ${d.node_count ? `<span class="pill">节点数：${d.node_count}</span>` : ""}
      </div>
      ${sec(d.triggers, "触发条件")}${sec(d.conditions, "附加条件 / 状态保持")}${sec(d.actions, "执行动作")}${sec(d.others, "其他逻辑节点")}${vars}
      <details style="margin-top:10px"><summary class="hint" style="cursor:pointer">查看原始 JSON 定义</summary><pre class="json-box">${esc(JSON.stringify(d.raw, null, 2))}</pre></details>`;
    $("#detail-modal").classList.remove("hidden");
  } catch (e) { toast(e.message, "error"); }
};
window.closeDetail = () => $("#detail-modal").classList.add("hidden");

window.toggleAuto = async (id, en) => { try { await api(`/api/automations/${id}/toggle`, { method: "POST", body: JSON.stringify({ enable: en }) }); toast("状态已更新", "ok"); await loadOverview(); } catch (e) { toast(e.message, "error"); } };
window.rollbackAuto = async (id) => {
  try {
    const r = await api(`/api/automations/${id}/rollback`, { method: "POST" });
    // 后端可能在「你改过这条」时跳过回滚并返回 ok:false + message，
    // 这时不能报「已回滚」，否则用户以为成功了，其实他的改动被保护着没动。
    if (r && r.ok === false) {
      toast(r.message || "回滚没有完全执行，请查看详情", "error");
    } else if (r && r.partial) {
      toast("部分回滚完成，有面失败：" + JSON.stringify(r.failed || []), "error");
    } else {
      toast("已回滚", "ok");
    }
    await loadOverview();
  } catch (e) { toast(e.message, "error"); }
};
window.deleteAuto = async (id) => {
  // 删除是不可逆的（网关图和云端场景都没了），必须先确认。
  // 对比：「清空对话」这种小事反而有确认 —— 顺序本来反了。
  const row = (overviewCache.managed || []).find((x) => String(x.id) === String(id));
  const label = row ? `「${row.name}」` : "这条自动化";
  if (!confirm(`要删除${label}吗？\n\n删了就找不回来了（网关里的规则和米家侧的场景都会删掉）。`)) return;
  try {
    const r = await api(`/api/automations/${id}`, { method: "DELETE" });
    if (r && r.ok === false) {
      toast(r.message || "部分面没删成功，已标记为待清理，可以再点一次删除", "error");
    } else {
      toast("已删除", "ok");
    }
    await loadOverview();
  } catch (e) { toast(e.message, "error"); }
};

// ---------------------------------------------------------------- 中枢变量
async function loadVariables() {
  try {
    const res = await api("/api/variables");
    varsCache = res.items || [];
    renderVariablesTable();
    renderDashboard();
  } catch (e) { toast(e.message, "error"); }
}

function renderVariablesTable() {
  const f = $("#var-scope-filter").value;
  const kw = ($("#var-search").value || "").trim().toLowerCase();
  const items = varsCache.filter((v) => {
    if (f === "global" && !v.is_global) return false;
    if (f === "local" && v.is_global) return false;
    if (kw && !`${v.name} ${v.id}`.toLowerCase().includes(kw)) return false;
    return true;
  });
  $("#vars-table-wrap").innerHTML = items.length
    ? `<table class="data-table"><thead><tr><th>变量名称</th><th>作用域</th><th>类型</th><th>当前值</th><th>写者</th><th>读者</th></tr></thead><tbody>
        ${items.map((v) => `<tr>
          <td><strong>${esc(v.name)}</strong><div class="muted" style="font-size:11px">${esc(v.id)}</div></td>
          <td><span class="pill ${v.is_global ? "warn" : "muted"}">${v.is_global ? "全局" : esc(v.scope)}</span></td>
          <td>${esc(v.type || "-")}</td>
          <td><code>${esc(JSON.stringify(v.value))}</code></td>
          <td>${(v.writers || []).map((x) => esc(x)).join("、") || "-"}</td>
          <td>${(v.readers || []).map((x) => esc(x)).join("、") || "-"}</td>
        </tr>`).join("")}
      </tbody></table>`
    : `<p class="hint">暂无变量数据（请先在「设备与网关」连接中枢网关）。</p>`;
}
$("#var-scope-filter").addEventListener("change", renderVariablesTable);
$("#var-search").addEventListener("input", renderVariablesTable);
$("#btn-refresh-vars").addEventListener("click", loadVariables);

// ---------------------------------------------------------------- 概览 Dashboard
function renderDashboard() {
  // 兜底：老版本 profile / 手工导入的数据可能没有 device_count / room_count，
  // 直接用会渲染出「undefined 个房间」。按实际数组长度算一遍更稳。
  const _devN = currentProfile
    ? (currentProfile.device_count ?? (currentProfile.devices || []).length)
    : 0;
  const _roomN = currentProfile
    ? (currentProfile.room_count ?? (currentProfile.rooms || []).length)
    : 0;
  $("#kpi-devices").textContent = _devN;
  $("#kpi-rooms").textContent = currentProfile ? `${_roomN} 个房间` : "未扫描";
  $("#kpi-gw-autos").textContent = (overviewCache.gateway || []).length;
  $("#kpi-mh-autos").textContent = (overviewCache.mihome || []).length;
  $("#kpi-managed").textContent = (overviewCache.managed || []).length;
  $("#kpi-vars").textContent = `${varsCache.length} 个中枢变量`;

  // 概览页顶部的一句话结论：复用健康检查的数据，让用户打开就知道「现在怎么样」
  fetch("/api/health/overview", { headers: authHeaders() }).then((r) => r.json()).then((h) => {
    const el = $("#dash-verdict");
    if (!el || !h || !h.verdict) return;
    // 没连网关时，上面那条橙色横幅已经在说「还没连上」了。
    // 这里再挂一张「还查不了」的卡片只是把同一句话说两遍，还占掉一屏。
    // 结论卡片只在**真能给出结论**的时候才显示。
    if (h.gateway_state && h.gateway_state !== "connected") {
      el.innerHTML = "";
      return;
    }
    const cls = h.level === "ok" ? "ok" : (h.level === "warn" ? "warn" : "danger");
    const ic = h.level === "ok" ? "check" : "sparkle";
    const need = h.counts && h.counts.open_proposals;
    el.innerHTML = `
      <div class="evo-verdict ${cls}" style="margin-bottom:0">
        <div class="evo-verdict-icon">${icon(ic, "ic-lg")}</div>
        <div style="flex:1">
          <div class="evo-verdict-title">${esc(h.verdict)}</div>
          <div class="evo-verdict-detail">${esc(h.detail)}</div>
        </div>
        ${need || h.level !== "ok" ? `<button class="btn" onclick="navTo('evolution')">去看看 →</button>` : ""}
      </div>`;
  }).catch(() => {});

  const rec = (overviewCache.managed || []).slice(0, 5);
  $("#dash-recent-autos").innerHTML = rec.length
    ? rec.map((it) => `<div class="item-row"><div><strong>${esc(it.name)}</strong><div class="muted" style="font-size:12px">${esc((it.human_summary || {}).action || "")}</div></div><span class="pill ${it.enabled ? "ok" : "muted"}">${it.enabled ? "启用" : "停用"}</span></div>`).join("")
    : `<p class="hint">暂无托管自动化，点击右上角「+ 新建自动化」开始。</p>`;
}

// ---------------------------------------------------------------- 进化中心 & 必学规范
async function loadEvolution() {
  let h;
  try {
    h = await api("/api/health/overview");
  } catch (e) {
    $("#evolution-summary").innerHTML = `<p class="hint">健康检查暂时不可用：${esc(e.message)}</p>`;
    return;
  }

  // ---- 第一屏：一句话结论 ----
  const cls = h.level === "ok" ? "ok" : (h.level === "warn" ? "warn" : "danger");
  const iconName = h.level === "ok" ? "check" : "sparkle";
  $("#evolution-summary").innerHTML = `
    <div class="evo-verdict ${cls}">
      <div class="evo-verdict-icon">${icon(iconName, "ic-lg")}</div>
      <div>
        <div class="evo-verdict-title">${esc(h.verdict)}</div>
        <div class="evo-verdict-detail">${esc(h.detail)}</div>
      </div>
    </div>
    <div class="evo-kpis">
      <div><b>${h.counts.managed}</b><span>条托管自动化</span></div>
      <div><b>${h.counts.runtime_checked}</b><span>条已检查</span></div>
      <div><b class="${h.counts.open_proposals ? "warn" : ""}">${h.counts.open_proposals}</b><span>条待你决定</span></div>
      <div><b class="${h.counts.offline_devices ? "warn" : ""}">${h.counts.offline_devices}</b><span>台设备离线</span></div>
    </div>`;

  // ---- 需要你处理的事 ----
  const props = h.proposals || [];
  const card = $("#evo-actions-card");
  if (!props.length) {
    card.style.display = "none";
  } else {
    card.style.display = "";
    $("#proposals-list").innerHTML = props.map((p) => `
      <div class="item-row">
        <div>
          <strong>${esc(p.title)}</strong>
          <div class="hint">${esc(p.description)}</div>
        </div>
        <div class="actions">
          <button class="btn primary" onclick="applyProp(${Number(p.id) || 0})">就这么办</button>
          <button class="btn ghost" onclick="dismissProp(${Number(p.id) || 0})">不用了</button>
        </div>
      </div>`).join("");
  }

  // ---- 运行情况 ----
  $("#evo-log-window").textContent = h.log_window || "";
  const rt = h.runtime || [];
  $("#runtime-list").innerHTML = rt.length
    ? rt.map((r) => `
      <div class="item-row">
        <div>
          <strong>${esc(r.name)}</strong>
          <div class="hint">${esc(r.summary)}</div>
        </div>
        <div class="evo-state">
          <span class="pill ${r.status_class}">${esc(r.status_label)}</span>
          <span class="hint">触发 ${r.trigger_count} 次${r.error_count ? ` · 报错 ${r.error_count} 次` : ""}</span>
        </div>
      </div>`).join("")
    : `<p class="hint">还没有托管自动化，所以没什么可检查的。去「新建自动化」建一条，过一阵再来这里看它的运行情况。</p>`;

  // ---- 设备情况 ----
  const off = h.offline_devices || [];
  const bad = h.device_facts || [];
  let devHtml = "";
  if (bad.length) {
    devHtml += bad.map((f) => `
      <div class="item-row">
        <div>
          <strong>${esc(f.name)}${f.room ? ` · ${esc(f.room)}` : ""}</strong>
          <div class="hint">${esc(f.advice)}（收不到指令 ${f.timeout_count} 次）</div>
        </div>
        <span class="pill warn">不稳定</span>
      </div>`).join("");
  }
  if (off.length) {
    // 离线设备可能几十台（灯泡、加湿器平时就断电），全铺开会刷屏。
    // 默认折叠，只给一句概括，想看的自己展开。
    devHtml += `
      <details style="margin-top:12px">
        <summary style="cursor:pointer;color:var(--muted);font-size:13px">
          另外有 ${off.length} 台设备现在连不上（点开看清单）
        </summary>
        <p class="hint" style="margin:8px 0 6px">
          灯泡、加湿器、足浴盆这类平时就断电的，显示离线很正常，不用管。
          只有当某台设备**被自动化当触发条件**、又一直离线时，那条自动化才会不生效。
        </p>
        ${off.map((d) => `
        <div class="item-row" style="padding:6px 0">
          <div><strong>${esc(d.name)}</strong><div class="hint">${esc(d.room || "")}</div></div>
          <span class="pill muted">离线</span>
        </div>`).join("")}
      </details>`;
  }
  $("#facts-list").innerHTML = devHtml || `<p class="hint">所有设备都在线，也没有发现下发不稳定的。✅</p>`;

  // ---- 家庭规矩 ----
  try {
    const res = await api("/api/learning/rules");
    const rules = res.items || [];
    window.__autoRules = res.auto_count || 0;
    $("#rules-list").innerHTML = rules.length
      ? rules.map((r) => `
        <div class="item-row">
          <div>
            <strong>${esc(r.title)}</strong>
            ${r.auto ? '<span class="pill warn" style="margin-left:6px">自动学到</span>' : '<span class="pill muted" style="margin-left:6px">你写的</span>'}
            <div class="hint">${esc(r.content)}</div>
          </div>
          <button class="btn danger" onclick="delRule(${Number(r.id) || 0})">删除</button>
        </div>`).join("")
      : `<p class="hint">还没写过。不影响使用。系统过一阵会自己从你的操作里学一些。</p>`;
  } catch (_) { $("#rules-list").innerHTML = ""; }

  // ---- 首页的待处理提案也要同步 ----
  try {
    $("#dash-proposals").innerHTML = props.length
      ? props.slice(0, 3).map((p) => `<div class="item-row"><div><strong>${esc(p.title)}</strong></div><button class="btn" onclick="navTo('evolution')">处理</button></div>`).join("")
      : `<p class="hint">系统运行稳定，暂无待处理事项。</p>`;
  } catch (_) {}

  // ---- 技术细节（懒加载）----
  if (typeof window.__mandatoryLoaded === "undefined") {
    try {
      const m = await api("/api/knowledge/mandatory");
      $("#mandatory-rules-box").textContent = m.content || "";
      window.__mandatoryLoaded = true;
    } catch (_) {}
  }
}

window.runLearning = async () => {
  try {
    const r = await api("/api/learning/scan", { method: "POST", body: "{}" });
    if (r.learned && r.learned.length) {
      toast(`学到了 ${r.learned.length} 条新规矩`, "ok");
    } else {
      toast("暂时没有新发现（你还没删过/停用过 AI 建的规则）", "info");
    }
    await loadEvolution();
  } catch (e) { toast(e.message, "error"); }
};

async function loadDevicesHealth() {
  await loadEvolution();
}

window.applyProp = async (id) => { try { await api(`/api/evolution/proposals/${id}/apply`, { method: "POST" }); toast("提案已采纳", "ok"); await loadEvolution(); await loadOverview(); } catch (e) { toast(e.message, "error"); } };
window.dismissProp = async (id) => { await api(`/api/evolution/proposals/${id}/dismiss`, { method: "POST" }); await loadEvolution(); };
window.delRule = async (id) => { await api(`/api/evolution/rules/${id}`, { method: "DELETE" }); await loadEvolution(); };
$("#btn-evo-scan").addEventListener("click", async () => {
  const btn = $("#btn-evo-scan");
  const old = btn.textContent;
  btn.disabled = true; btn.textContent = "检查中…";
  try {
    await api("/api/evolution/scan", { method: "POST", body: JSON.stringify({}) });
    await loadEvolution();
    toast("检查完成", "ok");
  } catch (e) {
    toast(e.message, "error");
  } finally {
    btn.disabled = false; btn.textContent = old;
  }
});
$("#btn-add-rule").addEventListener("click", async () => {
  const title = $("#rule-title").value.trim(), content = $("#rule-content").value.trim();
  if (!title || !content) return toast("请填写规则标题和内容", "error");
  await api("/api/evolution/rules", { method: "POST", body: JSON.stringify({ title, content }) });
  $("#rule-title").value = ""; $("#rule-content").value = "";
  await loadEvolution();
});

// ---------------------------------------------------------------- 系统设置（多协议 + 拉取模型 + 表单直测）
function aiFormOverride() {
  return {
    protocol: $("#cfg-ai-protocol").value,
    base_url: $("#cfg-ai-url").value.trim(),
    api_key: $("#cfg-ai-key").value.trim(),
    model: $("#cfg-ai-model").value.trim(),
  };
}

$("#cfg-ai-protocol").addEventListener("change", () => {
  const proto = $("#cfg-ai-protocol").value;
  const curUrl = $("#cfg-ai-url").value.trim();
  if (!curUrl || Object.values(DEFAULT_AI_URLS).includes(curUrl)) {
    $("#cfg-ai-url").value = DEFAULT_AI_URLS[proto] || "";
  }
});

$("#cfg-model-select").addEventListener("change", () => {
  const v = $("#cfg-model-select").value;
  if (v) $("#cfg-ai-model").value = v;
});

$("#btn-fetch-models").addEventListener("click", async () => {
  const btn = $("#btn-fetch-models");
  btn.disabled = true; btn.textContent = "拉取中…";
  try {
    const res = await api("/api/ai/models", { method: "POST", body: JSON.stringify(aiFormOverride()) });
    const models = res.models || [];
    const sel = $("#cfg-model-select");
    // 模型名来自 AI 服务商（外部数据），属性值和文本都要转义
    sel.innerHTML = models.map((m) => `<option value="${esc(m)}">${esc(m)}</option>`).join("") || `<option value="">未返回模型</option>`;
    if (models.length) {
      const cur = $("#cfg-ai-model").value.trim();
      if (cur && models.includes(cur)) sel.value = cur;
      else $("#cfg-ai-model").value = models[0];
      toast(`成功拉取 ${models.length} 个模型`, "ok");
    } else {
      toast("接口返回模型列表为空", "info");
    }
  } catch (e) { toast(e.message, "error"); }
  finally { btn.disabled = false; btn.textContent = "拉取模型列表"; }
});

async function loadConfig() {
  const c = await api("/api/config");
  const aiCfg = c.ai || {};
  $("#cfg-ai-protocol").value = aiCfg.protocol || "openai";
  $("#cfg-ai-url").value = aiCfg.base_url || DEFAULT_AI_URLS[aiCfg.protocol || "openai"];
  $("#cfg-ai-model").value = aiCfg.model || "";
  $("#cfg-prefix").value = c.managed_prefix || "[AP]";
  $("#cfg-prefer-virtual").checked = !!(c.bridge || {}).prefer_virtual_event;
  $("#cfg-allow-switch").checked = !!(c.bridge || {}).allow_bridge_switch;
  const isLocalAI = /^https?:\/\/(127\.0\.0\.1|localhost|\[::1\]|host\.docker\.internal)(:|\/|$)/i.test(String(aiCfg.base_url || ""));
  $("#ai-key-warn").classList.toggle("hidden", !!aiCfg.has_api_key || isLocalAI);
}

$("#btn-save-cfg").addEventListener("click", async () => {
  const patch = {
    managed_prefix: $("#cfg-prefix").value.trim() || "[AP]",
    ai: {
      protocol: $("#cfg-ai-protocol").value,
      base_url: $("#cfg-ai-url").value.trim(),
      model: $("#cfg-ai-model").value.trim(),
    },
    bridge: {
      prefer_virtual_event: $("#cfg-prefer-virtual").checked,
      allow_bridge_switch: $("#cfg-allow-switch").checked,
    },
  };
  const key = $("#cfg-ai-key").value.trim();
  if (key) patch.ai.api_key = key;
  await api("/api/config", { method: "POST", body: JSON.stringify(patch) });
  $("#cfg-ai-key").value = "";
  await loadConfig();
  toast("设置已保存", "ok");
});

$("#btn-test-ai").addEventListener("click", async () => {
  try {
    const r = await api("/api/ai/test", { method: "POST", body: JSON.stringify(aiFormOverride()) });
    $("#cfg-msg").textContent = `连接成功 · [${r.protocol}] ${r.model}（${r.reply}）`;
    toast("AI 连通性测试通过", "ok");
  } catch (e) {
    $("#cfg-msg").textContent = `连接失败：${e.message}`;
    toast(e.message, "error");
  }
});

// ---------------------------------------------------------------- MCP 服务
// 端点地址要拼成外部客户端能直接用的完整 URL：协议 + 主机 + 路径。
// 用 location 而不是硬编码 localhost —— 用户在局域网里用 IP 打开页面时，
// 客户端配置里也该是那个 IP，否则别人从自己电脑连不上。
function mcpEndpointUrl(path) {
  return `${location.protocol}//${location.host}${path || "/mcp"}`;
}

function mcpConfigSample(path) {
  // Claude Desktop 走 stdio 启动器时用 mcp-remote 包一层 HTTP；
  // 直接支持 http 的客户端（Cursor / 新版 Claude）可以直接填 url。
  return JSON.stringify(
    {
      mcpServers: {
        "mihome-autopilot": {
          type: "http",
          url: mcpEndpointUrl(path),
          headers: { Authorization: "Bearer <你的 AUTOPILOT_TOKEN>" },
        },
      },
    },
    null,
    2
  );
}

async function loadMcp() {
  try {
    const st = await api("/api/mcp/status");
    const on = !!st.enabled;
    $("#mcp-enabled").checked = on;
    $("#mcp-allow-write").checked = !!st.allow_write;
    $("#mcp-path").value = st.path || "/mcp";
    $("#mcp-endpoint").value = mcpEndpointUrl(st.mount_path || st.path);
    $("#mcp-auth-hint").textContent = st.auth_hint || "—";

    const badge = $("#mcp-state-badge");
    badge.textContent = on ? (st.allow_write ? "已启用 · 可写" : "已启用 · 只读") : "未启用";
    badge.className = "pill " + (on ? (st.allow_write ? "warn" : "ok") : "muted");

    $("#mcp-tool-count").textContent = `（${st.tool_count} 个）`;
    $("#mcp-tool-list").innerHTML = (st.tools || [])
      .map((t) => `<span class="chip"><code>${t}</code></span>`)
      .join("");
    $("#mcp-config-sample").textContent = mcpConfigSample(st.path);

    // 路径改了但还没重启：必须明说，否则用户会以为「保存了却没生效」
    if (st.restart_required) {
      $("#mcp-msg").textContent =
        `⚠️ 路径已改为 ${st.path}，但当前进程仍挂在 ${st.mount_path} 上，重启服务后生效。`;
      $("#mcp-msg").style.color = "var(--warn)";
    }
  } catch (e) {
    $("#mcp-msg").textContent = `读取 MCP 状态失败：${e.message}`;
  }
}

$("#btn-save-mcp").addEventListener("click", async () => {
  const btn = $("#btn-save-mcp");
  btn.disabled = true;
  try {
    const allowWrite = $("#mcp-allow-write").checked;
    // 允许写入是有风险的开关，多问一句 —— 误点一下就让外部 AI 能改全屋设备，
    // 这个代价比多一次确认大得多。
    if (allowWrite) {
      const ok = window.confirm(
        "开启后，外部 AI 客户端可以直接创建/修改你的自动化，不再需要你在网页上点确认。\n\n" +
          "建议只在你完全信任的客户端上开。确定要开启吗？"
      );
      if (!ok) {
        $("#mcp-allow-write").checked = false;
        return;
      }
    }
    await api("/api/config", {
      method: "POST",
      body: JSON.stringify({
        mcp: {
          enabled: $("#mcp-enabled").checked,
          path: $("#mcp-path").value.trim() || "/mcp",
          allow_write: allowWrite,
        },
      }),
    });
    $("#mcp-msg").style.color = "";
    $("#mcp-msg").textContent = "MCP 设置已保存。";
    toast("MCP 设置已保存", "ok");
    await loadMcp();
  } catch (e) {
    $("#mcp-msg").style.color = "var(--danger)";
    $("#mcp-msg").textContent = e.message;
    toast(e.message, "error");
  } finally {
    btn.disabled = false;
  }
});

$("#btn-test-mcp").addEventListener("click", async () => {
  const btn = $("#btn-test-mcp");
  btn.disabled = true;
  btn.textContent = "自检中…";
  try {
    const r = await api("/api/mcp/test", { method: "POST" });
    $("#mcp-msg").style.color = "var(--ok)";
    $("#mcp-msg").textContent = `✅ 自检通过：${r.tool_count} 个工具已注册（${(r.tools || []).map((t) => t.name).join("、")}）`;
    toast(`MCP 自检通过，${r.tool_count} 个工具`, "ok");
  } catch (e) {
    $("#mcp-msg").style.color = "var(--danger)";
    $("#mcp-msg").textContent = `自检失败：${e.message}`;
    toast(e.message, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = "自检（列出工具）";
  }
});

$("#btn-copy-endpoint").addEventListener("click", async () => {
  const v = $("#mcp-endpoint").value;
  try {
    await navigator.clipboard.writeText(v);
    toast("地址已复制", "ok");
  } catch {
    // 非 https 或没权限时 clipboard 会失败，退回手选
    $("#mcp-endpoint").select();
    toast("已选中，按 ⌘C 复制", "info");
  }
});

async function loadBackups() {
  const res = await api("/api/backups?limit=30");
  const items = res.items || [];
  $("#backups-table-wrap").innerHTML = items.length
    // target_id / reason 里可能有场景名等外部文本，全部转义
    ? `<table class="data-table"><thead><tr><th>ID</th><th>类型</th><th>目标ID</th><th>原因</th><th>时间</th></tr></thead><tbody>${items.map((b) => `<tr><td>#${esc(b.id)}</td><td>${esc(b.target_type)}</td><td>${esc(b.target_id)}</td><td>${esc(b.reason)}</td><td>${esc(new Date(b.created_at * 1000).toLocaleString())}</td></tr>`).join("")}</tbody></table>`
    : `<p class="hint">暂无备份快照。</p>`;
}
$("#btn-refresh-backups").addEventListener("click", loadBackups);

(async function init() {
  // ⚠️ 首屏 8 个请求原来是**串行** await，一个等一个。
  // 每个都要走一次网络（部分还要打米家云），累加起来就是「打开页面要等好几秒」。
  // 它们之间没有依赖，完全可以并行 —— 只保留真正的依赖关系：
  //   addTriggerRow/addActionRow 依赖 catalog 先加载完。
  await loadBuilderCatalog(true);
  addTriggerRow();
  addActionRow();
  // 其余 6 个互不依赖，一起发。
  // allSettled 而不是 all：任何一个失败都不该让整个首屏卡死
  // （每个 load* 内部已经自己 toast 报错了）。
  await Promise.allSettled([
    refreshStatus(),
    loadProfile(),
    loadOverview(),
    loadEvolution(),
    loadConfig(),
    loadMcp(),
  ]);
  // 深链接：#chat / #studio 之类，方便直接跳到某页（也方便截图与排错）
  // hash 可能是 "#studio?mode=builder"，要先按 ? 拆开再查
  const rawHash = (location.hash || "").replace("#", "").trim();
  const [hashPage, hashQuery] = rawHash.split("?");
  const hashParams = new URLSearchParams(hashQuery || "");
  const mode = hashParams.get("mode") || new URLSearchParams(location.search).get("mode");
  const filter = hashParams.get("filter");
  if (filter) {
    autoFilter = filter;
    setTimeout(() => {
      $$("#auto-filter-group .seg").forEach((b) => b.classList.toggle("active", b.dataset.filter === filter));
      if (typeof renderOverviewTable === "function") renderOverviewTable();
    }, 600);
  }
  if (hashPage && PAGE_META[hashPage]) {
    navTo(hashPage);
    if (hashPage === "studio" && mode === "builder") {
      const btn = document.querySelector('#studio-mode-group .seg[data-mode="builder"]');
      if (btn) btn.click();
    }
  }
})();

// ================================================================ 问 AI（聊天）
// 关键：SSE 只是「看的人」。生成在服务端独立任务里跑，
// 这里断了就连回去接着看，不会让用户看到一个空泡泡。
const CHAT_RESUME_KEY = "ap_chat_job";
let chatStreaming = false;
let chatImages = [];   // 待发送的图片（data URL）
let chatJobId = null;

/* 生成一个 SVG 图标（引用 index.html 里的 sprite）。cls 可传 "ic" / "ic-lg"。 */
function icon(name, cls) {
  return `<svg class="${cls || "ic"}" viewBox="0 0 24 24" aria-hidden="true"><use href="#i-${name}"/></svg>`;
}

/* 设备角色 -> 中文。后端返回的是 light/presence/other 这种字段名，
   直接显示给用户等于让他读代码。 */
const ROLE_ZH = {
  light: "灯", plug: "插座", wall_switch: "墙壁开关", curtain: "窗帘",
  climate: "空调/温控", presence: "人体存在传感器", motion: "人体移动传感器",
  contact: "门窗传感器", illuminance: "光照传感器", sensor: "温湿度传感器",
  speaker: "音箱", hub: "网关", bridge_switch: "桥接开关", other: "其他设备",
};
function roleZh(r) { return ROLE_ZH[r] || "其他设备"; }

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}

/* 极简 markdown：只处理 **粗体**、`代码`、换行、列表。够用且不会引入 XSS。 */
function renderChatText(el, text) {
  let h = esc(text || "");
  h = h.replace(/`([^`\n]+)`/g, '<code>$1</code>');
  h = h.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
  h = h.replace(/^(\s*)[-*]\s+/gm, '$1• ');
  el.innerHTML = h.replace(/\n/g, "<br>");
}

function chatScroll() {
  const log = $("#chat-log");
  if (log) log.scrollTop = log.scrollHeight;
}

function chatSetState(txt, cls) {
  const el = $("#chat-state");
  if (!el) return;
  el.textContent = txt;
  el.className = `pill ${cls || ""}`;
}

function chatRow(role) {
  const log = $("#chat-log");
  const empty = log.querySelector(".chat-empty");
  if (empty) empty.remove();
  const row = document.createElement("div");
  row.className = `chat-row ${role}`;
  const avatar = document.createElement("div");
  avatar.className = "chat-avatar";
  avatar.textContent = role === "user" ? "我" : "AI";
  const main = document.createElement("div");
  main.className = "chat-main";
  const bubble = document.createElement("div");
  bubble.className = "chat-bubble";
  main.appendChild(bubble);
  row.appendChild(avatar);
  row.appendChild(main);
  log.appendChild(row);
  chatScroll();
  return { row, main, bubble };
}

function chatAddPending(pending, bubble) {
  const box = document.createElement("div");
  box.className = "chat-pending";
  const isDeploy = pending.kind === "deploy_plan";
  const dl = [];
  if (isDeploy) {
    if (pending.placement_label) dl.push(["位置", pending.placement_label]);
    if (pending.trigger) dl.push(["触发", pending.trigger]);
    if (pending.condition) dl.push(["条件", pending.condition]);
    if (pending.action) dl.push(["动作", pending.action]);
  } else {
    dl.push(["规则", pending.title || ""]);
    dl.push(["原因", pending.reason || ""]);
  }
  box.innerHTML = `<h4>${icon("wrench")}${isDeploy ? "待你确认：创建自动化" : "待你确认：启停改动"}</h4>
    <dl>${dl.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>
    <div class="actions">
      <button class="btn primary" data-act="confirm">确认执行</button>
      <button class="btn ghost" data-act="cancel">先算了</button>
    </div>`;

  const btnOk = box.querySelector('[data-act="confirm"]');
  const btnNo = box.querySelector('[data-act="cancel"]');
  btnNo.addEventListener("click", () => {
    box.classList.add("done");
    box.querySelector(".actions").innerHTML = '<span class="hint">已取消，没有做任何改动。</span>';
  });
  btnOk.addEventListener("click", async () => {
    btnOk.disabled = true;
    btnOk.textContent = "执行中…";
    try {
      // 带上服务端签发的一次性令牌；后端凭它取回原方案，不完全信我们传的内容
      const r = await api("/api/chat/pending/confirm", {
        method: "POST",
        body: JSON.stringify({ action: pending, confirm_token: pending.confirm_token || "" }),
      });
      box.classList.add("done");
      box.querySelector(".actions").innerHTML =
        `<span class="hint">${icon("check")}${esc(r.message || "已完成")}</span>`;
      toast(r.message || "已完成", "ok");
      loadOverview();
    } catch (e) {
      btnOk.disabled = false;
      btnOk.textContent = "确认执行";
      toast(e.message, "error");
    }
  });
  bubble.appendChild(box);
  chatScroll();
}

function chatAddTool(data, container) {
  const chip = document.createElement("div");
  chip.className = `chat-tool-chip ${data.ok ? "" : "fail"}`;
  const rawArgs = data.params && Object.keys(data.params).length ? JSON.stringify(data.params) : "";
  const shortArgs = rawArgs.length > 64 ? rawArgs.slice(0, 64) + "…" : rawArgs;
  chip.title = rawArgs ? `${data.method}(${rawArgs})` : data.method;
  chip.innerHTML = `${icon(data.ok ? "check" : "x")}${esc(data.method)}${shortArgs ? esc(" · " + shortArgs) : ""}`;
  const det = document.createElement("div");
  det.className = "chat-tool-detail hidden";
  det.textContent = data.ok
    ? JSON.stringify(data.result, null, 1).slice(0, 1500)
    : String(data.error || "");
  chip.addEventListener("click", () => det.classList.toggle("hidden"));
  container.appendChild(chip);
  container.appendChild(det);
  chatScroll();
}

/* 统一处理一个 SSE 事件。返回 true 表示到了终态（done/error）。 */
function chatHandleSSE(ev, ctx) {
  if (!ev || typeof ev !== "object") return false;
  if (ev.type === "job") { ctx.jobId = ev.id; chatJobId = ev.id; return false; }
  if (ev.type === "replay") {
    // 重连补发：整段覆盖，不是追加（否则已生成内容会重复一遍）
    ctx.acc = ev.text || "";
    renderChatText(ctx.bubble, ctx.acc);
    chatScroll();
    return false;
  }
  if (ev.type === "token") {
    ctx.bubble.classList.add("typing");
    ctx.acc += ev.text || "";
    renderChatText(ctx.bubble, ctx.acc);
    chatScroll();
    return false;
  }
  if (ev.type === "tool") { chatAddTool(ev.data, ctx.toolBox); return false; }
  if (ev.type === "pending") { chatAddPending(ev.data, ctx.main || ctx.bubble); return false; }
  if (ev.type === "round") { chatSetState(`第 ${ev.n} 轮`, "muted"); return false; }
  if (ev.type === "error") {
    ctx.errored = true;
    ctx.bubble.classList.remove("typing");
    if (!ctx.acc) ctx.bubble.textContent = `出错了：${ev.error}`;
    else {
      const e = document.createElement("div");
      e.className = "hint";
      e.style.color = "#b91c1c";
      e.style.marginTop = "8px";
      e.textContent = `出错：${ev.error}`;
      ctx.bubble.appendChild(e);
    }
    return true;
  }
  if (ev.type === "done") {
    ctx.done = true;
    ctx.bubble.classList.remove("typing");
    // 服务端可能重排过正文（强制收尾会把结论提到最前面）。
    // done 带 final 时以它为准整段覆盖，否则页面会和库里不一致。
    if (typeof ev.final === "string" && ev.final && ev.final !== ctx.acc) {
      ctx.acc = ev.final;
      renderChatText(ctx.bubble, ctx.acc);
    }
    if (!ctx.acc.trim()) renderChatText(ctx.bubble, "（这一轮没有产出内容，请再发一次）");
    if (ev.tools) {
      const n = document.createElement("div");
      n.className = "hint";
      n.style.fontSize = "11.5px";
      n.style.marginTop = "6px";
      n.textContent = `本轮查询了 ${ev.tools} 次`;
      ctx.toolBox.appendChild(n);
    }
    return true;
  }
  return false;
}

/* 读一个 SSE 流。返回 'done' | 'error' | 'broken'（连接断了要重连） */
async function chatPumpSSE(resp, ctx) {
  if (!resp.ok) {
    let msg = `HTTP ${resp.status}`;
    try { const d = await resp.json(); msg = d.detail || d.error || msg; } catch (_) {}
    ctx.errored = true;
    ctx.bubble.textContent = `出错了：${msg}`;
    return "error";
  }
  if (!resp.body) {
    ctx.errored = true;
    ctx.bubble.textContent = "出错了：浏览器不支持流式响应，请换 Chrome/Edge 再试。";
    return "error";
  }
  const reader = resp.body.getReader();
  const dec = new TextDecoder();
  let buf = "";
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      const parts = buf.split("\n\n");
      buf = parts.pop() || "";
      for (const part of parts) {
        const line = part.trim();
        if (!line.startsWith("data:")) continue;   // 跳过 ": ping" 心跳
        let ev;
        try { ev = JSON.parse(line.slice(5).trim()); } catch (_) { continue; }
        if (chatHandleSSE(ev, ctx)) return ev.type === "error" ? "error" : "done";
      }
    }
    // 流正常结束但没收到 done/error ⇒ 服务端/代理把连接掐了
    return "broken";
  } finally {
    reader.cancel().catch(() => {});
  }
}

async function chatResumeJob(jobId, ctx) {
  // ⚠️ 必须带口令。漏了它，设了 AUTOPILOT_TOKEN 之后
  // 「刷新页面 / 断线重连」续接聊天流一律 401，用户会以为聊天坏了。
  const resp = await fetch(`/api/chat/jobs/${jobId}/stream`, { headers: authHeaders() });
  return chatPumpSSE(resp, ctx);
}

async function chatSend(text) {
  if (chatStreaming) { toast("还在回答上一个问题，稍等一下", "info"); return; }
  text = (text || "").trim();
  const imgs = chatImages.slice();
  if (!text && !imgs.length) return;

  const input = $("#chat-text");
  if (input) { input.value = ""; input.style.height = "auto"; }

  // 用户气泡：有图先显示缩略图，再显示文字
  const userBubble = chatRow("user").bubble;
  if (imgs.length) {
    const wrap = document.createElement("div");
    wrap.className = "msg-images";
    imgs.forEach((src) => {
      const im = document.createElement("img");
      im.src = src;
      im.title = "点击放大";
      im.addEventListener("click", () => window.open(src, "_blank"));
      wrap.appendChild(im);
    });
    userBubble.appendChild(wrap);
  }
  if (text) {
    const t = document.createElement("div");
    t.textContent = text;
    userBubble.appendChild(t);
  }
  chatImages = [];
  renderAttachPreview();

  const { row, main, bubble } = chatRow("assistant");
  bubble.classList.add("typing");
  bubble.textContent = "…";
  const toolBox = document.createElement("div");
  toolBox.className = "chat-tools";
  main.appendChild(toolBox);

  const ctx = { acc: "", errored: false, done: false, jobId: null, main, bubble, toolBox };
  chatStreaming = true;
  chatSetState("思考中…", "muted");
  const btn = $("#btn-chat-send");
  if (btn) btn.disabled = true;

  try {
    const resp = await fetch("/api/chat", {
      method: "POST",
      headers: authHeaders(),
      body: JSON.stringify({ message: text, images: imgs }),
    });
    let st = await chatPumpSSE(resp, ctx);
    if (st === "broken" && ctx.jobId) {
      // 生成还在服务端跑，这里只是「看的人」断了 → 续接
      chatSetState("连接中断，正在重连…", "muted");
      localStorage.setItem(CHAT_RESUME_KEY, String(ctx.jobId));
      try { st = await chatResumeJob(ctx.jobId, ctx); } catch (_) {}
    }
    localStorage.removeItem(CHAT_RESUME_KEY);
    if (st === "broken" && !ctx.acc) {
      bubble.textContent = "连接断开了，没能接上这次的回复。可以再发一次，或刷新页面后我会自动接上。";
    }
  } catch (e) {
    if (ctx.jobId) {
      localStorage.setItem(CHAT_RESUME_KEY, String(ctx.jobId));
      try {
        const r = await chatResumeJob(ctx.jobId, ctx);
        if (r === "done" || ctx.acc) { return; }
      } catch (_) {}
    }
    bubble.textContent = `出错了：${e.message}`;
  } finally {
    bubble.classList.remove("typing");
    chatStreaming = false;
    chatJobId = null;
    if (btn) btn.disabled = false;
    chatSetState("空闲", "muted");
    chatScroll();
  }
}

/* 页面重开时：如果上一轮还在跑（或跑完了但没看到），自动接上。
   这是 xgg 里最容易漏的一环 —— 不接的话用户回来就看到空白。 */
async function chatResumeIfAny() {
  if (chatStreaming) return;
  let job = null;
  try { const r = await api("/api/chat/jobs/latest?running=1"); job = r && r.job; } catch (_) {}
  if (!job) return;
  const { row, main, bubble } = chatRow("assistant");
  bubble.classList.add("typing");
  bubble.textContent = "…";
  const toolBox = document.createElement("div");
  toolBox.className = "chat-tools";
  main.appendChild(toolBox);
  const ctx = { acc: "", errored: false, done: false, jobId: job.id, main, bubble, toolBox };
  chatStreaming = true;
  chatSetState("接续上一轮…", "muted");
  try {
    await chatResumeJob(job.id, ctx);
  } catch (_) {
    bubble.textContent = "（上一轮的回复没能接上，可以刷新页面重试）";
  } finally {
    bubble.classList.remove("typing");
    chatStreaming = false;
    chatSetState("空闲", "muted");
  }
}

async function chatLoadHistory() {
  try {
    const { items } = await api("/api/chat/history?limit=40");
    if (!items || !items.length) return;
    const log = $("#chat-log");
    log.innerHTML = "";
    for (const it of items) {
      const { main, bubble } = chatRow(it.role === "user" ? "user" : "assistant");
      renderChatText(bubble, it.content || "");
      if (it.meta && it.meta.tools && it.meta.tools.length) {
        const tb = document.createElement("div");
        tb.className = "chat-tools";
        main.appendChild(tb);
        for (const t of it.meta.tools) chatAddTool(t, tb);
      }
    }
    chatScroll();
  } catch (e) { console.warn(e); }
}

window.chatQuick = (t) => { navTo("chat"); chatSend(t); };

// ---------------------------------------------------------------- 图片上传
const MAX_IMG = 4;
const MAX_IMG_BYTES = 4 * 1024 * 1024;

function renderAttachPreview() {
  const box = $("#chat-attach-preview");
  if (!box) return;
  if (!chatImages.length) {
    box.classList.add("hidden");
    box.innerHTML = "";
    return;
  }
  box.classList.remove("hidden");
  box.innerHTML = chatImages
    .map((src, i) => `<div class="attach-thumb"><img src="${src}" alt="附图${i + 1}" /><button class="rm" data-i="${i}" title="移除">×</button></div>`)
    .join("");
  box.querySelectorAll(".rm").forEach((b) => {
    b.addEventListener("click", () => {
      chatImages.splice(Number(b.dataset.i), 1);
      renderAttachPreview();
    });
  });
}

function readImageFile(file) {
  return new Promise((resolve, reject) => {
    if (!/^image\/(png|jpeg|webp|gif)$/.test(file.type)) {
      reject(new Error(`「${file.name}」不是支持的图片格式（只收 PNG/JPG/WebP/GIF）`));
      return;
    }
    if (file.size > MAX_IMG_BYTES) {
      reject(new Error(`「${file.name}」太大了（${(file.size / 1048576).toFixed(1)}MB，上限 4MB）`));
      return;
    }
    const fr = new FileReader();
    fr.onload = () => resolve(String(fr.result || ""));
    fr.onerror = () => reject(new Error(`读不了「${file.name}」`));
    fr.readAsDataURL(file);
  });
}

async function addImageFiles(files) {
  const list = [...(files || [])];
  for (const f of list) {
    if (chatImages.length >= MAX_IMG) {
      toast(`一次最多带 ${MAX_IMG} 张图`, "error");
      break;
    }
    try {
      chatImages.push(await readImageFile(f));
    } catch (e) {
      toast(e.message, "error");
    }
  }
  renderAttachPreview();
}

(function bindImageUpload() {
  const btn = $("#btn-chat-attach");
  const file = $("#chat-file");
  if (btn && file) {
    btn.addEventListener("click", () => file.click());
    file.addEventListener("change", async () => {
      await addImageFiles(file.files);
      file.value = "";   // 允许重复选同一张
    });
  }
  // 直接粘贴截图（Cmd/Ctrl+V）—— 小白最常见的传图方式
  const ta = $("#chat-text");
  if (ta) {
    ta.addEventListener("paste", async (e) => {
      const items = [...(e.clipboardData?.items || [])];
      const imgs = items.filter((x) => x.type.startsWith("image/")).map((x) => x.getAsFile()).filter(Boolean);
      if (imgs.length) {
        e.preventDefault();
        await addImageFiles(imgs);
      }
    });
    // 拖图进来
    ta.addEventListener("dragover", (e) => { e.preventDefault(); });
    ta.addEventListener("drop", async (e) => {
      const files = [...(e.dataTransfer?.files || [])].filter((f) => f.type.startsWith("image/"));
      if (files.length) { e.preventDefault(); await addImageFiles(files); }
    });
  }
})();

(function bindChat() {
  const send = $("#btn-chat-send");
  const input = $("#chat-text");
  if (send) send.addEventListener("click", () => chatSend(input.value));
  if (input) {
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        chatSend(input.value);
      }
    });
    input.addEventListener("input", () => {
      input.style.height = "auto";
      input.style.height = Math.min(160, input.scrollHeight) + "px";
    });
  }
  const clr = $("#btn-chat-clear");
  if (clr) clr.addEventListener("click", async () => {
    if (!confirm("清空全部对话记录？")) return;
    await api("/api/chat/clear", { method: "POST", body: "{}" });
    $("#chat-log").innerHTML = `<div class="chat-empty"><div class="chat-empty-icon">${icon("robot", "ic-lg")}</div><p><strong>对话已清空。</strong></p></div>`;
    toast("已清空", "ok");
  });
})();

// ---------------------------------------------------------------- 智能日志（米家 + 中枢双栏）
let SL_MODE = "all";

function slHM(tsSec) {
  if (!tsSec) return "--:--";
  const d = new Date(tsSec * 1000);
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  const ss = String(d.getSeconds()).padStart(2, "0");
  return `${hh}:${mm}:${ss}`;
}

function slDay(tsSec) {
  if (!tsSec) return "未知日期";
  const d = new Date(tsSec * 1000);
  const now = new Date();
  const key = (x) => `${x.getFullYear()}-${String(x.getMonth() + 1).padStart(2, "0")}-${String(x.getDate()).padStart(2, "0")}`;
  if (key(d) === key(now)) return "今天";
  const y = new Date(now.getTime() - 86400000);
  if (key(d) === key(y)) return "昨天";
  return key(d);
}

function slCollapse(items) {
  const out = [];
  for (const it of items || []) {
    const prev = out[out.length - 1];
    const same = prev
      && prev.name === it.name
      && Boolean(prev.ok) === Boolean(it.ok)
      && (prev.targets || []).join() === (it.targets || []).join()
      && (prev.error || prev.code || "") === (it.error || it.code || "");
    if (same) {
      prev.n += 1;
      prev.firstTs = it.ts;
      continue;
    }
    out.push({ ...it, n: 1, firstTs: it.ts });
  }
  return out;
}

function slRenderList(host, items, emptyMsg = "暂无记录") {
  if (!host) return;
  if (!items || !items.length) {
    host.innerHTML = `<div class="sl-empty">${esc(emptyMsg)}</div>`;
    return;
  }
  const merged = slCollapse(items);
  let html = "";
  let day = "";
  for (const it of merged) {
    const d = slDay(it.ts);
    if (d !== day) {
      html += `<div class="sl-day">${esc(d)}</div>`;
      day = d;
    }
    const bad = it.ok === 0 || it.kind === "error";
    const code = it.error || it.code || "";
    const chips = [];
    if (bad && code) chips.push(`<span class="sl-chip">${esc(code)}</span>`);
    if (bad && it.reason) chips.push(`<span class="sl-chip">${esc(it.reason)}</span>`);
    const metaBits = [];
    const tgtNew = (it.targets || []).filter((t) => t && !(it.name || "").includes(t));
    if (tgtNew.length) metaBits.push(esc(tgtNew.join("、")));
    if (bad && it.msg) metaBits.push(esc(it.msg));
    const meta = (chips.length || metaBits.length)
      ? `<div class="sl-meta">${chips.join("")}${metaBits.join(" · ")}</div>`
      : "";
    const title = it.n > 1
      ? `${it.name}\n${slHM(it.firstTs)} – ${slHM(it.ts)}，共 ${it.n} 次`
      : (it.text || it.name || "");
    html += `<div class="sl-item ${bad ? "bad" : "ok"}" title="${esc(title)}">
      <span class="sl-tm">${slHM(it.ts)}</span>
      <span class="sl-nm">${esc(it.name || "(未命名)")}${it.n > 1 ? `<span class="sl-x">×${it.n}</span>` : ""}</span>
      <span class="sl-st">${bad ? "失败" : "成功"}</span>
      ${meta}
    </div>`;
  }
  host.innerHTML = html;
}

async function loadSceneLogs(refresh = false) {
  const miHost = $("#sl-mi-list");
  const gwHost = $("#sl-gw-list");
  const q = ($("#sl-search")?.value || "").trim();
  const onlyFail = SL_MODE === "fail";
  const gwOnlyErr = Boolean($("#sl-gw-err")?.checked) || onlyFail;
  const qsMi = new URLSearchParams({
    limit: "200",
    only_fail: onlyFail ? "true" : "false",
    refresh: refresh ? "true" : "false",
  });
  if (q) qsMi.set("q", q);
  const qsGw = new URLSearchParams({
    hours: "12",
    only_error: gwOnlyErr ? "true" : "false",
    pages: "4",
  });
  if (q) qsGw.set("q", q);

  try {
    const res = await api(`/api/scene-logs?${qsMi.toString()}`);
    const st = res.stats || {};
    const hint = $("#sl-mi-hint");
    if (hint) {
      let msg = `24h 共 ${st.total || 0} 条，失败 ${st.failed || 0} 条`;
      if (res.fetched && res.fetched.ok === false) {
        msg += ` · 拉取失败：${res.fetched.error || ""}`;
      }
      hint.textContent = msg;
    }
    slRenderList(
      miHost,
      res.items || [],
      refresh ? "暂无记录" : "本地暂无记录，点击「刷新」或「补齐 72h 历史」拉取"
    );
  } catch (e) {
    if (miHost) miHost.innerHTML = `<div class="sl-empty">读取失败：${esc(e.message)}</div>`;
  }

  try {
    const res = await api(`/api/gateway/logs/view?${qsGw.toString()}`);
    const hint = $("#sl-gw-hint");
    if (!res.connected) {
      if (hint) hint.textContent = "网关未连接";
      slRenderList(gwHost, [], "中枢网关未连接");
    } else {
      if (hint) hint.textContent = `近 ${res.hours}h 共 ${res.count || 0} 条`;
      slRenderList(gwHost, res.items || [], "近 12h 暂无记录");
    }
  } catch (e) {
    if (gwHost) gwHost.innerHTML = `<div class="sl-empty">读取失败：${esc(e.message)}</div>`;
  }
}

(function bindSceneLogs() {
  $("#sl-seg")?.addEventListener("click", (e) => {
    const b = e.target.closest("button[data-mode]");
    if (!b) return;
    $$("#sl-seg button").forEach((x) => x.classList.toggle("on", x === b));
    SL_MODE = b.dataset.mode;
    loadSceneLogs(false);
  });
  $("#sl-gw-err")?.addEventListener("change", () => loadSceneLogs(false));
  $("#sl-search")?.addEventListener("input", () => loadSceneLogs(false));
  $("#btn-sl-refresh")?.addEventListener("click", async () => {
    const btn = $("#btn-sl-refresh");
    btn.disabled = true;
    try {
      await loadSceneLogs(true);
      toast("日志已刷新", "ok");
    } finally {
      btn.disabled = false;
    }
  });
  $("#btn-sl-sync")?.addEventListener("click", async () => {
    const btn = $("#btn-sl-sync");
    btn.disabled = true;
    try {
      const r = await api("/api/scene-logs/sync", { method: "POST", body: JSON.stringify({ hours: 72 }) });
      if (r.ok) {
        toast(`已补齐 ${r.count || 0} 条米家智能日志`, "ok");
        await loadSceneLogs(false);
      } else {
        toast(`补齐失败：${r.error || "未知错误"}`, "error");
      }
    } catch (e) {
      toast(e.message, "error");
    } finally {
      btn.disabled = false;
    }
  });
})();
