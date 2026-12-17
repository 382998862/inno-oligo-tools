/* 序列比对 · 物种/基因识别（任务版）· 工具前端
 * 契约： window.InnoTool = { id, mount(host, shell), unmount(), showRun(runId, opts), goView(v) }
 * 职责：配置页（序列 + 参数）→ 提交服务端任务 → 轮询进度 → 渲染报告。
 * 真正的比对与注释都在服务端 adapter.py 里跑，这里只负责交互与展示。
 */
(function () {
  "use strict";

  const TID = "seq_taxid";
  const SAMPLE = ">示例-人类TP53片段\nATGGAGGAGCCGCAGTCAGATCCTAGCGTCGAGCCCCCTCTGAGTCAGGAAACATTTTCAGACCTATGGAAACTACTTCCTGAAAACAACGTTCTGTCCCCCTTGCCGTCCCAAGCAATGGATGATTTGATGCTGTCCCCGGGGAAGACACGGTGCGGTGAGGCTCTGCTCACATAGGACACGCTTTCCTTTGCCATCATG";
  // 与 adapter.py 的 DATABASES 保持一致（写错库名会被 EBI 判 400）
  const DATABASES = [
    ["em_all", "ENA 全库（≈NCBI nt，最全，较慢）"],
    ["em_vrl", "病毒 Viruses"],
    ["em_pro", "原核 Prokaryotes"],
    ["em_fun", "真菌 Fungi"],
    ["em_pln", "植物 Plants"],
    ["em_hum", "人类 Human"],
    ["em_mam", "哺乳动物 Mammals"],
    ["em_vrt", "脊椎动物 Vertebrates"],
    ["em_inv", "无脊椎 Invertebrates"],
    ["em_rod", "啮齿类 Rodents"],
    ["em_phg", "噬菌体 Phage"],
    ["em_syn", "人工合成 Synthetic"],
    ["em_cds", "编码序列 CDS（全类群）"],
    ["em_rrna", "核糖体 RNA（16S/18S 等）"],
  ];

  // ---- 外壳注入的能力 ----
  let _api = async () => ({ ok: false, error: "外壳尚未就绪" });
  let _withToken = (u) => u;
  let _esc = (s) => String(s == null ? "" : s);
  let _hasPerm = () => true;
  let _toast = null;

  const S = { runId: "", timer: null, cfg: null, rep: null, lastRunId: "", man: null };

  const $ = (s, el) => (el || document).querySelector(s);
  const $$ = (s, el) => Array.from((el || document).querySelectorAll(s));

  function bindShell(rt) {
    if (rt.api) _api = rt.api;
    if (rt.withToken) _withToken = rt.withToken;
    if (rt.esc) _esc = rt.esc;
    if (rt.hasPerm) _hasPerm = rt.hasPerm;
    if (rt.tool) S.man = rt.tool;                 // manifest（含 version），用于破缓存
    if (typeof rt.toast === "function") _toast = rt.toast;
  }
  // 外壳没提供 toast 时退化为一个自绘的浮动提示（保证工具单独调试时也能用）
  function toast(t) {
    if (_toast && _toast !== _noop) return _toast(t);
    const d = document.createElement("div");
    d.textContent = t;
    d.style.cssText = "position:fixed;left:50%;top:18px;transform:translateX(-50%);z-index:99;" +
      "background:#0d1b2a;color:#fff;padding:9px 16px;border-radius:8px;font-size:13px;" +
      "box-shadow:0 10px 26px rgba(6,18,32,.35)";
    document.body.appendChild(d);
    setTimeout(() => d.remove(), 2600);
  }
  const _noop = () => {};

  const api = (p, o) => _api(p, o);
  const withToken = (p) => _withToken(p);

  // ---------------------------------------------------------------- 视图切换
  function goView(v) {
    $$("#nav button").forEach(x => x.classList.toggle("on", x.dataset.sub === v));
    const host = document.getElementById("toolHost") || document;
    $$(".view", host).forEach(x => x.classList.remove("on"));
    const el = $("#view-" + v);
    if (el) el.classList.add("on");
    if (v === "run") loadRun();
    if (v === "report") loadReport(S.runId);
  }

  // ---------------------------------------------------------------- 配置页
  function fillForm(cfg) {
    S.cfg = cfg || {};
    $("#inSeq").value = cfg.seq_text || "";
    $("#inExp").value = cfg.exp || "10";
    $("#inHits").value = cfg.n_hits || 50;
    $("#inMail").value = cfg.email || "";
    $("#inAnno").checked = cfg.annotate !== false;
    $("#inDb").value = cfg.database || "em_all";
    updateSeqStat();
    const ver = (S.man && S.man.version) || "1";
    $("#btnDirect").href = withToken(`/api/tools/${TID}/asset/app.html?v=${ver}`);
  }

  function updateSeqStat() {
    const v = ($("#inSeq").value || "").trim();
    if (!v) { $("#seqStat").textContent = ""; $("#parseMsg").textContent = ""; return; }
    const recs = v.includes(">")
      ? v.split("\n").filter(l => l.startsWith(">")).length
      : 1;
    const bp = (v.replace(/>[^\n]*/g, "").replace(/[^A-Za-z]/g, "")).length;
    $("#seqStat").textContent = `${recs} 条序列 · ${bp} bp`;
    $("#parseMsg").textContent = recs > 5 ? "⚠️ 一次最多 5 条，请分批提交" : "";
  }

  function collect() {
    return {
      seq_text: $("#inSeq").value || "",
      database: $("#inDb").value || "em_all",
      exp: ($("#inExp").value || "10").trim(),
      n_hits: parseInt($("#inHits").value || "50", 10) || 50,
      email: ($("#inMail").value || "").trim(),
      annotate: !!$("#inAnno").checked,
    };
  }

  async function loadConfig() {
    const r = await api(`/api/tools/${TID}/state`);
    fillForm((r && r.config) || {});
    // 有正在跑的任务就直接进监控页
    const st = await api(`/api/tools/${TID}/run/status`);
    if (st && st.ok && st.run_id && (st.status === "running")) {
      S.runId = st.run_id;
      setRunning(true);
      goView("run");
    }
  }

  // ---------------------------------------------------------------- 启动 / 停止
  async function startRun() {
    const cfg = collect();
    if (!cfg.seq_text.trim()) return toast("请先输入序列");
    $("#btnRun").disabled = true;
    try {
      const saved = await api(`/api/tools/${TID}/state`, { method: "PUT", body: cfg });
      if (!saved || !saved.ok) {
        return toast("参数不合法：" + ((saved && (saved.error || (saved.errors || [])[0])) || ""));
      }
      const r = await api(`/api/tools/${TID}/run/start`, { method: "POST", body: {} });
      if (!r || !r.ok) return toast("启动失败：" + ((r && r.error) || ""));
      S.runId = r.run_id || "";
      toast("已提交任务，可在「我的任务」查看进度");
      setRunning(true);
      goView("run");
      loadRun();
    } finally {
      $("#btnRun").disabled = false;
    }
  }

  async function stopRun() {
    if (!S.runId) return;
    const r = await api(`/api/tools/${TID}/run/stop`, { method: "POST", body: {} });
    toast(r && r.ok ? "已请求停止" : "停止失败：" + ((r && r.error) || ""));
    setRunning(false);
    loadRun();
  }

  function setRunning(on) {
    $("#btnStop").style.display = on ? "" : "none";
    $("#btnRun").style.display = on ? "none" : "";
    if (on && !S.timer) {
      S.timer = setInterval(async () => {
        const st = await api(`/api/tools/${TID}/run/status`);
        renderRun(st);
        if (!st || !st.ok || !st.run_id || (st.status !== "running")) {
          clearInterval(S.timer); S.timer = null;
          setRunning(false);
          if (st && st.run_id) {
            toast("任务结束：" + (st.message || st.status));
            S.runId = st.run_id;
            loadReport(S.runId);
          }
        }
      }, 3000);
    }
    if (!on && S.timer) { clearInterval(S.timer); S.timer = null; }
  }

  // ---------------------------------------------------------------- 运行监控
  async function loadRun() {
    const st = await api(`/api/tools/${TID}/run/status` + (S.runId ? `?run_id=${encodeURIComponent(S.runId)}` : ""));
    renderRun(st);
    const jb = await api(`/api/tools/${TID}/jobs` + (S.runId ? `?run_id=${encodeURIComponent(S.runId)}` : ""));
    renderJobs((jb && jb.jobs) || []);
  }

  function renderRun(st) {
    if (!st || !st.ok || !st.run_id) {
      $("#runStat").textContent = "还没有任务";
      $("#runBar").style.width = "0";
      $("#jobsWrap").innerHTML = `<div class="note">还没有任务。到「① 配置」填序列后点「开始比对」。</div>`;
      $("#runLog").textContent = "—";
      return;
    }
    S.runId = st.run_id;
    S.lastRunId = st.run_id;
    const total = st.total || 0, done = st.done || 0;
    $("#runStat").textContent = `#${st.run_id} · ${st.status} · ${done}/${total}` +
      (st.error ? ` · ${st.error} 条失败` : "");
    $("#runBar").style.width = total ? Math.round(done / total * 100) + "%" : "3%";
    $("#runLog").textContent = st.message || "—";
    if (st.jobs) renderJobs(st.jobs);
  }

  function renderJobs(jobs) {
    if (!jobs || !jobs.length) {
      if (!$("#jobsWrap").innerHTML) $("#jobsWrap").innerHTML = `<div class="note">暂无明细。</div>`;
      return;
    }
    $("#jobsWrap").innerHTML = `<table><thead><tr>
      <th style="width:40px">#</th><th>查询序列</th><th style="width:70px">长度</th>
      <th style="width:100px">状态</th><th style="width:90px">已用时</th>
      <th style="width:80px">命中</th><th>EBI Job</th></tr></thead><tbody>` +
      jobs.map((j, i) => `<tr>
        <td>${i + 1}</td>
        <td>${_esc(j.name || "")}</td>
        <td class="mono">${_esc(j.len || "")}</td>
        <td>${statusBadge(j.status)}${j.message ? ` <span class="mini" title="${_esc(j.message)}">!</span>` : ""}</td>
        <td class="mono">${j.elapsed ? Math.round(j.elapsed) + "s" : "—"}</td>
        <td class="mono">${j.n_hits || 0}</td>
        <td class="mono" style="font-size:11.5px">${_esc(j.job_id || "—")}</td>
      </tr>`).join("") + "</tbody></table>";
  }

  function statusBadge(s) {
    const map = { queued: ["排队", "b-none"], submitting: ["提交中", "b-pend"],
                  running: ["比对中", "b-pend"], done: ["完成", "b-pair"], error: ["失败", "b-chain"] };
    const v = map[s] || [s || "-", "b-none"];
    return `<span class="badge ${v[1]}">${_esc(v[0])}</span>`;
  }

  // ---------------------------------------------------------------- 报告
  async function loadReport(runId) {
    const rid = runId || S.runId || "";
    const r = await api(`/api/tools/${TID}/report` + (rid ? `?run_id=${encodeURIComponent(rid)}` : ""));
    if (!r || !r.ok) {
      $("#repKpis").innerHTML = "";
      $("#repMeta").textContent = "";
      $("#repStat").textContent = "";
      $("#repHint").textContent = (r && r.error) || "还没有可查看的报告：先跑一次比对，或到「我的任务」点某次任务的「查看报告」。";
      $("#repBody").innerHTML = "";
      $("#cardRaw").style.display = "none";
      S.rep = null;
      return;
    }
    S.rep = r;
    S.runId = (r.meta && r.meta.run_id) || rid;
    S.lastRunId = S.runId;
    $("#repMeta").textContent = `${(r.meta && r.meta.run_name) || S.runId} · ${S.runId}`;
    const seqs = r.sequences || [];
    const nErr = ((r.jobs || []).filter(j => j.status === "error")).length;
    $("#repStat").textContent = `共 ${seqs.length} 条序列 · ${r.n_hits || 0} 个命中` +
      (nErr ? ` · ${nErr} 条失败` : "");
    $("#repKpis").innerHTML = kpis(reportKpis(seqs));
    $("#repHint").innerHTML = "覆盖率 = 命中区间在该查询序列上的并集占比（与原工具同口径）；" +
      "物种 / TaxID / 基因来自 NCBI 自动注释（esummary + efetch 特征表），未注释到会留空。" +
      "<b>点表格任意一行</b>可展开该命中的比对细节。";
    S.csvUrl = withToken(`/api/tools/${TID}/report.csv?run_id=${encodeURIComponent(S.runId)}`);
    $("#dlCsvMain").href = S.csvUrl;

    $("#repBody").innerHTML = seqs.map((seq, qi) => seqBlock(seq, qi, r)).join("")
      || `<div class="card"><div class="note">报告为空。</div></div>`;

    // 行点击 → 展开该命中的比对细节（与原工具一致：点哪行看哪行的比对）
    $$("#repBody tr.hitrow").forEach(tr => {
      tr.onclick = (e) => { if (e.target.closest("a")) return; toggleDetail(tr); };
    });
    $$("#repBody [data-raw]").forEach(b => b.onclick = () => showRaw(b.dataset.raw));
    $$("#repBody [data-csv]").forEach(a => a.href = S.csvUrl);
  }

  function kpis(items) {
    return items.map(([k, v, u]) =>
      `<div class="kpi"><div class="v">${_esc(v)}</div><div class="k">${_esc(k)}</div>
        <div class="mini">${_esc(u)}</div></div>`).join("");
  }

  // ---------- 报告渲染：字段、列序、下钻与配色都和线下单机版对齐 ----------
  // 一致性按区间着色（≥99 绿 / ≥95 蓝 / ≥90 琥珀 / 其余灰），阈值取自原工具 identBadge()
  function identColor(pct) {
    return pct >= 99 ? "#1b7f4f" : (pct >= 95 ? "#2e75b6" : (pct >= 90 ? "#b7791f" : "#94a3b8"));
  }
  function identBadge(h) {
    const pct = Number(h.ident_pct || 0);
    return `<span class="idbadge" style="background:${identColor(pct)}">${pct}%</span>`;
  }

  // KPI 与单机版一致：Top1 物种 / Top1 基因·注释 / Top1 一致性 / 涉及物种数
  function reportKpis(seqs) {
    let top = null;
    for (const s of seqs) { if ((s.hits || []).length) { top = s.hits[0]; break; } }
    const sp = new Set(), genes = new Set(), taxids = new Set();
    seqs.forEach(s => (s.hits || []).forEach(h => {
      if (h.species) sp.add(h.species);
      const g = h.gene || h.product;
      if (g) genes.add(g);
      if (h.taxid) taxids.add(h.taxid);
    }));
    const ident = top
      ? `${top.ident_pct}%` + (top.ident ? `(${top.ident[0]}/${top.ident[1]})` : "")
      : "—";
    return [
      ["Top1 物种", top ? (top.species || "—") : "—", "首选命中"],
      ["Top1 基因/注释", top ? (top.gene || top.product || "—") : "—", "注释后"],
      ["Top1 一致性", ident, "identities"],
      ["涉及物种数", sp.size, `基因 ${genes.size} 个 · TaxID ${taxids.size} 个`],
    ];
  }

  function seqBlock(seq, qi, r) {
    const hits = seq.hits || [];
    const lib = (r.options && r.options.database) || "";
    const head = `<div class="qtitle">「${_esc(seq.name)}」` +
      (seq.q_len ? `（${_esc(seq.q_len)} nt）` : "") +
      (lib ? ` · 库 ${_esc(lib)}` : "") + ` · ${hits.length} 命中</div>`;
    if (seq.error) {
      return `<div class="card" data-qi="${qi}">${head}` +
        `<div class="note warn">该序列失败：${_esc(seq.error)}</div></div>`;
    }
    if (!hits.length) {
      return `<div class="card" data-qi="${qi}">${head}` +
        `<div class="note">无命中结果 —— 可尝试放宽 E 值或更换数据库。</div></div>`;
    }
    return `<div class="card" data-qi="${qi}">
      ${head}
      <div class="tbl-wrap" style="max-height:none"><table class="hit-tbl"><thead><tr>
        <th style="width:34px">#</th><th style="width:132px">物种</th><th style="width:200px">基因/注释</th>
        <th style="width:112px">Accession</th><th>描述</th>
        <th style="width:64px">覆盖率</th><th style="width:104px">一致性</th>
        <th style="width:74px">E 值</th><th style="width:52px">Bits</th><th style="width:120px">NCBI 注释</th>
      </tr></thead><tbody>${hits.map((h, hi) => hitRow(h, hi, qi)).join("")}</tbody></table></div>
      <div class="toolbar" style="margin-top:10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">
        <a class="btn btn-o btn-sm" data-csv="1">⬇ 导出 CSV</a>
        <button class="btn btn-o btn-sm" data-raw="${qi + 1}">查看原始 BLAST 输出</button>
        <span class="mini">点任意一行可展开该命中的比对细节</span>
      </div>
    </div>`;
  }

  function hitRow(h, hi, qi) {
    const acc = h.acc || "";
    const gene = h.gene || "";
    const prod = h.product ? String(h.product) : "";
    const desc = h.desc || "";
    return `<tr class="hitrow" data-q="${qi}" data-h="${hi}">
      <td>${hi + 1}</td>
      <td>${h.species
        ? `<b class="ellip" title="${_esc(h.species)}">${_esc(h.species)}</b>`
        : '<span class="mini">—</span>'}</td>
      <td>${gene
        ? `<b class="ellip" title="${_esc(gene)}">${_esc(gene)}</b>`
        : '<span class="mini">—</span>'}
          ${prod ? `<div class="mini ellip" title="${_esc(prod)}">${_esc(prod)}</div>` : ""}</td>
      <td><a class="mono" href="https://www.ncbi.nlm.nih.gov/nuccore/${encodeURIComponent(acc)}"
             target="_blank" rel="noopener">${_esc(acc)}</a></td>
      <td><span class="mini clamp2" title="${_esc(desc)}">${_esc(desc)}</span></td>
      <td><b>${_esc(h.cov)}%</b></td>
      <td>${identBadge(h)}${h.ident ? ` <span class="mini">${h.ident[0]}/${h.ident[1]}</span>` : ""}</td>
      <td class="mono">${fmtE(h.e)}</td>
      <td class="mono">${_esc(h.bits)}</td>
      <td><span class="mini">${h.taxid ? "TaxID " + _esc(h.taxid) : "—"}</span>
          ${h.strain ? `<div class="mini ellip" title="${_esc(h.strain)}">${_esc(h.strain)}</div>` : ""}</td>
    </tr>`;
  }

  // 展开 / 收起某一行：比对文本由服务端按命中切好放在 raw 里，不必去翻整份原始输出
  function toggleDetail(tr) {
    const tb = tr.parentNode;
    const next = tr.nextElementSibling;
    if (next && next.classList.contains("detail")) {
      next.remove(); tr.classList.remove("sel"); return;
    }
    $$("tr.detail", tb).forEach(x => x.remove());
    $$("tr.sel", tb).forEach(x => x.classList.remove("sel"));
    tr.classList.add("sel");

    const card = tr.closest("div.card");
    const seq = (S.rep && (S.rep.sequences || [])[Number(tr.dataset.q)]) || null;
    const hit = seq && (seq.hits || [])[Number(tr.dataset.h)];
    if (!hit || !card) return;
    const align = (hit.raw && hit.raw.length) ? hit.raw.join("\n") : "（无比对细节）";
    const dtr = document.createElement("tr");
    dtr.className = "detail";
    dtr.innerHTML = `<td colspan="10">
      <b style="color:var(--navy1);font-size:13px">${_esc(hit.acc || "")}</b>
      <span class="pill" style="margin-left:8px">覆盖率 ${_esc(hit.cov)}%</span>
      <span class="pill">一致性 ${_esc(hit.ident_pct)}%</span>
      <span class="pill">E 值 ${fmtE(hit.e)}</span>
      <div class="mini" style="margin:6px 0">${_esc(hit.def || "")}</div>
      <pre class="raw">${_esc(align)}</pre>
    </td>`;
    tr.parentNode.insertBefore(dtr, next);
    try { dtr.scrollIntoView({ block: "nearest" }); } catch (e) { /* 旧浏览器忽略 */ }
  }

  // E 值格式照搬单机版：2e-65 / 0.0 / 0.50 —— 同样的数字在两处看起来要一样
  function fmtE(e) {
    const v = Number(e);
    if (!isFinite(v)) return "—";
    if (v === 0) return "0.0";
    if (v < 0.01) return v.toExponential(1).replace(/\.0e/, "e").replace(/e\+?/, "e");
    return v.toFixed(2);
  }

  async function showRaw(idx) {
    const r = await api(`/api/tools/${TID}/x/raw?seq=${encodeURIComponent(idx)}` +
      (S.runId ? `&run_id=${encodeURIComponent(S.runId)}` : ""));
    const box = $("#cardRaw");
    box.style.display = "";
    $("#rawBox").textContent = (r && r.ok) ? r.raw : ("读取失败：" + ((r && r.error) || ""));
    box.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  // ---------------------------------------------------------------- 权限
  function applyPerms() {
    const can = _hasPerm("task.run");
    ["#btnRun", "#btnExample", "#btnClearSeq"].forEach(s => {
      const el = $(s); if (!el) return;
      el.disabled = !can;
      if (!can) { el.classList.add("perm-off"); el.title = "当前角色没有「启动任务」权限"; }
    });
    const box = $("#permNotice");
    if (box) {
      box.style.display = can ? "none" : "";
      if (!can) box.innerHTML = "<b>当前角色为只读</b>：可以查看配置与历史报告，但不能启动比对。" +
        "如需放开请联系管理员在「设置 → 角色与权限」里调整。";
    }
  }

  // ---------------------------------------------------------------- 绑定
  function bind() {
    $$("#nav button").forEach(b => b.onclick = () => goView(b.dataset.sub));
    $("#inSeq").oninput = updateSeqStat;
    $("#btnExample").onclick = () => { $("#inSeq").value = SAMPLE; updateSeqStat(); };
    $("#btnClearSeq").onclick = () => { $("#inSeq").value = ""; updateSeqStat(); };
    $("#fileInput").onchange = (e) => {
      const f = e.target.files && e.target.files[0];
      if (!f) return;
      const fr = new FileReader();
      fr.onload = () => { $("#inSeq").value = String(fr.result || ""); updateSeqStat(); };
      fr.readAsText(f);
    };
    $("#btnRun").onclick = startRun;
    $("#btnStop").onclick = stopRun;
    $("#btnRawClose").onclick = () => { $("#cardRaw").style.display = "none"; };
  }

  // ---------------------------------------------------------------- 生命周期
  let _mounted = false;
  async function mount(host, shell) {
    bindShell(shell);
    if (_mounted) { applyPerms(); return; }
    _mounted = true;
    $("#inDb").innerHTML = DATABASES.map(([v, t]) => `<option value="${v}">${t}</option>`).join("");
    bind();
    applyPerms();
    await loadConfig();
    goView("config");
  }

  window.InnoTool = {
    id: TID,
    mount,
    unmount() { setRunning(false); },
    async showRun(runId) {
      S.runId = runId || "";
      goView("report");
      await loadReport(runId);
    },
    goView,
  };
})();
