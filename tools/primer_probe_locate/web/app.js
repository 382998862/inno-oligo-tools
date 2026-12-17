/* 引物探针 · BLAST 定位比对（任务版）· 工具前端
 * 契约： window.InnoTool = { id, mount(host, shell), unmount(), showRun(runId, opts), goView(v) }
 * 职责：配置页（序列 + 参数）→ 提交服务端任务 → 轮询进度 → 渲染定位报告。
 */
(function () {
  "use strict";

  const TID = "primer_probe_locate";
  const SAMPLE = ">F\nCAGTTGGTTCTAAAGAATGAT\n>R\nATACCTTTAACCACGCCCAC\n>Probe\nACTTGGGCGGGAAAAGGTGGCG";

  // ---------------------------------------------------------------- CSV 导入
  // 设计工具导出的 24 列报告：一行 = 一套 F/R/P，展开成 3 条 FASTA 记录。
  const MAX_SEQ = 90;

  function splitCsvLine(line, delim) {
    const out = [];
    let cur = "", q = false;
    for (let i = 0; i < line.length; i++) {
      const c = line[i];
      if (q) {
        if (c === '"') {
          if (line[i + 1] === '"') { cur += '"'; i++; }
          else q = false;
        } else cur += c;
      } else if (c === '"') q = true;
      else if (c === delim) { out.push(cur); cur = ""; }
      else cur += c;
    }
    out.push(cur);
    return out;
  }

  function normHead(s) {
    return String(s || "")
      .replace(/^\uFEFF/, "")
      .replace(/[（(].*?[)）]/g, "")
      .replace(/[\s_\-]/g, "")
      .toUpperCase();
  }

  function parsePrimerCsv(text) {
    const raw = String(text || "").replace(/^\uFEFF/, "").replace(/\r\n?/g, "\n");
    const lines = raw.split("\n").filter(l => l.trim());
    if (lines.length < 2) return null;
    const F = new Set(["F引物", "F", "FPRIMER", "FORWARD", "FORWARDPRIMER"]);
    const R = new Set(["R引物", "R", "RPRIMER", "REVERSE", "REVERSEPRIMER"]);
    const P = new Set(["P探针", "P", "PROBE", "探针", "PPROBE"]);
    const NAME = new Set(["序号", "NO", "#", "ID", "名称", "NAME", "编号"]);
    let headAt = -1, cols = null, delim = ",";
    for (let i = 0; i < Math.min(lines.length, 6); i++) {
      const d = lines[i].indexOf("\t") >= 0 ? "\t" : (lines[i].indexOf(";") >= 0 ? ";" : ",");
      const cells = splitCsvLine(lines[i], d).map(normHead);
      let iF = -1, iR = -1, iP = -1, iN = -1;
      cells.forEach((h, k) => {
        if (iF < 0 && F.has(h)) iF = k;
        else if (iR < 0 && R.has(h)) iR = k;
        else if (iP < 0 && P.has(h)) iP = k;
        else if (iN < 0 && NAME.has(h)) iN = k;
      });
      if (iF >= 0 && iR >= 0) { headAt = i; cols = { iF, iR, iP, iN }; delim = d; break; }
    }
    if (headAt < 0) return null;
    const fa = [];
    let sets = 0;
    for (let i = headAt + 1; i < lines.length; i++) {
      const c = splitCsvLine(lines[i], delim);
      const f = (c[cols.iF] || "").trim().toUpperCase();
      const r = (c[cols.iR] || "").trim().toUpperCase();
      const p = cols.iP >= 0 ? (c[cols.iP] || "").trim().toUpperCase() : "";
      if (!/^[ACGTUNRYKMSWBDHV]+$/.test(f) || !/^[ACGTUNRYKMSWBDHV]+$/.test(r)) continue;
      sets++;
      const base = (cols.iN >= 0 && (c[cols.iN] || "").trim()) || String(sets);
      // 每套固定按 F / R / P 三条展开，保留「序号-角色」命名，便于后端识别角色做组合共定位
      [["F", f], ["R", r], ["P", p]].forEach(([role, seq]) => {
        if (!seq || !/^[ACGTUNRYKMSWBDHV]+$/.test(seq)) return;
        fa.push(">" + base + "-" + role + "\n" + seq);
      });
    }
    if (!fa.length) return null;
    return { fasta: fa.join("\n"), sets, count: fa.length };
  }

  const DATABASES = [
    ["em_all", "ENA 全库（≈NCBI nt，特异性检查首选，较慢）"],
    ["em_vrl", "病毒 Viruses"],
    ["em_pro", "原核 Prokaryotes"],
    ["em_fun", "真菌 Fungi"],
    ["em_pln", "植物 Plants"],
    ["em_hum", "人类 Human"],
    ["em_mam", "哺乳动物 Mammals"],
    ["em_vrt", "脊椎动物 Vertebrates"],
    ["em_rod", "啮齿类 Rodents"],
    ["em_phg", "噬菌体 Phage"],
    ["em_syn", "人工合成 Synthetic"],
  ];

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
    if (rt.tool) S.man = rt.tool;
    if (typeof rt.toast === "function") _toast = rt.toast;
  }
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
    $("#inMode").value = cfg.mode || "blast";
    $("#inTaxid").value = cfg.taxid || "";
    $("#inAcc").value = cfg.acc_text || "";
    $("#inSeqType").value = cfg.seq_type || "genome";
    $("#inGene").value = cfg.gene || "";
    $("#inChrom").value = cfg.chrom || "";
    $("#inMaxSeq").value = cfg.max_seq || 20;
    $("#inMaxMb").value = cfg.max_mb || 20;
    $("#inMm").value = String(cfg.primer_mm == null ? 2 : cfg.primer_mm);
    $("#inExp").value = cfg.exp || "10";
    $("#inHits").value = cfg.n_hits || 50;
    $("#inMail").value = cfg.email || "";
    $("#inApiKey").value = cfg.api_key || "";
    $("#inDb").value = cfg.database || "em_all";
    $("#inProgram").value = cfg.program || "megablast";
    $("#inWordsize").value = String(cfg.wordsize || 6);
    $("#inContext").checked = cfg.context !== false;
    applyMode();
    updateSeqStat();
  }

  function applyMode() {
    const mode = $("#inMode").value || "blast";
    const isTax = mode === "taxid";
    const isAcc = mode === "acc";
    const isLocal = isTax || isAcc;
    $("#blastOpts").style.display = isLocal ? "none" : "";
    $("#taxidOpts").style.display = isTax ? "" : "none";
    $("#accOpts").style.display = isAcc ? "" : "none";
    $("#localOpts").style.display = isLocal ? "" : "none";
    $("#ctxRow").style.display = isLocal ? "none" : "";
    $("#taxidHint").style.display = isTax ? "" : "none";
    $("#accHint").style.display = isAcc ? "" : "none";
    $("#modeHint").textContent = isTax
      ? "可填多个 TaxID（逗号分隔）；取回序列后本地逐位定位，基因组过大时自动改为在线比对"
      : isAcc
        ? "直接按 accession 下载参考序列，取回后本地逐位定位"
        : "EBI BLAST 在所选库里定位，适合跨物种特异性检查";
    const btn = $("#btnRun");
    if (btn) btn.textContent = isTax ? "🎯 按 TaxID 定位" : isAcc ? "🎯 按 Accession 定位" : "🚀 提交定位";
    applySeqType();
    if (isAcc) {
      const lbl = $("#maxSeqLabel");
      if (lbl) lbl.textContent = "最多取几条参考";
    }
  }

  function applySeqType() {
    const isGene = ($("#inSeqType").value || "genome") === "gene";
    $("#geneRow").style.display = isGene ? "" : "none";
    const cr = $("#chromRow");
    if (cr) cr.style.display = isGene ? "none" : "";
    const lbl = $("#maxSeqLabel");
    if (lbl) lbl.textContent = isGene ? "最大序列数" : "最大基因组数（组）";
    const hint = $("#taxidHint");
    if (!hint) return;
    hint.innerHTML = isGene
      ? "<b>特定基因</b>：按基因名 / 标题关键词取该 taxon 下的基因序列（如 VP2、16S rRNA、gag、S），<b>不再回退</b>到其它序列；引物应靶向该基因。"
      : "<b>完整基因组</b>：优先从 <b>NCBI Assembly 库</b>取 Complete Genome 的真实基因组 FASTA；Assembly 没有时回退核酸库 complete genome / complete sequence，<b>不再回退</b>到部分序列或 WGS 脚手架。每个组装的染色体 / 质粒 / 节段会全部保留；最大基因组数按组装计。" +
        "<br><b>多个 TaxID</b>：用逗号分隔（最多 8 个），下载预算按个数均分；每条参考都会标注所属物种。" +
        "<br><b>大基因组自动加速</b>：常见真核宿主（人/鼠/猪/牛/犬/猫/鸡/兔/猴/马/羊/斑马鱼）不下载基因组，" +
        "直接走 <b>UCSC BLAT</b>，秒级给出染色体坐标与链向；其余物种回落 <b>EBI 窄库</b>比对（人 em_hum、哺乳 em_mam 等，" +
        "比全库快 5–10 倍），并用这些 TaxID 限定范围。" +
        "<br><b>染色体 / contig（可选）</b>：填名称就<b>只把命中的那条带进比对</b>，序列量与定位时间都会小很多；" +
        "<b>留空 = 整个基因组的所有记录</b>。支持 <code>chr1</code>、<code>chromosome 1</code>、<code>NC_001133.9</code>、" +
        "<code>NODE_12</code> 等写法，逗号分隔可填多个；直接填 accession 时走<b>单条直取</b>，不用下载整个组装包。";
  }

  function updateSeqStat() {
    const v = ($("#inSeq").value || "").trim();
    if (!v) { $("#seqStat").textContent = ""; $("#parseMsg").textContent = ""; return; }
    const names = v.includes(">")
      ? v.split("\n").filter(l => l.startsWith(">")).map(l => l.slice(1).trim())
      : [];
    const recs = names.length || 1;
    const bp = (v.replace(/>[^\n]*/g, "").replace(/[^A-Za-z]/g, "")).length;
    // 「序号-F/R/P」命名的按套统计
    const sets = new Set(names.filter(n => /-[FRP]$/i.test(n)).map(n => n.replace(/-[FRP]$/i, ""))).size;
    $("#seqStat").textContent = `${recs} 条序列 · ${bp} bp` + (sets ? ` · ${sets} 套` : "");
    $("#parseMsg").textContent = recs > MAX_SEQ ? `⚠️ 一次最多 ${MAX_SEQ} 条，请分批提交` : "";
  }

  function collect() {
    const mode = $("#inMode").value || "blast";
    const isAcc = mode === "acc";
    return {
      mode,
      seq_text: $("#inSeq").value || "",
      taxid: ($("#inTaxid").value || "").trim(),
      acc_text: isAcc ? ($("#inAcc").value || "").trim() : "",
      seq_type: $("#inSeqType").value || "genome",
      gene: ($("#inGene").value || "").trim(),
      // 特定基因模式下 chromosome 输入是隐藏的，别再把它带上去
      chrom: ($("#inSeqType").value === "gene" ? "" : ($("#inChrom").value || "").trim()),
      max_seq: parseInt($("#inMaxSeq").value || "20", 10) || 20,
      max_mb: parseInt($("#inMaxMb").value || "20", 10) || 20,
      primer_mm: parseInt($("#inMm").value || "2", 10),
      database: $("#inDb").value || "em_all",
      program: $("#inProgram").value || "megablast",
      exp: ($("#inExp").value || "10").trim(),
      n_hits: parseInt($("#inHits").value || "50", 10) || 50,
      email: ($("#inMail").value || "").trim(),
      api_key: ($("#inApiKey").value || "").trim(),
      wordsize: parseInt($("#inWordsize").value || "6", 10) || 6,
      context: !!$("#inContext").checked,
    };
  }

  async function loadConfig() {
    const r = await api(`/api/tools/${TID}/state`);
    fillForm((r && r.config) || {});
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
      $("#jobsWrap").innerHTML = `<div class="note">还没有任务。到「① 配置」填序列后点「提交定位」。</div>`;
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
    const map = { queued: ["EBI 排队中", "b-none"], submitting: ["提交中", "b-pend"],
                  running: ["比对中", "b-pend"], ready: ["取结果中", "b-pend"],
                  done: ["完成", "b-pair"], error: ["失败", "b-chain"] };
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
      $("#repHint").textContent = (r && r.error) || "还没有可查看的报告：先跑一次定位，或到「我的任务」点某次任务的「查看报告」。";
      $("#repBody").innerHTML = "";
      $("#comboWrap").innerHTML = "";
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
      (nErr ? ` · ${nErr} 条失败` : "") +
      ((r.combinations || []).length ? ` · ${r.combinations.length} 个组合` : "");
    $("#repKpis").innerHTML = kpis(reportKpis(seqs));
    $("#repHint").innerHTML = "覆盖率 = 命中区间在该查询序列上的并集占比（与原单机版同口径）；<b>点表格任意一行</b>可展开该命中的比对细节与对应位置序列信息。";
    S.csvUrl = withToken(`/api/tools/${TID}/report.csv?run_id=${encodeURIComponent(S.runId)}`);
    $("#dlCsvMain").href = S.csvUrl;

    if (r.mode === "taxid" || r.mode === "acc") {
      renderTaxidReport(r);
      return;
    }

    $("#repBody").innerHTML = seqs.map((seq, qi) => seqBlock(seq, qi, r)).join("")
      || `<div class="card"><div class="note">报告为空。</div></div>`;

    $("#comboWrap").innerHTML = renderCombos(r.combinations || []);

    $$("#repBody tr.hitrow").forEach(tr => {
      tr.onclick = (e) => { if (e.target.closest("a")) return; toggleDetail(tr); };
    });
    $$("#repBody [data-raw]").forEach(b => b.onclick = () => showRaw(b.dataset.raw));
    $$("#repBody [data-csv]").forEach(a => a.href = S.csvUrl);
  }

  // ---------------------------------------------------------------- 本地定位报告（TaxID / Accession）
  function fmtBp(n) {
    n = n || 0;
    return n >= 1e6 ? `${(n / 1e6).toFixed(2)} Mb` : `${Math.round(n / 1e3)} kb`;
  }

  function genomeModeTxt(t) {
    if (t.seq_type === "gene") return `特定基因 ${t.gene || ""}`.trim();
    if (t.seq_type === "acc") return "指定参考序列（accession）";
    const only = (t.chrom || "").trim() ? ` · 仅 ${t.chrom.trim()}` : "";
    if (t.genome_source === "accession") return `完整基因组（按 accession 直取${only}）`;
    if (t.genome_source === "assembly") {
      const st = t.genome_status;
      return "完整基因组（NCBI Assembly" + (st && st !== "Complete Genome" ? ` · ${st}` : "") + only + "）";
    }
    return "完整基因组（核酸库回退" + only + "）";
  }

  function renderTaxidReport(r) {
    const t = r.taxon || {};
    const refs = r.references || [];
    const combos = r.combinations || [];
    const seqs = r.sequences || [];
    const nHits = r.n_hits || 0;

    const modeTxt = genomeModeTxt(t);
    const isAcc = t.seq_type === "acc";
    const asmTxt = t.n_asm ? `（${t.n_asm} 个基因组）` : "";
    const headTxt = isAcc
      ? `指定参考序列 ${refs.length} 条（accession）`
      : `TaxID ${t.taxid || ""} · ${t.name || ""}（${t.rank || ""}） · ${modeTxt}`;
    $("#repMeta").textContent = headTxt;
    $("#repStat").textContent = `${refs.length} 条参考${asmTxt} · ${t.n_species || 0} 个物种 · ${nHits} 个命中` +
      (combos.length ? ` · ${combos.length} 个组合` : "");
    $("#repKpis").innerHTML = kpis([
      isAcc ? ["参考序列", refs.length, "指定 accession"] : [`TaxID ${t.taxid || "—"}`, t.name || "—", t.rank || ""],
      isAcc ? ["总长", fmtBp(t.n_bp), `${t.n_species || 0} 个物种`]
            : ["参考序列", refs.length, t.seq_type === "gene"
                ? `${t.n_species || 0} 个物种`
                : `${t.n_asm || refs.length} 个基因组`],
      ["命中", nHits, `${seqs.length} 条引探`],
      ["组合共定位", combos.length, "F+R+P"],
    ]);
    $("#repHint").innerHTML = `定位方式：<b>本地 IUPAC 匹配</b>（正 / 反链各找一次，允许错配 ≤ ${(r.options && r.options.mm) ?? "—"}）；` +
      `下方按参考序列给出 F / P / R 的逐位比对，反链行显示的是<b>与参考同向的反向互补序列</b>。`;
    if (nHits === 0 && t.seq_type === "gene") {
      $("#repHint").innerHTML += `<br><b style="color:#b7791f">没有命中：</b>请确认引物是否靶向「${_esc(t.gene || "")}」，或改用「完整基因组」。`;
    }

    const blocks = [taxonCard(r)];
    if (combos.length) {
      blocks.push(`<div class="card"><div class="comboTitle">🔗 组合共定位明细（${combos.length} 个）</div>
        <div class="mini" style="margin-bottom:6px">F(+) 与 R(−) 夹出扩增子，P(+) 落在中间。逐位比对中 <b>|</b> 表示匹配、<b>·</b> 表示错配；黄底为该位置与参考不一致。</div></div>`);
      combos.forEach((c, i) => blocks.push(comboDetail(c, i)));
    } else {
      blocks.push(`<div class="card"><div class="comboTitle">🔗 组合共定位明细</div>
        <div class="note">没有发现 F(+) 与 R(−) 夹持在同一参考上的组合；可查看下面的命中明细，或放宽错配 / 增加参考序列。</div></div>`);
    }
    blocks.push(`<details class="hitdetail" ${combos.length ? "" : "open"}>
      <summary>命中明细（按引物 / 探针，共 ${nHits} 条）</summary>
      <div style="margin-top:10px">${seqs.map((s, qi) => seqBlock(s, qi, r)).join("") || '<div class="note">无命中。</div>'}</div>
    </details>`);
    $("#repBody").innerHTML = blocks.join("");
    $("#comboWrap").innerHTML = renderTaxidCombos(combos);
    $$("#repBody tr.hitrow").forEach(tr => {
      tr.onclick = (e) => { if (e.target.closest("a")) return; toggleDetail(tr); };
    });
  }

  function taxonCard(r) {
    const t = r.taxon || {}, refs = r.references || [];
    const species = [...new Set(refs.map(x => x.species).filter(Boolean))];
    const showTax = refs.some(x => x.taxid);   // 多 TaxID 时单独出一列，单 taxid 不占版面
    const modeTxt = genomeModeTxt(t);
    const isAcc = t.seq_type === "acc";
    const title = isAcc
      ? `🧬 指定参考序列（${refs.length} 条 accession）`
      : `🧬 TaxID ${_esc(t.taxid)} · ${_esc(t.name)}（${_esc(t.rank)}） · ${_esc(modeTxt)}`;
    return `<div class="card"><div class="qtitle">${title}</div>
      <div class="mini">${refs.length} 条参考${t.n_asm ? ` / ${t.n_asm} 个基因组` : ""} · ${species.length} 个物种 · 总长 ${fmtBp(t.n_bp)} · ${isAcc ? `来源 ${_esc((t.acc_list || []).slice(0, 3).join("、"))}${(t.acc_list || []).length > 3 ? " 等" : ""}` : _esc(modeTxt)} · 定位允许错配 ≤ ${t.mm ?? "—"}</div>
      <div class="tbl-wrap" style="max-height:260px;overflow:auto;margin-top:8px"><table><thead><tr>
        <th style="width:34px">#</th><th style="width:120px">Accession</th>${showTax ? `<th style="width:74px">TaxID</th>` : ""}<th>物种 / 株</th>
        <th style="width:80px">长度</th><th>标题</th></tr></thead><tbody>` +
      refs.map((x, i) => `<tr><td>${i + 1}</td>
        <td><a class="mono" href="${x.assembly
          ? `https://www.ncbi.nlm.nih.gov/assembly/${encodeURIComponent(x.assembly)}`
          : `https://www.ncbi.nlm.nih.gov/nuccore/${encodeURIComponent(x.acc)}`}" target="_blank" rel="noopener">${_esc(x.acc)}</a>${x.assembly ? `<div class="mini">Assembly ${_esc(x.assembly)}${x.status ? ` · ${_esc(x.status)}` : ""}</div>` : ""}</td>
        ${showTax ? `<td class="mono">${_esc(x.taxid || "—")}</td>` : ""}<td>${_esc(x.organism || "—")}</td><td>${x.length} bp</td>
        <td><span class="mini">${_esc((x.title || "").slice(0, 80))}</span></td></tr>`).join("") +
      `</tbody></table></div></div>`;
  }

  const IUPAC_SETS = {
    A: "A", C: "C", G: "G", T: "T", U: "T",
    R: "AG", Y: "CT", S: "CG", W: "AT", K: "GT", M: "AC",
    B: "CGT", D: "AGT", H: "ACT", V: "ACG", N: "ACGT",
  };

  function baseMatch(q, r) {
    if (r === "N") return false;
    const sq = IUPAC_SETS[q], sr = IUPAC_SETS[r];
    if (!sq || !sr) return false;
    for (const ch of sq) if (sr.indexOf(ch) >= 0) return true;
    return false;
  }

  function rulerHtml(d) {
    const len = (d.ref_seq || "").length;
    if (!len) return "";
    const step = len <= 150 ? 50 : (len <= 400 ? 100 : 200);
    const first = Math.ceil(d.ref_start / step) * step;
    let labels = "";
    for (let p = first; p <= d.ref_end; p += step) {
      const off = p - d.ref_start;
      if (off < 0 || off >= len) continue;
      labels += `<span style="left:${off}ch">${p}</span>`;
    }
    return `<div class="aln-line ruler-line"><span class="aln-lab"></span><span class="ruler" style="width:${len}ch">${labels}</span></div>`;
  }

  function matchHtml(chars) {
    let s = "";
    for (let i = 0; i < chars.length; i++) {
      const ch = chars[i];
      if (ch === "|") s += '<span class="mk">|</span>';
      else if (ch === ":") s += '<span class="mk c">:</span>';
      else if (ch === "x") s += '<span class="mk x">x</span>';
      else s += " ";
    }
    return s;
  }

  function primerRowHtml(chars, roles, mmSet) {
    let s = "";
    for (let i = 0; i < chars.length; i++) {
      const ch = chars[i];
      if (ch === " ") { s += " "; continue; }
      const role = (roles[i] || "").toLowerCase();
      const cls = "pb " + (role === "p" ? "p" : (role === "r" ? "r" : "f")) + (mmSet.has(i) ? " mm" : "");
      s += `<span class="${cls}">${ch}</span>`;
    }
    return s;
  }

  function legendRow(r, d) {
    const L = (r.seq || "").length;
    const mm = r.mm || 0;
    const pct = L ? (((L - mm) / L) * 100).toFixed(1) : "0.0";
    const start = d.ref_start + r.start;
    const end = start + L - 1;
    const cls = r.role === "F" ? "f" : (r.role === "P" ? "p" : "r");
    return `<div class="leg-row ${cls}">
      <span class="leg-badge">${_esc(r.role)}</span>
      <b>${_esc(r.name || r.role)}</b>
      <span>· ${start}–${end}（${r.strand === "+" ? "+链" : "−链"}）</span>
      <span>· 错配 ${mm}</span>
      <span>· 匹配率 ${pct}%</span>
      ${r.strand === "-" ? '<span class="note">· 图中按反向互补（与参考同向）显示</span>' : ""}
      ${mm > 0 ? `<span class="chip-warn">有${mm}处错配</span>` : ""}
    </div>`;
  }

  function comboDetail(c, idx) {
    const d = c.detail;
    if (!d) return "";
    const ref = d.ref_seq || "";
    const n = ref.length;
    const pchars = new Array(n).fill(" ");
    const proles = new Array(n).fill("");
    const mchars = new Array(n).fill(" ");
    const mmSet = new Set();
    (d.rows || []).forEach(r => {
      for (let i = 0; i < r.seq.length; i++) {
        const p = r.start + i;
        if (p < 0 || p >= n) continue;
        const q = (r.seq[i] || "").toUpperCase();
        const rc = (ref[p] || "N").toUpperCase();
        pchars[p] = r.seq[i];
        proles[p] = r.role;
        if (q === rc) mchars[p] = "|";
        else if (baseMatch(q, rc)) mchars[p] = ":";
        else { mchars[p] = "x"; mmSet.add(p); }
      }
    });
    const refHtml = ref.split("").map(ch => `<span class="rb">${ch}</span>`).join("");
    const legends = (d.rows || []).map(r => legendRow(r, d)).join("");
    return `<div class="card combo-card" id="combo-${idx}">
      <div class="comboTitle">#${idx + 1} ${_esc(c.acc)} · ${_esc(c.sp || "")} · <b>${c.amp} bp</b></div>
      <div class="aln-dark">
        ${rulerHtml(d)}
        <div class="aln-line"><span class="aln-lab">参考</span><code class="aln-code">${refHtml}</code></div>
        <div class="aln-line"><span class="aln-lab">匹配</span><code class="aln-code">${matchHtml(mchars)}</code></div>
        <div class="aln-line"><span class="aln-lab">引物</span><code class="aln-code">${primerRowHtml(pchars, proles, mmSet)}</code></div>
      </div>
      <div class="aln-legend">${legends}</div>
    </div>`;
  }

  function renderTaxidCombos(combos) {
    if (!combos.length) {
      return `<div class="card"><div class="comboTitle">🔗 组合共定位分析</div>
        <div class="mini" style="margin-bottom:6px">没有发现 F(+) 与 R(−) 夹持在同一参考上的组合。</div></div>`;
    }
    let html = `<div class="card"><div class="comboTitle">🔗 组合共定位分析（F(+) + R(−) 夹持）</div>
      <div class="tbl-wrap" style="max-height:340px;overflow:auto;border:1px solid var(--line);border-radius:8px"><table><thead><tr>
      <th>#</th><th>Accession</th><th>物种</th><th>F (+) 位置</th><th>P (+) 位置</th><th>R (−) 位置</th><th>扩增子</th><th>判定</th>
      </tr></thead><tbody>`;
    combos.forEach((c, i) => {
      html += `<tr><td><a href="#combo-${i}">${i + 1}</a></td>
        <td>${_esc(c.acc || "")}</td><td>${_esc(c.sp || "—")}</td>
        <td>${posTxt(c.f.h)}</td><td>${c.p ? posTxt(c.p.h) : "—"}</td><td>${posTxt(c.r.h)}</td>
        <td><b>${c.amp} bp</b></td>
        <td>${c.full ? '<span class="badge" style="background:#1b7f4f">F+R+P ✓</span>' : '<span class="badge" style="background:#2e75b6">正反夹持</span>'}</td></tr>`;
    });
    html += `</tbody></table></div></div>`;
    return html;
  }

  function kpis(items) {
    return items.map(([k, v, u]) =>
      `<div class="kpi"><div class="v">${_esc(v)}</div><div class="k">${_esc(k)}</div>
        <div class="mini">${_esc(u)}</div></div>`).join("");
  }

  // KPI 与单机版一致：每个序列的首选命中摘要
  function reportKpis(seqs) {
    const items = [];
    seqs.forEach((s, i) => {
      const top = (s.hits || [])[0];
      items.push([
        `F${i + 1} ${_esc(s.name)}`,
        top ? `${_esc(top.sp || top.acc)}` : "无命中",
        top ? `${posTxt(top)} · ${strandTxt(top)}${top.mm != null ? ` · 错配 ${top.mm}` : ""}` : "",
      ]);
    });
    return items;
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
        <th style="width:34px">#</th><th style="width:132px">物种</th>
        <th style="width:112px">Accession</th><th style="width:110px">位置</th><th style="width:64px">链</th>
        <th style="width:64px">覆盖</th><th style="width:104px">一致性</th><th style="width:54px">错配</th>
        <th style="width:74px">E 值</th><th>描述</th>
      </tr></thead><tbody>${hits.map((h, hi) => hitRow(h, hi, qi)).join("")}</tbody></table></div>
      <div class="toolbar" style="margin-top:10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">
        <a class="btn btn-o btn-sm" data-csv="1">⬇ 导出 CSV</a>
        <button class="btn btn-o btn-sm" data-raw="${qi + 1}">查看原始 BLAST 输出</button>
        <span class="mini">点任意一行可展开该命中的比对细节与对应位置序列信息</span>
      </div>
    </div>`;
  }

  function hitRow(h, hi, qi) {
    const acc = h.acc || "";
    const pct = Number(h.ident_pct || 0);
    const mm = h.mm;
    return `<tr class="hitrow" data-q="${qi}" data-h="${hi}">
      <td>${hi + 1}</td>
      <td>${h.sp
        ? `<b class="ellip" title="${_esc(h.sp)}">${_esc(h.sp)}</b>`
        : '<span class="mini">—</span>'}</td>
      <td><a class="mono" href="https://www.ncbi.nlm.nih.gov/nuccore/${encodeURIComponent(acc)}"
             target="_blank" rel="noopener">${_esc(acc)}</a></td>
      <td><b>${posTxt(h)}</b>${h.span ? `<div class="mini">长 ${h.span[1] - h.span[0] + 1} nt${h.n_hsp > 1 ? ` · 另 ${h.n_hsp - 1} 段` : ""}</div>` : ""}</td>
      <td>${strandBadge(h)}</td>
      <td><b>${_esc(h.cov)}%</b></td>
      <td>${identBadge(h)}${h.ident ? ` <span class="mini">${h.ident[0]}/${h.ident[1]}</span>` : ""}</td>
      <td>${mm != null && mm >= 0
        ? `<b${mm >= 3 ? ' style="color:#c0392b"' : (mm >= 1 ? ' style="color:#b7791f"' : ' style="color:#1b7f4f"')}>${mm}</b>`
        : '—'}</td>
      <td class="mono">${fmtE(h.e)}</td>
      <td><span class="mini clamp2" title="${_esc(h.desc || "")}">${_esc((h.desc || "").slice(0, 80))}</span></td>
    </tr>`;
  }

  function posTxt(h) {
    if (!h.span) return "—";
    return `${h.span[0]}–${h.span[1]}`;
  }
  function strandTxt(h) {
    return h.strand === "-" ? "负链" : "正链";
  }
  function strandBadge(h) {
    return h.strand === "-"
      ? '<span class="chainbadge" style="background:#b06a1f">− 负链</span>'
      : '<span class="chainbadge" style="background:#1b7f4f">+ 正链</span>';
  }
  function identBadge(h) {
    const pct = Number(h.ident_pct || 0);
    const c = pct >= 99 ? "#1b7f4f" : (pct >= 95 ? "#2e75b6" : (pct >= 90 ? "#b7791f" : "#94a3b8"));
    return `<span class="idbadge" style="background:${c}">${pct}%</span>`;
  }

  function toggleDetail(tr) {
    const tb = tr.parentNode;
    const next = tr.nextElementSibling;
    if (next && next.classList.contains("detail")) {
      next.remove(); tr.classList.remove("sel"); return;
    }
    $$("tr.detail", tb).forEach(x => x.remove());
    $$("tr.sel", tb).forEach(x => x.classList.remove("sel"));
    tr.classList.add("sel");

    const seq = (S.rep && (S.rep.sequences || [])[Number(tr.dataset.q)]) || null;
    const hit = seq && (seq.hits || [])[Number(tr.dataset.h)];
    if (!hit) return;
    const align = (hit.raw && hit.raw.length) ? hit.raw.join("\n") : "（无比对细节）";
    const ctxHtml = renderContext(hit);
    const dtr = document.createElement("tr");
    dtr.className = "detail";
    dtr.innerHTML = `<td colspan="10">
      <b style="color:var(--navy1);font-size:13px">${_esc(hit.acc || "")}</b>
      ${hit.span ? `<span class="pill" style="margin-left:8px">位置 ${hit.span[0]}–${hit.span[1]}</span>` : ""}
      <span class="pill">${hit.strand === "-" ? "负链" : "正链"}</span>
      <span class="pill">一致性 ${hit.ident_pct || 0}%</span>
      <span class="pill">E 值 ${fmtE(hit.e)}</span>
      <div class="mini" style="margin:6px 0">${_esc(hit.def || "")}</div>
      <pre class="raw">${_esc(align)}</pre>
      <div style="margin-top:10px"><b style="color:var(--navy1);font-size:13px">📍 对应位置序列信息</b>${ctxHtml}</div>
    </td>`;
    tr.parentNode.insertBefore(dtr, next);
    try { dtr.scrollIntoView({ block: "nearest" }); } catch (e) {}
  }

  function renderContext(h) {
    const c = h.context;
    if (!c || !c.seq) return '<div class="mini" style="margin-top:6px">上下文序列获取失败（记录可能太大或不在线）</div>';
    const relStart = Math.max(h.span[0] - c.start, 0);
    const relEnd = Math.min(h.span[1] - c.start + 1, c.seq.length);
    const L = c.seq.slice(0, relStart);
    const M = c.seq.slice(relStart, relEnd);
    const R2 = c.seq.slice(relEnd);
    let html = `<div class="mini" style="margin:6px 0">基因组位置 ${c.start}–${c.end}（高亮 = 结合区 ${h.span[0]}–${h.span[1]}，两侧各 40 nt 侧翼）</div>`;
    html += `<div class="ctx"><span class="flank">${_esc(L)}</span><span class="core">${_esc(M)}</span><span class="flank">${_esc(R2)}</span></div>`;
    html += `<div class="mini">正链 5'→3' 结合区：<span class="mono">${_esc(M)}</span></div>`;
    if (h.strand === "-") {
      html += `<div class="mini">负链结合：你的序列 5'→3' 实际结合在互补链上 = 高亮区的反向互补：<span class="mono">${_esc(rc(M))}</span></div>`;
    }
    return html;
  }

  function rc(s) {
    const m = { A: "T", T: "A", G: "C", C: "G", U: "A", R: "N", Y: "N", N: "N" };
    return s.split("").reverse().map(c => m[c.toUpperCase()] || "N").join("");
  }

  // ---------------------------------------------------------------- 组合共定位
  function renderCombos(combos) {
    if (!combos.length) {
      return `<div class="card"><div class="comboTitle">🔗 组合共定位分析</div>
        <div class="mini" style="margin-bottom:6px">未发现多条序列命中同一基因组并构成「正链 + 负链」夹持结构——输入单条序列、或各序列命中不同基因组时无此项。组合检查只统计最优 HSP。</div></div>`;
    }
    let html = `<div class="card"><div class="comboTitle">🔗 组合共定位分析（同一基因组上多序列夹持 = 潜在扩增子）</div>`;
    html += `<div class="tbl-wrap" style="max-height:340px;overflow:auto;border:1px solid var(--line);border-radius:8px"><table><thead><tr>` +
      `<th>Accession</th><th>物种</th><th>正向序列位置（链）</th><th>反向序列位置（链）</th><th>夹在中间的序列</th><th>扩增子</th><th>判定</th>` +
      `</tr></thead><tbody>`;
    combos.forEach(w => {
      html += `<tr>` +
        `<td><a href="https://www.ncbi.nlm.nih.gov/nuccore/${encodeURIComponent(w.acc || "")}" target="_blank" rel="noopener">${_esc(w.acc || "")}</a></td>` +
        `<td>${w.sp ? `<b>${_esc(w.sp)}</b>` : "—"}</td>` +
        `<td>${_esc(qname(w.f.qi))} ${posTxt(w.f.h)} <span class="mini">(F${w.f.qi + 1}，${w.f.h.strand})</span></td>` +
        `<td>${_esc(qname(w.r.qi))} ${posTxt(w.r.h)} <span class="mini">(F${w.r.qi + 1}，${w.r.h.strand})</span></td>` +
        `<td>${w.p ? `${_esc(qname(w.p.qi))} ${posTxt(w.p.h)}` : '<span class="mini">—</span>'}</td>` +
        `<td><b>${w.amp} bp</b></td>` +
        `<td>${w.full
          ? '<span class="badge" style="background:#1b7f4f">F+R+P 共定位 ✓</span>'
          : '<span class="badge" style="background:#2e75b6">正反夹持（无内部序列）</span>'}</td>` +
        `</tr>`;
    });
    html += `</tbody></table></div>`;
    html += `<div class="mini" style="margin-top:6px">判定为「F+R+P 共定位」的记录：正向序列(+)、反向序列(−)、内部序列(+) 都落在同一条基因组的正确相对位置上，扩增子大小 = 反向序列末端 − 正向序列起点 + 1。</div></div>`;
    return html;
  }

  function qname(qi) {
    const r = S.rep && (S.rep.sequences || [])[qi];
    return r ? `「${r.name}」` : `序列${qi + 1}`;
  }

  // E 值格式照搬单机版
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
    $("#inMode").onchange = applyMode;
    $("#inSeqType").onchange = applySeqType;
    $("#btnExample").onclick = () => { $("#inSeq").value = SAMPLE; updateSeqStat(); };
    $("#btnClearSeq").onclick = () => { $("#inSeq").value = ""; updateSeqStat(); };
    $("#fileInput").onchange = (e) => {
      const f = e.target.files && e.target.files[0];
      if (!f) return;
      const isCsv = /\.csv$/i.test(f.name || "");
      const read = (enc) => new Promise((res) => {
        const fr = new FileReader();
        fr.onload = () => res(String(fr.result || ""));
        fr.onerror = () => res("");
        fr.readAsText(f, enc);
      });
      (async () => {
        let text = await read("UTF-8");
        if (text.indexOf("\uFFFD") >= 0) text = await read("GBK");   // 老 Excel 导出的 GBK 文件
        const csv = isCsv ? parsePrimerCsv(text) : null;
        if (csv) {
          $("#inSeq").value = csv.fasta;
          toast(`已识别 ${csv.sets} 套引物探针 → ${csv.count} 条序列`);
        } else {
          $("#inSeq").value = text;
          if (isCsv) toast("没找到 F_引物 / R_引物 表头，已按原文填入，请检查文件");
        }
        updateSeqStat();
        e.target.value = "";
      })();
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
