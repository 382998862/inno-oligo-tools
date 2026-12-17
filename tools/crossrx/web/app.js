/* CrossRx 前端逻辑：状态 <-> API <-> 表单/矩阵渲染 */
"use strict";

/* 平台化：整个工具包在 IIFE 里，避免污染外壳的全局作用域。
   外壳与其它工具都会在自己的脚本里定义 $(...) / $$(...) 之类的辅助函数，
   若各工具把这些 const 甩进全局词法环境，就会互相冲突、整脚本报 SyntaxError。*/
(function () {


const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];

const S = {
  config: null, run: null, channel: "ncbi", timer: null,
  user: null,        // 当前登录用户
  runId: "",         // 当前运行/最近的任务 ID
  viewRunId: "",     // 报告页正在查看的任务 ID
  overUid: "",       // 管理员审计：正在查看「哪个用户」的任务（空=自己）
  runs: [],          // 历史任务列表
};
function ensureConfig() {
  S.config = S.config || {};
  S.config.oligos = S.config.oligos || [];
  S.config.layers = S.config.layers || [];
  S.config.params = S.config.params || {};
  return S.config;
}

// ---------------- API（工具作用域） ----------------
// 平台化后 CrossRx 的业务接口挂在 /api/tools/crossrx 下。这里在**唯一入口**做路径
// 改写，而不是去 40+ 个调用点逐个改前缀 —— 漏一处就是一个线上 bug。
// 认证、用户管理、任务中心归外壳管，本文件一律不碰。
const TOOL_BASE = "/api/tools/crossrx";
// 工具专有只读接口走外壳的 x/<action> 兜底通道
const PATH_ALIAS = {
  "/api/drill": TOOL_BASE + "/x/drill",        // 单格下钻
  "/api/template": TOOL_BASE + "/x/template",  // 按坐标取模板序列片段
};
function toolPath(p) {
  if (!p || p[0] !== "/") return p;
  const qi = p.indexOf("?");
  const path = qi < 0 ? p : p.slice(0, qi);
  const qs = qi < 0 ? "" : p.slice(qi);
  if (PATH_ALIAS[path]) return PATH_ALIAS[path] + qs;
  // /api/state -> /api/tools/crossrx/state（认证与任务中心接口不改写）
  if (path.startsWith("/api/") && !path.startsWith("/api/auth/")
      && !path.startsWith("/api/tools/") && !path.startsWith("/api/admin/")
      && !path.startsWith("/api/runs")) {
    return TOOL_BASE + path.slice(4) + qs;
  }
  return p;
}

// 外壳注入的实现（见文件末尾 window.InnoTool.mount）
let _rawApi = async () => ({ ok: false, error: "外壳尚未就绪" });
let _token = () => "";
let _withToken = (u) => u;
function bindShell(rt) {
  if (rt.api) _rawApi = rt.api;
  if (rt.token) _token = rt.token;
  if (rt.withToken) _withToken = rt.withToken;
}
async function api(path, opts = {}) {
  return _rawApi(toolPath(path), opts);
}
function token() { return _token(); }
// CSV 等「浏览器直接下载」的链接无法带请求头，改用 query 传令牌
function withToken(url) { return _withToken(toolPath(url)); }
function msg(el, text, ok) {
  if (!el) return;
  el.textContent = text;
  el.className = "note " + (ok === true ? "okbar" : ok === false ? "err" : "");
}
const DEF_PARAMS_LABEL = {
  database: ["数据库", "NCBI 库名，如 nt / refseq_genomic"],
  word_size: ["Word size", "短序列必须 < 11（默认 7）"],
  expect: ["EXPECT", "短序列需放宽；Primer-BLAST 量级 30000"],
  hitlist_size: ["Hitlist", "单次检索返回命中数上限"],
  megablast: ["Megablast", "短序列用 blastn，不勾选 megablast"],
  amp_min: ["扩增子最小跨距", "按你的 Primer 设计长度填（近似值）"],
  amp_max: ["扩增子最大跨距", "同上"],
  // ---- 上游引物 F/R ----
  mm_total_max: ["引物 · 总错配上限", "F/R 单条命中允许的总错配数（不含 GAP）"],
  mm_3end_max: ["引物 · 3' 端 5nt 错配上限", "F/R 末端 5 nt 内允许的错配数"],
  gap_max: ["引物 · GAP 列上限", "F/R 对齐允许的 gap 列数；0 = 不允许任何 gap"],
  require_last_base: ["引物 · 3' 末端必须配对", "勾选后末端错配即判不可延伸"],
  // ---- 探针 P（独立一套）----
  probe_mm_total_max: ["探针 · 总错配上限", "P 单条命中允许的总错配数（不含 GAP）"],
  probe_mm_3end_max: ["探针 · 3' 端 5nt 错配上限", "P 末端 5 nt 内允许的错配数"],
  probe_gap_max: ["探针 · GAP 列上限", "P 对齐允许的 gap 列数；0 = 不允许任何 gap"],
  poll_interval: ["RID 轮询间隔(秒)", "NCBI 建议 >= 30"],
  submit_gap: ["提交间隔(秒)", "无 key 建议 >= 10；有 key 可减小"],
  api_key: ["NCBI API key", "可选；提升 3qps -> 10qps"],
  base_url: ["BLAST API 地址", "默认 NCBI 官方；镜像/代理时改"],
};
// 参数表单分区：顺序即展示顺序；未列出的键会兜底追加到"其它"
const PARAM_SECTIONS = [
  { t: "检索（BLAST）", d: "提交给 NCBI 的检索参数",
    keys: ["database", "word_size", "expect", "hitlist_size", "megablast"] },
  { t: "判定阈值 · 上游引物 F/R", d: "决定「成对扩增」成立与否，同时是下钻页「合格序列」的 F/R 筛选口径",
    keys: ["mm_total_max", "mm_3end_max", "gap_max", "require_last_base"] },
  { t: "判定阈值 · 探针 P", d: "独立于引物：探针三要件判定与「合格序列」的 P 筛选都按这套阈值（探针不延伸，故无末端配对项）",
    keys: ["probe_mm_total_max", "probe_mm_3end_max", "probe_gap_max"] },
  { t: "扩增子与限速", d: "跨距区间用于成对判定的几何筛选；两个间隔用于真实通道限速",
    keys: ["amp_min", "amp_max", "poll_interval", "submit_gap"] },
  { t: "NCBI 接入", d: "", keys: ["api_key", "base_url"] },
];
// 长文本字段：整行铺开（不参与磁贴分栏），避免内容被列宽截断
const WIDE_PARAM_KEYS = new Set(["database", "api_key", "base_url"]);
const DEFAULT_PARAMS = {
  database: "nt", word_size: 7, expect: 1000, hitlist_size: 200, megablast: false,
  amp_min: 60, amp_max: 600,
  mm_total_max: 3, mm_3end_max: 2, gap_max: 1, require_last_base: true,
  probe_mm_total_max: 3, probe_mm_3end_max: 2, probe_gap_max: 1,
  poll_interval: 30, submit_gap: 10, api_key: "",
  base_url: "https://blast.ncbi.nlm.nih.gov/blast/Blast.cgi"
};

// ---------------- 视图切换 ----------------
function bindNav() {
  $$("#nav button").forEach(b => b.onclick = () => {
    $$("#nav button").forEach(x => x.classList.remove("on"));
    $$(".view").forEach(x => x.classList.remove("on"));
    b.classList.add("on");
    $("#view-" + b.dataset.v).classList.add("on");
    if (b.dataset.v === "run") loadRun(true);
    if (b.dataset.v === "report") loadReport();
    // 注：历史任务 / 用户管理已上移到平台外壳（左侧菜单），本工具不再有这两个视图
  });
  // 配置页子 tab（仅两个 chip 带 data-sub，不会误伤导航/通道 chip）
  document.querySelectorAll("[data-sub]").forEach(c => {
    c.onclick = () => {
      document.querySelectorAll("[data-sub]").forEach(x => x.classList.remove("on"));
      c.classList.add("on");
      $("#sub-seq").style.display = c.dataset.sub === "seq" ? "" : "none";
      $("#sub-target").style.display = c.dataset.sub === "target" ? "" : "none";
    };
  });
  // + 添加靶标层
  $("#btnAddLayer").onclick = () => {
    captureLayers();
    ensureConfig();
    const base = S.config.layers.map(l => l.id);
    let lid = "L" + (base.length + 1);
    for (let k = 1; ; k++) { if (!base.includes("L" + k)) { lid = "L" + k; break; } }
    S.config.layers.push({ id: lid, name: "新层-请命名", expand_subtree: true,
      taxons: [{ id: lid + "_0", label: "", txid: 0 }] });
    renderLayers();
  };

  // 报告矩阵：行列转置切换（默认 行=靶标/列=检测组）
  $("#btnMtxT").onclick = toggleMatrix;
  // 无二级导航时，报告/运行页从「我的任务」进入，提供返回配置入口
  $$(".btn-back-config").forEach(b => b.onclick = () => goView("config"));

  // 报告矩阵：点击命中格 -> 单格下钻（事件委托，矩阵重绘不影响）
  $("#matrixWrap").addEventListener("click", (e) => {
    const td = e.target.closest(".cell-click");
    if (!td) return;
    openDrill(td.dataset.g, td.dataset.l, td.dataset.t);
  });
  // 下钻页：返回报告 / 刷新本页 / 导出独立 HTML
  $("#btnDrillBack").onclick = () => { goView("report"); loadReport(); };
  $("#btnDrillExport").onclick = exportDrill;
  $("#btnDrillRefresh").onclick = async () => {
    if (!DRILL) return;
    const m = DRILL.meta;
    await openDrill(m.group, m.layer_id, m.target_id);
  };
  // 报告页：刷新报告 —— 重新读 jobs.json 已完成结果并重绘（不重跑任务、不消耗 NCBI 配额）
  $("#btnRefreshReport").onclick = async (e) => {
    const btn = e.currentTarget;
    const old = btn.textContent;
    btn.disabled = true;
    btn.textContent = "🔄 刷新中…";
    try {
      await loadReport();
      btn.textContent = "✅ 已刷新";
      setTimeout(() => { btn.textContent = old; }, 1200);
    } finally {
      btn.disabled = false;
    }
  };
  // 运行页：失败任务一键重试（网络抖动后补救）
  const rf = $("#btnRetryFailed");
  if (rf) rf.onclick = async () => {
    const r = await api("/api/run/retry-failed", { method: "POST" });
    if (r && r.ok) {
      alert(r.requeued ? `已重新入队 ${r.requeued} 个失败任务，正在继续跑` : "当前没有失败的任务");
      loadRun(true);
    } else {
      alert("操作失败：" + ((r && r.error) || "未知错误"));
    }
  };
}

// ---------------- 通道（固定真实 NCBI，UI 不再提供切换） ----------------
function applyChannel() { S.channel = "ncbi"; }
function bindChannel() {}

// ---------------- 运行摘要（概览已删除，仅保留 KPI 渲染辅助） ----------------
function kpis(items) {
  return items.map(([k, v, u]) => `<div class="kpi"><div class="v">${v}</div><div class="k">${k}</div><div class="u">${u}</div></div>`).join("");
}

// ---------------- 序列编辑器 ----------------
function captureOligos() {
  // 仅在用户触发「增/删」前调用：把当前编辑框的值写回 S.config，避免重绘丢失已填内容。
  // 不要在 renderOligos 内部调用，否则每次渲染都会把不完整 DOM 覆盖真实数据。
  const out = [];
  $$("#tblOligos tbody tr").forEach(tr => {
    const g = $("[data-f=group]", tr).value.trim();
    const role = $("[data-f=role]", tr).value;
    const seq = $("[data-f=seq]", tr).value.trim().toUpperCase();
    const note = $("[data-f=note]", tr).value.trim();
    const channel_probe = $("[data-f=probe]", tr).checked;
    if (!g && !seq) return; // 完全空行不保留，与 collectOligos/save 一致
    out.push({ id: g ? `${g}_${role}` : "", group: g, role, seq, note, channel_probe });
  });
  S.config.oligos = out;
}
function renderOligos() {
  const tb = $("#tblOligos tbody");
  const os = (S.config && S.config.oligos) || [];
  tb.innerHTML = os.map((o, i) => `<tr>
    <td><input type="checkbox" data-i="${i}"></td>
    <td><input type="text" value="${esc(o.group)}" data-f="group" data-i="${i}" placeholder="PaBV-1-1"></td>
    <td><select data-f="role" data-i="${i}">
      ${["F", "R", "P"].map(r => `<option ${o.role === r ? "selected" : ""}>${r}</option>`).join("")}
    </select></td>
    <td><input class="mono" type="text" value="${esc(o.seq)}" data-f="seq" data-i="${i}" placeholder="ACGTTGC…（仅 ACGT，IUPAC 请备注说明）"></td>
    <td><input type="text" value="${esc(o.note)}" data-f="note" data-i="${i}" placeholder="5'FAM-3'BHQ1 等"></td>
    <td style="text-align:center"><input type="checkbox" ${o.channel_probe !== false ? "checked" : ""} data-f="probe" data-i="${i}"></td>
  </tr>`).join("");
}
function collectOligos() {
  const rows = $$("#tblOligos tbody tr");
  const out = [];
  rows.forEach((tr, i) => {
    const g = $("[data-f=group]", tr).value.trim();
    const role = $("[data-f=role]", tr).value;
    const seq = $("[data-f=seq]", tr).value.trim().toUpperCase();
    if (!g && !seq) return; // 空行忽略
    out.push({
      id: g + "_" + role, group: g, role, seq: seq.replace(/U/g, "T"),
      note: $("[data-f=note]", tr).value.trim(),
      channel_probe: $("[data-f=probe]", tr).checked,
    });
  });
  return out;
}
function bindOligoBtns() {
  $("#btnAddRow").onclick = () => {
    captureOligos();
    ensureConfig().oligos.push({ id: "", group: "", role: "F", seq: "", note: "", channel_probe: true });
    renderOligos();
  };
  $("#btnAddGroup").onclick = () => {
    captureOligos();
    ensureConfig();
    const base = S.config.oligos.filter(o => o.group).map(o => o.group);
    let g = "G" + (base.length + 1);
    for (let k = 1; ; k++) { if (!base.includes("G" + k)) { g = "G" + k; break; } }
    ["F", "R", "P"].forEach(role => S.config.oligos.push({
      id: g + "_" + role, group: g, role, seq: "", note: "", channel_probe: true }));
    renderOligos();
  };
  $("#btnDelRow").onclick = () => {
    captureOligos();
    const idx = $$("#tblOligos tbody tr").map(tr => $("[type=checkbox]", tr).checked)
      .map((c, i) => c ? i : -1).filter(i => i >= 0).reverse();
    if (!idx.length) return alert("请先勾选要删除的行");
    idx.forEach(i => S.config.oligos.splice(i, 1));
    renderOligos();
  };
}

// ---------------- 靶标层编辑器 ----------------
function captureLayers() {
  // 仅在用户触发「增/删」前调用：把当前编辑框的值写回 S.config，避免重绘丢失已填内容。
  // 不要在 renderLayers 内部调用，否则每次渲染都会把不完整 DOM 覆盖真实数据。
  const layers = [];
  $$("#layersBox .layer-box").forEach(box => {
    const id = $("b", box).textContent.trim();
    const name = $("[data-l=name]", box).value.trim();
    const taxons = [];
    $$("[data-t=label]", box).forEach((inp, ti) => {
      const lbl = inp.value.trim();
      const row = inp.closest("tr");
      const txRaw = row ? $("[data-t=txid]", row).value : "0";
      const tx = parseInt(txRaw, 10) || 0;
      taxons.push({ id: id + "_" + ti, label: lbl, txid: tx });
    });
    layers.push({ id, name, expand_subtree: $("[data-l=exp]", box).checked, taxons });
  });
  S.config.layers = layers;
}
function renderLayers() {
  const box = $("#layersBox");
  const layers = (S.config && S.config.layers) || [];
  box.innerHTML = layers.map((l, li) => `<div class="layer-box" data-li="${li}">
    <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
      <b style="color:var(--navy1)">${esc(l.id || "")}</b>
      <input type="text" value="${esc(l.name)}" data-l="name" data-li="${li}" style="flex:1;min-width:200px" placeholder="层名，如 R2-近缘病毒种">
      <label style="font-size:12px;white-space:nowrap"><input type="checkbox" data-l="exp" data-li="${li}" ${l.expand_subtree !== false ? "checked" : ""}> 展开后代(ORGN:exp)</label>
      <button class="btn btn-g" style="padding:3px 10px" data-li="${li}" data-del-layer="1">删层</button>
    </div>
    <table class="editor" style="margin-top:8px">
      <tbody>
        ${(l.taxons || []).map((t, ti) => `<tr>
          <td><input type="text" value="${esc(t.label)}" data-t="label" data-li="${li}" data-ti="${ti}" placeholder="如 Psittaciformes 鹦鹉目"></td>
          <td style="width:140px"><input class="mini" type="number" value="${t.txid}" data-t="txid" data-li="${li}" data-ti="${ti}"></td>
          <td style="width:80px"><button class="btn btn-g" style="padding:2px 8px" data-li="${li}" data-ti="${ti}" data-del-tax="1">删</button></td>
        </tr>`).join("")}
      </tbody>
    </table>
    <button class="btn btn-o" style="padding:2px 10px;margin-top:6px" data-li="${li}" data-add-tax="1">+ 靶标</button>
  </div>`).join("");

  $$("#layersBox [data-add-tax]").forEach(b => b.onclick = () => {
    captureLayers();
    const li = +b.dataset.li;
    S.config.layers[li].taxons.push({ id: "t" + Date.now(), label: "", txid: 0 });
    renderLayers();
  });
  $$("#layersBox [data-del-tax]").forEach(b => b.onclick = () => {
    captureLayers();
    const li = +b.dataset.li, ti = +b.dataset.ti;
    S.config.layers[li].taxons.splice(ti, 1);
    renderLayers();
  });
  $$("#layersBox [data-del-layer]").forEach(b => b.onclick = () => {
    if (!confirm("删除该靶标层？")) return;
    captureLayers();
    S.config.layers.splice(+b.dataset.li, 1);
    renderLayers();
  });
}
function collectLayers() {
  const layers = [];
  $$("#layersBox .layer-box").forEach(box => {
    const name = $("[data-l=name]", box).value.trim();
    const id = $("b", box).textContent.trim();
    const taxons = [];
    $$("[data-t=label]", box).forEach(inp => {
      const li = +inp.dataset.li, ti = +inp.dataset.ti;
      const lbl = inp.value.trim();
      const row = inp.closest("tr");
      const txRaw = row ? $("[data-t=txid]", row).value : "0";
      const tx = parseInt(txRaw, 10);
      if (!lbl || !tx) return;
      taxons.push({ id: id + "_" + ti, label: lbl, txid: tx });
    });
    layers.push({ id, name, expand_subtree: $("[data-l=exp]", box).checked, taxons });
  });
  return layers;
}

// ---------------- 参数表单 ----------------
function paramCtl(key, p) {
  if (key === "megablast" || key === "require_last_base") {
    return `<input type="checkbox" data-p="${key}" ${p[key] ? "checked" : ""}>`;
  }
  if (key === "api_key") {
    return `<input type="password" data-p="${key}" value="${esc(p[key] || "")}" placeholder="选填">`;
  }
  if (key === "base_url" || key === "database") {
    return `<input class="mono" type="text" data-p="${key}" value="${esc(p[key] || (key === "database" ? "nt" : ""))}">`;
  }
  return `<input type="number" step="any" data-p="${key}" value="${p[key] ?? ""}" style="width:130px">`;
}
function renderParams() {
  const p = (S.config && S.config.params) || {};
  const box = $("#paramsForm");
  // 分区渲染；DEF_PARAMS_LABEL 里未被任何分区引用的键兜底追加，避免新增参数"隐身"
  const used = new Set(PARAM_SECTIONS.flatMap(s => s.keys));
  const sections = PARAM_SECTIONS.concat(
    Object.keys(DEF_PARAMS_LABEL).some(k => !used.has(k))
      ? [{ t: "其它", d: "", keys: Object.keys(DEF_PARAMS_LABEL).filter(k => !used.has(k)) }] : []);
  box.innerHTML = sections.map(s => {
    const rows = s.keys.filter(k => DEF_PARAMS_LABEL[k]).map(k => {
      const [label, hint] = DEF_PARAMS_LABEL[k];
      // 长文本字段（库名/密钥/接口地址）另起整行，避免 URL 被磁贴列宽截断
      const wide = WIDE_PARAM_KEYS.has(k) ? " pitem-wide" : "";
      return `<div class="pitem${wide}">
        <label class="lb">${label}</label>
        <div class="pv">${paramCtl(k, p)}<span class="ph">${hint}</span></div>
      </div>`;
    }).join("");
    return `<div class="pset">
      <div class="pset-h">${s.t}${s.d ? `<span>${s.d}</span>` : ""}</div>
      <div class="pset-body">${rows}</div>
    </div>`;
  }).join("");
}
function collectParams() {
  const out = {};
  $$("#paramsForm [data-p]").forEach(el => {
    const k = el.dataset.p;
    if (el.type === "checkbox") out[k] = el.checked;
    else if (el.type === "number") out[k] = parseFloat(el.value);
    else out[k] = el.value;
  });
  return out;
}

// ---------------- 配置页动作（保存/清空/演示/自检） ----------------
function bindConfigActions() {
  // ① 序列录入：只保存 oligos，保留现有 layers/params
  $("#btnSaveOligos").onclick = async () => {
    ensureConfig();
    const payload = { oligos: collectOligos() };
    const r = await api("/api/state", { method: "PUT", body: payload });
    if (r.ok) { msg($("#seqMsg"), "✓ 序列配置已保存", true); S.config.oligos = payload.oligos; renderOligos(); }
    else msg($("#seqMsg"), "✗ " + ((r.errors || []).join("；") || r.error || "保存失败"), false);
  };
  $("#btnClearOligos").onclick = () => {
    if (!confirm("清空当前所有序列行？靶标层与参数会保留。")) return;
    ensureConfig().oligos = [];
    renderOligos();
    // 同步保存：只清空 oligos
    api("/api/state", { method: "PUT", body: { oligos: [] } })
      .then(r => msg($("#seqMsg"), r.ok ? "✓ 序列已清空并保存" : "✗ 清空保存失败", r.ok));
  };

  // ② 靶标层：保存 layers（顺带提交 params，等价本子页「全部保存」），保留现有 oligos
  $("#btnSaveLayers").onclick = async () => {
    ensureConfig();
    const payload = { layers: collectLayers(), params: collectParams() };
    const r = await api("/api/state", { method: "PUT", body: payload });
    if (r.ok) {
      msg($("#layerMsg"), "✓ 靶标层配置已保存", true);
      S.config.layers = payload.layers;
      S.config.params = payload.params;
      renderLayers(); renderParams();
    }
    else msg($("#layerMsg"), "✗ " + ((r.errors || []).join("；") || r.error || "保存失败"), false);
  };
  $("#btnClearLayers").onclick = () => {
    if (!confirm("清空当前靶标层配置？序列与判定参数会保留。")) return;
    ensureConfig();
    S.config.layers = [];
    renderLayers();
    api("/api/state", { method: "PUT", body: { layers: [] } })
      .then(r => msg($("#layerMsg"), r.ok ? "✓ 靶标层已清空并保存" : "✗ 清空保存失败", r.ok));
  };

  // ③ 判定参数：独立保存（与靶标层同为「②」子页，但拆成下方整宽卡片）
  $("#btnSaveParams").onclick = async () => {
    ensureConfig();
    const payload = { params: collectParams() };
    const r = await api("/api/state", { method: "PUT", body: payload });
    if (r.ok) {
      msg($("#paramsMsg"), "✓ 判定参数已保存", true);
      S.config.params = payload.params;
      renderParams();
    }
    else msg($("#paramsMsg"), "✗ " + ((r.errors || []).join("；") || r.error || "保存失败"), false);
  };
  $("#btnResetParams").onclick = () => {
    if (!confirm("把全部检索与判定参数恢复为默认值（B 级工程值）？")) return;
    S.config.params = { ...DEFAULT_PARAMS };
    renderParams();
    api("/api/state", { method: "PUT", body: { params: { ...DEFAULT_PARAMS } } })
      .then(r => msg($("#paramsMsg"), r.ok ? "✓ 已恢复默认值并保存" : "✗ 恢复失败", r.ok));
  };

  // 参数折叠
  $("#paramsToggle").onclick = () => {
    const form = $("#paramsForm");
    const icon = $("#paramsToggleIcon");
    const open = form.style.display === "none";
    form.style.display = open ? "" : "none";
    icon.textContent = open ? "▼ 收起" : "▶ 展开";
  };

  $("#btnClearRun").onclick = () => clearData("run");
  $("#btnClearAll").onclick = () => clearData("all");
}

// ---------------- 数据清除（不可恢复） ----------------
async function clearData(mode) {
  const all = mode === "all";
  const cfgHas = S.config && (((S.config.oligos || []).length) || ((S.config.layers || []).length));
  const target = all
    ? "序列/靶标配置 (config.json)\n· 全部任务运行结果 (jobs.json / run.json)\n· 原始 XML 证据文件 (xml/)"
    : "全部任务运行结果 (jobs.json / run.json)\n· 原始 XML 证据文件 (xml/)";
  const tip = all && !cfgHas ? "\n（当前没有已保存的配置。）" : "";
  if (!window.confirm(
    "此操作不可恢复！\n\n将删除：\n· " + target + "\n\n"
    + (all ? "工具将回到全新初始状态。" : "序列与靶标配置会保留，清空后可立即重新启动评估。")
    + tip)) return;
  const r = await api("/api/clear", { method: "POST", body: { mode } });
  if (!r.ok) return msg($("#quickMsg"), "✗ " + (r.error || "清除失败"), false);
  await refreshState();
  renderAll();
  msg($("#quickMsg"), "✓ 已" + (all ? "清空全部数据，回到全新初始状态" : "清空运行历史（配置已保留）"), true);
}

// ---------------- 运行控制 ----------------
async function loadRun(forceJobs = false) {
  const st = await api("/api/run/status");
  const c = st.counts || {};
  const done = c.done || 0, total = st.total || 0, err = c.error || 0;
  const pct = total ? Math.round(100 * done / total) : 0;
  $("#runKpis").innerHTML = kpis([
    ["任务总数", total, "oligo×靶标"],
    ["进行中", (c.queued || 0) + (c.submitted || 0) + (c.polling || 0), "排队+轮询"],
    ["已完成", done, pct + "%"],
    ["失败", err, "需处理"],
  ]);
  const act = st.active, pau = st.paused;
  $("#runStateTxt").textContent = act ? (pau ? "⏸ 已暂停" : "运行中…") : "空闲";
  $("#runBar").style.width = pct + "%";
  $("#btnPause").textContent = pau ? "▶ 继续" : "⏸ 暂停";
  $("#btnPause").disabled = !act;
  $("#btnStop").disabled = !act;
  // btnRun 已移到配置页底部；运行监控页不再放置启动按钮
  $("#btnResume2").disabled = act && !pau;
  const errEl = $("#lastErr");
  if (st.last_error) { errEl.style.display = ""; errEl.textContent = "编排异常：" + st.last_error; } else errEl.style.display = "none";
  if (st.channel === "ncbi") {
    $("#ncbiLimitHint").textContent = "NCBI 真实通道限速：提交间隔≥10s、RID 轮询≥30s；" + total + " 个任务估算耗时可能达小时级，可随时暂停/续跑。断点续跑按 run 快照参数执行。";
    $("#ncbiLimitHint").className = "note warn";
  } else $("#ncbiLimitHint").className = "note";
  if (forceJobs || act) renderJobs();
}
// 任务明细折叠状态：跨轮询/重绘保持（键 g:<组名> / r:<组名>|<角色>）
const JOB_COLLAPSED = new Set();
let JOB_GROUPS = [];                 // 最近一次渲染的组名列表（供"全部收起"用）
const ROLE_CN = { F: "正向引物", R: "反向引物", P: "探针" };
const JOB_ROW_LIMIT = 600;           // 叶子行上限：真实通道上千任务时不撑爆 DOM

function jobStats(list) {
  const s = { total: list.length, done: 0, error: 0, rid: 0, hits: 0, running: 0 };
  list.forEach(j => {
    if (j.status === "done") s.done++;
    else if (j.status === "error") s.error++;
    else s.running++;
    if (j.rid) s.rid++;
    s.hits += (j.n_hits || 0);
  });
  return s;
}
function jobStatLine(s) {
  return `任务 ${s.total} · 完成 <b>${s.done}/${s.total}</b>` +
    (s.running ? ` · 进行中 ${s.running}` : "") +
    (s.error ? ` · <span class="jt-err">✗ 失败 ${s.error}</span>` : "") +
    ` · RID ${s.rid} · 命中 ${s.hits}`;
}

// 任务明细：按提交层级（组 → 角色 → 靶标）渲染为可折叠树
async function renderJobs() {
  const d = await api("/api/jobs");
  const tb = $("#tblJobs tbody");
  const jobs = d.jobs || [];
  if (!jobs.length) {
    tb.innerHTML = `<tr><td colspan="7" style="text-align:center;color:var(--sub)">暂无任务 —— 先在「序列与靶标配置」保存配置，再启动评估</td></tr>`;
    const f0 = $("#jobsFoot"); if (f0) f0.textContent = "";
    JOB_GROUPS = [];
    return;
  }
  // 与 engine/worker.build_jobs 的三层循环同序：oligo(组×角色) → 靶标层 → 靶标
  const tree = [], gIdx = new Map();
  jobs.forEach(j => {
    let g = gIdx.get(j.group);
    if (!g) { g = { name: j.group, roles: [], rIdx: new Map(), all: [] }; gIdx.set(j.group, g); tree.push(g); }
    let r = g.rIdx.get(j.role);
    if (!r) { r = { name: j.role, jobs: [] }; g.rIdx.set(j.role, r); g.roles.push(r); }
    r.jobs.push(j); g.all.push(j);
  });
  JOB_GROUPS = tree.map(g => g.name);

  const probeOf = {};
  ((S.config && S.config.oligos) || []).forEach(o => {
    if (!(o.group in probeOf)) probeOf[o.group] = o.channel_probe !== false;
  });

  const out = [];
  let nRow = 0;
  for (const g of tree) {
    const gKey = "g:" + g.name, gOff = JOB_COLLAPSED.has(gKey);
    const pv = probeOf[g.name];
    out.push(`<tr class="row-group" data-k="${esc(gKey)}" title="点击${gOff ? "展开" : "折叠"}该组">
      <td colspan="7"><span class="jt-cav">${gOff ? "▸" : "▾"}</span>
        组 <b>${esc(g.name)}</b>
        <span class="tag">${pv === false ? "染料/熔解" : "水解探针法"}</span>
        <span class="jt-sub">${jobStatLine(jobStats(g.all))}</span></td></tr>`);
    for (const r of g.roles) {
      const rKey = `r:${g.name}|${r.name}`, rOff = gOff || JOB_COLLAPSED.has(rKey);
      if (!gOff) {
        out.push(`<tr class="row-role" data-k="${esc(rKey)}" title="点击${rOff ? "展开" : "折叠"}该角色">
          <td colspan="7"><span class="jt-cav">${rOff ? "▸" : "▾"}</span>
            <b>${esc(r.name)}</b> ${esc(ROLE_CN[r.name] || "")}
            <span class="jt-sub">${jobStatLine(jobStats(r.jobs))}</span></td></tr>`);
      }
      for (const j of r.jobs) {
        if (rOff || nRow >= JOB_ROW_LIMIT) continue;
        nRow++;
        out.push(`<tr class="row-leaf">
          <td class="lvl-leaf">${esc(j.target_label || j.target_id || "")}</td>
          <td>${jobBadge(j)}</td>
          <td class="mono">${esc(j.rid || "-")}</td>
          <td>${esc((j.submitted_at || j.created_at || "").replace("T", " ").slice(5, 19))}</td>
          <td>${j.n_hits}</td>
          <td>${esc(j.db || "")}</td>
          <td style="color:var(--chain);font-size:11px">${esc(j.error || "")}</td>
        </tr>`);
      }
    }
  }
  tb.innerHTML = out.join("");

  const nCollapsed = [...JOB_COLLAPSED].filter(k => k.startsWith("g:")).length;
  const foot = $("#jobsFoot");
  if (foot) {
    const nRole = tree.reduce((a, g) => a + g.roles.length, 0);
    foot.innerHTML = `共 <b>${tree.length}</b> 个检测组 · <b>${nRole}</b> 个角色分支 · <b>${jobs.length}</b> 个任务 · ` +
      `当前列出 <b>${nRow}</b> 行` +
      (nCollapsed ? `（${nCollapsed} 个组已折叠）` : "") +
      (nRow >= JOB_ROW_LIMIT && nRow < jobs.length
        ? ` —— <span style="color:#8a5a12">行数达上限 ${JOB_ROW_LIMIT}，其余请折叠上层分支或看 CSV 明细</span>` : "");
  }
}
function bindJobTree() {
  const tb = $("#tblJobs tbody");
  if (tb) tb.addEventListener("click", (e) => {
    const tr = e.target.closest("tr[data-k]");
    if (!tr) return;
    const k = tr.dataset.k;
    JOB_COLLAPSED.has(k) ? JOB_COLLAPSED.delete(k) : JOB_COLLAPSED.add(k);
    renderJobs();
  });
  const all = $("#btnJobsAll"); if (all) all.onclick = () => { JOB_COLLAPSED.clear(); renderJobs(); };
  const none = $("#btnJobsNone");
  if (none) none.onclick = () => {
    JOB_GROUPS.forEach(g => JOB_COLLAPSED.add("g:" + g));   // 只收组级，一屏看清有哪些组
    renderJobs();
  };
}
function jobBadge(j) {
  const map = { queued: ["b-pend", "排队"], submitting: ["b-pend", "提交中"], submitted: ["b-pend", "待轮询"],
    polling: ["b-pend", "轮询中"], done: ["b-none", "✓ 完成"], error: ["b-chain", "✗ 失败"] };
  const [c, t] = map[j.status] || ["b-pend", j.status];
  return `<span class="badge ${c}">${t}</span>`;
}
function startRun() {
  // 工具强相关的启动选项放 options（通用外壳只认 options，不认业务字段）
  return api("/api/run/start", { method: "POST", body: { options: { channel: S.channel } } });
}
function bindRunBtns() {
  const go = async () => {
    msg($("#quickMsg"), "先保存当前配置…");
    const payload = { oligos: collectOligos(), layers: collectLayers(), params: collectParams() };
    const r = await api("/api/state", { method: "PUT", body: payload });
    if (!r.ok) { msg($("#quickMsg"), "✗ 配置未通过校验：" + ((r.errors || []).join("；") || r.error), false); return; }
    S.config = payload;
    const st = await api("/api/run/start", { method: "POST", body: { options: { channel: S.channel } } });
    msg($("#quickMsg"), st.ok ? `✓ 已启动 ${st.total} 个任务（真实 NCBI）· 任务 ${st.run_id}` : "✗ " + (st.error || "启动失败"), st.ok);
    if (st.ok) { S.runId = st.run_id; S.viewRunId = st.run_id; loadRun(true); }
  };
  $("#btnRun").onclick = go;
  $("#btnResume").onclick = async () => { const r = await api("/api/run/resume", { method: "POST" }); msg($("#quickMsg"), r.ok ? "✓ 已触发续跑" : "✗ " + (r.error || "无任务可续"), r.ok); loadRun(true); };
  $("#btnResume2").onclick = async () => { await api("/api/run/resume", { method: "POST" }); loadRun(true); };
  $("#btnPause").onclick = async () => { await api("/api/run/" + ($("#btnPause").textContent.startsWith("▶") ? "resume" : "pause"), { method: "POST" }); loadRun(true); };
  $("#btnStop").onclick = async () => { if (confirm("停止评估？已完成任务的结果会保留。")) { await api("/api/run/stop", { method: "POST" }); loadRun(true); } };
}

// ---------------- 报告 ----------------
// 矩阵判定码 -> 徽章样式/文案（与后端 verdict 码一致）
const VM = {
  signal_chain: ["b-chain", "F/R/P 齐备"], primer_pair: ["b-pair", "引物对可扩增"],
  none: ["b-none", "无成对扩增"], pending: ["b-pend", "未完成"],
};
const vdBucket = vd => vd === "signal_chain" ? "chain" : vd === "primer_pair" ? "pair"
  : VM[vd] ? vd : "pending";
let REP = null;      // 报告数据缓存：切换朝向时只重绘，不重新请求、不重跑任务、不耗 NCBI 配额
let MTX_T = true;    // 矩阵朝向：true=行靶标/列检测组（转置）；false=行检测组/列靶标

// 单格 HTML。除「任务未完成」外全部可下钻：verdict=none 的格更需要看"为什么没扩增"
// （逐序列的 F/R 命中质量与错配位置）。pending 的格尚无结果，点进去无意义。
// 朝向切换只改行列位置，格子本体与 data-g/l/t 下钻属性完全一致。
function cellHtml(cell, group, counts) {
  const vd = cell.verdict || "none";
  const metaV = VM[vd] || VM.pending;
  counts[vdBucket(vd)]++;
  const drillable = vd !== "pending";
  const tdAttr = drillable
    ? ` class="cell-verdict cell-click" data-g="${esc(group)}" data-l="${esc(cell.layer_id || "")}" data-t="${esc(cell.target_id || "")}" title="点击下钻：逐序列逐位点比对"`
    : ` class="cell-verdict"`;
  return `<td${tdAttr}><span class="badge ${metaV[0]}" title="${esc(cell.note || "")}">${metaV[1]}${cell.candidates ? `<span class="b-num">${cell.candidates}</span>` : ""}</span></td>`;
}

// 渲染风险矩阵（两种朝向共用一套格子渲染），返回档位计数供 KPI 使用
function renderMatrix() {
  const counts = { chain: 0, pair: 0, none: 0, pending: 0 };
  const title = $("#mtxTitle"), btn = $("#btnMtxT");
  if (!REP) {
    $("#matrixWrap").innerHTML = `<div class="note">尚无报告 —— 请先完成至少一个靶标的检索。</div>`;
    if (btn) btn.style.display = "none";
    return counts;
  }
  if (btn) {
    btn.style.display = "";
    btn.textContent = MTX_T ? "⇄ 切回 行=检测组" : "⇄ 转置为 行=靶标";
  }
  if (title) title.textContent = MTX_T ? "风险矩阵（行=靶标，列=检测组）" : "风险矩阵（行=检测组，列=靶标）";

  const rows = REP.rows;
  // 列定义取自第一组：同一套靶标顺序，各行按 ci 对齐
  const cellCols = rows[0].cells.map((c, ci) => ({ ci, layer: c.layer, target: c.target }));
  let h = "";

  if (MTX_T) {
    // 转置视图：行 = 靶标（连续同层合并且首列 rowspan），列 = 检测组
    const runs = [];
    cellCols.forEach(c => {
      const last = runs[runs.length - 1];
      if (last && last.name === c.layer) last.count++;
      else runs.push({ name: c.layer, count: 1 });
    });
    h += `<table class="mtx-t"><thead><tr><th>靶标层</th><th>靶标</th>`;
    rows.forEach(r => h += `<th class="colaxis">${esc(r.group)}<br><span class="tag">${r.channel_probe ? "探针法" : "染料"}</span></th>`);
    h += "</tr></thead><tbody>";
    let ri = 0, left = runs.length ? runs[0].count : 0;
    cellCols.forEach(c => {
      h += "<tr>";
      if (runs.length && left === runs[ri].count)
        h += `<td class="axis" rowspan="${runs[ri].count}">${esc(runs[ri].name)}</td>`;
      h += `<td class="tgt">${esc(c.target)}</td>`;
      rows.forEach(r => { h += cellHtml(r.cells[c.ci] || {}, r.group, counts); });
      h += "</tr>";
      if (--left === 0 && ri < runs.length - 1) { ri++; left = runs[ri].count; }
    });
    h += "</tbody></table>";
  } else {
    // 原视图：行 = 检测组，列 = 靶标（层分组表头，连续 layer 合并 colspan）
    const layerSeq = [];
    cellCols.forEach(c => { if (!layerSeq.length || layerSeq[layerSeq.length - 1].name !== c.layer) layerSeq.push({ name: c.layer, count: 0 }); layerSeq[layerSeq.length - 1].count++; });
    h += "<table><thead><tr><th rowspan='2'>检测组</th>";
    layerSeq.forEach(ls => { h += `<th colspan='${ls.count}'>${esc(ls.name)}</th>`; });
    h += "</tr><tr>";
    cellCols.forEach(c => h += `<th>${esc(c.target)}</th>`);
    h += "</tr></thead><tbody>";
    rows.forEach(row => {
      h += `<tr><td><b>${esc(row.group)}</b> <span class="tag">${row.channel_probe ? "探针法" : "染料"}</span></td>`;
      row.cells.forEach(cell => { h += cellHtml(cell, row.group, counts); });
      h += "</tr>";
    });
    h += "</tbody></table>";
  }
  $("#matrixWrap").innerHTML = h;
  return counts;
}

// 朝向切换：仅重绘矩阵（档位计数与朝向无关，KPI 无需变动）
function toggleMatrix() { MTX_T = !MTX_T; renderMatrix(); }

async function loadReport(runId) {
  const rid = runId || S.viewRunId || "";
  // 管理员审计场景：外壳用 showRun(id, {uid}) 指定了「看谁的任务」，只读透传给接口
  const q = new URLSearchParams();
  if (rid) q.set("run_id", rid);
  if (S.overUid) q.set("uid", S.overUid);
  const qs = q.toString();
  const r = await api("/api/report" + (qs ? "?" + qs : ""));
  REP = (r && r.ok && r.rows && r.rows.length) ? r : null;
  const counts = renderMatrix();
  if (!REP) return;
  const meta = r.meta;
  if (meta.run_id) S.viewRunId = meta.run_id;

  // ---- 命中物种汇总（甲+ 同属命中拆格）----
  const sp = r.species || [];
  const spCard = $("#cardSpecies");
  if (spCard) spCard.style.display = sp.length ? "" : "none";
  if (sp.length) {
    $("#speciesWrap").innerHTML = `<table><thead><tr>
      <th>检测组</th><th>靶标层</th><th>命中物种（学名键）</th><th>档位</th>
      <th>涉及引物</th><th>序列数</th><th>est 跨距</th></tr></thead><tbody>` +
      sp.map(x => `<tr>
        <td><b>${esc(x.group)}</b> <span class="tag">${x.channel_probe ? "探针法" : "染料"}</span></td>
        <td>${esc(x.layer)}<br><span style="font-size:11px;color:var(--sub)">${esc(x.target)}</span></td>
        <td title="物种键：${esc(x.key)}">${esc(spName(x.key))}
          <div class="mutip" style="font-size:11px;color:var(--sub)" title="${esc((x.accessions || []).join(" · "))}">${esc(trunc(x.display, 52))}</div></td>
        <td><span class="badge ${x.verdict === "signal_chain" ? "b-chain" : "b-pair"}">${x.verdict === "signal_chain" ? "F/R/P 齐备" : "引物对可扩增"}</span>${x.probe_ok ? "" : `<span class="b-num" style="margin-left:4px">P 未齐</span>`}</td>
        <td>${(x.roles || []).map(r => `<span class="tag">${esc(r)}</span>`).join("")}</td>
        <td><span class="b-num">${(x.accessions || []).length}</span></td>
        <td class="mono">${x.est_min}–${x.est_max}</td>
      </tr>`).join("") + "</tbody></table>";
  }

  const d = r.detail || [];
  $("#detailWrap").innerHTML = d.length ? `<table><thead><tr>
    <th>组</th><th>层</th><th>靶标</th><th>判定</th><th>accession</th><th>hit 描述(去冗余代表)</th>
    <th>跨距(近似)</th><th>探针</th><th>F 命中质量</th><th>R 命中质量</th><th>P 命中质量</th></tr></thead><tbody>` +
    d.map(x => `<tr>
      <td>${esc(x.group)}</td><td>${esc(x.layer)}</td><td>${esc(x.target)}</td>
      <td><span class="badge ${x.verdict === "signal_chain" ? "b-chain" : "b-pair"}">${x.verdict === "signal_chain" ? "链齐备" : "引物对"}</span></td>
      <td class="mono">${esc(x.accession)}</td><td>${esc(x.hit_def)}</td>
      <td>${x.amp_span_est}</td><td>${x.probe_ok ? "✓" : "—"}</td>
      <td class="mutip">${esc(fmtMm(x.mm_f))}</td><td class="mutip">${esc(fmtMm(x.mm_r))}</td><td class="mutip">${esc(fmtMm(x.mm_p))}</td>
    </tr>`).join("") + "</tbody></table>"
    : `<div class="note">当前无潜在命中明细。矩阵中若出现 signal_chain / primer_pair 档位而明细为空，请检查任务是否全部完成。</div>`;

  $("#repKpis").innerHTML = kpis([
    ["F/R/P 链齐备", counts.chain, "最高优先"],
    ["引物对可扩增", counts.pair, "探针未齐/染料法"],
    ["无成对扩增", counts.none, "该靶标"],
    ["拆格物种命中", sp.length, "同属/同靶标"],
    ["未完成", counts.pending, "续跑补齐"],
  ]);
  const ev = meta.evidence || {};
  const isMock = meta.channel === "mock";
  // 真实通道却没有任何 RID / 原始 XML => 说明并未真正提交到 NCBI，报告不可作为证据
  const noEvidence = !isMock && ((ev.n_rid || 0) === 0 || (ev.n_xml || 0) === 0);
  const evHtml = isMock
    ? `<span class="tag">离线演示 mock · 未请求 NCBI</span> 结果仅用于熟悉流程与报告形态，不得作为交叉反应证据。`
    : (noEvidence
      ? `<span class="badge b-chain">⚠ 真实通道但无提交证据</span> 有 RID 的任务 <b>${ev.n_rid || 0}</b>/${ev.n_jobs || 0}，原始 XML <b>${ev.n_xml || 0}</b> 份 —— 请检查网络/NCBI 是否被封禁，或任务是否失败。`
      : `<span class="badge b-none">✓ 已请求 NCBI</span> 有 RID 的任务 <b>${ev.n_rid}</b>/${ev.n_jobs} · 原始 XML <b>${ev.n_xml}</b> 份 · 检索库 ${esc((ev.dbs || []).join(", ") || "-")}`);
  const P = meta.params || {};
  $("#repMeta").innerHTML = `
    <div style="margin-bottom:6px">${evHtml}</div>
    <b>追溯字段</b>（证据链要求）：生成时间 <b>${esc(meta.generated_at || "-")}</b> · 通道 <b>${isMock ? "mock(演示)" : "NCBI blastn"}</b> · 启动于 <b>${esc(meta.started_at || "-")}</b><br>
    检索参数：db=${esc((meta.params || {}).database)} word_size=${esc((meta.params || {}).word_size)} expect=${esc((meta.params || {}).expect)} hitlist=${esc((meta.params || {}).hitlist_size)}<br>
    判定阈值 <b>引物 F/R</b>：错配≤${esc(P.mm_total_max)} / 3'端错配≤${esc(P.mm_3end_max)} / GAP≤${esc(P.gap_max)} / 末端配对=${esc(P.require_last_base)}<br>
    判定阈值 <b>探针 P</b>：错配≤${esc(P.probe_mm_total_max)} / 3'端错配≤${esc(P.probe_mm_3end_max)} / GAP≤${esc(P.probe_gap_max)} · 扩增子跨距 ${esc(P.amp_min)}–${esc(P.amp_max)}<br>
    <span style="color:#8a5a12">${esc(meta.disclaimer || "")}</span>`;
  $("#dlCsv").href = withToken("/api/report.csv?ts=" + Date.now() +
    (S.viewRunId ? "&run_id=" + encodeURIComponent(S.viewRunId) : ""));
}
// ---------------- 单格下钻报告 ----------------
let DRILL = null;
const TMPL = {};   // 模板序列缓存：acc_start_end -> seq（导出时一并内嵌，减少重复请求）
const VD_LABEL = { signal_chain: "F/R/P 信号链齐备", primer_pair: "引物对可扩增", none: "无成对扩增", pending: "未完成" };
const STRAIN_META = {
  perfect: ["v_ok", "完美匹配"], f_only: ["v_warn", "仅 F 错配"],
  r_only: ["v_warn", "仅 R 错配"], both: ["v_bad", "双向均错配"],
  partial: ["", "仅单侧命中"],
};
const pctOf = (a, b) => (b ? Math.round(100 * a / b) + "%" : "0%");

function goView(v) {
  $$("#nav button").forEach(x => x.classList.toggle("on", x.dataset.v === v));
  // 只在本工具的宿主里切换。外壳也用 .view 这个类名（#view-workspace / #view-tasks …），
  // 不加限定就会把外壳的 #view-workspace 一起关掉 —— 表现是「报告有数据但整页空白」。
  const host = document.getElementById("toolHost") || document;
  $$(".view", host).forEach(x => x.classList.remove("on"));
  const el = $("#view-" + v);
  if (el) el.classList.add("on");
}

async function openDrill(group, layerId, targetId) {
  goView("drill");
  $("#drillWrap").innerHTML = `<div class="card"><div class="note">正在加载下钻数据…（首次会联网注释宿主/谱系，可能数秒）</div></div>`;
  window.scrollTo(0, 0);
  const q = new URLSearchParams({ group, layer_id: layerId || "", target_id: targetId || "", top_n: "300", annotate: "1" });
  if (S.viewRunId) q.set("run_id", S.viewRunId);
  if (S.overUid) q.set("uid", S.overUid);
  const r = await api("/api/drill?" + q.toString());
  if (!r || !r.ok) {
    $("#drillWrap").innerHTML = `<div class="card"><div class="note err">无法生成下钻报告：${esc((r && r.error) || "未知错误")}</div></div>`;
    return;
  }
  DRILL = r;
  $("#drillWrap").innerHTML = renderDrill(r);
  bindFig(r);
}

// 图谱行点击 -> 展开该序列的逐位点 ATGC 比对（错配位红底显示模板碱基）
function bindFig(r) {
  const wrap = $("#figWrap");
  if (!wrap) return;
  wrap.addEventListener("click", (e) => {
    const g = e.target.closest("g[data-i]");
    if (!g) return;
    const idx = +g.dataset.i;
    const row = wrap.querySelector(`g[data-i="${idx}"]`);
    if (row) row.classList.add("on");
    showFigDetail(r, idx);
  });
}

// 展开详情：模板一行（完整正链）+ 引物一行（F/P/R 对位到模板位置）
async function showFigDetail(r, i) {
  const q = (r.qualified || [])[i];
  const box = $("#figDetail");
  if (!q || !box) return;
  const F = q.sides.F, R = q.sides.R;
  if (!F || !R) return;
  const start = F.start, end = R.end;

  box.innerHTML = `<div class="card" style="margin:14px 0 0">
    <h2>${esc(q.accession)} · 模板与引物对位</h2>
    <div class="note" style="margin-top:0">${esc(q.hit_def)}${q.host ? " ｜ 宿主 " + esc(q.host) : ""}</div>
    <div class="note">正在读取模板序列（坐标 ${esc(String(start))}–${esc(String(end))}）…</div>
  </div>`;
  box.scrollIntoView({ block: "nearest", behavior: "smooth" });

  const key = `${q.accession}_${start}_${end}`;
  let tmpl = TMPL[key] || "";
  if (!tmpl) {
    try {
      const resp = await api(`/api/template?accession=${encodeURIComponent(q.accession)}&start=${start}&end=${end}`);
      if (resp && resp.ok && resp.seq) {
        tmpl = resp.seq;
        TMPL[key] = tmpl;
      }
    } catch (e) { tmpl = ""; }
  }

  box.innerHTML = renderAlign(q, tmpl, start, end);
}

const _COMP = { A: "T", T: "A", C: "G", G: "C", N: "N" };
const _comp = c => _COMP[c] || "N";

function renderAlign(q, tmpl, start, end) {
  const n = end - start + 1;
  const hasT = !!(tmpl && tmpl.length === n);
  const tCh = new Array(n).fill(null);
  const pCh = new Array(n).fill(null);

  for (const role of ["F", "P", "R"]) {
    const sd = q.sides[role];
    if (!sd) continue;
    const mmSet = new Set(sd.mmpos || []);
    const qs = sd.q || "", hs = sd.h || "";
    for (let k = 1; k <= qs.length; k++) {
      // 引物第 k 位（5'→3'）对应的模板正链坐标
      const coord = sd.dir_plus ? (sd.start + k - 1) : (sd.end - k + 1);
      const idx = coord - start;
      if (idx < 0 || idx >= n) continue;
      pCh[idx] = { ch: qs[k - 1], role, mm: mmSet.has(k) };
      if (tCh[idx] === null) {
        // 正链碱基：正向命中直接取 h；反向命中取 h 的互补
        tCh[idx] = sd.dir_plus ? (hs[k - 1] || "N") : _comp(hs[k - 1] || "N");
      }
    }
  }

  let tRow = "", pRow = "";
  for (let i2 = 0; i2 < n; i2++) {
    const unknown = tCh[i2] === null;
    const tc = hasT ? tmpl[i2] : (unknown ? "·" : tCh[i2]);
    tRow += `<span class="nt${!hasT && unknown ? " nt-gap" : ""}">${esc(tc)}</span>`;
    const pc = pCh[i2];
    pRow += pc
      ? `<span class="nt ${pc.mm ? "nt-mm " : ""}nt-${pc.role}">${esc(pc.ch)}</span>`
      : `<span class="nt"></span>`;
  }

  const legend = ["F", "P", "R"].map(role => {
    const sd = q.sides[role];
    if (!sd) return "";
    const nm = { F: "正向引物", P: "探针", R: "反向引物" }[role];
    return `<span class="tag">${role} ${nm} ${esc(String(sd.start))}–${esc(String(sd.end))} · ${sd.dir_plus ? "正向" : "反向"} · ${sd.mm} 错配</span>`;
  }).join(" ");

  return `<div class="card" style="margin:14px 0 0">
    <h2>${esc(q.accession)} · 模板与引物对位</h2>
    <div class="note" style="margin-top:0">${esc(q.hit_def)}${q.host ? " ｜ 宿主 " + esc(q.host) : ""}${q.tax_group ? " ｜ " + esc(q.tax_group) : ""}</div>
    <div style="margin:10px 0">${legend}</div>
    <div class="fig-align-wrap">
      <div class="nt-row"><span class="nt-lab">模板</span>${tRow}</div>
      <div class="nt-row"><span class="nt-lab">引物</span>${pRow}</div>
    </div>
    <div class="note">
      ${hasT ? "模板行 = 该序列正链完整序列（NCBI efetch 实取）。" : "⚠️ 未取到完整模板，主要间隔区以 · 占位；引物区碱基仍准确。"}
      引物行按位置对位：<b style="color:#185FA5">蓝 = F / R</b>、<b style="color:#0F6E56">绿 = P</b>，<b>红底 = 错配</b>。
      反向引物与模板正链天然互补配对（字母不同属正常），<b>只有红底才是错配</b>。
      序列较长时可在框内<b>横向滚动</b>查看全部。
    </div>
  </div>`;
}

function alignHtml(side, primerLen) {
  if (!side) return `<span style="color:var(--sub)">无命中</span>`;
  const bs = side.blocks || [];
  if (!bs.length) return `<span style="color:var(--sub)">无逐位点数据</span>`;
  const map = {};
  bs.forEach(b => { map[b.pos] = b; });
  const n = primerLen || bs.length;
  let out = "";
  for (let i = 1; i <= n; i++) {
    const b = map[i];
    if (!b) { out += `<span class="m">·</span>`; continue; }
    out += b.mm
      ? `<span class="m m_bad" title="pos${i} 引物${b.q}→模板${b.h}">${esc(b.h)}</span>`
      : `<span class="m m_ok">${esc(b.q)}</span>`;
  }
  return `<span class="drill-align">${out}</span>`;
}

// 扩增长度单元格。口径与 judge 成对判定一致（est = minus 3'锚点 − plus 3'锚点 + plus 引物全长）；
// 不成对（方向不相向 / 两结合区重叠 / 缺一侧命中）显示 "—"，悬停给出正链区间便于回溯。
function ampCell(a) {
  if (!a || a.est == null) return `<span style="color:var(--sub)">—</span>`;
  const tip = `扩增子正链区间（近似） ${a.lo}–${a.hi} bp；`
    + `est = ${a.minus_role} 3'锚点 − ${a.plus_role} 3'锚点 + ${a.plus_role} 全长(${a.plus_len} nt)`;
  return `<b title="${esc(tip)}">${a.est} bp</b>`;
}

function hapTable(hs, role) {
  if (!hs || !hs.length) return `<div class="note">该侧无"全长覆盖"的命中模式可聚类。</div>`;
  return `<div class="tbl-wrap shallow"><table><thead><tr>
    <th>${role} 比对模式</th><th>错配位点（引物→模板）</th><th>序列数</th><th>包含序列</th>
  </tr></thead><tbody>` + hs.map(x => `<tr>
    <td class="drill-align">${esc(x.pattern)}</td>
    <td class="drill-small">${x.mm_desc && x.mm_desc.length ? esc(x.mm_desc.join(", ")) : "无错配（完全一致）"}</td>
    <td><span class="b-num">${x.n}</span></td>
    <td class="drill-small">${esc((x.strains || []).slice(0, 50).join(", "))}${(x.strains || []).length > 50 ? " …" : ""}</td>
  </tr>`).join("") + `</tbody></table></div>`;
}

// 合格序列的位置图谱：一行一条，以 F 的 5' 端为锚对齐；
// 错配位点用红色竖线标出，行尾给错配摘要（一眼可见哪个位置有问题）。
function figSvg(r) {
  const qs = r.qualified || [];
  const qm = r.qualified_meta || {};
  if (!qs.length) {
    return `<div class="note">没有序列通过筛选。<br>筛选口径：${esc(qm.criteria || "")}</div>`;
  }
  const lenOf = role => ((r.primers[role] || {}).seq || "").length;
  const FL = lenOf("F"), RL = lenOf("R"), PL = lenOf("P");

  let maxSpan = 1;
  qs.forEach(q => {
    const F = q.sides.F, R = q.sides.R, P = q.sides.P;
    if (!F) return;
    const end = Math.max(R ? R.end : 0, P ? P.end : 0);
    maxSpan = Math.max(maxSpan, end - F.start);
  });

  const X0 = 172, X1 = 902, ROW = 26, TOP = 30;
  const scale = (X1 - X0) / maxSpan;
  const H = TOP + qs.length * ROW + 14;
  const W = 1180, AX = 1170;   // 右侧新增「扩增长度」列（右对齐到 AX）；图形区 X0..X1 不动
                               // W 需小于卡片内容宽（约 1238），否则该列被容器横向裁掉；原 1100，只加 80 给新列

  let s = `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" xmlns="http://www.w3.org/2000/svg">`;
  s += `<title>合格序列的引物与探针位置图谱</title>`;
  s += `<text x="1092" y="14" font-size="10.5" text-anchor="end" fill="#8a97a6">错配摘要</text>`;
  s += `<text x="${AX}" y="14" font-size="10.5" text-anchor="end" fill="#8a97a6">扩增长度</text>`;

  qs.forEach((q, i) => {
    const y = TOP + i * ROW;
    const F = q.sides.F || {}, R = q.sides.R || {}, P = q.sides.P || {};
    const base = F.start || 0;
    const bx = v => X0 + (v - base) * scale;

    let row = `<rect x="0" y="${y - 3}" width="${W}" height="${ROW}" fill="transparent"/>`;
    row += `<text x="8" y="${y + 16}" font-size="11" font-family="Consolas,monospace" fill="#5b6b7b">${esc(q.accession)}</text>`;
    row += `<line x1="${X0}" y1="${y + 13}" x2="${X1 + 26}" y2="${y + 13}" stroke="#dbe3ec" stroke-width="0.5"/>`;

    if (F.start != null) row += `<rect x="${bx(F.start).toFixed(1)}" y="${y + 8}" width="${(FL * scale).toFixed(1)}" height="10" rx="2" fill="#dbeafe" stroke="#2e75b6" stroke-width="0.5"/>`;
    if (P.start != null) row += `<rect x="${bx(P.start).toFixed(1)}" y="${y + 8}" width="${(PL * scale).toFixed(1)}" height="10" rx="2" fill="#d1fae5" stroke="#0f6e56" stroke-width="0.5"/>`;
    if (R.start != null) row += `<rect x="${bx(R.start).toFixed(1)}" y="${y + 8}" width="${(RL * scale).toFixed(1)}" height="10" rx="2" fill="#dbeafe" stroke="#2e75b6" stroke-width="0.5"/>`;

    if (F.end != null) {
      const x = bx(F.start) + FL * scale;
      row += `<path d="M${(x - 6).toFixed(1)} ${y + 9}L${(x - 1).toFixed(1)} ${y + 13}L${(x - 6).toFixed(1)} ${y + 17}Z" fill="#2e75b6"/>`;
    }
    if (R.start != null) {
      const x = bx(R.start);
      row += `<path d="M${(x + 6).toFixed(1)} ${y + 9}L${(x + 1).toFixed(1)} ${y + 13}L${(x + 6).toFixed(1)} ${y + 17}Z" fill="#2e75b6"/>`;
    }

    const misTxt = [];
    [["F", F], ["P", P], ["R", R]].forEach(([role, sd]) => {
      const qs2 = sd.q || "", hs2 = sd.h || "";
      (sd.mmpos || []).forEach(pos => {
        const mx = bx(sd.start) + (pos - 0.5) * scale;
        row += `<line x1="${mx.toFixed(1)}" y1="${y + 5}" x2="${mx.toFixed(1)}" y2="${y + 21}" stroke="#d9534f" stroke-width="1.6"/>`;
        misTxt.push(role + pos + (qs2[pos - 1] || "?") + ">" + (hs2[pos - 1] || "?"));
      });
    });
    row += misTxt.length
      ? `<text x="1092" y="${y + 16}" font-size="11" text-anchor="end" fill="#d9534f">${esc(misTxt.join(" "))}</text>`
      : `<text x="1092" y="${y + 16}" font-size="11" text-anchor="end" fill="#3c9a5f">0 错配</text>`;

    // 扩增长度（与判定同口径的近似跨距；不成对显示 —）
    const amp = q.amp || {};
    row += amp.est != null
      ? `<text x="${AX}" y="${y + 16}" font-size="11.5" text-anchor="end" font-weight="600" fill="#1b4965">${amp.est} bp</text>`
      : `<text x="${AX}" y="${y + 16}" font-size="11.5" text-anchor="end" fill="#aab6c2">—</text>`;

    s += `<g class="figrow" data-i="${i}">${row}</g>`;
  });
  s += `</svg>`;
  return s;
}

function renderDrill(r) {
  const m = r.meta, pr = r.primers, k = r.kpis;
  const hasP = !!(pr.P && pr.P.seq);
  const fLen = (pr.F.seq || "").length, rLen = (pr.R.seq || "").length, pLen = (pr.P.seq || "").length;
  let h = "";

  h += `<div class="drill-hero">
    <h2>${esc(m.group)} × ${esc(m.target)} · 单格下钻报告</h2>
    <p>检测组 <b>${esc(m.group)}</b> ｜ 靶标层 ${esc(m.layer)} ｜ 通道 <b>${m.channel_probe ? "水解探针法" : "染料/熔解"}</b> ｜ 矩阵判定 <b>${esc(VD_LABEL[m.verdict] || m.verdict)}</b></p>
    <p>比对序列数 <b>${k.n_strains}</b>（本页展示 ${m.n_shown}${m.truncated ? "，按错配数截断" : ""}） ｜ 生成于 ${esc(m.generated_at)}</p>
    <div class="drill-primer">
      <div>正向 F 5'-<code>${esc(pr.F.seq)}</code>-3'（${fLen} nt）</div>
      <div>反向 R 5'-<code>${esc(pr.R.seq)}</code>-3'（${rLen} nt）</div>
      ${hasP ? `<div>探针 P 5'-<code>${esc(pr.P.seq)}</code>-3'（${pLen} nt）</div>` : ""}
    </div>
  </div>`;

  h += `<div class="kpis">
    <div class="kpi alt"><div class="v">${k.n_strains}</div><div class="k">比对总序列数</div></div>
    <div class="kpi alt"><div class="v" style="color:var(--none)">${k.n_perfect}</div><div class="k">双向零错配（${pctOf(k.n_perfect, k.n_strains)}）</div></div>
    <div class="kpi alt"><div class="v" style="color:var(--pair)">${k.n_f_mm}</div><div class="k">正向 F 存在错配</div></div>
    <div class="kpi alt"><div class="v" style="color:var(--pair)">${k.n_r_mm}</div><div class="k">反向 R 存在错配</div></div>
    <div class="kpi alt"><div class="v" style="color:var(--chain)">${k.n_pair}</div><div class="k">可构成扩增子</div></div>
    ${m.channel_probe ? `<div class="kpi alt"><div class="v" style="color:var(--chain)">${k.n_chain}</div><div class="k">F/R/P 链齐备</div></div>` : ""}
  </div>`;

  h += `<div class="card"><h2>一、按谱系/宿主分组覆盖度</h2>
  <div class="tbl-wrap shallow"><table><thead><tr>
    <th>分组（谱系属 · 宿主）</th><th>序列数</th><th>完美匹配</th><th>仅 F 错配</th><th>仅 R 错配</th><th>双向错配</th><th>单侧命中</th><th>最大错配</th><th>完美覆盖率</th>
  </tr></thead><tbody>` +
    r.groups.map(g => `<tr>
      <td><b>${esc(g.key)}</b></td>
      <td>${g.n}</td>
      <td class="v_ok">${g.perfect}</td>
      <td class="${g.f_only ? "v_warn" : ""}">${g.f_only}</td>
      <td class="${g.r_only ? "v_warn" : ""}">${g.r_only}</td>
      <td class="${g.both ? "v_bad" : ""}">${g.both}</td>
      <td class="${g.partial ? "v_warn" : ""}">${g.partial}</td>
      <td>${g.max_mm}</td>
      <td>${Math.round(g.perfect_rate * 100)}%</td>
    </tr>`).join("") + `</tbody></table></div>
  <div class="note">分组键 = NCBI taxonomy 谱系中的<b>属</b>（退化到科/种）+ nuccore esummary 的 <b>host</b> 字段；注释来源：${esc((m.taxonomy_sources || []).join(" / ") || "-")}。宿主为数据库入库标注，非实验宿主定论。</div></div>`;

  const qm = r.qualified_meta || {};
  const rej = Object.entries(qm.rejects || {}).map(([k, v]) => `${esc(k)} ${v}`).join(" · ");
  const as = qm.amp_stats;
  const ampHead = as
    ? ` <span style="font-weight:500;font-size:13px;color:var(--navy2)">· 扩增长度 ${as.min}–${as.max} bp，中位 ${as.median}（n=${as.n}）</span>`
    : "";
  h += `<div class="card">
    <h2>二、合格序列位置图谱（${qm.n_qualified ?? 0} / ${qm.n_total ?? 0} 条通过筛选）${ampHead}</h2>
    <div style="display:flex;gap:16px;align-items:center;flex-wrap:wrap;font-size:12px;color:var(--sub);margin-bottom:8px">
      <span><span style="display:inline-block;width:22px;height:10px;background:#dbeafe;border:0.5px solid #2e75b6;border-radius:2px;vertical-align:middle"></span> F 正向</span>
      <span><span style="display:inline-block;width:22px;height:10px;background:#d1fae5;border:0.5px solid #0f6e56;border-radius:2px;vertical-align:middle"></span> P 探针</span>
      <span><span style="display:inline-block;width:22px;height:10px;background:#dbeafe;border:0.5px solid #2e75b6;border-radius:2px;vertical-align:middle"></span> R 反向</span>
      <span><span style="display:inline-block;width:3px;height:14px;background:#d9534f;vertical-align:middle"></span> 错配位</span>
      <span style="color:var(--navy2)">按 F 的 5' 端横向对齐；块上的小三角表示链方向</span>
    </div>
    <div class="note" style="margin-top:0">筛选口径：${esc(qm.criteria || "")}</div>
    ${rej ? `<div class="note">未通过（${esc(String((qm.n_total || 0) - (qm.n_qualified || 0)))} 条）：${rej}</div>` : ""}
    <div class="tbl-wrap" style="max-height:600px;overflow:auto;margin-top:10px" id="figWrap">${figSvg(r)}</div>
    <div id="figDetail"></div>
  </div>`;

  h += `<div class="card"><h2>三、逐序列明细（按错配数降序，最多 ${m.n_shown} 条）</h2>
  <div class="drill-scroll"><table><thead><tr>
    <th>登录号</th><th>谱系 · 宿主</th>
    <th>F 起点</th><th>正向比对</th><th>F 错配</th>
    <th>R 起点</th><th>反向比对</th><th>R 错配</th>
    <th>扩增长度</th>
    ${hasP ? "<th>P 比对</th><th>P 错配</th>" : ""}
    <th>合计</th><th>判定</th>
  </tr></thead><tbody>` +
    r.strains.map(s => {
      const sm = STRAIN_META[s.verdict] || ["", s.verdict];
      const mmf = s.mm_f < 0 ? "—" : s.mm_f, mmr = s.mm_r < 0 ? "—" : s.mm_r;
      const total = (s.mm_f < 0 ? 0 : s.mm_f) + (s.mm_r < 0 ? 0 : s.mm_r);
      const flag = s.is_chain ? ' <span class="tag">链</span>' : s.is_pair ? ' <span class="tag">对</span>' : "";
      return `<tr>
        <td class="mono">${esc(s.accession)}</td>
        <td class="drill-small">${esc(s.tax_group)}${s.host ? " · " + esc(s.host) : ""}${flag}</td>
        <td>${s.f ? s.f.start : "—"}</td>
        <td>${alignHtml(s.f, fLen)}</td>
        <td>${mmf}</td>
        <td>${s.r ? s.r.start : "—"}</td>
        <td>${alignHtml(s.r, rLen)}</td>
        <td>${mmr}</td>
        <td>${ampCell(s.amp)}</td>
        ${hasP ? `<td>${alignHtml(s.p, pLen)}</td><td>${s.p ? s.p.mm : "—"}</td>` : ""}
        <td><b>${total}</b></td>
        <td class="${sm[0]}">${sm[1]}</td>
      </tr>`;
    }).join("") + `</tbody></table></div>
  <p class="drill-small">比对字符串：每位对应引物 5'→3' 一位；灰字 = 与模板一致（显示引物碱基），
  <span class="legend-chip">彩字</span> = 模板实际碱基（错配，悬停看 pos/替换）。HSP 未覆盖引物全长时起止位为近似推断。<br>
  <b>扩增长度</b>：est = <b>R 3' 锚点 − F 3' 锚点 + F 引物全长</b>（与成对判定同口径的近似值，悬停看正链区间）。
  此处如实展示实际跨距、<b>不按 amp_min~amp_max 设计范围过滤</b>——"能否构成扩增子"以「判定」列为准；不成对（方向不相向／结合区重叠／缺一侧）显示 —。</p></div>`;

  h += `<div class="card"><h2>四、正向引物（F）错配单倍型聚类</h2>${hapTable(r.f_haplotypes, "F")}</div>`;
  h += `<div class="card"><h2>五、探针（P）命中汇总</h2>${hapTable(r.p_haplotypes || [], "P")}</div>`;
  h += `<div class="card"><h2>六、反向引物（R）错配单倍型聚类</h2>${hapTable(r.r_haplotypes, "R")}</div>`;

  h += `<div class="card"><h2>七、结论与建议（规则生成）</h2>
  <ul class="drill-concl">${(r.conclusion || []).map(c => `<li>${c}</li>`).join("")}</ul>
  <div class="note">以上按统计事实自动生成，仅供筛选；不构成"合格/不合格"结论。分组依据为 NCBI taxonomy 注释，阴性为弱证据（库中未收录近缘株会漏检）。</div></div>`;
  return h;
}

// 生成"自包含 + 可交互"的独立 HTML：内嵌样式、数据与渲染函数，
// 离线打开也能渲染，且点击图谱行仍可展开逐位比对。
function buildDrillHtml(css) {
  const m = DRILL.meta;
  const consts =
    "const VD_LABEL = " + JSON.stringify(VD_LABEL) + ";\n" +
    "const STRAIN_META = " + JSON.stringify(STRAIN_META) + ";\n" +
    "const _COMP = " + JSON.stringify(_COMP) + ";\n" +
    "const TMPL = " + JSON.stringify(TMPL) + ";\n";

  const declFns = [esc, trunc, figSvg, alignHtml, ampCell, hapTable, renderDrill,
                   bindFig, showFigDetail, renderAlign];
  const arrowFns = [["pctOf", pctOf], ["_comp", _comp]];
  const fns = declFns.map(f => f.toString()).join("\n\n") + "\n\n" +
              arrowFns.map(([n, f]) => "const " + n + " = " + f.toString() + ";").join("\n");

  return `<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>${esc(m.group)} × ${esc(m.target)} 交叉扩增下钻报告</title>
<style>${css}
body{background:#f2f5f9;} .wrap{max-width:1320px;margin:0 auto;padding:24px 22px 60px;}
</style></head><body><div class="wrap">
<div id="drillWrap"></div>
<div class="foot">由 CrossRx 生成 · ${esc(m.generated_at)} · 判定阈值为 B 级工程值，请以湿实验复核为准。<br>
本文件自包含、可离线打开（点击图谱行可展开逐位碱基比对）。模板行需联网取 NCBI 序列，离线时以 · 占位。</div>
</div>
<script>
const $ = (s, el) => (el || document).querySelector(s);
const $$ = (s, el) => [...(el || document).querySelectorAll(s)];
const api = async () => ({ ok: false });
${consts}
const DRILL = ${JSON.stringify(DRILL)};
${fns}
document.getElementById("drillWrap").innerHTML = renderDrill(DRILL);
bindFig(DRILL);
<\/script></body></html>`;
}

// 3 并发预取模板序列（NCBI 无 key 约 3 qps，正好不越限）
async function prefetchTemplates(list, onProgress) {
  const queue = [...list];
  let done = 0;
  const worker = async () => {
    while (queue.length) {
      const q = queue.shift();
      const F = q.sides.F, R = q.sides.R;
      if (F && R) {
        const key = `${q.accession}_${F.start}_${R.end}`;
        if (!TMPL[key]) {
          try {
            const resp = await api(`/api/template?accession=${encodeURIComponent(q.accession)}&start=${F.start}&end=${R.end}`);
            if (resp && resp.ok && resp.seq) TMPL[key] = resp.seq;
          } catch (e) { /* 单条失败不影响整体 */ }
        }
      }
      done++;
      if (onProgress) onProgress(done);
    }
  };
  await Promise.all([worker(), worker(), worker()]);
}

async function exportDrill() {
  if (!DRILL) { alert("请先打开一个下钻报告"); return; }
  const qs = DRILL.qualified || [];
  const missing = qs.filter(q => {
    const F = q.sides.F, R = q.sides.R;
    return F && R && !TMPL[`${q.accession}_${F.start}_${R.end}`];
  });

  if (missing.length) {
    const prefetch = confirm(
      `有 ${missing.length} 条序列的模板序列尚未缓存。\n\n` +
      `【确定】先联网预取（约 ${Math.ceil(missing.length / 3)} 秒）—— 导出文件可完整离线查看；\n` +
      `【取消】直接导出 —— 模板行的引物之间间隔区显示为 ·，引物区碱基仍完整。`);
    if (prefetch) {
      const btn = $("#btnDrillExport");
      const old = btn.textContent;
      btn.disabled = true;
      await prefetchTemplates(missing, (n) => { btn.textContent = `⬇ 预取模板 ${n}/${missing.length}…`; });
      btn.disabled = false;
      btn.textContent = old;
    }
  }

  let css = "";
  try { const resp = await fetch("/style.css"); css = await resp.text(); } catch (e) { css = ""; }
  const m = DRILL.meta;
  const blob = new Blob([buildDrillHtml(css)], { type: "text/html;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = ("crossrx_drill_" + m.group + "_" + (m.target_id || "target") + ".html").replace(/[^\w.\-]+/g, "_");
  document.body.appendChild(a); a.click(); a.remove();
  URL.revokeObjectURL(a.href);
}

function fmtMm(m) {
  if (!m) return "-";
  return `tot=${m.mm_total}  3'端=${m.mm_3end}  末端配对=${m.last_base_ok}\n方向=${m.dir_plus ? "+" : "-"}  anchor=${m.anchor3}  identity=${m.identity}`;
}
function spName(key) {
  const s = String(key == null ? "" : key);
  return s ? s.charAt(0).toUpperCase() + s.slice(1) : "(无法按学名归类)";
}
function trunc(s, n) {
  s = String(s == null ? "" : s);
  return s.length > n ? s.slice(0, n) + "…" : s;
}

// ---------------- 状态刷新 ----------------
async function refreshState() {
  const st = await api("/api/state");
  S.config = st.config; S.run = st.run;
  renderAll();
}
window.refreshState = refreshState;
function renderAll() {
  renderOligos(); renderLayers(); renderParams();
}
function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// ================================================================ 工具装载契约
// 外壳切入本工具时调用 mount(host, shell)；切走或换工具时调用 unmount()。
// 页面片段（workspace.html）注入后才会调用 mount，因此这里可以安全地绑 DOM。

let _pollTimer = null;
let _mounted = false;

// ---------------------------------------------------------------- 角色权限
// 外壳按当前角色把动作权限注入进来；服务端同样会拦（403），这里只是
// 把"点了才报错"变成"一眼看出不能点"。
let _hasPerm = () => true;
function can(perm) { return !!_hasPerm(perm); }

function bindPerms(shell) {
  if (shell && typeof shell.hasPerm === "function") _hasPerm = shell.hasPerm;
  else if (shell && typeof shell.perms === "function") {
    const ps = shell.perms() || [];
    _hasPerm = (p) => ps.includes(p);
  }
}

function applyPerms() {
  // 写配置 = 准备一次运行，所以跟「启动任务」同一档权限
  const RUN_BTNS = "#btnRun,#btnResume,#btnAddRow,#btnAddGroup,#btnDelRow," +
    "#btnSaveOligos,#btnClearOligos,#btnSaveLayers,#btnClearLayers," +
    "#btnSaveParams,#btnResetParams,#btnAddLayer";
  const gate = (sel, ok, why) => {
    $$(sel).forEach(el => {
      if (ok) return;
      el.classList.add("perm-off");
      if (el.tagName === "BUTTON") el.disabled = true;
      el.title = why;
      if (el.tagName === "A") el.removeAttribute("href");
    });
  };
  gate(RUN_BTNS, can("task.run"), "当前角色没有「启动任务」权限，如需使用请联系管理员");
  gate("#btnResume2,#btnPause,#btnStop,#btnRetryFailed", can("task.control"),
    "当前角色没有「控制任务」权限");
  gate("#btnClearRun,#btnClearAll", can("data.clear"), "当前角色没有「清空数据」权限");
  gate("#dlCsv,#btnDrillExport", can("task.export"), "当前角色没有「导出结果」权限");

  // 只读角色进配置页时给一句明确说明，免得对着一排灰按钮猜
  const box = $("#permNotice");
  if (box) {
    const lack = [];
    if (!can("task.run")) lack.push("跑任务 / 改配置");
    if (!can("task.control")) lack.push("暂停 / 停止 / 续跑");
    if (!can("task.export")) lack.push("导出");
    if (!can("data.clear")) lack.push("清空数据");
    if (lack.length) {
      box.style.display = "";
      box.innerHTML = `<b>当前角色为受限模式</b>：<b>${lack.join(" / ")}</b> 已禁用。` +
        `你可以查看配置与历史报告；如需放开，请联系管理员在「设置 → 角色与权限」里调整。`;
    } else box.style.display = "none";
  }
}

async function mount(host, shell) {
  bindShell(shell);
  bindPerms(shell);
  if (_mounted) { applyPerms(); return; }   // 幂等：重复切入只刷新权限态

  // 防御：页面片段没注入就别往下绑事件 —— 否则报的是
  // "Cannot set properties of null (setting 'onclick')"，用户只看到一句含糊的
  // 「工具装载失败」，根本不知道是片段没加载。这里主动抛清晰的错误。
  if (!host || !host.querySelector("#view-config")) {
    throw new Error("工具页面片段未注入，请退出工具后重新进入");
  }

  S.user = (shell && shell.user) || null;
  _mounted = true;                      // 先占位：防止 await 期间的重入重复绑事件
  try {
    bindNav(); bindChannel(); bindOligoBtns(); bindConfigActions(); bindRunBtns(); bindJobTree();
    const st = await api("/api/state");
    S.run = st.run;
    S.runId = st.run_id || "";
    S.viewRunId = st.view_run_id || st.run_id || "";
    // 自动恢复已保存配置；若后端无配置则保留默认值（首次使用不空表）。
    const saved = (st && st.config) || {};
    S.config = {
      oligos: Array.isArray(saved.oligos) ? saved.oligos : [],
      layers: Array.isArray(saved.layers) ? saved.layers : [],
      params: { ...DEFAULT_PARAMS, ...(saved.params || {}) },
    };
    S.channel = st.channel || "ncbi";
    applyChannel();
    renderAll();
    applyPerms();

    // 运行状态轮询：仅在「运行监控」页可见时刷新任务明细
    if (_pollTimer) clearInterval(_pollTimer);
    _pollTimer = setInterval(async () => {
      const view = $("#view-run");
      if (!view || !view.classList.contains("on")) return;
      const s = await api("/api/run/status").catch(() => null);
      if (!s) return;
      S.run = s;
      loadRun(true);
    }, 2000);
  } catch (e) {
    // 装载失败必须回到「未挂载」状态，否则下次重进会被 `if (_mounted) return` 直接跳过，
    // 表现就是「工具装载失败」之后永远打不开。
    if (_pollTimer) { clearInterval(_pollTimer); _pollTimer = null; }
    _mounted = false;
    throw e;
  }
}

function unmount() {
  if (_pollTimer) { clearInterval(_pollTimer); _pollTimer = null; }
  _mounted = false;                     // 允许再次切入时重新绑定（DOM 已重建）
}

window.InnoTool = {
  id: "crossrx",
  mount,
  unmount,
  // 外壳把它当前「查看的任务」告诉工具，工具据此拉报告。
  // opts.uid：管理员审计他人任务时指定查看对象（只读）。
  async showRun(runId, opts) {
    S.viewRunId = runId || "";
    S.overUid = (opts && opts.uid) || "";
    goView("report");
    await loadReport(runId);
  },
  // 外壳点工具卡片上的「运行监控」时用
  goView,
};

})();
