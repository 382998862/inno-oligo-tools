/* 多序列比对（任务版）· 工具前端
 * 契约： window.InnoTool = { id, mount(host, shell), unmount(), showRun(runId, opts), goView(v) }
 *
 * 比对结果的展示**完全复刻「MSA 实时引物分析」**：
 * 报告页内嵌其完整前端（tools/seq_align/web/viewer.html，与
 * tools/msa_rt_primer/web/app.html 逐字节同源，仅追加宿主注入接口），
 * 服务端比对完成后把「比对后 FASTA」注入查看器。
 * 因此以下能力与「MSA 实时引物分析」完全一致：
 *   · 载入区（选择文件 / 拖拽 / 示例 / FASTA·Clustal·Phylip·Stockholm·裸序列自动识别）
 *   · Canvas 虚拟渲染：左侧固定序列名列 + 顶部标尺 + 保守度条 + 共识行 + 序列行 +
 *     底部固定简并行（多态位点紫底）+ 右/下自绘圆角滚动条
 *   · 4 种着色方案（按保守度 / 突出不一致 / 按碱基残基固定色 / 不着色）
 *   · 4 档字号（小 / 中 / 大 / 特大），同一套 cw=round(fs*1.28)+1、rh=round(fs*1.62)+2
 *   · 显示开关：共识行 / 保守度条 / 简并序列 / 计算时去 gap
 *   · 搜索序列名（回车定位）
 *   · 拖选任意区段 → 选区实时指标：GC% / Tm / ΔG37 / 发夹 ΔG / 同源二聚体 ΔG / 3′ 端参与二聚 / 目标 Tm 偏差
 *   · 共识行、简并行也可选中：简并模式列出「加载序列中实际存在的变体（去 gap、去重）」及各自指标
 *   · 同区间 · 全部序列对照表（点击行跳转定位）
 *   · 计算参数（Na⁺/K⁺、Mg²⁺、dNTP、引物浓度、ΔG 温度、最小发夹环长、目标 Tm）+ 恢复默认
 *   · 内嵌 primer3 WASM 引擎（发夹 / 同源二聚体精算，离线可用，标记 ✓WASM）
 *   · 复制选区序列 / 复制反向互补 / 导出本行全窗口 CSV
 */
(function () {
  "use strict";

  const TID = "seq_align";

  // 示例：6 条相近但带 SNP / indel 的片段（模拟同种病毒不同株的靶区）
  const SAMPLE = [
    ">Isolate_A",
    "ATGCGTACGTAGCTAGCTAGCATCGATCGATCGTAGCTAGCATCGATCGTAGCTAGCTAGCATCGATCGATCGATCGTAGCTAGCTAGCATCG",
    ">Isolate_B",
    "ATGCGTACGTAGCTAGCTAGCATCGATCGATCGTAGCTAGCATCGATCGTAGCTAGCTAGCATCGATCGATCGATCGTAGCTAGCTAGCATCG",
    ">Isolate_C",
    "ATGCGTACGTAGCTAGCTAGCATCGATC--TCGTAGCTAGCATCGATCGTAGCTAGCTAGCATCGATCGATCGATCGTAGCTAGCTAGCATCG",
    ">Isolate_D",
    "ATGCGTACGTAGCTAGCTAGCATCGATCGATCGTAGCTAGCATCGATCGTAGCTAGCTAGCATCGATCGATCGATCGTAGCTAGCTAGCATCG",
    ">Isolate_E",
    "ATGCGTACGAAGCTAGCTAGCATCGATCGATCGTAGCTAGCATCGATCGTAGCTAGCTAGCATCGATCGATCGATCGTAGCTAGCTAGCATCG",
    ">Isolate_F",
    "ATGCGTACGTAGCTAGCTAGCATCGATCGATCG-AGCTAGCATCGATCGTAGCTAGCTAGCATCGATCGATCGATCGTAGCTAGCTAGCATCG",
  ].join("\n");

  let _api = async () => ({ ok: false, error: "外壳尚未就绪" });
  let _withToken = (u) => u;
  let _esc = (s) => String(s == null ? "" : s);
  let _toast = null;
  const _noop = () => {};

  const S = {
    runId: "", timer: null, rep: null, lastRunId: "", man: null,
    pendingFasta: "", pendingLabel: "", pendingMeta: "", pendingPrimerNames: [],
    viewerSrc: "", viewerEl: null,
  };
  const $ = (s, el) => (el || document).querySelector(s);
  const $$ = (s, el) => Array.from((el || document).querySelectorAll(s));

  function bindShell(rt) {
    if (rt.api) _api = rt.api;
    if (rt.withToken) _withToken = rt.withToken;
    if (rt.esc) _esc = rt.esc;
    if (rt.tool) S.man = rt.tool;
    if (typeof rt.toast === "function") _toast = rt.toast;
  }
  function toast(t) {
    if (_toast && _toast !== _noop) return _toast(t);
    const d = document.createElement("div");
    d.textContent = t;
    d.style.cssText = "position:fixed;left:50%;top:18px;transform:translateX(-50%);z-index:99;" +
      "background:#0d1b2a;color:#fff;padding:9px 16px;border-radius:8px;font-size:13px;box-shadow:0 10px 26px rgba(6,18,32,.35)";
    document.body.appendChild(d);
    setTimeout(() => d.remove(), 2600);
  }
  const api = (p, o) => _api(p, o);
  const withToken = (p) => _withToken(p);

  // ---------------------------------------------------------------- 视图切换
  function goView(v) {
    // 顶部子页标签：切换高亮 + **绑定点击**。
    // 必须在每次切换时重绑：外壳在「返回工具列表再进来」时会重建这段 DOM，
    // 旧的 onclick 随之丢失；重复赋值 onclick 本身是幂等的。
    $$("#nav button").forEach(function (x) {
      x.classList.toggle("on", x.dataset.sub === v);
      x.onclick = function () { goView(x.dataset.sub); };
    });
    const host = document.getElementById("toolHost") || document;
    $$(".view", host).forEach(x => x.classList.remove("on"));
    const el = $("#view-" + v);
    if (el) el.classList.add("on");
    if (v === "run") loadRun();
    if (v === "report") {
      ensureViewer();
      loadReport(S.runId).then(function () { pushToViewer(8); });
      pushToViewer(8);
    }
  }

  // ---------------------------------------------------------------- 比对查看器（内嵌「MSA 实时引物分析」完整前端）
  function viewerUrl() {
    const v = (S.man && S.man.version) || "";
    const base = `/api/tools/${TID}/asset/viewer.html` + (v ? `?v=${encodeURIComponent(v)}` : "");
    return withToken(base);
  }

  /* 只在「iframe 元素变了」或「地址变了」时才重载，避免每次切页都重新加载 300KB 查看器。
     注意必须比对元素本身：外壳重建工作区 DOM 后 iframe 是新节点（src 为空），
     只比地址会误判为「没变」而永远不加载。 */
  function ensureViewer() {
    const fr = $("#alignViewer");
    if (!fr) return;
    const url = viewerUrl();
    if (S.viewerEl !== fr || S.viewerSrc !== url) {
      S.viewerEl = fr;
      S.viewerSrc = url;
      fr.setAttribute("src", url);
    }
  }

  /* 把「比对后 FASTA」注入查看器：优先同源直调，其次 postMessage；未就绪时定时重试 */
  function pushToViewer(retry) {
    const fr = $("#alignViewer");
    if (!fr || !S.pendingFasta) return;
    let w = null;
    try { w = fr.contentWindow; } catch (e) { w = null; }
    if (w && typeof w.__loadAlign === "function") {
      let ok = false;
      try { ok = !!w.__loadAlign(S.pendingFasta, S.pendingLabel, null, { primerNames: S.pendingPrimerNames }); } catch (e) { ok = false; }
      if (ok) {
        const st = $("#viewerStat");
        if (st) st.textContent = "已载入 " + (S.pendingMeta || "比对结果") + " · 与「MSA 实时引物分析」同一套视图";
        return;
      }
    }
    try { if (w) w.postMessage({ type: "innooligo:loadAlign", fasta: S.pendingFasta, label: S.pendingLabel, opts: { primerNames: S.pendingPrimerNames } }, "*"); } catch (e) { }
    if (retry > 0) setTimeout(function () { pushToViewer(retry - 1); }, 260);
  }

  window.addEventListener("message", function (ev) {
    const d = ev && ev.data;
    if (!d || typeof d !== "object") return;
    if (d.type === "innooligo:viewerReady") { pushToViewer(3); return; }
    if (d.type === "innooligo:height") {
      const h = Number(d.h) || 0;
      const fr = $("#alignViewer");
      if (fr && h > 300) fr.style.height = Math.min(5600, Math.max(800, Math.round(h + 8))) + "px";
    }
  });

  function renderViewer(r) {
    S.pendingFasta = fastaOf(r);
    S.pendingPrimerNames = (r.aligned || []).filter(a => a.kind === "primer").map(a => a.name);
    const pm = r.primer_meta || {};
    S.pendingMeta = (r.n_seq || 0) + " 条序列 × " + (r.ncol || 0) + " 列" +
      (pm.n ? " · 引物 " + pm.n + " 条" : "");
    S.pendingLabel = "服务端比对结果 · " + S.pendingMeta;
    const st = $("#viewerStat");
    if (st) st.textContent = "载入中…";
    ensureViewer();
    pushToViewer(8);
  }

  // ---------------------------------------------------------------- 配置页
  function fillForm(cfg) {
    cfg = cfg || {};
    $("#inSeq").value = cfg.seq_text || "";
    $("#inPrimer").value = cfg.primer_text || "";
    $("#inMatrix").value = cfg.matrix || "auto";
    $("#inThreads").value = (cfg.threads == null ? 0 : cfg.threads);
    $("#inWrap").value = String(cfg.unwrap == null ? 60 : cfg.unwrap);
    $("#inCase").value = cfg.case || "keep";
    $("#primerMm").value = String(cfg.primer_mm == null ? 2 : cfg.primer_mm);
    updateSeqStat();
    updatePrimerStat();
  }

  function countIn(id) {
    const v = ($(id).value || "").trim();
    if (!v) return { n: 0, bp: 0 };
    if (v.includes(">")) {
      const n = v.split("\n").filter(l => l.trim().startsWith(">")).length;
      const bp = v.replace(/>[^\n]*/g, "").replace(/[^A-Za-z]/g, "").length;
      return { n: n, bp: bp };
    }
    return { n: 1, bp: v.replace(/[^A-Za-z]/g, "").length };
  }
  function countRecords() { return countIn("#inSeq"); }

  function updateSeqStat() {
    const { n, bp } = countRecords();
    const el = $("#seqStat"), msg = $("#parseMsg");
    if (!el) return;
    if (!n) { el.textContent = ""; if (msg) msg.textContent = ""; return; }
    el.textContent = `${n} 条序列 · ${bp.toLocaleString()} bp`;
    let warn = "";
    if (n < 2) warn = "⚠️ 至少需要 2 条序列";
    else if (n > 1000) warn = "⚠️ 一次最多 1000 条，请分批";
    else if (bp > 5000000) warn = "⚠️ 总长超过 500 万 bp 上限";
    if (msg) { msg.textContent = warn; msg.style.color = warn ? "var(--bad, #c0392b)" : ""; }
  }

  function updatePrimerStat() {
    const { n } = countIn("#inPrimer");
    const el = $("#primerStat"), msg = $("#primerMsg");
    if (!el) return;
    el.textContent = n ? (n + " 条引物/探针") : "";
    let warn = "";
    if (n > 200) warn = "⚠️ 一次最多 200 条引物/探针";
    if (msg) { msg.textContent = warn; msg.style.color = warn ? "var(--bad, #c0392b)" : ""; }
  }

  /* 纯序列文件没有 > 头：用文件名补一个，避免多个文件合并后都叫 seq1 */
  function fileBlocks(name, text) {
    const t = String(text || "").replace(/\r/g, "").trim();
    if (!t) return "";
    if (/^\s*>/m.test(t)) return t;
    const base = String(name || "seq").replace(/\.[^.]+$/, "").replace(/[^\w.\-]+/g, "_") || "seq";
    return ">" + base + "\n" + t;
  }

  /* 多文件合并：按选择顺序追加到目标输入框（已有内容保留） */
  function mergeFiles(fileList, targetId, statFn, kind) {
    const files = Array.from(fileList || []);
    if (!files.length) return;
    Promise.all(files.map(function (f) {
      return new Promise(function (resolve) {
        const fr = new FileReader();
        fr.onload = function () { resolve({ name: f.name, text: String(fr.result || "") }); };
        fr.onerror = function () { resolve({ name: f.name, text: "" }); };
        fr.readAsText(f);
      });
    })).then(function (items) {
      const blocks = items.map(function (it) { return fileBlocks(it.name, it.text); })
        .filter(function (s) { return !!s; });
      if (!blocks.length) { toast("文件里没有读到序列"); return; }
      const ta = $(targetId);
      const old = String(ta.value || "").replace(/\s+$/, "");
      ta.value = (old ? old + "\n" : "") + blocks.join("\n") + "\n";
      statFn();
      toast("已合并 " + files.length + " 个文件（当前共 " + countIn(targetId).n + " 条" + (kind || "序列") + "）");
    });
  }

  function collect() {
    return {
      seq_text: $("#inSeq").value || "",
      primer_text: $("#inPrimer").value || "",
      primer_mm: parseInt($("#primerMm").value || "2", 10),
      matrix: $("#inMatrix").value || "auto",
      threads: parseInt($("#inThreads").value || "0", 10) || 0,
      unwrap: String($("#inWrap").value || "60"),
      case: $("#inCase").value || "keep",
    };
  }

  async function loadConfig() {
    const r = await api(`/api/tools/${TID}/state`);
    fillForm((r && r.config) || {});
    const st = await api(`/api/tools/${TID}/run/status`);
    if (st && st.ok && st.run_id && st.status === "running") {
      S.runId = st.run_id;
      setRunning(true);
      goView("run");
    }
  }

  // ---------------------------------------------------------------- 启动 / 停止
  async function startRun() {
    const cfg = collect();
    const { n } = countRecords();
    if (n < 2) return toast("请至少输入 2 条 FASTA 序列");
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
        if (!st || !st.ok || !st.run_id || st.status !== "running") {
          clearInterval(S.timer); S.timer = null;
          setRunning(false);
          if (st && st.run_id) {
            toast("比对完成，已打开比对结果 · " + (st.message || st.status));
            S.runId = st.run_id;
            updateMainLinks();
            // 直接进「③ 比对结果」：内部会加载报告并把结果注入内嵌查看器
            goView("report");
          }
        }
      }, 1500);
    }
    if (!on && S.timer) { clearInterval(S.timer); S.timer = null; }
  }

  // ---------------------------------------------------------------- 运行监控
  async function loadRun() {
    const q = S.runId ? `?run_id=${encodeURIComponent(S.runId)}` : "";
    renderRun(await api(`/api/tools/${TID}/run/status` + q));
    const jb = await api(`/api/tools/${TID}/jobs` + q);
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
    S.runId = st.run_id; S.lastRunId = st.run_id;
    const total = st.total || 0, done = st.done || 0;
    $("#runStat").textContent = `#${st.run_id} · ${st.status} · ${done}/${total}` +
      (st.error ? ` · ${st.error} 条失败` : "");
    $("#runBar").style.width = total ? Math.round(done / total * 100) + "%" : "30%";
    $("#runLog").textContent = st.message || "—";
    if (st.jobs) renderJobs(st.jobs);
    updateMainLinks();
  }

  function renderJobs(jobs) {
    if (!jobs || !jobs.length) {
      if (!$("#jobsWrap").innerHTML) $("#jobsWrap").innerHTML = `<div class="note">暂无明细。</div>`;
      return;
    }
    $("#jobsWrap").innerHTML = `<table><thead><tr>
      <th style="width:40px">#</th><th>序列</th><th style="width:80px">原始长度</th>
      <th style="width:90px">状态</th><th>说明</th></tr></thead><tbody>` +
      jobs.map((j, i) => `<tr>
        <td>${i + 1}</td><td class="mono">${_esc(j.name || "")}</td>
        <td class="mono">${j.len || ""}</td>
        <td><span class="badge ${j.status === "done" ? "b-pair" : (j.status === "error" ? "b-chain" : "b-pend")}">${
          _esc({ queued: "排队", running: "进行中", done: "完成", error: "失败" }[j.status] || j.status || "-")}</span></td>
        <td class="mini" style="color:var(--sub)">${_esc(j.message || "")}</td>
      </tr>`).join("") + "</tbody></table>";
  }

  // ---------------------------------------------------------------- 报告
  async function loadReport(runId) {
    const rid = runId || S.runId || "";
    const r = await api(`/api/tools/${TID}/report` + (rid ? `?run_id=${encodeURIComponent(rid)}` : ""));
    if (!r || !r.ok) {
      S.rep = null;
      S.pendingFasta = "";
      $("#repKpis").innerHTML = "";
      $("#repStat").textContent = ""; $("#repMeta").textContent = "";
      $("#repHint").textContent = (r && r.error) || "还没有可查看的结果：先提交一次比对，或到「我的任务」点某次任务的「查看报告」。";
      $("#consWrap").innerHTML = "";
      const st = $("#viewerStat");
      if (st) st.textContent = "还没有可显示的比对结果";
      return;
    }
    if (r.run_id) S.runId = r.run_id;
    S.rep = r;
    renderReport(r);
    renderViewer(r);
    updateLinks(r);
  }

  function renderReport(r) {
    const opt = r.options || {};
    const pm = r.primer_meta || {};
    $("#repStat").textContent = `#${S.runId}`;
    $("#repMeta").textContent = `${r.n_seq} 条序列 · ${r.ncol} 列` +
      (pm.n ? ` · 引物 ${pm.n} 条` : "") +
      (opt.alphabet === "protein" ? " · 蛋白" : " · 核酸") +
      ` · 矩阵 ${opt.matrix === "auto" ? "自动" : opt.matrix}` +
      ` · 用时 ${(r.elapsed || 0).toFixed(2)}s` +
      (opt.engine ? ` · 引擎 ${opt.engine}` : "");

    $("#repKpis").innerHTML = [
      ["序列数", r.n_seq || 0, ""],
      ["比对后列数", r.ncol || 0, " 列"],
      ["整体一致率", (r.ident_pct == null ? "—" : r.ident_pct.toFixed(1)), " %"],
      ["多态列", r.n_var_cols || 0, " 列"],
    ].map(([t, v, u]) => `<div class="kpi"><div class="t">${t}</div><div class="v">${v}<span class="mini">${u}</span></div></div>`).join("");

    const bits = [];
    bits.push(`原始长度 ${r.min_len}~${r.max_len} bp（总长 ${(r.total_bp_in || 0).toLocaleString()} bp）`);
    bits.push(`gap 合计 ${r.gap_total || 0}`);
    if (pm.n) bits.push(`引物 ${pm.n} 条 → 正链行 ${pm.plus} / 反链行 ${pm.minus}` +
      (pm.unmatched ? ` / 未匹配 ${pm.unmatched}` : "") + `（定位允许错配 ≤ ${pm.mm}）`);
    if (r.truncated) bits.push(`⚠️ 比对矩阵较大，视图仅显示前 ${r.shown} 条；完整结果请下载 FASTA`);
    $("#repHint").textContent = bits.join(" · ");

    const cs = r.conserved || [];
    $("#consWrap").innerHTML = cs.length
      ? `<table class="c-tbl"><thead><tr><th style="width:60px">#</th><th style="width:200px">区间（1-based）</th>
         <th style="width:100px">长度</th><th>建议</th></tr></thead><tbody>` +
        cs.map((c, i) => `<tr><td>${i + 1}</td><td class="mono">${c.s} – ${c.e}</td>
          <td class="mono">${c.len} bp</td>
          <td class="mini" style="color:var(--sub)">${c.len >= 70 ? "可用于扩增子区段（≥70 bp）" : (c.len >= 20 ? "可用于引物/探针落位" : "较短，可作探针或备选")}</td></tr>`).join("")
        + "</tbody></table>"
      : `<div class="note">未找到满足「连续 · 无 gap · 多态率 ≤ 5%」的区段（序列分歧较大时常见）。</div>`;
  }

  // ---------------------------------------------------------------- 下载 / 复制
  function updateLinks(r) {
    const rid = (r && r.run_id) || S.runId || "";
    if (!rid) { updateMainLinks(); return; }
    $("#dlFasta").href = "javascript:void(0)";
    $("#dlFasta").onclick = (e) => { e.preventDefault(); download("fasta"); };
    $("#dlClustal").href = "javascript:void(0)";
    $("#dlClustal").onclick = (e) => { e.preventDefault(); download("clustal"); };
    $("#dlCsv").href = withToken(`/api/tools/${TID}/report.csv?run_id=${encodeURIComponent(rid)}`);
  }

  function updateMainLinks() {
    const rid = S.lastRunId || S.runId || "";
    if (!rid) {
      $("#dlFastaMain").removeAttribute("href"); $("#dlClustalMain").removeAttribute("href");
      return;
    }
    $("#dlFastaMain").href = "javascript:void(0)";
    $("#dlFastaMain").onclick = (e) => { e.preventDefault(); download("fasta", rid); };
    $("#dlClustalMain").href = "javascript:void(0)";
    $("#dlClustalMain").onclick = (e) => { e.preventDefault(); download("clustal", rid); };
  }

  async function download(kind, rid) {
    const id = rid || S.runId || "";
    if (!id) return toast("还没有可下载的任务");
    const r = await api(`/api/tools/${TID}/x/${kind}?run_id=${encodeURIComponent(id)}`);
    if (!r || !r.ok) return toast("下载失败：" + ((r && r.error) || ""));
    saveText(r.name || (kind === "fasta" ? "aligned.fasta" : "aligned.aln"), r.text || "");
    toast("已下载 " + (r.name || kind));
  }

  function saveText(name, text) {
    const blob = new Blob([text], { type: "text/plain;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob); a.download = name;
    document.body.appendChild(a); a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 800);
  }

  function wrapText(s, w) {
    if (!w) return s;
    const out = [];
    for (let i = 0; i < s.length; i += w) out.push(s.slice(i, i + w));
    return out.join("\n");
  }

  function fastaOf(r) {
    const w = parseInt((r.options || {}).unwrap || 60, 10) || 0;
    return (r.aligned || []).map(a => ">" + a.name + (a.desc ? " " + a.desc : "") + "\n" + wrapText(a.seq, w)).join("\n") + "\n";
  }

  async function copyText(t) {
    try { await navigator.clipboard.writeText(t); toast("已复制 " + t.length + " 字符"); }
    catch (e) {
      const ta = document.createElement("textarea");
      ta.value = t; ta.style.cssText = "position:fixed;left:-9999px";
      document.body.appendChild(ta); ta.select();
      try { document.execCommand("copy"); toast("已复制 " + t.length + " 字符"); }
      catch (e2) { toast("复制失败，请手动选择"); }
      ta.remove();
    }
  }

  // ---------------------------------------------------------------- 事件绑定
  function bind() {
    // 顶部标签（兜底：goView 里也会绑，双保险）
    $$("#nav button").forEach(function (b) { b.onclick = function () { goView(b.dataset.sub); }; });
    $("#inSeq").oninput = updateSeqStat;
    $("#btnRun").onclick = startRun;
    $("#btnStop").onclick = stopRun;
    $("#btnExample").onclick = () => {
      $("#inSeq").value = SAMPLE;
      updateSeqStat();
      toast("已载入示例：6 条带 SNP / indel 的片段");
    };
    $("#btnClearSeq").onclick = () => { $("#inSeq").value = ""; updateSeqStat(); };
    $("#fileInput").onchange = (e) => {
      mergeFiles(e.target.files, "#inSeq", updateSeqStat, "序列");
      e.target.value = "";          /* 允许再次选同一个文件 */
    };
    $("#inPrimer").oninput = updatePrimerStat;
    $("#btnPrimerClear").onclick = () => { $("#inPrimer").value = ""; updatePrimerStat(); };
    $("#primerFileInput").onchange = (e) => {
      mergeFiles(e.target.files, "#inPrimer", updatePrimerStat, "引物");
      e.target.value = "";
    };
    /* 多个文件也可以直接拖进输入框 */
    function bindDrop(ta, statFn, kind, targetId) {
      ta.addEventListener("dragover", (e) => {
        const types = e.dataTransfer && e.dataTransfer.types
          ? Array.prototype.slice.call(e.dataTransfer.types) : [];
        if (types.indexOf("Files") < 0) return;
        e.preventDefault();
        ta.style.borderColor = "var(--pri, #2e75b6)";
        ta.style.background = "#f4f8fc";
      });
      ta.addEventListener("dragleave", () => { ta.style.borderColor = ""; ta.style.background = ""; });
      ta.addEventListener("drop", (e) => {
        const files = e.dataTransfer && e.dataTransfer.files;
        if (!files || !files.length) return;
        e.preventDefault();
        ta.style.borderColor = ""; ta.style.background = "";
        mergeFiles(files, targetId, statFn, kind);
      });
    }
    bindDrop($("#inSeq"), updateSeqStat, "序列", "#inSeq");
    bindDrop($("#inPrimer"), updatePrimerStat, "引物", "#inPrimer");
    $("#btnCopyFasta").onclick = () => {
      if (!S.rep) return toast("还没有比对结果");
      copyText(fastaOf(S.rep));
    };
    $("#btnCopyCons").onclick = () => {
      if (!S.rep || !S.rep.cons) return toast("还没有共识序列");
      copyText(">consensus\n" + wrapText(S.rep.cons, 60));
    };

    const fr = $("#alignViewer");
    // 用 onload 赋值而非 addEventListener：重复绑定是幂等的，避免外壳多次挂载时监听器叠加
    if (fr) fr.onload = function () { pushToViewer(4); };
  }

  // ---------------------------------------------------------------- 生命周期
  // 注意：外壳在「返回工具列表 → 再次进入」时会重建工作区 DOM（innerHTML 清空后重注入），
  // 此时旧的事件绑定全部失效；所以用「上次绑定的 DOM 节点」判断页面是否被重建，重建则重新绑定。
  let _boundEl = null;

  async function mount(host, shell) {
    bindShell(shell);
    const seqEl = $("#inSeq");
    if (_boundEl !== seqEl) {
      _boundEl = seqEl;
      bind();
      updateMainLinks();
      await loadConfig();
    } else {
      updateMainLinks();
    }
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
      pushToViewer(8);
      updateMainLinks();
    },
    goView,
  };
})();
