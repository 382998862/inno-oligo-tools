/* ============================================================================
 * 分析工具平台 · 外壳前端
 * ----------------------------------------------------------------------------
 * 职责：登录态、左侧菜单路由、工具门户、统一任务中心、用户与审核设置，
 *       以及「把某个工具的页面片段 + 它的 JS 装载进工具工作区」。
 *
 * 工具是插件：外壳不认识任何具体工具的业务。契约见 engine/tools.py 顶部注释，
 * 前端侧每个工具需要注册 window.InnoTool = { id, mount(host, shell), unmount() }。
 * ========================================================================== */
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g,
  c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtTime = (s) => String(s || "").replace("T", " ").slice(0, 19);
// 任务表里秒没意义，列也放不下 19 位，统一到分钟
const fmtMin = (s) => fmtTime(s).slice(0, 16);
const RUN_BADGE = { running: "badge-run", done: "badge-ok", partial: "badge-warn", empty: "badge-empty" };

// ---------------------------------------------------------------- 登录态
const TOKEN_KEY = "crossrx_token";
let _token = localStorage.getItem(TOKEN_KEY) || "";
function gotoTool() { location.replace("/login.html"); }
function setToken(t) { _token = t || ""; if (t) localStorage.setItem(TOKEN_KEY, t); else localStorage.removeItem(TOKEN_KEY); }

async function api(path, opts = {}) {
  const o = { ...opts, headers: { "Content-Type": "application/json", ...(opts.headers || {}) } };
  if (_token) {
    // 双通道：X-Auth-Token 是我们的专有头（网关不会注入/覆盖）；
    // Authorization 保留给标准场景，服务端只在值以 v1. 开头时才采信。
    o.headers["X-Auth-Token"] = _token;
    o.headers["Authorization"] = "Bearer " + _token;
  }
  if (o.body && typeof o.body !== "string") o.body = JSON.stringify(o.body);
  let r;
  try { r = await fetch(path, o); }
  catch (e) { return { ok: false, error: "网络异常：" + e.message }; }
  if (r.status === 401) { setToken(""); gotoTool(); return { ok: false, error: "登录已过期" }; }
  let d = null;
  try { d = await r.json(); } catch (e) { d = { ok: false, error: "响应非 JSON" }; }
  if (!r.ok && d && !d.error && d.detail) d.error = d.detail;
  if (!r.ok && d) d._http = r.status;
  // 积分不足：顺手把侧栏余额刷新一下，让用户看到差多少（工具内部也能拿到同一份提示）
  if (r.status === 402 && d && d.points_short && path !== "/api/auth/me") {
    api("/api/auth/me").then(m => {
      if (m && m.ok && m.points != null) { S.points = m.points; renderPoints(); }
    }).catch(() => {});
  }
  return d;
}
// 浏览器直接下载 / iframe / <script src> 无法带请求头 → 用 query 传令牌。
// 参数名用 xauth：有的网关会往 URL 追加自己的 token 参数，同名会互相干扰。
function withToken(url) {
  return url + (url.includes("?") ? "&" : "?") + "xauth=" + encodeURIComponent(_token);
}

// 交给各工具的 API（工具只准碰 /api/tools/<tid>/... 与 /api/auth/me）
// perms / hasPerm 让工具按动作权限决定按钮能不能点（服务端仍会兜一次，前端只是别让用户白点）
const SHELL_API = {
  api, withToken, esc, fmtTime, $, $$,
  token: () => _token,
  hasPerm, perms: () => S.perms,
  toast,                       // 工具需要给用户一句反馈时直接用外壳的提示条
};

// ---------------------------------------------------------------- 全局状态
const S = {
  user: null,
  points: null,          // 积分余额（/api/auth/me 下发，启动任务后刷新）
  perms: [],             // 当前角色的动作权限（服务端 /api/auth/me 下发）
  menus: [],             // 当前角色可见的左侧菜单
  roles: {},             // rid -> 角色定义（设置页用）
  roleIds: [],
  roleMeta: {},          // 角色可选项（菜单/权限/工具字典）
  roleUsage: {},         // rid -> 在用的用户数
  tools: [],
  categories: [],        // 工具分类（/api/tools 下发，门户按此分组）
  toolMeta: {},          // tid -> manifest detail
  toolNames: {},
  runs: [],
  groups: [],
  allowedTools: [],      // 当前角色能用的工具 ID
  curTool: "",           // 当前进入的工具
  curRunId: "",          // 外壳认为「正在查看」的任务
  filter: { tool: "", status: "", view: "list" },
  taskTimer: null,
  mounted: "",           // 当前已 mount 的工具
  notes: [],             // 铃铛「待处理」（状态型，无已读）
  bellNotices: [],       // 铃铛「公告」历史（含已读，可回看）
  bellAt: 0,             // 上次拉通知的时间（30s 去抖）
  setSec: "",            // 设置页当前分区（settings/users/roles/...）
  audit: null,           // 操作日志面板状态（筛选条件 + 当前页）
  learnDocs: [],         // 学习文档目录
  learnTid: "",          // 当前正在读的文档
  learnEditing: false,   // 学习文档是否处于编辑态（切走时要提示未保存）
};

// 动作权限判定（前端侧；真正的拦截在接口层）
function hasPerm(p) { return (S.perms || []).includes(p); }

// 左侧菜单按角色收敛：没权限的入口直接不渲染，而不是渲染出来点不动
function applyMenuPerms() {
  const menus = S.menus || [];
  const links = $$("#menu a");
  links.forEach(a => {
    const ok = menus.includes(a.dataset.v);
    a.style.display = ok ? "" : "none";
  });
  const cur = links.find(a => a.classList.contains("on") && a.style.display !== "none");
  if (!cur) {
    const first = links.find(a => a.style.display !== "none");
    if (first) first.click();
  }
}

function toast(text, ok = true) {
  const el = $("#toast") || (() => {
    const d = document.createElement("div");
    d.id = "toast"; document.body.appendChild(d); return d;
  })();
  el.textContent = text;
  el.className = "toast on " + (ok ? "ok" : "err");
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.className = "toast"; }, 2600);
}

// ---------------------------------------------------------------- 通用弹窗
const Modal = {
  _resolve: null,
  open({ title, body, fields = [], okText = "确定" }) {
    $("#mTitle").textContent = title;
    $("#mBody").innerHTML = body || "";
    const inputStyle = "width:100%;padding:6px 9px;border:1px solid var(--line);border-radius:6px";
    $("#mFields").innerHTML = fields.map(f => {
      const label = `<span style="font-size:12px;color:var(--sub);display:block;margin-bottom:3px">${esc(f.label)}</span>`;
      // select：用于「改角色」这类需要从固定集合里选一项的场景
      if (f.type === "select") {
        return `<label style="display:block;margin-bottom:8px">${label}
          <select id="mf_${f.key}" style="${inputStyle}">${
            (f.options || []).map(o => `<option value="${esc(o.value)}" ${
              String(o.value) === String(f.value ?? "") ? "selected" : ""}${o.disabled ? " disabled" : ""}>${esc(o.label)}</option>`).join("")
          }</select></label>`;
      }
      return `<label style="display:block;margin-bottom:8px">${label}
        <input id="mf_${f.key}" type="${f.type || "text"}" value="${esc(f.value || "")}"
               placeholder="${esc(f.placeholder || "")}" style="${inputStyle}"></label>`;
    }).join("");
    $("#mOk").textContent = okText;
    $("#modal").style.display = "flex";
    setTimeout(() => { const i = $("#mFields input"); if (i) i.focus(); }, 30);
    return new Promise(res => { this._resolve = res; });
  },
  close(val) {
    $("#modal").style.display = "none";
    const r = this._resolve; this._resolve = null;
    if (r) r(val);
  },
};
const _mCancel = $("#mCancel"), _mOk = $("#mOk"), _modal = $("#modal");
if (_mCancel) _mCancel.onclick = () => Modal.close(null);
if (_mOk) _mOk.onclick = () => {
  const fields = $$("#mFields input, #mFields select");
  Modal.close(fields.length ? Object.fromEntries(fields.map(i => [i.id.replace(/^mf_/, ""), i.value])) : true);
};
if (_modal) _modal.onclick = (e) => { if (e.target.id === "modal") Modal.close(null); };

const ask = (title, body, fields, okText) => Modal.open({ title, body, fields, okText });
const confirmBox = (title, body, okText = "确定") => Modal.open({ title, body, okText });

// ---------------------------------------------------------------- 菜单路由
const VIEW_LABEL = { tools: "分析工具", tasks: "我的任务", learn: "学习文档", settings: "设置" };

// 顶栏左侧面包屑：视图名 / 工具名
function setCrumb(parts) {
  const el = $("#tbCrumb");
  if (!el) return;
  el.innerHTML = parts.filter(Boolean).map((p, i, arr) =>
    (i ? '<span class="sep">/</span>' : "") +
    (i === arr.length - 1 ? `<b>${esc(p)}</b>` : esc(p))
  ).join("");
}

function goView(v) {
  // 只切外壳自己的视图。工具页面里也用了 .view 这个类名（配置页/报告页…），
  // 若不加限定就会把工具的 view 一起关掉，甚至反过来被工具关掉整个工作区。
  $$("main.content > .view").forEach(x => x.classList.remove("on"));
  const el = $("#view-" + v);
  if (el) el.classList.add("on");
  $$("#menu a").forEach(a => a.classList.toggle("on", a.dataset.v === v ||
    (v === "workspace" && a.dataset.v === "tools")));
  // 工具页先落「分析工具」，具体工具名由 openTool 补上（那里才知道点的是哪个）
  setCrumb([v === "workspace" ? "分析工具" : (VIEW_LABEL[v] || "")]);
  closeTopPops();
  // 离开设置页就把「设置分区」的 hash 清掉：否则下次刷新会被带回设置，
  // 而不是回到用户离开时看的页面（hash 只用来记住设置内部的当前位置）。
  if (v !== "settings" && /^#settings\//.test(location.hash || "")) {
    try { history.replaceState(null, "", location.pathname + location.search); } catch (e) { /* ignore */ }
  }
  window.scrollTo(0, 0);
}
$$("#menu a").forEach(a => a.onclick = () => {
  const v = a.dataset.v;
  if (v === "tools") openToolList();
  if (v === "tasks") { goView("tasks"); loadTasks(); }
  if (v === "learn") openLearn();
  if (v === "settings") { goView("settings"); loadSettings(); }
});

// ---------------------------------------------------------------- 用户区（顶栏右上角）
function renderMe() {
  const u = S.user || {};
  const name = u.display_name || u.username || "";
  const initial = (name || "?").trim().slice(0, 1);
  const roleTxt = u.role_label || (u.is_admin ? "管理员" : "普通用户");
  const me = $("#meBox");
  if (me) {
    me.innerHTML = `
      <div class="me-avatar">${esc(initial)}</div>
      <div class="me-name">${esc(name)}</div>
      <span class="caret">▾</span>`;
  }
  const av = $("#meAvatar"); if (av) av.textContent = initial;
  const nm = $("#meName"); if (nm) nm.textContent = name || "—";
  const rl = $("#meRole");
  if (rl) rl.textContent = [u.username || "", roleTxt].filter(Boolean).join(" · ");
  const vb = $("#verBox"); if (vb) vb.textContent = "v3.3 · 平台外壳";
  renderPoints();
}

// ---------------------------------------------------------------- 积分
const PT_COST = 10, PT_DAILY = 100;

function renderPoints() {
  const box = $("#ptsBox");
  if (!box) return;
  const n = S.points;
  if (n == null) { box.innerHTML = ""; return; }
  const prices = (S.tools || []).map(t => Number(t.cost != null ? t.cost : PT_COST))
    .filter(c => c > 0);
  const lo = prices.length ? Math.min(...prices) : PT_COST;
  const hi = prices.length ? Math.max(...prices) : PT_COST;
  const range = lo === hi ? `${lo}` : `${lo}–${hi}`;
  box.innerHTML = `
    <button class="tb-pts-btn${n < lo ? " low" : ""}" id="btnPts"
            title="当前余额 ${nf(n)} 积分 · 按工具 ${range} 积分/次 · 每天登录 +${PT_DAILY}">
      ${nf(n)} <span class="u">积分</span>
    </button>`;
  const b = $("#btnPts");
  if (b) b.onclick = showPoints;
}

/* ---------------- 顶栏下拉：通知 / 用户 ---------------- */
function closeTopPops() {
  ["#bellPop", "#userPop", "#ptsPop"].forEach(sel => {
    const p = $(sel); if (p) p.hidden = true;
  });
  ["#btnBell", "#meBox"].forEach(sel => {
    const b = $(sel); if (b) b.classList.remove("on");
  });
}

function toggleTopPop(popSel, btnSel) {
  const p = $(popSel);
  if (!p) return;
  const willOpen = p.hidden;
  closeTopPops();
  if (!willOpen) return;
  p.hidden = false;
  const b = $(btnSel); if (b) b.classList.add("on");
  if (popSel === "#bellPop") { renderBell(); loadBell(true); }
}

// 通知：后端分两段回来 —— items 是「现在需要处理的事」（状态型，无已读），
// notices 是公告历史（含已读，可回看）。展开即刷新。
const NOTE_IC = { run: "▶", warn: "!", user: "👤", fb: "✉" };

function bellCount() {
  return (S.notes || []).reduce((a, x) => a + (x.n || 0), 0)
    + (S.bellNotices || []).filter(x => !x.read).length;
}

function refreshBellDot() {
  const dot = $("#bellDot");
  if (dot) dot.hidden = !bellCount();
}

let _bellSeq = 0;

async function loadBell(force) {
  const now = Date.now();
  if (!force && now - (S.bellAt || 0) < 30000) return;
  S.bellAt = now;
  // 请求序号：登录时 boot 的刷新与本地的强制刷新会并发，
  // 只认最后一次发出的响应，否则旧响应回来会把刚打上的「已读」冲掉。
  const seq = ++_bellSeq;
  const r = await api("/api/notifications");
  if (!r.ok || seq !== _bellSeq) return;
  S.notes = r.items || [];
  S.bellNotices = r.notices || [];
  refreshBellDot();
  if (!$("#bellPop").hidden) renderBell();
}

function renderBell() {
  const pop = $("#bellPop");
  if (!pop) return;
  const items = S.notes || [];
  const notices = S.bellNotices || [];
  const total = items.reduce((a, x) => a + (x.n || 0), 0);
  const unread = notices.filter(x => !x.read).length;
  const head = [
    items.length ? total + " 项待处理" : "",
    unread ? unread + " 条未读公告" : (notices.length ? notices.length + " 条公告" : ""),
  ].filter(Boolean).join(" · ");
  const sec = (t) => `<div class="tb-pop-sec">${t}</div>`;
  pop.innerHTML = `
    <div class="tb-pop-hd"><span>通知</span>
      <span class="tb-pop-n">${esc(head || "暂无消息")}</span></div>
    ${items.length ? sec("待处理") + items.map((x, i) => `
      <button class="tb-note ${esc(x.level || "info")}" data-i="${i}">
        <span class="tb-note-ic">${esc(NOTE_IC[x.icon] || "•")}</span>
        <span>
          <span class="tb-note-t">${esc(x.title || "")}</span>
          <span class="tb-note-d">${esc(x.desc || "")}</span>
        </span>
      </button>`).join("") : ""}
    ${notices.length ? sec("公告") + notices.map((x, i) => `
      <button class="tb-note notice ${esc(x.level || "info")}${x.read ? " read" : ""}" data-n="${i}">
        <span class="tb-note-ic">◎</span>
        <span>
          <span class="tb-note-t">${esc(x.title || "")}</span>
          <span class="tb-note-d">${esc((x.created_at || "").replace("T", " ").slice(0, 16))}${x.read ? " · 已读" : ""}</span>
        </span>
        ${x.read ? "" : `<i class="tb-note-dot"></i>`}
      </button>`).join("") : ""}
    ${!items.length && !notices.length ? `<div class="tb-empty">暂时没有通知</div>` : ""}`;
  pop.querySelectorAll(".tb-note[data-i]").forEach(btn => {
    btn.onclick = () => {
      const it = items[Number(btn.dataset.i)];
      closeTopPops();
      if (!it) return;
      if (it.link === "settings") { goView("settings"); loadSettings(); }
      else if (it.link === "feedback") {
        // 直达「设置 → 反馈建议」：loadSettings 是异步的，等它铺好分区再切
        goView("settings");
        Promise.resolve(loadSettings()).then(() => setSetSec("feedback"));
      }
      else { goView("tasks"); loadTasks(); }
    };
  });
  // 公告：已读的也能点开回看，未读的顺手补记已读（不必等遮罩）
  pop.querySelectorAll(".tb-note[data-n]").forEach(btn => {
    btn.onclick = () => {
      const it = notices[Number(btn.dataset.n)];
      closeTopPops();
      if (!it) return;
      if (!it.read) {
        it.read = true;
        refreshBellDot();
        api(`/api/notices/${encodeURIComponent(it.id)}/read`, { method: "POST" });
      }
      mountNoticeCard(it, { btn: "关闭", free: true,
        prog: (it.created_at || "").replace("T", " ").slice(0, 16) });
    };
  });
}

/* ---------------- 登录通知（遮罩展示） ---------------- */
let _noticeQ = [], _noticeI = 0;
const NOTICE_LABEL = { info: "通知", warn: "注意", danger: "重要", success: "公告" };

async function checkNotices() {
  const r = await api("/api/notices/pending");
  if (!r.ok || !(r.items || []).length) return;
  _noticeQ = r.items;
  _noticeI = 0;
  renderNotice();
}

/** 单条公告卡片。登录遮罩（强制逐条确认）与铃铛回看共用同一个渲染。 */
function mountNoticeCard(it, opts) {
  opts = opts || {};
  const old = document.getElementById("noticeMask");
  if (old) old.remove();
  const mask = document.createElement("div");
  mask.id = "noticeMask";
  mask.className = "notice-mask";
  mask.innerHTML = `
    <div class="notice-card" role="dialog" aria-modal="true">
      <div class="notice-head">
        <span class="notice-badge ${esc(it.level || "info")}">${esc(NOTICE_LABEL[it.level] || "通知")}</span>
        <h3 class="notice-title">${esc(it.title || "")}</h3>
      </div>
      <div class="notice-body">${esc(it.body || "")}</div>
      <div class="notice-foot">
        <span class="notice-prog">${esc(opts.prog
          || (it.created_at || "").replace("T", " ").slice(0, 16))}</span>
        <button class="btn btn-p" id="noticeOk">${esc(opts.btn || "我知道了")}</button>
      </div>
    </div>`;
  document.body.appendChild(mask);
  const ok = mask.querySelector("#noticeOk");
  ok.onclick = () => {
    if (opts.onOk) opts.onOk({ mask, btn: ok });
    else mask.remove();
  };
  // 回看模式（opts.free）允许点空白关闭；登录遮罩必须点按钮，避免被误触跳过
  if (opts.free) {
    mask.addEventListener("click", (e) => { if (e.target === mask) mask.remove(); });
  }
  ok.focus();
  return mask;
}

function renderNotice() {
  const it = _noticeQ[_noticeI];
  if (!it) return;
  const multi = _noticeQ.length > 1;
  const last = _noticeI + 1 >= _noticeQ.length;
  mountNoticeCard(it, {
    prog: multi ? `第 ${_noticeI + 1} / ${_noticeQ.length} 条` : "",
    btn: last ? "我知道了" : "下一条",
    onOk: async ({ mask, btn }) => {
      btn.disabled = true;
      // 先记已读再翻页：即使网络慢，用户也不会被同一条拦两次
      await api(`/api/notices/${encodeURIComponent(it.id)}/read`, { method: "POST" });
      markNoticeReadLocal(it.id);
      mask.remove();
      _noticeI++;
      if (_noticeI < _noticeQ.length) renderNotice();
      // 读完最后一条：强制重拉一次，让铃铛「公告」区立刻显示已读态
      else loadBell(true);
    },
  });
}

/** 本地把某条公告标成已读，并同步铃铛红点（不重新拉接口）。 */
function markNoticeReadLocal(nid) {
  const hit = (S.bellNotices || []).find(x => x.id === nid);
  if (hit) hit.read = true;
  refreshBellDot();
}

/* ---------------- 捐助 ---------------- */
function showDonate() {
  const old = document.getElementById("donateMask");
  if (old) old.remove();
  const mask = document.createElement("div");
  mask.id = "donateMask";
  mask.className = "donate-mask";
  mask.innerHTML = `
    <div class="donate-box" role="dialog" aria-modal="true" aria-label="支持平台">
      <button class="donate-x" aria-label="关闭">×</button>
      <h3>支持这个平台</h3>
      <p class="donate-sub">平台是自费在跑：服务器、NCBI 请求、以及验证用的耗材。如果它对你有用，欢迎扫码支持，金额随意。</p>
      <div class="donate-grid">
        <figure class="donate-item">
          <img src="/donate/alipay.jpg?v=1" alt="支付宝收款码">
          <figcaption><span class="dp dp-ali">支付宝</span>扫一扫</figcaption>
        </figure>
        <figure class="donate-item">
          <img src="/donate/wechat.jpg?v=1" alt="微信收款码">
          <figcaption><span class="dp dp-wx">微信</span>扫一扫</figcaption>
        </figure>
      </div>
      <p class="donate-tip">付款备注里写一下你的用户名，我好在积分上给你记一笔回馈。</p>
      <div class="donate-acts"><button class="btn btn-p" id="donateOk">知道了</button></div>
    </div>`;
  document.body.appendChild(mask);
  const close = () => mask.remove();
  mask.addEventListener("click", (e) => { if (e.target === mask) close(); });
  mask.querySelector(".donate-x").onclick = close;
  mask.querySelector("#donateOk").onclick = close;
  const esc = (e) => { if (e.key === "Escape") { close(); document.removeEventListener("keydown", esc); } };
  document.addEventListener("keydown", esc);
}

/* ---------------- 反馈 / 建议 ----------------
 *
 * 入口在顶栏（铃铛左边）。提交后服务端先落盘再给管理员发邮件，
 * 所以邮件没配也不会丢 —— 文案里要说清楚"后台能看到"，别让用户以为白填。
 */
function currentPageLabel() {
  const q = new URLSearchParams(location.search || "");
  const t = (q.get("tool") || "").trim();
  if (t) return "工具 " + t;
  const v = document.querySelector(".view.on");
  const id = v ? String(v.id || "").replace(/^view-/, "") : "";
  return VIEW_LABEL[id] || id || "";
}

function showFeedback() {
  closeTopPops();
  const old = document.getElementById("fbMask");
  if (old) old.remove();
  const mask = document.createElement("div");
  mask.id = "fbMask";
  mask.className = "fbm-mask";
  mask.innerHTML = `
    <div class="fbm-box" role="dialog" aria-modal="true" aria-label="反馈或建议">
      <button class="fbm-x" aria-label="关闭">×</button>
      <h3>反馈 / 建议</h3>
      <p class="fbm-sub">用起来不顺手、结果看着不对、想要个新功能，都写在这里。
        提交后会直接发邮件给管理员，处理进度可以在「设置 → 反馈建议」里看。</p>

      <div class="fbm-field">
        <label for="fbKind">类型</label>
        <select id="fbKind">
          <option value="suggest">功能建议</option>
          <option value="bug">问题反馈</option>
          <option value="data">数据 / 结果有误</option>
          <option value="other">其他</option>
        </select>
      </div>

      <div class="fbm-field">
        <label for="fbTitle">一句话标题（可不填）</label>
        <input id="fbTitle" maxlength="80" placeholder="例如：希望基因序列下载支持批量">
      </div>

      <div class="fbm-field">
        <label for="fbBody">详细描述 *</label>
        <textarea id="fbBody" maxlength="3000"
          placeholder="说清楚三件事就够了：①你当时在做什么 ②期望是什么 ③实际发生了什么（有报错就把提示抄过来）"></textarea>
      </div>

      <div class="fbm-meta" id="fbMeta"></div>

      <div class="fbm-acts">
        <span class="fbm-msg" id="fbMsg"></span>
        <button class="btn btn-g" id="fbCancel">取消</button>
        <button class="btn btn-p" id="fbSend">提交反馈</button>
      </div>
    </div>`;
  document.body.appendChild(mask);
  const close = () => mask.remove();
  mask.addEventListener("click", (e) => { if (e.target === mask) close(); });
  mask.querySelector(".fbm-x").onclick = close;
  mask.querySelector("#fbCancel").onclick = close;

  const page = currentPageLabel();
  const who = (S.user || {});
  mask.querySelector("#fbMeta").innerHTML =
    `当前页面：<b>${esc(page || "—")}</b> · 提交人：<b>${esc(who.display_name || who.username || "")}</b>` +
    (who.email ? ` · 回复邮箱：<b>${esc(who.email)}</b>`
               : ` · 你还没填邮箱，管理员只能在这里回复`);

  const bodyEl = mask.querySelector("#fbBody");
  const msgEl = mask.querySelector("#fbMsg");
  const btn = mask.querySelector("#fbSend");
  bodyEl.focus();
  btn.onclick = async () => {
    const body = (bodyEl.value || "").trim();
    if (body.length < 4) {
      msgEl.style.color = "#b42318";
      msgEl.textContent = "请把问题或建议写清楚一点（至少 4 个字）";
      bodyEl.focus();
      return;
    }
    btn.disabled = true;
    msgEl.style.color = "";
    msgEl.textContent = "提交中…";
    const r = await api("/api/feedback", {
      method: "POST",
      body: {
        kind: mask.querySelector("#fbKind").value,
        title: (mask.querySelector("#fbTitle").value || "").trim(),
        body, page,
      },
    });
    btn.disabled = false;
    if (!r.ok) {
      msgEl.style.color = "#b42318";
      msgEl.textContent = r.error || "提交失败，请稍后再试";
      return;
    }
    mask.querySelector(".fbm-box").innerHTML = `
      <div class="fbm-ok">
        <div class="ic">✓</div>
        <h4>已收到，谢谢！</h4>
        <p>${esc(r.message || "反馈已提交。")}<br>
           <span style="color:#98a2b3">编号 ${esc(r.id || "")}${r.mailed ? "" : "（邮件通知暂未发出，后台已记录）"}</span></p>
        <div style="margin-top:16px"><button class="btn btn-p" id="fbDone">关闭</button></div>
      </div>`;
    const done = mask.querySelector("#fbDone");
    if (done) done.onclick = close;
    done && done.focus();
  };
  const onKey = (e) => {
    if (e.key === "Escape") { close(); document.removeEventListener("keydown", onKey); }
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); btn.click(); }
  };
  document.addEventListener("keydown", onKey);
}

function nf(n) { return String(n == null ? 0 : n).replace(/\B(?=(\d{3})+(?!\d))/g, ","); }

const PT_REASON = {
  daily_login: "每日登录", run: "启动分析", run_failed: "启动失败退回",
  refund: "退回", admin_adjust: "管理员调整",
};

function ptReason(x) {
  const r = String(x || "");
  if (PT_REASON[r]) return PT_REASON[r];
  if (r.startsWith("admin:")) return "管理员：" + r.slice(6);
  if (r.startsWith("tool:")) return "工具计算 · " + r.slice(5);
  return r || "—";
}

async function showPoints() {
  const pop = $("#ptsPop");
  if (!pop) return;
  const willOpen = pop.hidden;
  closeTopPops();
  if (!willOpen) return;          // 再点一次 = 收起
  pop.hidden = false;
  pop.innerHTML = `<div class="pts-drop-empty">加载中…</div>`;
  const r = await api("/api/points/me?limit=40");
  if (!r || !r.ok) {
    pop.innerHTML = `<div class="pts-drop-empty">积分信息加载失败</div>`;
    return;
  }
  S.points = r.balance;
  renderPoints();
  const rule = (r.run_cost_varied ? `每次 ${r.run_cost}–${r.run_cost_max} 分` : `每次 ${r.run_cost} 分`)
    + `（按工具定）· 每天登录 +${r.daily_bonus} 分`
    + (r.bonus_claimed_today ? "（今日已领）" : "（今日未领）");
  const list = (r.history || []).map(h => `
    <div class="pts-drop-item">
      <span class="pts-drop-time">${esc((h.ts || "").slice(5, 16))}</span>
      <span class="pts-drop-reason">${esc(ptReason(h.reason))}${h.by ? ` · ${esc(h.by)}` : ""}</span>
      <span class="pts-drop-delta ${h.delta > 0 ? "pos" : "neg"}">${h.delta > 0 ? "+" : ""}${h.delta}</span>
    </div>`).join("");
  pop.innerHTML = `
    <div class="pts-drop-head">
      <span class="pts-drop-bal">${nf(r.balance)}</span>
      <span class="pts-drop-unit">积分</span>
    </div>
    <div class="pts-drop-rule">${esc(rule)}</div>
    ${list ? `<div class="pts-drop-list">${list}</div>`
           : `<div class="pts-drop-empty">还没有积分记录。<br>每天首次登录会自动赠送 ${r.daily_bonus} 积分。</div>`}
    <div class="pts-drop-foot">最近 ${(r.history || []).length} 条记录 · 列表内可滚动</div>`;
}

// 启动分析扣分失败时的统一提示
function pointsShort(r) {
  const msg = (r && r.error) || "积分不足";
  toast("✗ " + msg, false);
  const box = $("#ptsBox");
  if (box) { box.classList.add("low"); setTimeout(() => box.classList.remove("low"), 1600); }
}

// 工具在自己的页面里扣完分（纯前端计算的工具），通过 postMessage 告诉外壳
window.addEventListener("message", (e) => {
  const d = e.data;
  if (!d || !d.innoPoints) return;
  if (d.error) { pointsShort({ error: d.error, points_short: true }); return; }
  if (d.balance != null) { S.points = d.balance; renderPoints(); }
  if (d.cost) toast(`-${d.cost} 积分（余额 ${d.balance != null ? d.balance : "—"}）`);
});
$("#btnPwd").onclick = async () => {
  const fields = [
    { key: "old", label: "当前密码", type: "password" },
    { key: "new", label: "新密码（至少 8 位含字母）", type: "password" },
  ];
  const v = await ask("修改密码", "修改成功后需要用新密码重新登录。", fields, "确认修改");
  if (!v || !v.new) return;
  const r = await api("/api/auth/password", { method: "POST",
    body: { old_password: v.old, new_password: v.new } });
  if (!r.ok) return toast("✗ " + (r.error || "修改失败"), false);
  toast("✓ " + r.message);
  setTimeout(() => { setToken(""); gotoTool(); }, 1500);
};
$("#btnLogout").onclick = () => {
  // 先记一笔退出（审计里要能区分「主动退出」和「令牌过期」）。
  // 不 await：接口慢或失败都不该挡住用户离开。
  api("/api/auth/logout", { method: "POST" }).catch(() => {});
  setToken(""); gotoTool();
};

// 顶栏交互：通知铃铛、用户头像、捐助（都收在右上角）
$("#btnBell").onclick = (e) => { e.stopPropagation(); toggleTopPop("#bellPop", "#btnBell"); };
const _btnFeedback = $("#btnFeedback");
if (_btnFeedback) _btnFeedback.onclick = (e) => { e.stopPropagation(); showFeedback(); };
$("#meBox").onclick = (e) => { e.stopPropagation(); toggleTopPop("#userPop", "#meBox"); };
$("#btnDonate").onclick = () => { closeTopPops(); showDonate(); };
document.addEventListener("click", (e) => {
  if (e.target.closest("#bellPop") || e.target.closest("#userPop") || e.target.closest("#ptsPop")) return;
  if (e.target.closest("#btnBell") || e.target.closest("#meBox") || e.target.closest("#ptsBox")) return;
  closeTopPops();
});
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeTopPops(); });
// 每分钟看一次通知（页面在后台时不打扰）
setInterval(() => { if (!document.hidden) loadBell(false); }, 60000);

// ================================================================ ① 分析工具

async function openToolList() {
  goView("tools");
  await unmountTool();
  S.curTool = "";
  const r = await api("/api/tools");
  if (!r.ok) return toast("✗ " + (r.error || "工具列表加载失败"), false);
  S.tools = r.tools || [];
  S.categories = r.categories || [];
  S.toolNames = r.tool_names || {};
  renderToolGrid();
  const opts = $("#fTool"), adm = $("#admTool");
  const html = '<option value="">全部工具</option>' +
    S.tools.map(t => `<option value="${esc(t.id)}">${esc(t.name)}</option>`).join("");
  opts.innerHTML = html; adm.innerHTML = html;
  opts.value = S.filter.tool; adm.value = "";
}

/* ---------------------------------------------------------------- 门户图标
 * 统一线性图标（24×24 / stroke 1.7 / round）：比 emoji 在不同系统上渲染得更一致，
 * 也避免彩色 emoji 把卡片的视觉重心带跑。按工具 id 取，未知 id 用通用「工具」图标。
 */
const ICON = (p) => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">${p}</svg>`;
const TOOL_ICONS = {
  msa_rt_primer: ICON('<path d="M3 12h3.5l2-6 3.2 12 2.3-6H21"/>'),
  msa_primer_probe: ICON('<path d="M4 7h9M4 12h13M4 17h7"/><circle cx="18" cy="7" r="1.8"/><circle cx="20" cy="17" r="1.8"/>'),
  msa_box_design: ICON('<path d="M4 8V5.5A1.5 1.5 0 0 1 5.5 4H8M16 4h2.5A1.5 1.5 0 0 1 20 5.5V8M20 16v2.5a1.5 1.5 0 0 1-1.5 1.5H16M8 20H5.5A1.5 1.5 0 0 1 4 18.5V16"/><path d="M9 12h6"/>'),
  kmer_primer: ICON('<circle cx="6" cy="6.5" r="1.4"/><circle cx="12" cy="6.5" r="1.4"/><circle cx="18" cy="6.5" r="1.4"/><circle cx="6" cy="12" r="1.4"/><circle cx="12" cy="12" r="1.4"/><circle cx="18" cy="12" r="1.4"/><circle cx="6" cy="17.5" r="1.4"/><circle cx="12" cy="17.5" r="1.4"/><circle cx="18" cy="17.5" r="1.4"/>'),
  single_primer: ICON('<path d="M4 9h4.5l3 4H20"/><circle cx="4" cy="9" r="1.7"/><circle cx="20" cy="13" r="1.7"/><path d="M15.5 17.5h4.5"/>'),
  constrained_primer: ICON('<circle cx="12" cy="12" r="6.5"/><circle cx="12" cy="12" r="2.4"/><path d="M12 2v4M12 18v4M2 12h4M18 12h4"/>'),
  cons_primer: ICON('<path d="M4 6.5h16M4 12h16M4 17.5h16"/><circle cx="4" cy="6.5" r="1.5"/><circle cx="4" cy="12" r="1.5"/><circle cx="4" cy="17.5" r="1.5"/>'),
  cons_constrained: ICON('<path d="M4 6.5h10M4 12h16M4 17.5h10"/><circle cx="4" cy="6.5" r="1.5"/><circle cx="4" cy="12" r="1.5"/><circle cx="4" cy="17.5" r="1.5"/><path d="M18 4.5v6M15 7.5h6"/>'),
  design_cross: ICON('<path d="M3 7.5h9M3 15.5h6"/><path d="M13.5 6.5l3.5 3.5-3.5 3.5"/><circle cx="18.2" cy="16.6" r="3.2"/><path d="M16.8 16.6l1 1 1.7-1.9"/>'),
  species_cross: ICON('<circle cx="9" cy="12" r="5.2"/><path d="M9 8.4v7.2M5.6 12h6.8"/><path d="M15.6 9.2h5M15.6 14.8h5"/><circle cx="18" cy="7" r="1.6"/>'),
  seq_align: ICON('<path d="M4 6h16M4 12h10M4 18h13"/><path d="M17 10v4M15 12h4"/>'),
  seq_revcomp: ICON('<path d="M7 7 3 12l4 5M17 7l4 5-4 5"/><path d="M3 12h18"/>'),
  seq_extract: ICON('<circle cx="7" cy="18" r="2.2"/><circle cx="17" cy="18" r="2.2"/><path d="M8.6 16.3 18 4M15.4 16.3 6 4"/>'),
  example: ICON('<path d="M4 5h16l-6.2 7.2V19l-3.6 1.8v-8.6L4 5z"/>'),
  seq_taxid: ICON('<path d="M12 5v5M12 10H7v4M12 10h5v4"/><circle cx="12" cy="4.6" r="1.6"/><circle cx="7" cy="16" r="1.6"/><circle cx="17" cy="16" r="1.6"/>'),
  primer_probe_locate: ICON('<circle cx="12" cy="12" r="7.6"/><circle cx="12" cy="12" r="3"/><path d="M12 2.4v2.6M12 19v2.6M2.4 12H5M19 12h2.6"/>'),
  ppi_interference: ICON('<path d="M12 4.4 20.6 19H3.4L12 4.4z"/><path d="M12 10v4"/><circle cx="12" cy="16.8" r=".9" fill="currentColor" stroke="none"/>'),
  local_locate: ICON('<path d="M12 21c4.2-4.4 6.2-7.5 6.2-10.2A6.2 6.2 0 0 0 5.8 10.8C5.8 13.5 7.8 16.6 12 21z"/><circle cx="12" cy="10.6" r="2.2"/>'),
  primer_coverage: ICON('<rect x="3" y="5" width="18" height="14" rx="2.2"/><path d="M3 10h18M9 5v14M15 5v14"/>'),
  primer_panel: ICON('<rect x="3" y="4" width="18" height="16" rx="2.2"/><path d="M3 9.5h18M9.5 9.5V20"/>'),
  primer_report: ICON('<path d="M7 3h7l4 4v14H7z"/><path d="M14 3v4h4"/><path d="M10 12.5h5M10 16.5h5"/>'),
  gene_seq: ICON('<path d="M8.6 3.6c0 4.4 6.8 5.2 6.8 8.4s-6.8 4-6.8 8.4"/><path d="M15.4 3.6c0 4.4-6.8 5.2-6.8 8.4s6.8 4 6.8 8.4"/><path d="M9.9 6.4h4.2M9.1 12h5.8M9.9 17.6h4.2" stroke-opacity=".45"/>'),
  crossrx: ICON('<path d="M4 7.5c6 0 10 9 16 9"/><path d="M20 7.5c-6 0-10 9-16 9"/>'),
};
const ICON_FALLBACK = ICON('<path d="M14.5 4.5a3.5 3.5 0 0 0-4.6 4.5L4 15v4h4l6-5.9a3.5 3.5 0 0 0 4.5-4.6l-2.2 2.2-2.1-2.1 2.3-2.1z"/>');
/* 每个工具一组（浅底 / 图标色 / 描边），整体保持同一明度，避免卡片花花绿绿 */
const TOOL_THEME = {
  msa_rt_primer: ["#eff4ff", "#2563eb", "#dbe7fe"],
  msa_primer_probe: ["#eef8fb", "#0e7490", "#d6ecf4"],
  msa_box_design: ["#f3f1ff", "#6d4aff", "#e3dffb"],
  kmer_primer: ["#eefaf3", "#0f9d58", "#d6f0e2"],
  single_primer: ["#eff6ff", "#1d4ed8", "#dae7fd"],
  constrained_primer: ["#fff8eb", "#a16207", "#f4e0b4"],
  cons_primer: ["#f1f5ff", "#3b5bdb", "#dde5fb"],
  cons_constrained: ["#f0fdf4", "#15803d", "#d7f0de"],
  design_cross: ["#eef2ff", "#4f46e5", "#dbe1fd"],
  species_cross: ["#f4f2ff", "#5b3fd1", "#e4dffb"],
  seq_align: ["#eef6ff", "#0b74c4", "#d8e9f9"],
  seq_revcomp: ["#eefaf8", "#0d9488", "#d5efeb"],
  seq_extract: ["#fff4ed", "#c2410c", "#fbe2d3"],
  example: ["#f5f3ff", "#7c3aed", "#e8e1fb"],
  seq_taxid: ["#ecfdf5", "#047857", "#cdeede"],
  primer_probe_locate: ["#eff4ff", "#2563eb", "#dbe7fe"],
  ppi_interference: ["#fff7ed", "#b45309", "#f8e3c8"],
  local_locate: ["#f0f7ff", "#0369a1", "#d9e9f8"],
  primer_coverage: ["#f0fdf4", "#15803d", "#d5efdd"],
  primer_panel: ["#f5f3ff", "#5b21b6", "#e6ddfa"],
  primer_report: ["#f6f7f9", "#475569", "#e4e7ec"],
  gene_seq: ["#effcfa", "#0f766e", "#cff2ec"],
  taxon_info: ["#effbf9", "#0f766e", "#d3f1ec"],
  genome_download: ["#ecfdff", "#0e7490", "#cdf1f7"],
  name2taxid: ["#f5f2ff", "#6d28d9", "#e6ddfa"],
  crossrx: ["#fff1f2", "#be123c", "#fbd9df"],
};
const THEME_FALLBACK = ["#f3f4f7", "#475569", "#e4e7ec"];

function toolIcon(id) {
  // 优先用工具专属徽标（web/tool-logos.js）；没有才退回线性小图标
  const L = (typeof window !== "undefined" && window.TOOL_LOGOS || {})[id];
  if (L) return L;
  return TOOL_ICONS[id] || ICON_FALLBACK;
}
function hasLogo(id) { return !!(typeof window !== "undefined" && window.TOOL_LOGOS || {})[id]; }
function toolTheme(id) {
  const t = TOOL_THEME[id] || THEME_FALLBACK;
  return `--ic-bg:${t[0]};--ic-fg:${t[1]};--ic-bd:${t[2]}`;
}

// 卡片上的积分标签：单价由管理员在「设置 → 工具分类与积分」里配置，0 表示免费
function costTag(t) {
  const c = (t && t.cost != null) ? Number(t.cost) : PT_COST;
  if (!(c > 0)) return '<span class="tc-cost free" title="这个工具不消耗积分">免费</span>';
  return `<span class="tc-cost" title="每启动一次分析消耗 ${c} 积分">${c} 积分</span>`;
}

// 取某个工具当前的单价（用于面包屑 / 运行按钮旁 / 启动提示）
function costOfTool(tid) {
  const t = (S.tools || []).find(x => x.id === tid);
  const c = (t && t.cost != null) ? Number(t.cost) : PT_COST;
  return Math.max(0, c || 0);
}

function renderToolGrid() {
  const g = $("#toolGrid");
  const empty = $("#toolsEmpty");
  empty.style.display = S.tools.length ? "none" : "";
  if (!S.tools.length) {
    // 区分「平台没装工具」和「你的角色没被授权」——后者用户该找管理员，而不是自己折腾目录
    empty.innerHTML = `<h2>还没有可用的工具</h2>
      <div class="note">${(hasPerm("tool.reload") || hasPerm("rbac.manage"))
        ? `当前角色可见的工具为空。可能原因：① 平台里还没放工具（把工具放进 <code>tools/&lt;工具ID&gt;/</code>）；② 你所在角色的 <b>APP 权限</b>里没有勾选任何工具 —— 到「设置 → 角色与权限」勾选即可。`
        : `你当前的角色「${esc((S.user || {}).role_label || "")}」没有被授权使用任何分析工具。如需使用，请联系管理员在「设置 → 角色与权限」里为你的角色勾选工具。`}</div>`;
  }
  const st = $("#portalStats");
  if (st) {
    const nRun = S.tools.reduce((a, t) => a + (t.n_running || 0), 0);
    const nAll = S.tools.reduce((a, t) => a + (t.n_runs || 0), 0);
    const nOk = S.tools.filter(t => t.available).length;
    st.innerHTML = `
      <div class="pstat"><b>${S.tools.length}</b><span>个工具</span></div>
      <div class="pstat"><b>${nOk}</b><span>可用</span></div>
      <div class="pstat ${nRun ? "live" : ""}"><b>${nRun}</b><span>运行中</span></div>
      <div class="pstat"><b>${nAll}</b><span>累计任务</span></div>`;
  }
  const q = (S.toolQ || "").trim().toLowerCase();
  const list = q
    ? S.tools.filter(t => [
        t.name, t.id, t.description, t.version,
        ...(t.tags || []), ...((t.nav || []).map(n => n.label)),
      ].filter(Boolean).join(" ").toLowerCase().includes(q))
    : S.tools;
  const cardHtml = (t) => {
    const busy = t.n_running > 0;
    const last = t.last_run;
    const navs = (t.nav || []).map(n => `<span class="tag">${esc(n.label)}</span>`).join("");
    return `
    <div class="tool-card ${t.available ? "" : "off"}" data-tid="${esc(t.id)}" style="${toolTheme(t.id)}">
      <div class="tc-head">
        ${hasLogo(t.id)
          ? `<div class="tc-icon has-logo">${toolIcon(t.id)}</div>`
          : `<div class="tc-icon" style="${toolTheme(t.id)}">${toolIcon(t.id)}</div>`}
        <div class="tc-title">
          <b>${esc(t.name)}</b>
          <span class="tc-id">${esc(t.id)} · v${esc(t.version || "")}</span>
        </div>
        ${busy ? '<span class="badge b-pend">运行中</span>'
               : (t.available ? "" : '<span class="badge b-chain">不可用</span>')}
        ${costTag(t)}
      </div>
      <div class="tc-desc">${esc(t.description || "")}</div>
      <div class="tc-tags">
        ${(t.tags || []).map(x => `<span class="tag">${esc(x)}</span>`).join("")}
        ${navs}
      </div>
      <div class="tc-foot">
        <span class="tc-stat">
          ${t.available
            ? `共 <b>${t.n_runs || 0}</b> 个任务${last ? ` · 最近 ${esc(fmtTime(last.created_at))}` : ""}`
            : `加载失败：${esc(t.error || "")}`}
        </span>
        <span class="tc-btns">
          ${t.available ? `<button class="btn btn-p btn-sm" data-act="open">打开工作区</button>
            ${t.n_runs ? `<button class="btn btn-o btn-sm" data-act="history">历史任务</button>` : ""}`
            : ""}
        </span>
      </div>
    </div>`;
  };

  // 按分类分组：分类顺序由后端下发（管理员可调），组内保持原来的「可用在前」顺序。
  // 归属到不存在分类的工具一律落「未分类」，不能因为分类被删就从门户上消失。
  const cats = (S.categories || []).filter(c => c && c.id);
  const byCat = {};
  list.forEach(t => {
    const cid = cats.some(c => c.id === t.category) ? t.category : "uncategorized";
    (byCat[cid] = byCat[cid] || []).push(t);
  });
  let body = "";
  if (cats.length) {
    cats.forEach(c => {
      const arr = byCat[c.id] || [];
      if (!arr.length) return;      // 空分类不占版面（搜索时尤其明显）
      body += `<section class="cat-sec">
        <div class="cat-head"><span class="cat-ico">${esc(c.icon || "📁")}</span><h3>${esc(c.name)}</h3>
          <span class="cat-count">${arr.length} 个工具</span></div>
        <div class="tool-grid">${arr.map(cardHtml).join("")}</div>
      </section>`;
    });
  }
  // 后端没下发分类（旧缓存 / 接口异常）时退回单网格 —— 不能因为「分组」这个新玩意把工具藏了
  if (!body) body = `<div class="tool-grid">${list.map(cardHtml).join("")}</div>`;
  g.innerHTML = list.length ? body :
    `<div class="tool-empty">没有匹配 <b>${esc(q)}</b> 的工具，换个关键词试试（也可以搜能力，如「探针」「TaxID」）。</div>`;
  $$(".tool-card", g).forEach(card => {
    const tid = card.dataset.tid;
    const t = (S.tools.find(x => x.id === tid) || {});
    const open = card.querySelector('[data-act="open"]');
    const hist = card.querySelector('[data-act="history"]');
    // 所有工具统一「新窗口打开」：门户这一页留在工具列表上，不切走
    if (open) open.onclick = () => {
      openToolInNewTab(tid);
      toast(`已在新窗口打开「${t.name || tid}」`);
    };
    // 「历史任务」= 跳到「我的任务」并锁定到本工具（原来只是再打开一次工作区，纯摆设）
    if (hist) hist.onclick = () => {
      S.filter.tool = tid;
      S.filter.view = "list";
      const ft = $("#fTool"); if (ft) ft.value = tid;
      const fv = $("#fView"); if (fv) fv.value = "list";
      goView("tasks");
      loadTasks();
    };
  });
}
$("#btnToolsRefresh").onclick = openToolList;
{
  const ts = $("#toolSearch");
  if (ts) ts.oninput = () => { S.toolQ = ts.value; renderToolGrid(); };
}

// ---------------------------------------------------------------- 工具工作区

// 工具的深链地址：/?tool=<tid>&run=<run_id>&uid=<uid>
// 「所有工具都在新窗口打开」靠它实现 —— 新窗口加载外壳后由 boot() 直接进入该工具。
function toolDeepLink(tid, opts = {}) {
  const q = new URLSearchParams();
  q.set("tool", tid);
  if (opts.runId) q.set("run", opts.runId);
  if (opts.uid) q.set("uid", opts.uid);
  return "/?" + q.toString();
}

// 统一从这里开新窗口：方便验收时把 window.open 替换成同页跳转
function openToolInNewTab(tid, opts = {}) {
  window.open(toolDeepLink(tid, opts), "_blank");
}


async function loadToolScript(tid, file, version) {
  if (!file) return false;                       // 表单型工具没有自己的脚本
  // window.InnoTool 是**单槽位**：后打开的工具会覆盖先打开的。
  // 若当前槽位不是这个工具（来回切换过），必须重新执行它的 app.js 把自己注册回去，
  // 否则 mount/showRun 找不到 —— 表现是"切走再切回来，报告打不开/提示未注册契约"。
  const rt = window.InnoTool;
  const stale = !rt || rt.id !== tid;
  const old = document.querySelector(`script[data-tool="${tid}"]`);
  if (!stale && old) return true;                // 已就绪且就是当前工具：直接复用
  if (old) old.remove();
  await new Promise((res, rej) => {
    const s = document.createElement("script");
    let url = `/api/tools/${encodeURIComponent(tid)}/asset/${encodeURIComponent(file)}`;
    if (version) url += `?v=${encodeURIComponent(version)}`;
    s.src = withToken(url);
    s.dataset.tool = tid;
    s.onload = res;
    s.onerror = () => rej(new Error(`工具脚本加载失败：${file}`));
    document.head.appendChild(s);
  });
  return true;
}

async function unmountTool() {
  const rt = window.InnoTool;
  if (rt && typeof rt.unmount === "function" && S.mounted) {
    try { rt.unmount(); } catch (e) { console.warn("工具卸载异常", e); }
  }
  S.mounted = "";
  const host = $("#toolHost");
  host.innerHTML = "";
  // 关键：清掉「已注入」标记。否则再次进入同一工具时外壳以为片段还在，
  // 跳过注入 -> 工具 mount 绑不到任何元素 -> 「工具装载失败」。
  delete host.dataset.loaded;
  delete host.dataset.tid;
}

async function openTool(tid, opts = {}) {
  const r = await api(`/api/tools/${encodeURIComponent(tid)}`);
  if (!r.ok) { toast("✗ " + (r.error || "工具打开失败"), false); return false; }
  const man = r.tool;
  S.toolMeta[tid] = man;
  S.curTool = tid;
  S.curRunId = r.run_id || "";

  if (S.mounted && S.mounted !== tid) await unmountTool();
  goView("workspace");
  $("#crumbTool").textContent = man.name;
  setCrumb(["分析工具", man.name]);
  const cc = $("#crumbCost");
  if (cc) {
    const pc = costOfTool(tid);
    cc.textContent = pc > 0 ? `${pc} 积分 / 次` : "免费工具";
    cc.classList.toggle("free", pc <= 0);
    cc.title = pc > 0
      ? `每启动一次分析消耗 ${pc} 积分，当前余额 ${S.points == null ? "—" : S.points}`
      : `这个工具不消耗积分，当前余额 ${S.points == null ? "—" : S.points}`;
  }
  const ci = $("#crumbIcon");
  if (ci) {
    ci.innerHTML = hasLogo(tid) ? toolIcon(tid) : "";
    ci.style.display = hasLogo(tid) ? "" : "none";
  }
  $("#crumbRun").innerHTML = r.run_id
    ? `最近任务 <code>${esc(r.run_id)}</code>` : "";
  $("#crumbHint").textContent = man.description || "";

  const host = $("#toolHost");
  // 三个条件任一成立就重新注入：没标记过 / 换了工具 / 宿主里其实没内容
  // （最后一条是兜底：曾经出现过「标记还在但 DOM 被清空」导致工具绑不到元素）
  if (!host.dataset.loaded || host.dataset.tid !== tid || !host.firstElementChild) {
    // 拉工具自己的页面片段（只取内容区，不要 <html>/<head>）
    let html = "";
    if (man.config_mode === "custom") {
      let pageUrl = `/api/tools/${encodeURIComponent(tid)}/page/${encodeURIComponent(man.entry)}`;
      if (man.version) pageUrl += `?v=${encodeURIComponent(man.version)}`;
      const resp = await fetch(withToken(pageUrl),
        { headers: { Authorization: "Bearer " + _token } });
      if (!resp.ok) { toast("✗ 工具页面加载失败", false); return false; }
      html = await resp.text();
    } else {
      html = renderFormTool(man);
    }
    host.innerHTML = html;
    host.dataset.loaded = "1";
    host.dataset.tid = tid;
  }

  try {
    await loadToolScript(tid, man.script, man.version);
    const rt = window.InnoTool;
    if (rt && rt.id === tid && typeof rt.mount === "function") {
      await rt.mount(host, { ...SHELL_API, user: S.user, toolId: tid, tool: man });
      S.mounted = tid;
    } else if (man.script) {
      toast("✗ 工具未注册前端装载契约（window.InnoTool）", false);
      return false;
    }
  } catch (e) {
    console.error(e);
    toast("✗ 工具装载失败：" + e.message, false);
    return false;
  }

  if (man.config_mode === "form") bindFormTool(tid, man);
  if (opts.runId && window.InnoTool && window.InnoTool.id === tid && window.InnoTool.showRun) {
    // 带 uid = 管理员只读审计他人任务（深链 /?tool=..&run=..&uid=.. 也会走到这里）
    await window.InnoTool.showRun(opts.runId,
      opts.uid ? { uid: opts.uid, readonly: true } : undefined);
    if (opts.uid) {
      const hint = $("#crumbHint");
      if (hint) hint.innerHTML =
        `<span class="badge b-pair">只读审计</span> 正在查看用户 <b>${esc(opts.username || opts.uid)}</b> 的任务`;
    }
  } else if (window.InnoTool && window.InnoTool.id === tid && window.InnoTool.goView && man.home) {
    // 没指定任务就别停在上次看过的报告页，回到工具自己的首页（CrossRx 是配置页）
    window.InnoTool.goView(man.home);
  }
  return true;
}

// config_mode=form 的工具：外壳接管「采集参数 → 启动 → 轮询进度」，工具零前端代码
function bindFormTool(tid, man) {
  const schema = man.param_schema || [];
  const btn = $("#btnFormRun");
  if (!btn) return;
  // 启动按钮旁边标明这次要花多少积分（每个表单型工具都不用各自写一遍）
  if (!btn.parentNode.querySelector(".run-cost")) {
    const note = document.createElement("span");
    note.className = "run-cost";
    const pc = costOfTool(tid);
  note.textContent = pc > 0 ? `每次启动 −${pc} 积分` : "免费，不消耗积分";
    btn.parentNode.insertBefore(note, btn.nextSibling);
  }
  const base = `/api/tools/${encodeURIComponent(tid)}`;
  const collect = () => {
    const out = {};
    schema.forEach(p => {
      const el = $("#pf_" + p.key);
      if (!el) return;
      if (p.type === "bool") out[p.key] = el.checked;
      else if (p.type === "number") out[p.key] = el.value === "" ? null : Number(el.value);
      else out[p.key] = el.value;
    });
    return out;
  };
  btn.onclick = async () => {
    const cfg = collect();
    const s = await api(base + "/state", { method: "PUT", body: cfg });
    if (!s.ok) return toast("✗ " + ((s.errors || []).join("；") || s.error || "参数不合法"), false);
    const r = await api(base + "/run/start", { method: "POST", body: { note: "" } });
    if (!r.ok) {
      if (r.points_short) return pointsShort(r);
      return toast("✗ " + (r.error || "启动失败"), false);
    }
    if (r.points != null) { S.points = r.points; renderPoints(); }
    const rc = (r.cost != null) ? Number(r.cost) : costOfTool(tid);
    toast(rc > 0
      ? `✓ 已启动，任务 ${r.run_id}（-${rc} 积分，余额 ${r.points != null ? r.points : "—"}）`
      : `✓ 已启动，任务 ${r.run_id}（免费，余额 ${r.points != null ? r.points : "—"}）`);
    $("#formMsg").textContent = "任务 " + r.run_id + " 已启动";
    if (window.InnoTool && window.InnoTool.showRun) await window.InnoTool.showRun(r.run_id);
    pollFormRun(tid);
  };
  pollFormRun(tid);
}

function pollFormRun(tid) {
  if (pollFormRun._t) clearInterval(pollFormRun._t);
  const base = `/api/tools/${encodeURIComponent(tid)}`;
  pollFormRun._t = setInterval(async () => {
    if (!$("#view-workspace").classList.contains("on") || S.curTool !== tid) return;
    const st = await api(base + "/run/status").catch(() => null);
    if (!st || !st.ok) return;
    const k = $("#runKpis");
    if (k) k.innerHTML = kpi([
      ["任务总数", st.total || 0, ""], ["已完成", st.done || 0, ""],
      ["失败", st.error || 0, ""], ["状态", STATUS_CN[st.status] || st.status || "", ""],
    ]);
    const box = $("#formResult");
    if (box) box.textContent = st.message || (st.status === "running" ? "运行中…" : "暂无附加信息");
    if (st.status === "done" || st.status === "partial") {
      clearInterval(pollFormRun._t);
      const rep = await api(base + "/report").catch(() => null);
      const rbox = $("#formReport");
      if (rbox && rep && rep.ok) rbox.innerHTML = `<div class="card"><h2>报告</h2>
        <pre class="jsonbox">${esc(JSON.stringify(rep, null, 1))}</pre></div>`;
    }
  }, 2500);
}

// config_mode=form 的工具：外壳按 schema 自动画参数表单（简单工具零前端代码）
function renderFormTool(man) {
  const schema = man.param_schema || [];
  const sections = {};
  schema.forEach(p => { (sections[p.section || "参数"] ||= []).push(p); });
  const body = Object.entries(sections).map(([name, ps]) => `
    <div class="card">
      <h2>${esc(name)}</h2>
      <div class="form-grid">
        ${ps.map(p => {
          const id = "pf_" + p.key;
          if (p.type === "bool")
            return `<label><span>${esc(p.label)}</span>
              <input id="${id}" type="checkbox" ${p.default ? "checked" : ""}></label>`;
          if (p.type === "select")
            return `<label><span>${esc(p.label)}</span>
              <select id="${id}">${(p.options || []).map(o =>
                `<option value="${esc(o.value)}" ${o.value === p.default ? "selected" : ""}>${esc(o.label ?? o.value)}</option>`).join("")}</select></label>`;
          if (p.type === "textarea")
            return `<label class="wide"><span>${esc(p.label)}</span>
              <textarea id="${id}" rows="5" placeholder="${esc(p.hint || "")}">${esc(p.default ?? "")}</textarea></label>`;
          return `<label><span>${esc(p.label)}</span>
            <input id="${id}" type="${p.type === "number" ? "number" : "text"}"
              ${p.min != null ? `min="${p.min}"` : ""} ${p.max != null ? `max="${p.max}"` : ""}
              ${p.step != null ? `step="${p.step}"` : ""}
              value="${esc(p.default ?? "")}" placeholder="${esc(p.hint || "")}"></label>`;
        }).join("")}
      </div>
    </div>`).join("");
  return `
    <div class="tool-head"><nav id="nav" class="tool-tabs"></nav></div>
    <div id="formToolBody">${body}</div>
    <div class="card" style="text-align:center">
      <button class="btn btn-p" id="btnFormRun" style="font-size:16px;padding:10px 28px">▶ 运行</button>
      <div class="note" id="formMsg"></div>
    </div>
    <div id="view-run" class="view"><div class="kpis" id="runKpis"></div>
      <div class="card"><h2>结果</h2><div id="formResult" class="note"></div></div></div>
    <div id="view-report" class="view"><div id="formReport"></div></div>`;
}

$("#crumbBack").onclick = openToolList;

// ================================================================ ② 我的任务

const TASK_POLL_MS = 3000;

async function loadTasks() {
  const q = new URLSearchParams();
  if (S.filter.tool) q.set("tool", S.filter.tool);
  if (S.filter.status) q.set("status", S.filter.status);
  q.set("group", S.filter.view === "group" ? "1" : "0");
  const r = await api("/api/runs?" + q.toString());
  if (!r.ok) return toast("✗ " + (r.error || "任务列表加载失败"), false);
  S.runs = r.runs || [];
  S.groups = r.groups || [];
  S.toolNames = r.tools || S.toolNames;
  S.toolIcons = r.tool_icons || {};
  if (r.allowed_tools) S.allowedTools = r.allowed_tools;
  if (r.perms) S.perms = r.perms;      // 角色权限改了以后，这里会跟着刷新
  renderTasks(r);
}

function renderTasks(payload) {
  const runs = S.runs;
  const running = runs.filter(x => x.status === "running");
  const done = runs.filter(x => x.status === "done").length;
  const bad = runs.filter(x => x.status === "partial").length;
  $("#taskKpis").innerHTML = kpi([
    ["任务总数", runs.length, "当前筛选"],
    ["进行中", running.length, "实时刷新"],
    ["已完成", done, "可回看报告"],
    ["部分失败", bad, "可一键重试"],
  ]);

  // 侧栏红点
  const pill = $("#pillRun");
  pill.textContent = running.length ? running.length : "";
  pill.style.display = running.length ? "" : "none";

  // 进行中
  $("#tblRunning").querySelector("tbody").innerHTML = running.map(x => `
    <tr>
      <td class="mono" style="font-size:12px">${esc(x.run_id)}</td>
      <td>${toolChip(x)}</td>
      <td><div class="bar" style="margin:0"><i style="width:${x.total ? Math.round(100 * x.done / x.total) : 0}%"></i></div>
        <span class="note" style="display:inline-block;margin-top:2px">${x.done || 0}/${x.total || 0}</span></td>
      <td><span class="badge ${RUN_BADGE[x.status]}">${esc(x.status_label || "")}</span></td>
      <td class="mono" style="font-size:12px">${esc(fmtTime(x.started_at || x.created_at))}</td>
      <td>${esc(x.note || x.name || "")}</td>
      <td>${taskActions(x)}</td>
    </tr>`).join("");
  $("#runningFoot").textContent = running.length
    ? `${running.length} 个任务正在运行。可以暂停 / 停止；跑到一半也能关页面，服务端会继续。`
    : "当前没有正在运行的任务。";
  $("#tasksRunningCard").style.display = running.length ? "" : "none";

  // 统一列表 / 分组
  const isGroup = S.filter.view === "group";
  $("#tasksGroupCard").style.display = isGroup ? "" : "none";
  $("#tasksListCard").style.display = isGroup ? "none" : "";
  if (isGroup) renderGroups();
  else renderTaskTable();
  $("#tasksCount").textContent = `${runs.length} 条`;
  $("#taskFilterHint").style.display =
    (S.filter.tool || S.filter.status) ? "" : "none";
  $("#taskFilterHint").textContent =
    `筛选：${S.filter.tool ? (S.toolNames[S.filter.tool] || S.filter.tool) : "全部工具"} / ` +
    `${S.filter.status ? (STATUS_CN[S.filter.status] || S.filter.status) : "全部状态"}`;
}

const STATUS_CN = { running: "进行中", done: "已完成", partial: "部分失败", empty: "空任务" };

function toolChip(x) {
  // 跟门户用同一套线性图标，别在任务表里又回到彩色 emoji
  const svg = TOOL_ICONS[x.tool_id] || ICON_FALLBACK;
  const fg = (TOOL_THEME[x.tool_id] || THEME_FALLBACK)[1];
  const nm = x.tool_name || x.tool_id || "";
  return `<span class="tag tag-tool" title="${esc(nm)}"><i class="ti" style="color:${fg}">${svg}</i>${esc(nm)}</span>`;
}

// 任务行操作：按角色权限决定显示哪些（改名要 task.rename、删除要 task.delete）。
// 「查看报告」还要看该任务所属工具是否在角色的 APP 权限内 —— 不在就直接禁用并说明原因，
// 比让用户点进去吃 403 好。
function taskActions(x) {
  const acts = [];
  const rid = esc(x.run_id), tid = esc(x.tool_id || "");
  if (x.tool_allowed === false) {
    acts.push(`<button class="btn btn-o btn-sm" disabled title="当前角色没有「${esc(x.tool_name || tid)}」的使用权限，请联系管理员授权">查看报告</button>`);
  } else {
    acts.push(`<button class="btn btn-o btn-sm" data-a="view" data-r="${rid}" data-t="${tid}">查看报告</button>`);
  }
  if (hasPerm("task.rename"))
    acts.push(`<button class="btn btn-g btn-sm" data-a="rename" data-r="${rid}">重命名</button>`);
  if (hasPerm("task.delete"))
    acts.push(`<button class="btn btn-r btn-sm" data-a="del" data-r="${rid}">删除</button>`);
  return acts.join(" ") || '<span class="note" style="margin:0">仅查看</span>';
}

function bindTaskActions(root) {
  $$("[data-a]", root).forEach(b => b.onclick = async () => {
    const rid = b.dataset.r, tid = b.dataset.t, a = b.dataset.a;
    if (a === "view") {
      // 与工具门户一致：报告也在新窗口打开，任务列表这页不动
      openToolInNewTab(tid, { runId: rid });
      return;
    }
    if (a === "rename") {
      const cur = (S.runs.find(x => x.run_id === rid) || {}).name || "";
      const v = await ask("重命名任务", "", [{ key: "name", label: "任务名称", value: cur }], "保存");
      if (!v) return;
      const r = await api(`/api/runs/${encodeURIComponent(rid)}/rename`, { method: "POST", body: { name: v.name } });
      if (!r.ok) return toast("✗ " + (r.error || "改名失败"), false);
      toast("✓ 已重命名"); loadTasks();
      return;
    }
    if (a === "del") {
      const ok = await confirmBox("删除任务", `确认删除任务 <code>${esc(rid)}</code>？<br>该任务的任务矩阵、参数快照与原始证据都会一并删除，<b>不可恢复</b>。`, "确认删除");
      if (!ok) return;
      const r = await api(`/api/runs/${encodeURIComponent(rid)}`, { method: "DELETE" });
      if (!r.ok) return toast("✗ " + (r.error || "删除失败"), false);
      toast("✓ 已删除"); loadTasks();
    }
  });
}

// 任务的默认名是「任务 <创建时间>」，跟左边的创建时间列完全重复，表里就不再占地方
function taskLabel(x) {
  const n = (x.name || "").trim();
  if (!n) return x.note || "—";
  if (/^任务\s+\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}$/.test(n)) return "—";
  return n;
}

function renderTaskTable() {
  const wrap = $("#tasksWrap");
  if (!S.runs.length) {
    wrap.innerHTML = `<div class="note">还没有任务。到「分析工具」选一个工具跑一次，任务就会出现在这里。</div>`;
    return;
  }
  wrap.innerHTML = `<table><thead><tr>
    <th style="width:198px">任务</th><th style="width:150px">来自工具</th>
    <th style="width:80px">状态</th><th style="width:86px">进度</th>
    <th style="width:132px">创建时间</th><th style="width:132px">结束时间</th>
    <th>名称 / 备注</th><th style="width:195px">操作</th>
  </tr></thead><tbody>` + S.runs.map(x => `
    <tr>
      <td class="mono" style="font-size:12px">${esc(x.run_id)}${
        x.is_active ? ' <span class="badge b-pend">当前</span>' : ""}</td>
      <td>${toolChip(x)}</td>
      <td><span class="badge ${RUN_BADGE[x.status] || "b-none"}">${esc(x.status_label || "")}</span></td>
      <td class="mono">${x.done || 0} / ${x.error || 0} / ${x.total || 0}</td>
      <td class="mono">${esc(fmtMin(x.created_at))}</td>
      <td class="mono">${esc(fmtMin(x.finished_at) || "—")}</td>
      <td class="task-name">${esc(taskLabel(x))}</td>
      <td>${taskActions(x)}</td>
    </tr>`).join("") + "</tbody></table>";
  bindTaskActions(wrap);
}

function renderGroups() {
  const wrap = $("#groupWrap");
  if (!S.groups.length) {
    wrap.innerHTML = `<div class="note">还没有任务。</div>`;
    return;
  }
  wrap.innerHTML = S.groups.map(g => `
    <div class="grp">
      <div class="grp-head" data-g="${esc(g.tool_id)}">
        <span class="grp-arrow">▶</span>
        <span class="tag">${esc((S.toolIcons || {})[g.tool_id] || "🔧")} ${esc(g.name)}</span>
        <span class="grp-stat">
          共 <b>${g.total}</b> 个
          ${g.running ? `· <span class="badge b-pend">进行中 ${g.running}</span>` : ""}
          ${g.done ? `· <span class="badge b-chain">已完成 ${g.done}</span>` : ""}
          ${g.partial ? `· <span class="badge b-pair">部分失败 ${g.partial}</span>` : ""}
          ${g.empty ? `· <span class="badge b-none">空 ${g.empty}</span>` : ""}
        </span>
        <span class="fb-spacer"></span>
        <span class="note" style="margin:0">最近 ${esc(fmtTime(g.last_at))}</span>
      </div>
      <div class="grp-body" style="display:none">
        <div class="tbl-wrap shallow"><table><thead><tr>
          <th style="width:190px">任务</th><th style="width:80px">状态</th>
          <th style="width:86px">进度</th><th style="width:132px">创建时间</th>
          <th>名称 / 备注</th><th style="width:195px">操作</th>
        </tr></thead><tbody>${(g.recent || []).map(x => `
          <tr>
            <td class="mono" style="font-size:12px">${esc(x.run_id)}</td>
            <td><span class="badge ${RUN_BADGE[x.status] || "b-none"}">${esc(x.status_label || "")}</span></td>
            <td class="mono">${x.done || 0} / ${x.error || 0} / ${x.total || 0}</td>
            <td class="mono">${esc(fmtMin(x.created_at))}</td>
            <td>${esc(x.name || x.note || "")}</td>
            <td>${taskActions(x)}</td>
          </tr>`).join("")}</tbody></table></div>
        <div style="margin-top:8px">
          <button class="btn btn-o btn-sm" data-open="${esc(g.tool_id)}">打开该工具工作区</button>
          <button class="btn btn-g btn-sm" data-filter="${esc(g.tool_id)}">只看这个工具的任务</button>
        </div>
      </div>
    </div>`).join("");

  $$(".grp-head", wrap).forEach(h => h.onclick = () => {
    const body = h.nextElementSibling;
    const open = body.style.display === "none";
    body.style.display = open ? "" : "none";
    h.querySelector(".grp-arrow").textContent = open ? "▼" : "▶";
    if (open) bindTaskActions(body);
  });
  $$("[data-open]", wrap).forEach(b => b.onclick = () => openTool(b.dataset.open));
  $$("[data-filter]", wrap).forEach(b => b.onclick = () => {
    S.filter.tool = b.dataset.filter;
    S.filter.view = "list";
    $("#fTool").value = S.filter.tool; $("#fView").value = "list";
    loadTasks();
  });
}

$("#btnTasksRefresh").onclick = loadTasks;
$("#fTool").onchange = e => { S.filter.tool = e.target.value; loadTasks(); };
$("#fStatus").onchange = e => { S.filter.status = e.target.value; loadTasks(); };
$("#fView").onchange = e => { S.filter.view = e.target.value; loadTasks(); };

function kpi(items) {
  return items.map(([k, v, u]) => `
    <div class="kpi"><div class="v">${esc(v)}</div><div class="k">${esc(k)}</div>
      <div class="u">${esc(u || "")}</div></div>`).join("");
}

// 进行中任务的轮询（只在本页可见时跑）
function startTaskPoll() {
  if (S.taskTimer) clearInterval(S.taskTimer);
  S.taskTimer = setInterval(async () => {
    if (!$("#view-tasks").classList.contains("on")) return;
    await loadTasks();
  }, TASK_POLL_MS);
}

// ================================================================ ③ 设置

// ---------------------------------------------------------------- 设置（二级菜单）
//
// 设置原来是一根长滚动条，卡片按「历史添加顺序」堆着，用户找「谁能改工具单价」
// 得滚很久。现在按功能拆成 7 个分区，左侧切换；每个分区只渲染自己有权限的入口，
// 不做「看得见点不动」。
const SET_SECS = [
  { id: "overview", name: "概览", icon: "◎", desc: "平台总量与常用入口" },
  { id: "users", name: "用户管理", icon: "👤", desc: "审核注册、新建账号、改角色、重置密码",
    show: () => hasPerm("user.manage") },
  { id: "roles", name: "角色与权限", icon: "◈", desc: "菜单 / 工具 / 动作三类权限",
    show: () => hasPerm("rbac.manage") || hasPerm("user.manage") },
  { id: "catalog", name: "工具与积分", icon: "⊞", desc: "分类分组、工具归属与单价排序",
    show: () => hasPerm("user.manage") || hasPerm("rbac.manage") },
  { id: "notices", name: "公告通知", icon: "◔", desc: "登录弹窗公告与受众范围",
    show: () => hasPerm("user.manage") || hasPerm("rbac.manage") },
  { id: "feedback", name: "反馈建议", icon: "💬", desc: "用户提交的反馈与处理状态",
    show: () => hasPerm("feedback.manage") },
  { id: "mail", name: "邮箱服务", icon: "✉", desc: "注册验证邮件的 SMTP 与发件人",
    show: () => hasPerm("mail.manage") },
  { id: "logs", name: "操作日志", icon: "▤", desc: "登录、改密与各类管理变更",
    show: () => hasPerm("log.view") || hasPerm("user.manage") },
  { id: "runs", name: "平台任务", icon: "▦", desc: "所有人的任务（只读审计）",
    show: () => hasPerm("audit.view") || hasPerm("user.manage") },
];

function setSecsVisible() {
  return SET_SECS.filter(s => !s.show || s.show());
}

function currentSetSec() {
  const vis = setSecsVisible();
  const want = (S.setSec || "").trim();
  return vis.some(s => s.id === want) ? want : (vis[0] ? vis[0].id : "");
}

function renderSetNav() {
  const nav = $("#setNav");
  if (!nav) return;
  const cur = currentSetSec();
  const vis = setSecsVisible();
  nav.innerHTML = `
    <div class="set-nav-hd">设置</div>` + vis.map(s => `
    <button class="set-nav-i${s.id === cur ? " on" : ""}" data-sec="${esc(s.id)}"
            title="${esc(s.desc)}">
      <span class="sn-ic">${esc(s.icon)}</span>
      <span class="sn-tx"><b>${esc(s.name)}</b><i>${esc(s.desc)}</i></span>
      <span class="sn-n" data-nsec="${esc(s.id)}" hidden></span>
    </button>`).join("");
  $$(".set-nav-i", nav).forEach(b => b.onclick = () => setSetSec(b.dataset.sec));
  const ov = $("#ovLinks");
  if (ov) {
    ov.innerHTML = vis.filter(s => s.id !== "overview").map(s => `
      <button class="ov-link" data-sec="${esc(s.id)}">
        <span class="ol-ic">${esc(s.icon)}</span>
        <b>${esc(s.name)}</b><i>${esc(s.desc)}</i>
      </button>`).join("");
    $$(".ov-link", ov).forEach(b => b.onclick = () => setSetSec(b.dataset.sec));
  }
}

/** 二级菜单角标（目前只有「用户管理」的待审核数用得上）。0 = 隐藏。 */
function setNavBadge(sec, n) {
  const el = document.querySelector(`#setNav .sn-n[data-nsec="${sec}"]`);
  if (!el) return;
  el.textContent = n > 0 ? String(n) : "";
  el.hidden = !(n > 0);
}

function secLoader(sec) {  if (sec === "overview") return loadOverview();
  if (sec === "users") return Promise.all([loadUsers(), loadPending()]);
  if (sec === "roles") return loadRoles();
  if (sec === "catalog") return loadCatalog();
  if (sec === "notices") return loadNotices();
  if (sec === "feedback") return loadFeedback();
  if (sec === "mail") return loadMail();
  if (sec === "logs") return loadAudit();
  if (sec === "runs") return loadAdmRuns();
  return Promise.resolve();
}

function setSetSec(sec, opts) {
  opts = opts || {};
  if (!sec) return;
  S.setSec = sec;
  $$(".set-pane").forEach(p => p.classList.toggle("on", p.dataset.sec === sec));
  $$(".set-nav-i").forEach(b => b.classList.toggle("on", b.dataset.sec === sec));
  const meta = SET_SECS.find(s => s.id === sec) || {};
  setCrumb(["设置", meta.name || ""]);
  // 记住分区：刷新 / 从别处跳回来还停在原地。用 hash 而不 query，避免影响深链工具参数
  try {
    const h = "#settings/" + sec;
    if (location.hash !== h) history.replaceState(null, "", h);
  } catch (e) { /* file:// 下可能受限，忽略 */ }
  if (!opts.noLoad) secLoader(sec);
}

function setSecFromHash() {
  const h = String(location.hash || "");
  const m = h.match(/^#settings\/([a-z]+)$/);
  if (m) S.setSec = m[1];
}

async function loadSettings() {
  // 进得来设置页 = 至少具备一条管理类权限（服务端也是这么判的，见 rbac.ADMIN_PERMS）
  const canUser = hasPerm("user.manage");
  const canRbac = hasPerm("rbac.manage") || canUser;
  const canLog = hasPerm("log.view") || canUser;
  const canMail = hasPerm("mail.manage") || canUser;
  const canFb = hasPerm("feedback.manage") || canUser;
  if (!canUser && !canRbac && !canLog && !canMail && !canFb) {
    $("#setDenied").style.display = "";
    $("#setBody").style.display = "none";
    return;
  }
  $("#setDenied").style.display = "none";
  $("#setBody").style.display = "";
  // 没有对应权限的卡片直接不渲染，避免"看得见点不动"
  const cardRoles = $("#cardRoles");
  if (cardRoles) cardRoles.style.display = canRbac ? "" : "none";
  const cardCat = $("#cardCatalog");
  if (cardCat) cardCat.style.display = (canUser || canRbac) ? "" : "none";
  const cardNt = $("#cardNotices");
  if (cardNt) cardNt.style.display = (canUser || canRbac) ? "" : "none";
  ["#cardPending", "#cardNewUser", "#cardUsers"].forEach(s => {
    const e = $(s); if (e) e.style.display = canUser ? "" : "none";
  });
  setSecFromHash();
  bindCatalogEvents();
  bindNoticeEvents();
  bindMailEvents();
  bindFeedbackEvents();
  bindAuditEvents();
  renderSetNav();
  const sec = currentSetSec();
  S.setSec = sec;
  await secLoader(sec);
  // 加载期间用户可能已经点了别的分区（例如刚进设置就点「邮箱服务」）。
  // 这里必须重新读一次当前分区，否则会被上面这个 await 之前的 sec 拽回原处。
  const now = currentSetSec();
  if (now && now !== sec) setSetSec(now);
  else setSetSec(sec, { noLoad: true });
}

// ---------------------------------------------------------------- 登录通知（设置页）
async function loadNotices() {
  const box = $("#noticeList");
  if (!box) return;
  // 受众勾选要角色名，角色还没加载就先拉一次
  if (!(S.roleIds || []).length) { try { await loadRoles(); } catch (e) { /* 没有权限也无所谓 */ } }
  const r = await api("/api/admin/notices");
  if (!r.ok) {
    box.innerHTML = `<div class="nt-empty">加载失败：${esc(r.error || "无权限")}</div>`;
    return;
  }
  S.notices = r.items || [];
  renderNoticeRoles();
  renderNoticeList();
}

function renderNoticeRoles() {
  const box = $("#ntRoles");
  if (!box || box.dataset.done) return;
  box.dataset.done = "1";
  const ids = (S.roleIds || []).length ? S.roleIds : Object.keys(S.roles || {});
  box.innerHTML = ids.map(id =>
    `<label><input type="checkbox" value="${esc(id)}">${esc((S.roles[id] || {}).label || id)}</label>`
  ).join("") || '<span class="note" style="margin:0">没有可选角色</span>';
}

function noticeRoleText(rs) {
  if (!rs || !rs.length) return "全体用户";
  return rs.map(r => (S.roles[r] || {}).label || r).join("、");
}

function renderNoticeList() {
  const box = $("#noticeList");
  if (!box) return;
  const items = S.notices || [];
  if (!items.length) {
    box.innerHTML = `<div class="nt-empty">还没有发布过通知。点右上角「＋ 新建通知」写一条。</div>`;
    return;
  }
  box.innerHTML = items.map(n => `
    <div class="nt-row${n.enabled === false ? " off" : ""}" data-id="${esc(n.id)}">
      <div class="nt-row-main">
        <div class="nt-row-title">
          <span class="notice-badge ${esc(n.level || "info")}">${esc(NOTICE_LABEL[n.level] || "通知")}</span>
          <span>${esc(n.title || "")}</span>
          ${n.enabled === false ? '<span class="badge b-none">已停用</span>' : ""}
        </div>
        <div class="nt-row-body">${esc(n.body || "")}</div>
        <div class="nt-row-meta">
          <span>受众：${esc(noticeRoleText(n.roles))}</span>
          <span>已读 ${n.read_count || 0} 人</span>
          <span>${esc((n.created_at || "").replace("T", " ").slice(0, 16))}</span>
        </div>
      </div>
      <div class="nt-row-ops">
        <button class="btn btn-g btn-sm" data-na="toggle">${n.enabled === false ? "启用" : "停用"}</button>
        <button class="btn btn-g btn-sm" data-na="reset">重新提醒</button>
        <button class="btn btn-g btn-sm" data-na="edit">编辑</button>
        <button class="btn btn-g btn-sm" data-na="del">删除</button>
      </div>
    </div>`).join("");
}

function noticeFormReset() {
  S.editingNotice = "";
  const f = $("#newNoticeForm");
  if (f) f.style.display = "none";
  $("#ntTitle").value = "";
  $("#ntBody").value = "";
  $("#ntLevel").value = "info";
  $$("#ntRoles input").forEach(i => { i.checked = false; });
  const msg = $("#newNoticeMsg"); if (msg) msg.textContent = "";
  const btn = $("#btnCreateNotice"); if (btn) btn.textContent = "＋ 发布";
}

function noticeFormOpen(item) {
  const f = $("#newNoticeForm");
  if (!f) return;
  f.style.display = "";
  $("#ntTitle").value = item ? (item.title || "") : "";
  $("#ntBody").value = item ? (item.body || "") : "";
  $("#ntLevel").value = item ? (item.level || "info") : "info";
  const roles = (item && item.roles) || [];
  $$("#ntRoles input").forEach(i => { i.checked = roles.includes(i.value); });
  S.editingNotice = item ? item.id : "";
  $("#btnCreateNotice").textContent = item ? "保存修改" : "＋ 发布";
  $("#ntTitle").focus();
}

function bindNoticeEvents() {
  const tg = $("#btnToggleNewNotice");
  if (tg && !tg.dataset.bound) {
    tg.dataset.bound = "1";
    tg.onclick = () => {
      const f = $("#newNoticeForm");
      if (f.style.display === "none") noticeFormOpen(null); else noticeFormReset();
    };
  }
  const cancel = $("#btnCancelNotice");
  if (cancel && !cancel.dataset.bound) {
    cancel.dataset.bound = "1";
    cancel.onclick = noticeFormReset;
  }
  const create = $("#btnCreateNotice");
  if (create && !create.dataset.bound) {
    create.dataset.bound = "1";
    create.onclick = async () => {
      const msg = $("#newNoticeMsg");
      const title = ($("#ntTitle").value || "").trim();
      const body = ($("#ntBody").value || "").trim();
      const level = $("#ntLevel").value;
      const roles = $$("#ntRoles input").filter(i => i.checked).map(i => i.value);
      if (!title) { msg.textContent = "请填写标题"; return; }
      if (!body) { msg.textContent = "请填写内容"; return; }
      const editing = S.editingNotice;
      const r = editing
        ? await api(`/api/admin/notices/${encodeURIComponent(editing)}`,
            { method: "PUT", body: { title, body, level, roles } })
        : await api("/api/admin/notices", { method: "POST", body: { title, body, level, roles } });
      if (!r.ok) { msg.textContent = r.error || "保存失败"; return; }
      toast(editing ? "✓ 已保存修改" : "✓ 通知已发布，用户下次登录会看到");
      noticeFormReset();
      loadNotices();
    };
  }

  const list = $("#noticeList");
  if (list && !list.dataset.bound) {
    list.dataset.bound = "1";
    list.addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-na]");
      if (!btn) return;
      const row = btn.closest(".nt-row");
      const nid = row.dataset.id;
      const item = (S.notices || []).find(x => x.id === nid) || {};
      const act = btn.dataset.na;
      if (act === "edit") return noticeFormOpen(item);
      if (act === "toggle") {
        const r = await api(`/api/admin/notices/${encodeURIComponent(nid)}`,
          { method: "PUT", body: { enabled: item.enabled === false } });
        if (!r.ok) return toast("✗ " + (r.error || "操作失败"), false);
        toast(item.enabled === false ? "✓ 已启用" : "✓ 已停用（不再弹给用户）");
        return loadNotices();
      }
      if (act === "reset") {
        const okd = await confirmBox("重新提醒",
          `清空「<b>${esc(item.title || nid)}</b>」的已读记录？<br>
           已读过的用户在<b>下次登录</b>时会再次看到这条通知。`, "重新提醒");
        if (!okd) return;
        const r = await api(`/api/admin/notices/${encodeURIComponent(nid)}/reset`, { method: "POST" });
        if (!r.ok) return toast("✗ " + (r.error || "操作失败"), false);
        toast(`✓ 已清空 ${r.cleared || 0} 人的已读记录`);
        return loadNotices();
      }
      if (act === "del") {
        const okd = await confirmBox("删除通知",
          `确定删除「<b>${esc(item.title || nid)}</b>」？<br>已读记录一并删除，不可恢复。`, "删除");
        if (!okd) return;
        const r = await api(`/api/admin/notices/${encodeURIComponent(nid)}`, { method: "DELETE" });
        if (!r.ok) return toast("✗ " + (r.error || "删除失败"), false);
        toast("✓ 已删除");
        return loadNotices();
      }
    });
  }
}

// ---------------------------------------------------------------- 工具分类与积分
async function loadCatalog() {
  const r = await api("/api/admin/catalog");
  const box = $("#catalogTools");
  if (!r.ok) {
    if (box) box.innerHTML = `<div class="note" style="margin:8px">加载失败：${esc(r.error || "无权限")}</div>`;
    return;
  }
  S.catalog = r;
  // 门户用的分类列表也跟着刷新，改完分类不用重新进工具页
  S.categories = r.categories || S.categories;
  renderCatalogCats(r);
  renderCatalogTools(r);
  renderToolGrid();
}

function renderCatalogCats(d) {
  const box = $("#catList");
  if (!box) return;
  const counts = {};
  (d.tools || []).forEach(t => { counts[t.category] = (counts[t.category] || 0) + 1; });
  const normal = (d.categories || []).filter(c => !c.system);
  box.innerHTML = (d.categories || []).map(c => {
    const i = normal.findIndex(x => x.id === c.id);
    const ops = c.system
      ? '<span class="note" style="margin:0">系统保留</span>'
      : `<span class="cat-ops">
           <button class="btn btn-g btn-sm" data-cat="up" data-cid="${esc(c.id)}" ${i === 0 ? "disabled" : ""} title="上移">↑</button>
           <button class="btn btn-g btn-sm" data-cat="down" data-cid="${esc(c.id)}" ${i === normal.length - 1 ? "disabled" : ""} title="下移">↓</button>
           <button class="btn btn-g btn-sm" data-cat="rename" data-cid="${esc(c.id)}">改名</button>
           <button class="btn btn-g btn-sm" data-cat="del" data-cid="${esc(c.id)}">删除</button>
         </span>`;
    return `<div class="cat-row" data-cid="${esc(c.id)}">
      <span class="cat-ico">${esc(c.icon || "📁")}</span>
      <b>${esc(c.name)}</b>
      <span class="cat-n">${counts[c.id] || 0} 个工具</span>
      ${ops}
    </div>`;
  }).join("");
}

function renderCatalogTools(d) {
  const box = $("#catalogTools");
  const cnt = $("#catalogCount");
  if (!box) return;
  const cats = d.categories || [];
  const opts = cats.map(c =>
    `<option value="${esc(c.id)}">${esc((c.icon || "") + " " + c.name)}</option>`).join("");
  const rows = (d.tools || []).map(t => {
    // tools 已按「分类 → 组内顺序」排好，算出组内位置来决定 ↑↓ 是否置灰
    const same = (d.tools || []).filter(x => x.category === t.category);
    const gi = same.findIndex(x => x.id === t.id);
    return `
    <tr data-tid="${esc(t.id)}">
      <td><span class="row-ops">
            <button class="btn btn-g btn-sm" data-ta="up" ${gi === 0 ? "disabled" : ""} title="在分类内上移">↑</button>
            <button class="btn btn-g btn-sm" data-ta="down" ${gi === same.length - 1 ? "disabled" : ""} title="在分类内下移">↓</button>
          </span>
          <b>${esc(t.name)}</b>${t.custom_name
            ? `<span class="note" style="margin:0 0 0 4px" title="tool.json 里的原名">原名 ${esc(t.orig_name)}</span>` : ""}
          <button class="btn btn-g btn-sm" data-ta="rename" style="margin-left:4px">改名</button>
          <span class="note" style="margin:0 0 0 6px">${esc(t.id)}${t.available ? "" : " · 不可用"}</span></td>
      <td><select class="cat-sel" data-tid="${esc(t.id)}"
            style="width:100%;padding:4px 7px;border:1px solid var(--line);border-radius:6px">${opts}</select></td>
      <td><input class="cat-cost" type="number" min="0" max="100000" step="1"
            data-tid="${esc(t.id)}" value="${t.cost}"
            style="width:80px;padding:4px 7px;border:1px solid var(--line);border-radius:6px"></td>
    </tr>`;}).join("");
  box.innerHTML = `<table class="tbl"><thead><tr>
      <th>工具</th><th style="width:200px">分类</th><th style="width:96px">积分 / 次</th>
    </tr></thead><tbody>${rows}</tbody></table>`;
  (d.tools || []).forEach(t => {
    const sel = box.querySelector(`select[data-tid="${t.id}"]`);
    if (sel) sel.value = t.category || "uncategorized";
  });
  if (cnt) cnt.textContent = `${(d.tools || []).length} 个工具 · 未单独设置的默认 ${d.default_cost} 积分`;
}

async function saveToolMeta(tid, patch) {
  const r = await api(`/api/admin/tools/${encodeURIComponent(tid)}/meta`, { method: "PUT", body: patch });
  if (!r.ok) { toast("✗ " + (r.error || "保存失败"), false); return loadCatalog(); }
  // 同步到门户的内存副本，返回上一页就能看到新分组 / 新价格
  // 门户副本和设置页缓存都要同步，否则「删除分类」的确认框
  // 会按旧归属数工具（明明移进去了却说「该分类下没有工具」）
  for (const copy of [S.tools || [], (S.catalog || {}).tools || []]) {
    const t = copy.find(x => x.id === tid);
    if (t) {
      if (r.category) t.category = r.category;
      if (r.cost != null) t.cost = r.cost;
    }
  }
  toast("✓ 已保存");
  renderToolGrid();
}

function bindCatalogEvents() {
  const list = $("#catList");
  if (list && !list.dataset.bound) {
    list.dataset.bound = "1";
    list.addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-cat]");
      if (!btn) return;
      const cid = btn.dataset.cid, act = btn.dataset.cat;
      const cat = ((S.catalog || {}).categories || []).find(c => c.id === cid) || {};
      if (act === "up" || act === "down") {
        const r = await api(`/api/admin/categories/${encodeURIComponent(cid)}/move`,
          { method: "POST", body: { delta: act === "up" ? -1 : 1 } });
        if (!r.ok) return toast("✗ " + (r.error || "移动失败"), false);
        return loadCatalog();
      }
      if (act === "rename") {
        const v = await ask("重命名分类", "改名不影响已归到这个分类下的工具。",
          [{ key: "name", label: "分类名称", value: cat.name || "" }], "保存");
        if (!v || !String(v.name || "").trim()) return;
        const r = await api(`/api/admin/categories/${encodeURIComponent(cid)}`,
          { method: "PUT", body: { name: String(v.name).trim() } });
        if (!r.ok) return toast("✗ " + (r.error || "改名失败"), false);
        toast("✓ 已改名");
        return loadCatalog();
      }
      if (act === "del") {
        const n = (((S.catalog || {}).tools) || []).filter(t => t.category === cid).length;
        const okd = await confirmBox("删除分类",
          `确定删除分类「<b>${esc(cat.name || cid)}</b>」？<br>` +
          (n ? `其中 <b>${n}</b> 个工具会移到「未分类」，工具本身不受影响。` : "该分类下没有工具。"),
          "删除");
        if (!okd) return;
        const r = await api(`/api/admin/categories/${encodeURIComponent(cid)}`, { method: "DELETE" });
        if (!r.ok) return toast("✗ " + (r.error || "删除失败"), false);
        toast("✓ 已删除");
        return loadCatalog();
      }
    });
  }

  const tools = $("#catalogTools");
  if (tools && !tools.dataset.bound) {
    tools.dataset.bound = "1";
    tools.addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-ta]");
      if (!btn) return;
      const tr = btn.closest("tr");
      const tid = tr.dataset.tid;
      const act = btn.dataset.ta;
      if (act === "up" || act === "down") {
        const r = await api(`/api/admin/tools/${encodeURIComponent(tid)}/move`,
          { method: "POST", body: { delta: act === "up" ? -1 : 1 } });
        if (!r.ok) return toast("✗ " + (r.error || "移动失败"), false);
        // 顺序变了，门户分组和设置表都要重排
        return loadCatalog();
      }
      if (act === "rename") {
        const t = ((S.catalog || {}).tools || []).find(x => x.id === tid) || {};
        const v = await ask("自定义工具名称",
          `当前名称：<b>${esc(t.name || tid)}</b>${t.custom_name
            ? `（原名 ${esc(t.orig_name || tid)}）` : ""}<br>只改显示名，不改工具代码与任务记录；<b>清空并保存即恢复原名</b>。`,
          [{ key: "name", label: "显示名称（最多 40 字）", value: t.name || t.orig_name || "" }], "保存");
        if (!v) return;
        const name = String(v.name || "").trim();
        const r = await api(`/api/admin/tools/${encodeURIComponent(tid)}/meta`,
          { method: "PUT", body: { name } });
        if (!r.ok) return toast("✗ " + (r.error || "保存失败"), false);
        toast(name ? "✓ 已改名为「" + name + "」" : "✓ 已恢复原名");
        // 名字在门户 / 面包屑 / 任务下拉都要跟着变，全部重新拉
        return loadCatalog();
      }
    });
    // change 在输入框失焦 / 下拉选完时才触发，正好是「改完就存」的时机
    tools.addEventListener("change", (e) => {
      const sel = e.target.closest("select.cat-sel");
      if (sel) return saveToolMeta(sel.dataset.tid, { category: sel.value });
      const inp = e.target.closest("input.cat-cost");
      if (inp) {
        const n = Number(inp.value);
        if (!isFinite(n) || n < 0) { toast("✗ 积分要填 0 或正整数", false); return loadCatalog(); }
        return saveToolMeta(inp.dataset.tid, { cost: Math.round(n) });
      }
    });
  }

  const tg = $("#btnToggleNewCat");
  if (tg && !tg.dataset.bound) {
    tg.dataset.bound = "1";
    tg.onclick = () => {
      const f = $("#newCatForm");
      f.style.display = f.style.display === "none" ? "" : "none";
    };
  }
  const bc = $("#btnCreateCat");
  if (bc && !bc.dataset.bound) {
    bc.dataset.bound = "1";
    bc.onclick = async () => {
      const name = ($("#catName").value || "").trim();
      const icon = ($("#catIcon").value || "").trim();
      const msg = $("#newCatMsg");
      if (!name) { msg.textContent = "请填写分类名称"; return; }
      const r = await api("/api/admin/categories", { method: "POST", body: { name, icon } });
      if (!r.ok) { msg.textContent = r.error || "创建失败"; return; }
      $("#catName").value = ""; $("#catIcon").value = ""; msg.textContent = "";
      $("#newCatForm").style.display = "none";
      toast("✓ 已创建分类「" + name + "」");
      loadCatalog();
    };
  }
  const rs = $("#btnCatalogReset");
  if (rs && !rs.dataset.bound) {
    rs.dataset.bound = "1";
    rs.onclick = async () => {
      const okd = await confirmBox("恢复内置默认",
        "会重置<b>分类列表、工具归属和全部单价</b>到出厂状态。<br>你自己加的分类会消失。", "恢复");
      if (!okd) return;
      const r = await api("/api/admin/catalog/reset", { method: "POST" });
      if (!r.ok) return toast("✗ " + (r.error || "重置失败"), false);
      toast("✓ 已恢复内置默认");
      loadCatalog();
    };
  }
}

async function loadOverview() {
  const r = await api("/api/admin/overview");
  if (!r.ok) return;
  const s = r.stats || {};
  $("#setKpis").innerHTML = kpi([
    ["用户总数", s.users || 0, "人"],
    ["待审核", s.pending || 0, "人"],
    ["正常账号", s.active || 0, "人"],
    ["已停用", s.disabled || 0, "人"],
    ["任务总数", s.runs || 0, "个"],
    ["运行中", s.running || 0, "个"],
  ]);
  const pill = $("#pillPending");
  pill.textContent = s.pending ? s.pending : "";
  pill.style.display = s.pending ? "" : "none";
}

const USER_STATUS = { pending: "待审核", unverified: "待验证邮箱", active: "正常",
                      disabled: "已停用", rejected: "已拒绝" };
const ST_BADGE = { pending: "badge-run", unverified: "badge-run", active: "badge-ok",
                   disabled: "badge-empty", rejected: "badge-warn" };

async function loadUsers() {
  const r = await api("/api/admin/users");
  if (!r.ok) return toast("✗ " + (r.error || "用户列表加载失败"), false);
  S.users = r.users || [];
  const kw = ($("#fUser").value || "").trim().toLowerCase();
  const rows = kw ? S.users.filter(u =>
    (u.username || "").toLowerCase().includes(kw) || (u.display_name || "").toLowerCase().includes(kw))
    : S.users;
  $("#tblUsers").querySelector("tbody").innerHTML = rows.map(u => `
    <tr>
      <td><b>${esc(u.username)}</b>${u.uid === S.user.uid ? '<span class="tag" style="margin-left:6px">我</span>' : ""}</td>
      <td>${esc(u.display_name || "")}<br><span style="font-size:11px;color:var(--sub)">${esc(u.email || "")}</span></td>
      <td>${roleBadge(u.role, u.role_label)}</td>
      <td><span class="badge ${ST_BADGE[u.status] || "b-none"}">${esc(u.status_label || USER_STATUS[u.status] || u.status)}</span></td>
      <td class="mono" style="font-weight:600">${nf(u.points || 0)}</td>
      <td class="mono">${u.n_runs != null ? u.n_runs : "—"}</td>
      <td class="mono" style="font-size:12px">${esc(fmtTime(u.created_at))}</td>
      <td class="mono" style="font-size:12px">${esc(fmtTime(u.last_login_at) || "—")}</td>
      <td>${userActions(u)}</td>
    </tr>`).join("") || `<tr><td colspan="9" class="note">没有匹配的用户</td></tr>`;
  bindUserActions($("#tblUsers"));
}

function userActions(u) {
  // 自己那行不给改角色/停用（防止把自己锁死），但积分可以自助调整
  if (u.uid === S.user.uid) {
    return hasPerm("user.manage")
      ? `<button class="btn btn-g btn-sm" data-ua="points" data-u="${esc(u.uid)}" data-un="${esc(u.username)}" data-pt="${u.points || 0}">积分</button>`
        + '<span class="note" style="margin:0 0 0 6px">（当前登录账号）</span>'
      : '<span class="note" style="margin:0">（当前登录账号）</span>';
  }
  const b = [];
  if (u.status === "pending") {
    b.push(`<button class="btn btn-p btn-sm" data-ua="approve" data-u="${esc(u.uid)}">✓ 批准</button>`);
    b.push(`<button class="btn btn-r btn-sm" data-ua="reject" data-u="${esc(u.uid)}">✗ 拒绝</button>`);
  } else if (u.status === "unverified") {
    // 邮件发不出去时管理员得能兜底：直接批准等于替他完成核实
    b.push(`<button class="btn btn-p btn-sm" data-ua="approve" data-u="${esc(u.uid)}"
             title="邮箱还没验证。确认是你本人同意开通时再点">✓ 直接开通</button>`);
    b.push(`<button class="btn btn-r btn-sm" data-ua="reject" data-u="${esc(u.uid)}">✗ 拒绝</button>`);
  } else if (u.status === "active") {
    b.push(`<button class="btn btn-g btn-sm" data-ua="disable" data-u="${esc(u.uid)}">停用</button>`);
  } else {
    b.push(`<button class="btn btn-p btn-sm" data-ua="enable" data-u="${esc(u.uid)}">启用</button>`);
  }
  b.push(`<button class="btn btn-g btn-sm" data-ua="role" data-u="${esc(u.uid)}" data-role="${esc(u.role)}" data-un="${esc(u.username)}">改角色</button>`);
  if (hasPerm("user.manage"))
    b.push(`<button class="btn btn-g btn-sm" data-ua="points" data-u="${esc(u.uid)}" data-un="${esc(u.username)}" data-pt="${u.points || 0}">积分</button>`);
  if (hasPerm("user.manage"))
    b.push(`<button class="btn btn-g btn-sm" data-ua="pwd" data-u="${esc(u.uid)}">重置密码</button>`);
  b.push(`<button class="btn btn-r btn-sm" data-ua="del" data-u="${esc(u.uid)}" data-n="${esc(u.username)}">删除</button>`);
  return b.join(" ");
}

function bindUserActions(root) {
  $$("[data-ua]", root).forEach(b => b.onclick = () => adminUserAct(b.dataset.ua, b.dataset));
}

async function adminUserAct(act, ds) {
  const uid = ds.u;
  const post = (path, body) => api(path, { method: "POST", body });
  if (act === "approve") {
    const r = await post(`/api/admin/users/${uid}/status`, { status: "active" });
    if (!r.ok) return toast("✗ " + (r.error || "操作失败"), false);
    toast("✓ 已批准，该用户现在可以登录了");
  } else if (act === "reject") {
    const ok = await confirmBox("拒绝注册", "拒绝后该账号无法登录。确认拒绝？", "确认拒绝");
    if (!ok) return;
    const r = await post(`/api/admin/users/${uid}/status`, { status: "rejected" });
    if (!r.ok) return toast("✗ " + (r.error || "操作失败"), false);
    toast("✓ 已拒绝");
  } else if (act === "disable") {
    const ok = await confirmBox("停用账号", "停用后该用户立即无法登录（已发出的令牌也会失效）。确认停用？", "确认停用");
    if (!ok) return;
    const r = await post(`/api/admin/users/${uid}/status`, { status: "disabled" });
    if (!r.ok) return toast("✗ " + (r.error || "操作失败"), false);
    toast("✓ 已停用");
  } else if (act === "enable") {
    const r = await post(`/api/admin/users/${uid}/status`, { status: "active" });
    if (!r.ok) return toast("✗ " + (r.error || "操作失败"), false);
    toast("✓ 已启用");
  } else if (act === "role") {
    // 角色来自 /api/admin/roles（含管理员自建的角色），不再是写死的 admin/user 二选一
    const opts = S.roleIds.map(rid => ({
      value: rid,
      label: `${(S.roles[rid] || {}).label || rid}（${rid}）` +
             (S.roleUsage[rid] ? ` · 当前 ${S.roleUsage[rid]} 人` : ""),
    }));
    if (!opts.length) return toast("✗ 角色列表未加载，请先刷新设置页", false);
    const v = await ask("调整角色",
      `把用户 <b>${esc(ds.un || uid)}</b> 的角色改为：<br>
       <span class="note" style="display:block;margin-top:6px">角色决定他能看到哪些菜单、哪些分析工具，以及能做什么操作。改完立即生效，无需该用户重新登录。</span>`,
      [{ key: "role", label: "角色", type: "select", value: ds.role, options: opts }], "确认调整");
    if (!v || !v.role || v.role === ds.role) return;
    const r = await post(`/api/admin/users/${uid}/role`, { role: v.role });
    if (!r.ok) return toast("✗ " + (r.error || "操作失败"), false);
    toast(`✓ 已改为「${(S.roles[v.role] || {}).label || v.role}」`);
    // 角色人数统计要跟着变
    loadRoles();
  } else if (act === "points") {
    const v = await ask("调整积分",
      `用户 <b>${esc(ds.un || uid)}</b> 当前余额 <b>${nf(ds.pt || 0)}</b> 积分。` +
      `<br><span style="color:var(--sub);font-size:12.5px">正数为增加，负数为扣减；调整记录会写进该用户的积分流水。</span>`,
      [
        { key: "delta", label: "调整数量（如 500 或 -100）", type: "text", placeholder: "500" },
        { key: "reason", label: "备注（可选）", type: "text", placeholder: "项目支持 / 充值" },
      ], "确认调整");
    if (!v || !v.delta) return;
    const r = await post(`/api/admin/users/${uid}/points`, { delta: v.delta, reason: v.reason || "" });
    if (!r.ok) return toast("✗ " + (r.error || "调整失败"), false);
    toast("✓ " + r.message);
    loadUsers();
  } else if (act === "pwd") {
    const v = await ask("重置密码", "重置后请把新密码告知该用户，并提醒其尽快自行修改。",
      [{ key: "p", label: "新密码", type: "text", placeholder: "至少 8 位含字母" }], "确认重置");
    if (!v || !v.p) return;
    const r = await post(`/api/admin/users/${uid}/password`, { new_password: v.p });
    if (!r.ok) return toast("✗ " + (r.error || "重置失败"), false);
    toast("✓ 密码已重置：" + v.p);
  } else if (act === "del") {
    const name = ds.n || uid;
    const ok = await confirmBox("删除账号",
      `确认删除账号 <b>${esc(name)}</b>？<br><br>默认<b>只删账号、保留数据</b>（误删可恢复）。` +
      `<br>如果想连该用户的配置与全部任务一起清除，请在下一步选择「连数据一起删除」。`, "下一步");
    if (!ok) return;
    const purge = await confirmBox("是否连数据一起删除？",
      `「连数据一起删除」会同时清除 <code>data/users/${esc(uid)}/</code> 下的<b>全部配置、任务、报告与原始证据</b>，<b>不可恢复</b>。` +
      `<br><br>选择「仅删账号」则数据保留。<br>若该用户还有任务在跑，会先被取消。`,
      "连数据一起删除");
    const r = await api(`/api/admin/users/${uid}${purge ? "?purge=1" : ""}`, { method: "DELETE" });
    if (!r.ok) return toast("✗ " + (r.error || "删除失败"), false);
    toast("✓ " + (r.note || "已删除"));
  }
  await loadUsers(); await loadPending(); await loadOverview();
}

// ------------------------------------------------ 角色与权限（RBAC）

// 管理员角色用醒目色；其余角色用中性色，靠角色名区分而不是靠颜色猜
function roleBadge(rid, label) {
  const cls = rid === "admin" ? "b-chain" : "b-none";
  return `<span class="badge ${cls}">${esc(label || rid || "—")}</span>`;
}

function toolLabel(tid) {
  const t = (S.roleMeta.tools || []).find(x => x.id === tid);
  return t ? `${t.icon} ${t.name}` : tid;
}

async function loadRoles() {
  const r = await api("/api/admin/roles");
  if (!r.ok) return toast("✗ " + (r.error || "角色列表加载失败"), false);
  applyRolePayload(r);
}

function applyRolePayload(r) {
  S.roles = r.roles || {};
  S.roleIds = r.role_ids || Object.keys(S.roles);
  S.roleUsage = r.usage || {};
  S.defaultRole = r.default_role || "";
  if (r.menus) S.roleMeta.menus = r.menus;
  if (r.perms) S.roleMeta.perms = r.perms;
  if (r.tools) S.roleMeta.tools = r.tools;
  fillRoleSelect();
  renderRoles();
}

function fillRoleSelect() {
  const sel = $("#nRole");
  if (!sel) return;
  sel.innerHTML = S.roleIds.map(rid => {
    const d = S.roles[rid] || {};
    return `<option value="${esc(rid)}" ${rid === S.defaultRole ? "selected" : ""}>${esc(d.label || rid)}（${esc(rid)}）</option>`;
  }).join("");
}

function roleSummary(rid) {
  const d = S.roles[rid] || {};
  const labelOf = (list, key, dict) => (list || [])
    .map(k => ((dict || []).find(x => x.key === k) || {}).label || k).join("、");
  return {
    menus: labelOf(d.menus, "", S.roleMeta.menus) || "无",
    tools: d.tools === "*" ? "全部工具（含新增）"
                          : (labelOf(d.tools, "", S.roleMeta.tools) || "无"),
    perms: labelOf(d.perms, "", S.roleMeta.perms) || "无",
  };
}

function renderRoles() {
  const wrap = $("#rolesWrap");
  if (!wrap) return;
  if (!S.roleIds.length) { wrap.innerHTML = `<div class="note">暂无角色定义。</div>`; return; }
  wrap.innerHTML = `<table><thead><tr>
    <th style="width:230px">角色</th><th>菜单</th><th>可用工具（APP）</th><th>动作权限</th>
    <th style="width:60px">在用</th><th style="width:140px">操作</th>
  </tr></thead><tbody>` + S.roleIds.map(rid => {
    const d = S.roles[rid] || {};
    const s = roleSummary(rid);
    const isAdmin = rid === "admin";
    return `<tr class="role-row" data-rid="${esc(rid)}">
      <td>
        <b>${esc(d.label || rid)}</b>
        <span class="tc-id">${esc(rid)}</span>
        <span class="tag">${d.builtin ? "内置" : "自定义"}</span>
        <div class="note" style="margin:3px 0 0">${esc(d.desc || "")}</div>
      </td>
      <td style="font-size:12.5px">${esc(s.menus)}</td>
      <td style="font-size:12.5px">${esc(s.tools)}</td>
      <td style="font-size:12.5px">${esc(s.perms)}</td>
      <td class="mono">${S.roleUsage[rid] || 0}</td>
      <td>
        <button class="btn btn-o btn-sm" data-ra="edit" data-rid="${esc(rid)}">${isAdmin ? "查看" : "编辑"}</button>
        ${d.builtin ? "" : `<button class="btn btn-r btn-sm" data-ra="del" data-rid="${esc(rid)}">删除</button>`}
      </td>
    </tr>
    <tr class="role-edit" id="row_${esc(rid)}" style="display:none">
      <td colspan="6">${roleEditorHtml(rid)}</td>
    </tr>`;
  }).join("") + "</tbody></table>";
  bindRoleActions();
}

function roleEditorHtml(rid) {
  const d = S.roles[rid] || {};
  const has = (arr, k) => (arr || []).includes(k);
  const locked = rid === "admin";        // 管理员恒为全权限，只给看
  const dis = locked ? " disabled" : "";
  const menuBoxes = (S.roleMeta.menus || []).map(m =>
    `<label class="rchk" title="${esc(m.desc || "")}">
       <input type="checkbox" data-m="${esc(m.key)}" ${has(d.menus, m.key) ? "checked" : ""}${dis}>
       <span>${esc(m.label)}</span></label>`).join("") || `<span class="note">无</span>`;
  const allTools = d.tools === "*";
  const toolBoxes = (S.roleMeta.tools || []).map(t =>
    `<label class="rchk" title="${esc(t.id)}${t.available ? "" : "（当前不可用）"}">
       <input type="checkbox" data-t="${esc(t.id)}" ${(allTools || has(d.tools, t.id)) ? "checked" : ""}${locked || allTools ? " disabled" : ""}>
       <span>${esc(t.icon)} ${esc(t.name)}</span></label>`).join("")
    || `<span class="note">平台里还没有工具</span>`;
  const permBoxes = (S.roleMeta.perms || []).map(p =>
    `<label class="rchk" title="${esc(p.desc || "")}">
       <input type="checkbox" data-p="${esc(p.key)}" ${has(d.perms, p.key) ? "checked" : ""}${dis}>
       <span>${esc(p.label)}</span></label>`).join("");
  return `<div class="role-editor">
    <div class="re-grid">
      <div><div class="re-h">菜单权限</div>${menuBoxes}</div>
      <div><div class="re-h">APP 工具权限</div>
        <label class="rchk all"><input type="checkbox" data-all="1" ${allTools ? "checked" : ""}${dis}>
          <span><b>全部工具</b>（含以后新增的）</span></label>
        <div class="re-tools">${toolBoxes}</div>
      </div>
      <div><div class="re-h">动作权限</div>${permBoxes}</div>
    </div>
    <div class="re-foot">
      <label><span>角色名称</span><input id="reLabel_${esc(rid)}" value="${esc(d.label || rid)}"${dis}></label>
      <label style="flex:1 1 320px"><span>说明</span><input id="reDesc_${esc(rid)}" value="${esc(d.desc || "")}"${dis}></label>
      ${locked
        ? `<span class="note" style="margin:0">管理员角色恒为全权限，不可修改（防止把自己锁在门外）</span>`
        : `<button class="btn btn-p btn-sm" data-ra="save" data-rid="${esc(rid)}">💾 保存</button>`}
    </div>
  </div>`;
}

function bindRoleActions() {
  // 「全部工具」勾上时，下面的单个工具勾选置灰（表示由"全部"统管）
  $$('[data-all]').forEach(cb => cb.onchange = () => {
    const box = cb.closest(".role-editor").querySelector(".re-tools");
    if (box) $$("input[data-t]", box).forEach(i => { i.disabled = cb.checked; });
  });
  $$('[data-ra="edit"]', $("#rolesWrap")).forEach(b => b.onclick = () => {
    const row = document.getElementById("row_" + b.dataset.rid);
    if (!row) return;
    row.style.display = row.style.display === "none" ? "" : "none";
  });
  $$('[data-ra="save"]', $("#rolesWrap")).forEach(b => b.onclick = () => saveRole(b.dataset.rid, b));
  $$('[data-ra="del"]', $("#rolesWrap")).forEach(b => b.onclick = () => deleteRole(b.dataset.rid));
}

async function saveRole(rid, btn) {
  const rid2 = rid;
  const all = document.querySelector(`#row_${rid2} input[data-all]`);
  const box = document.getElementById("row_" + rid2);
  const pick = (sel) => $$(sel, box).filter(i => i.checked).map(i => i.dataset.m || i.dataset.t || i.dataset.p);
  const body = {
    label: ($("#reLabel_" + rid2) || {}).value?.trim() || rid2,
    desc: ($("#reDesc_" + rid2) || {}).value?.trim() || "",
    menus: pick("input[data-m]"),
    perms: pick("input[data-p]"),
    tools: all && all.checked ? "*" : pick("input[data-t]"),
  };
  const old = btn && btn.textContent;
  if (btn) { btn.disabled = true; btn.textContent = "保存中…"; }
  const r = await api("/api/admin/roles/" + encodeURIComponent(rid2), { method: "PUT", body });
  if (btn) { btn.disabled = false; btn.textContent = old; }
  if (!r.ok) return toast("✗ " + (r.error || "保存失败"), false);
  toast(`✓ 角色「${body.label}」已保存，立即生效`);
  applyRolePayload(r);
  if (S.user && S.user.role === rid2) await refreshMe();   // 改的是自己的角色
  await openToolList();                                     // 工具可见范围可能变了
}

async function refreshMe() {
  const me = await api("/api/auth/me");
  if (!me || !me.ok) return;
  S.user = me.user;
  S.perms = me.perms || [];
  S.menus = me.menus || [];
  if (me.points != null) S.points = me.points;
  renderMe();
  applyMenuPerms();
  if (me.daily_bonus) toast(`今日登录 +${me.daily_bonus} 积分`);
}

async function deleteRole(rid) {
  const d = S.roles[rid] || {};
  const n = S.roleUsage[rid] || 0;
  const others = S.roleIds.filter(x => x !== rid);
  const ok = await confirmBox("删除角色",
    `确认删除自定义角色 <b>${esc(d.label || rid)}</b>？` +
    (n ? `<br><br>还有 <b>${n}</b> 个用户在用这个角色，删除后他们会被移到你所选的接管角色。` : ""),
    "下一步");
  if (!ok) return;
  const v = await ask("接管角色",
    n ? `${n} 个用户的角色将被改为：` : "没有用户在用该角色，接管角色仅作占位。",
    [{ key: "to", label: "接管角色", type: "select",
       value: others.includes(S.defaultRole) ? S.defaultRole : (others[0] || ""),
       options: others.map(x => ({ value: x, label: `${(S.roles[x] || {}).label || x}（${x}）` })) }],
    "确认删除");
  if (!v || !v.to) return;
  const url = `/api/admin/roles/${encodeURIComponent(rid)}?reassign_to=${encodeURIComponent(v.to)}`;
  const r = await api(url, { method: "DELETE" });
  if (!r.ok) return toast("✗ " + (r.error || "删除失败"), false);
  toast(`✓ 角色已删除${r.moved ? `，${r.moved} 个用户已改为「${(S.roles[v.to] || {}).label || v.to}」` : ""}`);
  applyRolePayload(r);
  if (hasPerm("user.manage")) { await loadUsers(); await loadPending(); }
  await loadOverview();
}

$("#btnToggleNewRole").onclick = () => {
  const f = $("#newRoleForm");
  f.style.display = f.style.display === "none" ? "" : "none";
};
$("#btnCreateRole").onclick = async () => {
  const body = {
    id: $("#rId").value.trim(),
    label: $("#rLabel").value.trim(),
    desc: $("#rDesc").value.trim(),
    menus: ["tasks"],            // 新角色从最小权限起步，逐项授权
    tools: [],
    perms: [],
  };
  const msg = $("#newRoleMsg");
  if (!body.id || !body.label) { msg.textContent = "角色 ID 与名称必填"; return; }
  const r = await api("/api/admin/roles", { method: "POST", body });
  if (!r.ok) { msg.textContent = r.error || "创建失败"; return; }
  msg.textContent = "";
  $("#rId").value = $("#rLabel").value = $("#rDesc").value = "";
  toast(`✓ 已创建角色「${body.label}」，请在下方逐项勾选权限`);
  applyRolePayload(r);
  const row = document.getElementById("row_" + body.id);
  if (row) row.style.display = "";
};

async function loadPending() {
  const r = await api("/api/admin/pending");
  if (!r.ok) return;
  const us = r.users || [];
  $("#pendingCount").textContent = us.length ? `${us.length} 条待处理` : "暂无待审核";
  setNavBadge("users", us.length);   // 左侧「用户管理」角标：有待审才亮
  const wrap = $("#pendingWrap");
  if (!us.length) {
    wrap.innerHTML = `<div class="note">没有待审核的注册申请。</div>`;
    $("#cardPending").classList.remove("attn");
    return;
  }
  $("#cardPending").classList.add("attn");
  wrap.innerHTML = `<table><thead><tr>
    <th>用户名</th><th>姓名 / 邮箱</th><th style="width:150px">申请时间</th>
    <th style="width:150px">备注</th><th style="width:180px">操作</th>
  </tr></thead><tbody>${us.map(u => `
    <tr>
      <td><b>${esc(u.username)}</b></td>
      <td>${esc(u.display_name || "")}<br><span style="font-size:11px;color:var(--sub)">${esc(u.email || "")}</span></td>
      <td class="mono" style="font-size:12px">${esc(fmtTime(u.created_at))}</td>
      <td>${esc(u.note || "")}</td>
      <td>
        <button class="btn btn-p btn-sm" data-ua="approve" data-u="${esc(u.uid)}">✓ 批准</button>
        <button class="btn btn-r btn-sm" data-ua="reject" data-u="${esc(u.uid)}">✗ 拒绝</button>
      </td>
    </tr>`).join("")}</tbody></table>`;
  bindUserActions(wrap);
}

$("#btnSetRefresh").onclick = loadSettings;
$("#fUser").oninput = () => loadUsers();
$("#btnToggleNew").onclick = () => {
  const f = $("#newForm");
  f.style.display = f.style.display === "none" ? "" : "none";
};
$("#btnCreateUser").onclick = async () => {
  const body = {
    username: $("#nUser").value.trim(),
    display_name: $("#nName").value.trim(),
    password: $("#nPwd").value,
    email: $("#nMail").value.trim(),
    role: $("#nRole").value,
    status: $("#nStatus").value,
  };
  const r = await api("/api/admin/users", { method: "POST", body });
  if (!r.ok) return toast("✗ " + (r.error || "创建失败"), false);
  toast(`✓ 已创建用户 ${body.username}`);
  $("#nUser").value = $("#nName").value = $("#nPwd").value = $("#nMail").value = "";
  await loadUsers(); await loadOverview();
};

// ---------------------------------------------------------------- 反馈建议（管理员处理队列）
let _fbStatus = "new";      // new | done | ""（全部）
let _fbItems = [];

const FB_KIND_CLS = { suggest: "", bug: "bug", data: "data", other: "other" };

function fbRow(x) {
  const done = x.status === "done";
  const mailTxt = x.mail === "sent" ? "已邮件通知"
    : x.mail === "failed" ? "邮件发送失败：" + (x.mail_error || "未知原因")
    : x.mail === "skipped" ? "未发邮件（" + (x.mail_error || "邮箱未配置") + "）"
    : "邮件通知中";
  return `
    <div class="fbl-item${done ? " done" : ""}" data-fid="${esc(x.id)}">
      <div class="fbl-item-hd">
        <span class="fbl-tag ${esc(FB_KIND_CLS[x.kind] || "other")}">${esc(x.kind_label || x.kind || "")}</span>
        <span class="fbl-item-t">${esc(x.title || "无标题")}</span>
        ${done ? '<span class="fbl-tag done">已处理</span>' : ""}
      </div>
      <div class="fbl-item-m">
        ${esc(x.id)} · ${esc((x.created_at || "").replace("T", " ").slice(0, 16))}
        · 来自 <b>${esc(x.display_name || x.username || "")}</b>
        ${x.page ? " · " + esc(x.page) : ""}
        ${x.email ? " · " + esc(x.email) : ""}
        · ${esc(mailTxt)}
      </div>
      <div class="fbl-item-b">${esc(x.body || "")}</div>
      <div class="fbl-item-acts">
        <button class="btn btn-g btn-sm" data-fb-act="${done ? "reopen" : "done"}"
                data-fid="${esc(x.id)}">${done ? "恢复未处理" : "✓ 标记已处理"}</button>
        <button class="btn btn-r btn-sm" data-fb-act="del" data-fid="${esc(x.id)}">删除</button>
      </div>
    </div>`;
}

async function loadFeedback() {
  const box = $("#fbList");
  if (!box) return;
  box.innerHTML = '<div class="fbl-empty">加载中…</div>';
  const r = await api("/api/admin/feedback" + (_fbStatus ? "?status=" + _fbStatus : ""));
  if (!r.ok) {
    box.innerHTML = `<div class="fbl-empty">加载失败：${esc(r.error || "无权限")}</div>`;
    return;
  }
  _fbItems = r.items || [];
  const c = r.counts || {};
  const stat = $("#fbStat");
  if (stat) stat.textContent = `${c.new || 0} 条未处理 · 共 ${c.total || 0} 条`;
  box.innerHTML = _fbItems.length
    ? _fbItems.map(fbRow).join("")
    : `<div class="fbl-empty">${_fbStatus === "new" ? "没有待处理的反馈" : "没有反馈"}</div>`;
  $$("[data-fb-act]", box).forEach(b => {
    b.onclick = async () => {
      const fid = b.dataset.fid;
      if (b.dataset.fbAct === "del") {
        if (typeof confirmBox === "function") {
          const yes = await confirmBox("删除反馈", "删除后不可恢复，确认删除 " + fid + "？", "删除");
          if (!yes) return;
        }
        const r2 = await api("/api/admin/feedback/" + encodeURIComponent(fid), { method: "DELETE" });
        if (!r2.ok) return toast("✗ " + (r2.error || "删除失败"), false);
        toast("✓ 已删除");
      } else {
        const st = b.dataset.fbAct === "done" ? "done" : "new";
        const r2 = await api(`/api/admin/feedback/${encodeURIComponent(fid)}/status`,
          { method: "POST", body: { status: st } });
        if (!r2.ok) return toast("✗ " + (r2.error || "操作失败"), false);
        toast(st === "done" ? "✓ 已标记处理" : "✓ 已恢复未处理");
      }
      await loadFeedback();
      loadBell(true);          // 铃铛里的「N 条反馈待处理」要跟着变
    };
  });
}

function bindFeedbackEvents() {
  const tabs = $("#fbTabs");
  if (tabs && !tabs.dataset.bound) {
    tabs.dataset.bound = "1";
    $$("button", tabs).forEach(b => {
      b.onclick = () => {
        _fbStatus = b.dataset.fb || "";
        $$("button", tabs).forEach(x => x.classList.toggle("on", x === b));
        loadFeedback();
      };
    });
  }
  const rf = $("#btnFbRefresh");
  if (rf && !rf.dataset.bound) {
    rf.dataset.bound = "1";
    rf.onclick = () => loadFeedback();
  }
}

// ---------------------------------------------------------------- 邮箱服务（注册验证邮件）
//
// 后端只回「授权码是否已设置」，所以密码框永远是空的：留空 = 不修改。
// 这点必须写在 placeholder 里，否则管理员会以为密码丢了、反复重填。
async function loadMail() {
  const msg = $("#mailMsg");
  const r = await api("/api/admin/mail");
  if (!r.ok) {
    if (msg) { msg.textContent = "加载失败：" + (r.error || "无权限"); msg.style.color = "#c2410c"; }
    return;
  }
  const c = r.config || {};
  $("#mailHost").value = c.host || "";
  $("#mailPort").value = c.port || "";
  $("#mailSecure").value = c.secure || "ssl";
  $("#mailUser").value = c.user || "";
  $("#mailPass").value = "";
  $("#mailPass").placeholder = c.password_set ? "已设置，留空表示不修改" : "授权码 / 密码";
  $("#mailFrom").value = c.from_addr || "";
  $("#mailFromName").value = c.from_name || "";
  $("#mailFeedbackTo").value = c.feedback_to || "";
  $("#mailEnabled").checked = !!c.enabled;
  $("#mailAutoActivate").checked = c.auto_activate !== false;
  $("#mailVerifyTls").checked = c.verify_tls !== false;
  if (!$("#mailTestTo").value) $("#mailTestTo").value = (S.user && S.user.email) || "";
  const st = $("#mailStatus");
  if (st) {
    st.textContent = c.hint || "";
    st.style.color = c.ready ? "#16794a" : "#b45309";
  }
  if (msg) { msg.textContent = ""; }
}

function mailPatch() {
  const p = {
    enabled: $("#mailEnabled").checked,
    host: ($("#mailHost").value || "").trim(),
    port: ($("#mailPort").value || "").trim(),
    secure: $("#mailSecure").value,
    user: ($("#mailUser").value || "").trim(),
    from_addr: ($("#mailFrom").value || "").trim(),
    from_name: ($("#mailFromName").value || "").trim(),
    feedback_to: ($("#mailFeedbackTo").value || "").trim(),
    verify_tls: $("#mailVerifyTls").checked,
    auto_activate: $("#mailAutoActivate").checked,
  };
  p.password = $("#mailPass").value;    // 空字符串 = 后端保持原授权码不动
  return p;
}

function bindMailEvents() {
  const save = $("#btnSaveMail");
  if (save && !save.dataset.bound) {
    save.dataset.bound = "1";
    save.onclick = async () => {
      const msg = $("#mailMsg");
      msg.textContent = "保存中…"; msg.style.color = "";
      const r = await api("/api/admin/mail", { method: "PUT", body: mailPatch() });
      if (!r.ok) {
        msg.textContent = r.error || "保存失败"; msg.style.color = "#c2410c";
        toast("✗ " + (r.error || "保存失败"), false);
        return;
      }
      toast("✓ 邮箱配置已保存");
      await loadMail();
      msg.textContent = "已保存。" + ((r.config || {}).hint || "");
      msg.style.color = "#16794a";
    };
  }
  const test = $("#btnTestMail");
  if (test && !test.dataset.bound) {
    test.dataset.bound = "1";
    test.onclick = async () => {
      const msg = $("#mailMsg");
      const to = ($("#mailTestTo").value || "").trim();
      if (!to) { toast("✗ 请先填测试收件邮箱", false); return; }
      test.disabled = true;
      msg.textContent = "正在发测试邮件…"; msg.style.color = "";
      const r = await api("/api/admin/mail/test", { method: "POST", body: { to } });
      test.disabled = false;
      if (!r.ok) {
        msg.textContent = r.error || "发送失败"; msg.style.color = "#c2410c";
        toast("✗ " + (r.error || "发送失败"), false);
        return;
      }
      msg.textContent = r.message || "测试邮件已发送";
      msg.style.color = "#16794a";
      toast("✓ " + (r.message || "测试邮件已发送"));
    };
  }
}

async function loadAdmRuns() {
  const tid = $("#admTool").value;
  const r = await api("/api/admin/runs" + (tid ? "?tool=" + encodeURIComponent(tid) : ""));
  if (!r.ok) return toast("✗ " + (r.error || "加载失败"), false);
  const runs = r.runs || [];
  $("#admRunsWrap").innerHTML = runs.length ? `<table><thead><tr>
    <th style="width:120px">用户</th><th style="width:120px">工具</th>
    <th style="width:160px">任务</th><th style="width:82px">状态</th>
    <th style="width:120px">进度</th><th style="width:126px">创建时间</th><th>名称</th>
    <th style="width:110px">操作</th>
  </tr></thead><tbody>${runs.map(x => `
    <tr>
      <td><b>${esc(x.username || "")}</b></td>
      <td><span class="tag">${esc(x.tool_name || x.tool_id || "")}</span></td>
      <td class="mono" style="font-size:12px">${esc(x.run_id)}</td>
      <td><span class="badge ${RUN_BADGE[x.status] || "b-none"}">${esc(x.status_label || "")}</span></td>
      <td class="mono">${x.done || 0} / ${x.error || 0} / ${x.total || 0}</td>
      <td class="mono">${esc(fmtMin(x.created_at))}</td>
      <td>${esc(x.name || x.note || "")}</td>
      <td><button class="btn btn-o btn-sm" data-av="${esc(x.tool_id)}" data-ar="${esc(x.run_id)}" data-au="${esc(x.uid)}">查看报告</button></td>
    </tr>`).join("")}</tbody></table>` : `<div class="note">没有任务。</div>`;
  $$("[data-ar]", $("#admRunsWrap")).forEach(b => b.onclick = async () => {
    // 管理员只读查看他人任务：同样在新窗口打开，报告接口带 uid（只读审计）
    const row = runs.find(x => x.run_id === b.dataset.ar) || {};
    openToolInNewTab(b.dataset.av, { runId: b.dataset.ar, uid: b.dataset.au });
    toast(`已在新窗口打开「${row.username || ""}」的任务报告（只读审计）`);
  });
}
$("#btnAdmRuns").onclick = loadAdmRuns;

// ================================================================ 操作日志
//
// 只读台账：登录成功/失败、退出、改密，以及用户 / 角色 / 公告 / 工具配置的变更。
// 服务端只提供查询与追加，没有删除接口 —— 能改的日志等于没有日志。
const AUDIT_PAGE = 50;

function auditState() {
  if (!S.audit) {
    S.audit = { rows: [], total: 0, offset: 0, days: 7, act: "", group: "", ok: "", q: "" };
  }
  return S.audit;
}

function bindAuditEvents() {
  if (S.auditBound) return;
  S.auditBound = true;
  $$("#logDays button").forEach(b => b.onclick = () => {
    $$("#logDays button").forEach(x => x.classList.toggle("on", x === b));
    auditState().days = Number(b.dataset.d || 0);
    auditState().offset = 0;
    loadAudit();
  });
  $("#logAct").onchange = () => { auditState().act = $("#logAct").value; auditState().offset = 0; loadAudit(); };
  $("#logGroup").onchange = () => { auditState().group = $("#logGroup").value; auditState().offset = 0; loadAudit(); };
  $("#logOk").onchange = () => { auditState().ok = $("#logOk").value; auditState().offset = 0; loadAudit(); };
  // 关键字防抖：每敲一个字就查一次会把接口打满
  let timer = null;
  $("#logQ").oninput = () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      auditState().q = $("#logQ").value.trim();
      auditState().offset = 0;
      loadAudit();
    }, 350);
  };
  $("#btnLogRefresh").onclick = () => loadAudit();
  $("#btnLogExport").onclick = exportAudit;
}

function auditQuery(extra) {
  const st = auditState();
  const q = new URLSearchParams();
  q.set("days", String(st.days));
  if (st.act) q.set("act", st.act);
  if (st.group) q.set("group", st.group);
  if (st.ok) q.set("ok", st.ok);
  if (st.q) q.set("q", st.q);
  Object.entries(extra || {}).forEach(([k, v]) => q.set(k, String(v)));
  return q.toString();
}

function fillAuditFilters(acts, groups) {
  const selA = $("#logAct");
  if (selA && !selA.dataset.done && acts && acts.length) {
    selA.dataset.done = "1";
    const byGroup = {};
    acts.forEach(a => { (byGroup[a.group] = byGroup[a.group] || []).push(a); });
    selA.innerHTML = `<option value="">全部动作</option>` + Object.keys(byGroup).map(g =>
      `<optgroup label="${esc(g)}">` + byGroup[g].map(a =>
        `<option value="${esc(a.key)}">${esc(a.label)}</option>`).join("") + `</optgroup>`).join("");
  }
  const selG = $("#logGroup");
  if (selG && !selG.dataset.done && groups && groups.length) {
    selG.dataset.done = "1";
    selG.innerHTML = `<option value="">全部分组</option>` +
      groups.map(g => `<option value="${esc(g)}">${esc(g)}</option>`).join("");
  }
}

const AUDIT_ACT_BADGE = {
  login_ok: "badge-ok", login_fail: "badge-warn", logout: "badge-empty",
  user_delete: "badge-warn", data_clear: "badge-warn", role_delete: "badge-warn",
  notice_delete: "badge-warn", catalog_reset: "badge-warn",
};

async function loadAudit() {
  const wrap = $("#logWrap");
  if (!wrap) return;
  const st = auditState();
  wrap.innerHTML = `<div class="note">正在读取日志…</div>`;
  // 连点筛选会并发多个请求，只认最后一次发出的响应，
  // 否则慢的旧请求后到会把新条件的表格覆盖掉（表现为「筛选没生效」）。
  const seq = (S.auditSeq = (S.auditSeq || 0) + 1);
  const r = await api("/api/admin/audit?" + auditQuery({ limit: AUDIT_PAGE, offset: st.offset }));
  if (seq !== S.auditSeq) return;
  if (!r.ok) {
    wrap.innerHTML = `<div class="note">读取失败：${esc(r.error || "无权限")}</div>`;
    return;
  }
  fillAuditFilters(r.acts, r.groups);
  st.rows = r.items || [];
  st.total = r.total || 0;
  st.limit = r.limit || AUDIT_PAGE;
  renderAuditRows();
  renderAuditPager();
  const sum = $("#logSum");
  if (sum) {
    const span = st.days ? `近 ${st.days} 天` : "全部时间";
    sum.innerHTML = `共 <b>${nf(st.total)}</b> 条${span ? "（" + esc(span) + "）" : ""}` +
      (r.truncated ? ` · <span style="color:#b45309">日志量过大，仅统计最近 ${nf(r.scanned)} 条</span>` : "") +
      (st.q ? ` · 关键字「${esc(st.q)}」` : "");
  }
}

function renderAuditRows() {
  const wrap = $("#logWrap");
  const rows = auditState().rows || [];
  if (!rows.length) {
    wrap.innerHTML = `<div class="log-empty">这个条件下没有记录。换个时间范围或清空筛选试试。</div>`;
    return;
  }
  wrap.innerHTML = `<table class="log-tbl"><thead><tr>
    <th style="width:138px">时间</th>
    <th style="width:132px">用户</th>
    <th style="width:118px">动作</th>
    <th style="width:150px">对象</th>
    <th>说明</th>
    <th style="width:124px">IP</th>
    <th style="width:54px">结果</th>
  </tr></thead><tbody>${rows.map(x => `
    <tr class="${x.ok ? "" : "bad"}">
      <td class="mono" style="font-size:12px">${esc(String(x.ts || "").replace("T", " "))}</td>
      <td><b>${esc(x.user || "—")}</b>${x.role ? `<br><span class="log-role">${esc(x.role)}</span>` : ""}</td>
      <td><span class="badge ${AUDIT_ACT_BADGE[x.act] || "b-none"}">${esc(x.label || x.act || "")}</span></td>
      <td class="mono" style="font-size:12px">${esc(x.target || "—")}</td>
      <td class="log-detail">${esc(x.detail || "")}</td>
      <td class="mono" style="font-size:11.5px;color:var(--sub)">${esc(x.ip || "—")}</td>
      <td>${x.ok ? '<span class="log-ok">✓</span>' : '<span class="log-fail">✕</span>'}</td>
    </tr>`).join("")}</tbody></table>`;
}

function renderAuditPager() {
  const box = $("#logPager");
  const st = auditState();
  if (!box) return;
  const total = st.total || 0;
  const size = st.limit || AUDIT_PAGE;
  if (total <= size) { box.innerHTML = ""; return; }
  const from = st.offset + 1;
  const to = Math.min(st.offset + size, total);
  box.innerHTML = `
    <span class="lp-info">第 ${nf(from)}–${nf(to)} 条 / 共 ${nf(total)} 条</span>
    <button class="btn btn-o btn-sm" data-pg="-1"${st.offset <= 0 ? " disabled" : ""}>← 上一页</button>
    <button class="btn btn-o btn-sm" data-pg="1"${to >= total ? " disabled" : ""}>下一页 →</button>`;
  $$("[data-pg]", box).forEach(b => b.onclick = () => {
    st.offset = Math.max(0, st.offset + Number(b.dataset.pg) * size);
    loadAudit();
  });
}

async function exportAudit() {
  const st = auditState();
  toast("正在导出…");
  const r = await api("/api/admin/audit?" + auditQuery({ limit: 5000, offset: 0 }));
  if (!r.ok) return toast("✗ " + (r.error || "导出失败"), false);
  const rows = r.items || [];
  if (!rows.length) return toast("这个条件下没有可导出的记录", false);
  const head = ["时间", "用户", "角色", "动作", "对象", "说明", "IP", "结果"];
  const cell = (v) => `"${String(v == null ? "" : v).replace(/"/g, '""')}"`;
  const lines = [head.map(cell).join(",")].concat(rows.map(x => [
    x.ts, x.user, x.role, x.label || x.act, x.target, x.detail, x.ip, x.ok ? "成功" : "失败",
  ].map(cell).join(",")));
  // BOM + CRLF：WPS / Excel 打开中文 CSV 不乱码、不分错列
  const blob = new Blob(["\ufeff" + lines.join("\r\n")], { type: "text/csv;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `操作日志_${new Date().toISOString().slice(0, 10)}.csv`;
  document.body.appendChild(a);
  a.click();
  setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
  toast(`已导出 ${rows.length} 条${rows.length >= 5000 ? "（单次上限 5000，可缩小时间范围）" : ""}`);
}

// ================================================================ 学习文档
//
// 文档作者写在 tools/<tid>/guide.md，服务端原样返回 markdown，这里转成 HTML。
// 自己写渲染器而不是引三方库：整个平台要求离线可用、单文件部署，多一个依赖就多一处断网风险。

let _mdSeq = 0;

function mdSlug() { return "mdh" + (_mdSeq++); }

function mdInline(s) {
  let t = esc(s);
  t = t.replace(/`([^`]+)`/g, (_, c) => `<code>${c}</code>`);
  t = t.replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>");
  t = t.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<i>$2</i>");
  t = t.replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+|\/[^)\s]*)\)/g,
    '<a href="$2" target="_blank" rel="noopener">$1</a>');
  return t;
}

function mdCells(line) {
  return String(line).trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map(s => s.trim());
}

/** 够用的 markdown → HTML：标题 / 列表 / 表格 / 代码块 / 引用 / 加粗 / 行内代码 / 链接。 */
function mdToHtml(md) {
  const lines = String(md || "").replace(/\r\n?/g, "\n").split("\n");
  const out = [];
  let i = 0, list = null;
  const closeList = () => { if (list) { out.push(`</${list}>`); list = null; } };
  const isBlockStart = (s) => /^(#{1,6}\s|```|\s*[-*+]\s|\s*\d+[.)]\s|\s*>|\s*\|)/.test(s);

  while (i < lines.length) {
    const line = lines[i];

    if (/^```/.test(line)) {
      closeList();
      const buf = []; i++;
      while (i < lines.length && !/^```/.test(lines[i])) { buf.push(lines[i]); i++; }
      i++;
      out.push(`<pre class="md-pre"><code>${esc(buf.join("\n"))}</code></pre>`);
      continue;
    }
    let m = line.match(/^(#{1,6})\s+(.*)$/);
    if (m) {
      closeList();
      // 卡片头已经显示工具名，正文里的 `# 名称` 由调用方剥掉；
      // 这里把 `##` 落成 h2（章节）、`###` 落成 h3，避免整篇只有一级标题。
      const lv = Math.max(2, Math.min(6, m[1].length));
      out.push(`<h${lv} id="${mdSlug()}">${mdInline(m[2])}</h${lv}>`);
      i++; continue;
    }
    if (/^\s*(---|\*\*\*|___)\s*$/.test(line)) { closeList(); out.push("<hr>"); i++; continue; }

    if (/^\s*\|/.test(line) && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1])) {
      closeList();
      const head = mdCells(line);
      i += 2;
      const rows = [];
      while (i < lines.length && /^\s*\|/.test(lines[i])) { rows.push(mdCells(lines[i])); i++; }
      out.push(`<div class="md-table"><table><thead><tr>${
        head.map(c => `<th>${mdInline(c)}</th>`).join("")}</tr></thead><tbody>${
        rows.map(r => `<tr>${r.map(c => `<td>${mdInline(c)}</td>`).join("")}</tr>`).join("")
      }</tbody></table></div>`);
      continue;
    }
    if (/^\s*>\s?/.test(line)) {
      closeList();
      const buf = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        buf.push(lines[i].replace(/^\s*>\s?/, "")); i++;
      }
      out.push(`<blockquote>${mdInline(buf.join(" "))}</blockquote>`);
      continue;
    }
    m = line.match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
    if (m) {
      const kind = /\d/.test(m[2]) ? "ol" : "ul";
      if (list !== kind) { closeList(); out.push(`<${kind}>`); list = kind; }
      out.push(`<li>${mdInline(m[3])}</li>`);
      i++; continue;
    }
    if (!line.trim()) { closeList(); i++; continue; }

    const buf = [line]; i++;
    while (i < lines.length && lines[i].trim() && !isBlockStart(lines[i])) { buf.push(lines[i]); i++; }
    closeList();
    out.push(`<p>${mdInline(buf.join(" "))}</p>`);
  }
  closeList();
  return out.join("\n");
}

async function openLearn(tid) {
  goView("learn");
  const nav = $("#learnNav");
  const doc = $("#learnDoc");
  if (!S.learnDocs || !S.learnDocs.length) {
    if (nav) nav.innerHTML = `<div class="learn-empty">正在加载…</div>`;
    const r = await api("/api/learn");
    if (!r.ok) {
      if (nav) nav.innerHTML = `<div class="learn-empty">加载失败：${esc(r.error || "无权限")}</div>`;
      return;
    }
    S.learnDocs = r.docs || [];
  }
  renderLearnNav();
  const want = tid || S.learnTid || (S.learnDocs[0] && S.learnDocs[0].tid);
  if (want) await openLearnDoc(want);
  else if (doc) doc.innerHTML = `<div class="learn-empty">平台还没有可用的学习文档。</div>`;
}

function renderLearnNav() {
  const nav = $("#learnNav");
  if (!nav) return;
  const docs = S.learnDocs || [];
  const kw = ($("#learnSearch") && $("#learnSearch").value || "").trim().toLowerCase();
  const hit = kw ? docs.filter(d =>
    (d.name + " " + d.summary + " " + (d.tags || []).join(" ") + " " + (d.sections || []).join(" "))
      .toLowerCase().includes(kw)) : docs;
  if (!hit.length) {
    nav.innerHTML = `<div class="learn-empty">没有匹配「${esc(kw)}」的文档。</div>`;
    return;
  }
  let html = "", lastCat = "";
  hit.forEach(d => {
    if (d.category_name !== lastCat) {
      lastCat = d.category_name;
      html += `<div class="ln-cat">${esc(d.category_name)}</div>`;
    }
    html += `<button class="ln-item${d.tid === S.learnTid ? " on" : ""}" data-lt="${esc(d.tid)}">
      <span class="ln-ic">${esc(d.icon || "🧩")}</span>
      <span class="ln-tx"><b>${esc(d.name)}</b><i>${esc((d.summary || "").slice(0, 30))}</i></span>
    </button>`;
  });
  nav.innerHTML = html;
  $$("[data-lt]", nav).forEach(b => b.onclick = () => openLearnDoc(b.dataset.lt));
}

async function openLearnDoc(tid, opts) {
  opts = opts || {};
  // 编辑中有改动时先确认：直接切走等于把修改丢掉，最容易挨骂的一个点
  if (!opts.force && S.learnEditing && _learnDirty) {
    const go = await confirmBox("放弃未保存的修改？",
      "这篇文档还有没保存的修改，切换后这些修改会丢失。", "放弃修改并切换");
    if (!go) return;
  }
  const doc = $("#learnDoc");
  if (!doc) return;
  doc.innerHTML = `<div class="learn-empty">正在加载…</div>`;
  const r = await api("/api/learn/" + encodeURIComponent(tid));
  if (!r.ok) {
    doc.innerHTML = `<div class="learn-empty">${esc(r.error || "文档加载失败")}</div>`;
    return;
  }
  S.learnTid = tid;
  S.learnEditing = false;
  _learnDirty = false;
  const d = r.doc || {};
  _mdSeq = 0;
  // 在线编辑过的版本是 HTML（服务端已清洗）；内置版本是 markdown。
  // markdown 首行的 `# 名称` 是给纯文本阅读器看的，页面标题已在卡片头，剥掉避免重复。
  const body = d.kind === "html"
    ? (d.html || "")
    : mdToHtml(String(d.markdown || "").replace(/^#\s+.*(\r?\n)+/, ""));
  doc.innerHTML = `
    <header class="ld-head">
      <div class="ld-icon">${esc(d.icon || "🧩")}</div>
      <div class="ld-title">
        <h1>${esc(d.name)}</h1>
        <div class="ld-meta">
          <span class="tag">${esc(d.tid)}</span>
          ${d.version ? `<span class="tag">v${esc(d.version)}</span>` : ""}
          <span class="note-inline">${esc(d.category_name || "")}</span>
          <span class="note-inline">约 ${nf(d.chars || 0)} 字</span>
          <span class="note-inline">更新于 ${esc(d.updated_at || "—")}</span>
          ${d.custom ? `<span class="ld-custom" title="本文档由管理员在线编辑，优先于代码内置版本">已自定义</span>` : ""}
        </div>
      </div>
      <div class="ld-acts">
        ${d.can_edit ? `<button class="btn btn-o btn-sm" id="ldEdit">✎ 编辑</button>` : ""}
        ${d.custom && d.can_edit ? `<button class="btn btn-o btn-sm" id="ldReset">恢复内置</button>` : ""}
        <button class="btn btn-p btn-sm" id="ldOpen">打开这个工具 →</button>
      </div>
    </header>
    <div class="ld-body" id="ldBody">${body || '<div class="learn-empty">这篇文档还是空的。</div>'}</div>
    <nav class="ld-toc" id="ldToc"></nav>
    <footer class="ld-foot">
      <button class="btn btn-o btn-sm" id="ldPrev"${r.prev ? "" : " disabled"}>← ${esc((r.prev || {}).name || "已是第一篇")}</button>
      <span class="ld-pos">${r.index} / ${r.total}</span>
      <button class="btn btn-o btn-sm" id="ldNext"${r.next ? "" : " disabled"}>${esc((r.next || {}).name || "已是最后一篇")} →</button>
    </footer>`;
  buildLearnToc();
  const open = $("#ldOpen");
  if (open) open.onclick = () => { if (S.learnTid) openTool(S.learnTid); };
  const pv = $("#ldPrev"), nx = $("#ldNext");
  if (pv) pv.onclick = () => r.prev && openLearnDoc(r.prev.tid);
  if (nx) nx.onclick = () => r.next && openLearnDoc(r.next.tid);
  const ed = $("#ldEdit");
  if (ed) ed.onclick = () => enterGuideEdit(d);
  const rs = $("#ldReset");
  if (rs) rs.onclick = () => resetGuide(d);
  // 工具栏切换后回到顶部：否则会停在上一篇的滚动位置，像没换内容
  $("main.content").scrollTop = 0;
  window.scrollTo(0, 0);
  renderLearnNav();
  setCrumb(["学习文档", d.name || ""]);
}

/** 给正文的 h2/h3 补锚点并生成右侧目录（HTML 版与 markdown 版共用）。 */
function buildLearnToc() {
  const heads = $$("#ldBody h2, #ldBody h3");
  heads.forEach((h, i) => { h.id = "ldh" + i; });
  const toc = $("#ldToc");
  if (!toc) return;
  toc.innerHTML = heads.length > 2
    ? `<div class="toc-hd">本篇目录</div>` + heads.map(h =>
        `<a class="toc-i ${h.tagName === "H3" ? "sub" : ""}" href="#${h.id}">${esc(h.textContent)}</a>`).join("")
    : "";
  $$("a", toc).forEach(a => a.onclick = (e) => {
    e.preventDefault();
    const el = document.getElementById(a.getAttribute("href").slice(1));
    if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
  });
}

$("#learnSearch").oninput = () => renderLearnNav();

// ---------------------------------------------------------------- 富文本文档编辑
//
// 用 contenteditable + execCommand 做所见即所得：平台要求离线、单文件部署，
// 引一个 UEditor/TipTap 就等于多一套构建与资源依赖，不划算。
// execCommand 虽被标记为废弃，但主流浏览器仍完整支持，对内部工具够用。
//
// 保存的是 HTML，落盘在 data/guides/<tid>.html（部署不覆盖）。
// 服务端会按白名单再洗一遍 —— 前端这只负责「编得顺手」，不承担安全。

let _learnDirty = false;

const GX_BLOCKS = [
  { cmd: "h2", label: "H2", title: "二级标题（章节）" },
  { cmd: "h3", label: "H3", title: "三级标题" },
  { cmd: "p", label: "正文", title: "正文段落" },
];
const GX_CMDS = [
  { cmd: "bold", label: "B", title: "加粗（Ctrl+B）", cls: "gx-b" },
  { cmd: "italic", label: "I", title: "斜体（Ctrl+I）", cls: "gx-i" },
  { cmd: "underline", label: "U", title: "下划线（Ctrl+U）", cls: "gx-u" },
  { cmd: "insertUnorderedList", label: "• 列表", title: "无序列表" },
  { cmd: "insertOrderedList", label: "1. 列表", title: "有序列表" },
  { cmd: "formatBlock:blockquote", label: "❝ 引用", title: "引用块" },
  { cmd: "__code", label: "‹/› 代码", title: "代码块" },
  { cmd: "__table", label: "▦ 表格", title: "插入 3×3 表格" },
  { cmd: "__link", label: "🔗 链接", title: "插入链接" },
  { cmd: "insertHorizontalRule", label: "—", title: "分隔线" },
  { cmd: "removeFormat", label: "清除格式", title: "去掉选中文本的格式" },
];

function gxExec(cmd) {
  const ed = $("#ldEditor");
  if (!ed) return;
  // 只有当编辑区没焦点时才抢回来；已经有选区时再 focus() 会把选区收掉
  if (document.activeElement !== ed) ed.focus();
  if (cmd.startsWith("formatBlock:")) {
    document.execCommand("formatBlock", false, cmd.split(":")[1]);
    return;
  }
  if (cmd === "__table") {
    document.execCommand("insertHTML", false,
      '<table><thead><tr><th>列 1</th><th>列 2</th><th>列 3</th></tr></thead>' +
      '<tbody>' + [1, 2].map(i => `<tr><td>内容 ${i}-1</td><td>内容 ${i}-2</td><td>内容 ${i}-3</td></tr>`).join("") +
      '</tbody></table><p><br></p>');
    return;
  }
  if (cmd === "__code") {
    const sel = window.getSelection();
    const txt = sel ? sel.toString() : "";
    document.execCommand("insertHTML", false,
      `<pre><code>${esc(txt || "在这里写代码或序列")}</code></pre><p><br></p>`);
    return;
  }
  document.execCommand(cmd, false, null);
}

async function gxInsertLink() {
  const ed = $("#ldEditor");
  if (!ed) return;
  // 弹窗会让编辑区失焦，选区必须先存下来，确定后再恢复
  const sel = window.getSelection();
  const saved = sel && sel.rangeCount ? sel.getRangeAt(0).cloneRange() : null;
  const v = await ask("插入链接", "填完整网址（http/https），选中文字会变成链接。",
    [{ key: "url", label: "链接地址", placeholder: "https://" }], "插入");
  if (!v || !v.url) return;
  if (saved) {
    ed.focus();
    sel.removeAllRanges();
    sel.addRange(saved);
  }
  const url = String(v.url).trim();
  if (!/^https?:\/\//i.test(url)) return toast("只支持 http/https 链接", false);
  document.execCommand("createLink", false, url);
}

/** 粘贴时只保留结构（标题/段落/列表/表格/链接），样式与脚本一律丢掉。 */
function gxCleanPaste(html) {
  const OK = new Set(["p", "div", "br", "h2", "h3", "h4", "ul", "ol", "li", "strong", "b",
    "em", "i", "u", "s", "code", "pre", "blockquote", "a", "hr",
    "table", "thead", "tbody", "tr", "th", "td"]);
  const wrap = document.createElement("div");
  wrap.innerHTML = html || "";
  const walk = (node, out) => {
    node.childNodes.forEach(n => {
      if (n.nodeType === 3) { out.appendChild(document.createTextNode(n.nodeValue)); return; }
      if (n.nodeType !== 1) return;
      const tag = n.tagName.toLowerCase();
      if (tag === "script" || tag === "style") return;
      if (!OK.has(tag)) { walk(n, out); return; }
      const el = document.createElement(tag);
      if (tag === "a") {
        const href = n.getAttribute("href") || "";
        if (/^https?:\/\//i.test(href)) el.setAttribute("href", href);
      }
      if ((tag === "td" || tag === "th")) {
        ["colspan", "rowspan"].forEach(k => {
          const v = n.getAttribute(k);
          if (v && /^\d{1,2}$/.test(v)) el.setAttribute(k, v);
        });
      }
      walk(n, el);
      out.appendChild(el);
    });
  };
  const out = document.createElement("div");
  walk(wrap, out);
  return out.innerHTML;
}

function enterGuideEdit(d) {
  const doc = $("#learnDoc");
  const body = $("#ldBody");
  if (!doc || !body || !d) return;
  S.learnEditing = true;
  _learnDirty = false;
  const seed = body.innerHTML || "";
  // 编辑态：标题区换成工具条，正文换成可编辑区；TOC 与翻页先收起（它们在编辑时没意义）
  doc.classList.add("editing");
  const head = doc.querySelector(".ld-head");
  if (head) {
    const acts = head.querySelector(".ld-acts");
    if (acts) acts.innerHTML = `
      <button class="btn btn-g btn-sm" id="gxCancel">取消</button>
      <button class="btn btn-p btn-sm" id="gxSave">保存</button>`;
  }
  const toc = $("#ldToc"); if (toc) toc.innerHTML = "";
  const foot = doc.querySelector(".ld-foot"); if (foot) foot.hidden = true;
  body.outerHTML = `
    <div class="gx-wrap">
      <div class="gx-bar" id="gxBar">
        ${GX_BLOCKS.map(b => `<button class="gx-btn" data-cmd="formatBlock:${b.cmd}" title="${esc(b.title)}">${esc(b.label)}</button>`).join('<i class="gx-sep"></i>')}
        <i class="gx-sep"></i>
        ${GX_CMDS.map(b => `<button class="gx-btn ${b.cls || ""}" data-cmd="${esc(b.cmd)}" title="${esc(b.title)}">${esc(b.label)}</button>`).join("")}
        <i class="gx-sep"></i>
        <button class="gx-btn" data-cmd="undo" title="撤销（Ctrl+Z）">↶</button>
        <button class="gx-btn" data-cmd="redo" title="重做（Ctrl+Y）">↷</button>
        <span class="gx-hint">粘贴会保留标题/列表/表格，去掉外部样式</span>
      </div>
      <div class="ld-body gx-editor" id="ldEditor" contenteditable="true"
           spellcheck="false" aria-label="文档正文编辑器">${seed}</div>
      <div class="gx-foot">
        <span class="gx-stat" id="gxStat">未修改</span>
        <span class="gx-keys">Ctrl+S 保存 · Esc 取消</span>
      </div>
    </div>`;
  const ed = $("#ldEditor");
  ed.focus();
  ed.addEventListener("input", () => {
    _learnDirty = true;
    const st = $("#gxStat");
    if (st) st.textContent = "已修改，未保存";
  });
  ed.addEventListener("paste", (e) => {
    e.preventDefault();
    const cd = e.clipboardData;
    if (!cd) return;
    const html = cd.getData("text/html");
    const text = cd.getData("text/plain");
    if (html) {
      document.execCommand("insertHTML", false, gxCleanPaste(html));
    } else if (text) {
      document.execCommand("insertText", false, text);
    }
  });
  ed.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") { e.preventDefault(); saveGuide(); }
    if (e.key === "Escape") { e.preventDefault(); cancelGuide(); }
  });
  document.querySelectorAll("#gxBar .gx-btn").forEach(b => {
    // 关键：按下按钮时别让编辑区失焦。一旦 focus 跑到按钮上，execCommand 就不知道该
    // 对哪段文字生效（表现是「点了加粗没反应」）。
    b.addEventListener("mousedown", (e) => e.preventDefault());
    b.onclick = (e) => {
      e.preventDefault();
      const cmd = b.dataset.cmd;
      if (cmd === "__link") gxInsertLink();
      else if (cmd === "undo" || cmd === "redo") document.execCommand(cmd, false, null);
      else gxExec(cmd);
      ed.focus();
    };
  });
  const cancel = $("#gxCancel"), save = $("#gxSave");
  if (cancel) cancel.onclick = cancelGuide;
  if (save) save.onclick = saveGuide;
  toast("进入编辑模式：支持标题、加粗、列表、表格、链接、代码块");
}

async function cancelGuide() {
  if (_learnDirty) {
    const go = await confirmBox("放弃未保存的修改？", "当前文档有修改还没保存，取消后会丢失。", "放弃修改");
    if (!go) return;
  }
  _learnDirty = false;
  S.learnEditing = false;
  openLearnDoc(S.learnTid, { force: true });
}

async function saveGuide() {
  const ed = $("#ldEditor");
  if (!ed || !S.learnTid) return;
  const btn = $("#gxSave");
  if (btn) { btn.disabled = true; btn.textContent = "保存中…"; }
  const r = await api(`/api/admin/guides/${encodeURIComponent(S.learnTid)}`,
    { method: "PUT", body: { html: ed.innerHTML } });
  if (!r.ok) {
    if (btn) { btn.disabled = false; btn.textContent = "保存"; }
    return toast("✗ " + (r.error || "保存失败"), false);
  }
  _learnDirty = false;
  S.learnEditing = false;
  toast("✓ " + (r.message || "已保存"));
  await openLearnDoc(S.learnTid, { force: true });
  // 列表里的「已自定义」标记与字数要刷新
  S.learnDocs = [];
  const idx = await api("/api/learn");
  if (idx.ok) S.learnDocs = idx.docs || [];
  renderLearnNav();
}

async function resetGuide(d) {
  const go = await confirmBox("恢复内置文档？",
    `将删除「${d.name}」的在线版本，回到代码里的内置文档。在线期间的修改会丢失。`, "恢复内置");
  if (!go) return;
  const r = await api(`/api/admin/guides/${encodeURIComponent(d.tid)}`, { method: "DELETE" });
  if (!r.ok) return toast("✗ " + (r.error || "操作失败"), false);
  toast("✓ " + (r.message || "已恢复内置文档"));
  S.learnDocs = [];
  const idx = await api("/api/learn");
  if (idx.ok) S.learnDocs = idx.docs || [];
  await openLearnDoc(d.tid, { force: true });
  renderLearnNav();
}

// ================================================================ 启动

async function boot() {
  if (!_token) return gotoTool();
  const me = await api("/api/auth/me");
  if (!me || !me.ok) return;          // 401 时 api() 已跳转
  S.user = me.user;
  // 菜单权限 / 动作权限由服务端按角色下发（前端只负责照着渲染）
  S.perms = me.perms || [];
  S.menus = me.menus || [];
  S.allowedTools = Array.isArray(me.tools) ? me.tools : [];
  if (me.points != null) S.points = me.points;
  renderMe();
  if (me.daily_bonus) toast(`今日登录 +${me.daily_bonus} 积分`);
  const vb = $("#verBox"); if (vb) vb.textContent = "v3.3 · 平台外壳";
  applyMenuPerms();
  loadBell(true);
  // 登录后立刻看有没有要弹的公告（有就遮罩，点「我知道了」才继续）
  checkNotices();

  // 落到当前角色有权访问的第一个页面
  // 深链优先：/?tool=<tid>&run=<run_id>&uid=<uid> —— 「新窗口打开工具」走的就是它
  const q = new URLSearchParams(location.search || "");
  const deepTool = (q.get("tool") || "").trim();
  // 其次：#settings/<分区> 是「设置页上次停在哪」的记号，刷新后要回到同一处
  const deepSet = /^#settings\/([a-z]+)$/.test(location.hash || "");
  if (deepTool) {
    goView("workspace");
    const ok = await openTool(deepTool, {
      runId: (q.get("run") || "").trim(),
      uid: (q.get("uid") || "").trim(),
    });
    if (!ok) {
      // 深链打不开（工具不存在/该角色无权）：回落到有权限的第一个页面，别留白屏
      if (S.menus.includes("tools")) await openToolList();
      else if (S.menus.includes("tasks")) { goView("tasks"); await loadTasks(); }
    }
  } else if (deepSet && S.menus.includes("settings")) {
    goView("settings"); await loadSettings();
  } else if (S.menus.includes("tools")) {
    await openToolList();
  } else if (S.menus.includes("tasks")) {
    goView("tasks"); await loadTasks();
  } else if (S.menus.includes("settings")) {
    goView("settings"); await loadSettings();
  } else {
    toast("当前角色没有任何菜单权限，请联系管理员", false);
  }
  startTaskPoll();
  if (hasPerm("user.manage") || hasPerm("rbac.manage")) loadOverview();
  if (hasPerm("user.manage")) loadRoles();   // 用户列表的「改角色」需要角色下拉
}
boot().catch(e => {
  console.error(e);
  toast("✗ 界面初始化失败：" + e.message, false);
});
