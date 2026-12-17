/* 序列截取（任务版）· 工具前端
 * 契约： window.InnoTool = { id, mount(host, shell), unmount(), showRun(runId, opts), goView(v) }
 * 职责：配置页（来源 + 坐标区间）→ 提交服务端任务 → 轮询进度 → 渲染截取结果。
 */
(function () {
  "use strict";

  const TID = "seq_extract";
  const SAMPLE = ">demo1 示例序列（200 bp）\n" +
    "ATGCGTACGTAGCTAGCTAGCATCGATCGATCGTAGCTAGCATCGATCGTAGCTAGCTAGCATCGATCGATCGATCGATCGTAGCTAGCTAGCATCGATCGTAGCTAGCATCGATCGATCGATCGATCGTAGCTAGCATCGATCGATCGTAGCTAGCTAGCATCGATCGATCG\n" +
    ">demo2 示例序列（120 bp）\n" +
    "TTGACCGTAAACCGTTAGGCATGCATCGGATCAGCTAGCTAGCATCGATCGATCGTAGCTAGCATCGATCGATCGTAGCTAGCTAGCATCGATCGATCG";

  let _api = async () => ({ ok: false, error: "外壳尚未就绪" });
  let _withToken = (u) => u;
  let _esc = (s) => String(s == null ? "" : s);
  let _hasPerm = () => true;
  let _toast = null;
  const _noop = () => {};

  const S = { runId: "", timer: null, rep: null, lastRunId: "", man: null };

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
  function mode() { return $("#inMode").value || "accession"; }

  function syncMode() {
    const m = mode();
    $("#boxAccession").style.display = m === "accession" ? "" : "none";
    $("#boxPaste").style.display = m === "paste" ? "" : "none";
    updateSrcStat();
  }

  function fillForm(cfg) {
    cfg = cfg || {};
    $("#inMode").value = cfg.source_mode || "accession";
    $("#inAcc").value = cfg.accessions || "";
    $("#inSeq").value = cfg.seq_text || "";
    $("#inRegions").value = cfg.regions || "";
    $("#inStyle").value = cfg.coord_style || "1closed";
    $("#inFlank").value = (cfg.flank == null ? 0 : cfg.flank);
    $("#inCase").value = cfg.case || "keep";
    $("#inWrap").value = String(cfg.unwrap == null ? 60 : cfg.unwrap);
    $("#inApiKey").value = cfg.api_key || "";
    syncMode();
  }

  function updateSrcStat() {
    const el = $("#srcStat");
    if (!el) return;
    if (mode() === "accession") {
      const n = ($("#inAcc").value || "").split(/[\s,;、，；]+/).filter(Boolean).length;
      const regs = countRegions();
      el.textContent = n ? `${n} 个 accession · ${regs} 个区间 → ${n * regs} 段` : "尚未填写 accession";
    } else {
      const v = ($("#inSeq").value || "").trim();
      const recs = v ? (v.includes(">") ? v.split("\n").filter(l => l.trim().startsWith(">")).length : 1) : 0;
      const bp = v.replace(/>[^\n]*/g, "").replace(/[^A-Za-z]/g, "").length;
      const regs = countRegions();
      el.textContent = recs ? `${recs} 条序列 · ${bp} bp · ${regs} 个区间 → ${recs * regs} 段` : "尚未粘贴序列";
    }
  }

  function countRegions() {
    const t = ($("#inRegions").value || "").trim();
    if (!t) return 0;
    return t.split(/[\n,;、，；]+/).map(x => x.trim()).filter(Boolean).length;
  }

  function collect() {
    return {
      source_mode: mode(),
      accessions: ($("#inAcc").value || "").trim(),
      seq_text: $("#inSeq").value || "",
      regions: ($("#inRegions").value || "").trim(),
      coord_style: $("#inStyle").value || "1closed",
      flank: parseInt($("#inFlank").value || "0", 10) || 0,
      case: $("#inCase").value || "keep",
      unwrap: String($("#inWrap").value || "60"),
      api_key: ($("#inApiKey").value || "").trim(),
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
    if (cfg.source_mode === "accession" && !cfg.accessions) return toast("请先填写 NCBI accession");
    if (cfg.source_mode === "paste" && !cfg.seq_text.trim()) return toast("请先粘贴序列或上传 .fa 文件");
    if (!cfg.regions) return toast("请先填写坐标区间，例如 100-200");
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
            toast("任务结束：" + (st.message || st.status));
            S.runId = st.run_id;
            loadReport(S.runId);
          }
        }
      }, 2000);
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
      $("#jobsWrap").innerHTML = `<div class="note">还没有任务。到「① 配置」填好来源与区间后点「提交截取」。</div>`;
      $("#runLog").textContent = "—";
      return;
    }
    S.runId = st.run_id;
    S.lastRunId = st.run_id;
    const total = st.total || 0, done = st.done || 0;
    $("#runStat").textContent = `#${st.run_id} · ${st.status} · ${done}/${total}` +
      (st.error ? ` · ${st.error} 段失败` : "");
    $("#runBar").style.width = total ? Math.round(done / total * 100) + "%" : "3%";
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
      <th style="width:40px">#</th><th>来源 · 区间</th><th style="width:90px">状态</th>
      <th style="width:90px">已用时</th><th style="width:90px">长度(bp)</th><th>备注</th></tr></thead><tbody>` +
      jobs.map((j, i) => `<tr>
        <td>${i + 1}</td>
        <td class="mono" style="font-size:12px">${_esc(j.name || "")}</td>
        <td>${statusBadge(j.status)}</td>
        <td class="mono">${j.elapsed ? Math.round(j.elapsed) + "s" : "—"}</td>
        <td class="mono">${j.n_hits || 0}</td>
        <td class="mini" style="color:var(--sub)">${_esc((j.message || "").slice(0, 80))}</td>
      </tr>`).join("") + "</tbody></table>";
  }

  function statusBadge(s) {
    const map = {
      queued: ["排队", "b-none"], running: ["进行中", "b-pend"], done: ["完成", "b-pair"],
      error: ["失败", "b-chain"],
    };
    const v = map[s] || [s || "-", "b-none"];
    return `<span class="badge ${v[1]}">${_esc(v[0])}</span>`;
  }

  // ---------------------------------------------------------------- 报告
  async function loadReport(runId) {
    const rid = runId || S.runId || "";
    const r = await api(`/api/tools/${TID}/report` + (rid ? `?run_id=${encodeURIComponent(rid)}` : ""));
    if (!r || !r.ok) {
      S.rep = null;
      $("#repKpis").innerHTML = "";
      $("#repMeta").textContent = "";
      $("#repStat").textContent = "";
      $("#repHint").textContent = (r && r.error) || "还没有可查看的结果：先提交一次截取，或到「我的任务」点某次任务的「查看报告」。";
      $("#srcWrap").innerHTML = "";
      $("#repBody").innerHTML = "";
      updateLinks(null);
      return;
    }
    if (r.run_id) S.runId = r.run_id;
    S.rep = r;
    renderReport(r);
    updateLinks(r);
  }

  function renderReport(r) {
    const opt = r.options || {};
    const res = r.results || [];
    const okN = r.n_ok || res.filter(x => !x.error).length;
    const errN = r.n_err || res.filter(x => x.error).length;
    const bp = r.total_bp || res.reduce((a, x) => a + (x.len || 0), 0);
    const modeTxt = opt.source_mode === "accession" ? "NCBI accession" : "本地序列";

    $("#repStat").textContent = `#${S.runId}`;
    $("#repMeta").textContent = `${modeTxt} · ${opt.n_sources || 0} 个来源 × ${opt.n_regions || 0} 个区间` +
      (opt.flank ? ` · 两端延伸 ${opt.flank} bp` : "") +
      (opt.coord_style === "0half" ? " · 0-based 半开坐标" : " · 1-based 闭区间");

    $("#repKpis").innerHTML = [
      ["成功段数", okN, ""],
      ["失败段数", errN, ""],
      ["来源数", (r.sources || []).length, ""],
      ["输出总碱基", bp, " bp"],
    ].map(([t, v, u]) => `<div class="kpi"><div class="t">${t}</div><div class="v">${v}<span class="mini">${u}</span></div></div>`).join("");

    const errs = res.filter(x => x.error).map(x => `${x.src} · ${x.region}：${x.error}`);
    $("#repHint").textContent = errs.length
      ? ("有 " + errs.length + " 段失败 —— " + errs.slice(0, 3).join("；") + (errs.length > 3 ? " …" : ""))
      : (okN ? "全部成功。点下方任意一行可展开完整序列并复制。" : "");

    // 来源表
    const srcs = r.sources || [];
    $("#srcWrap").innerHTML = srcs.length
      ? `<table><thead><tr><th style="width:200px">来源</th><th style="width:110px">全长(bp)</th>
         <th style="width:90px">类型</th><th>描述</th></tr></thead><tbody>` +
        srcs.map(s => `<tr>
          <td class="mono">${_esc(s.name)}</td>
          <td class="mono">${s.length || "—"}</td>
          <td>${s.from === "ncbi" ? "NCBI" : "本地"}</td>
          <td class="mini" title="${_esc(s.desc)}">${_esc(s.desc || "")}</td>
        </tr>`).join("") + "</tbody></table>"
      : `<div class="note">无来源信息。</div>`;

    // 每段结果表
    const rows = res.map((x, i) => {
      const coord = x.start ? `${x.start}-${x.end}` : "—";
      const strand = x.strand === "-" ? `<span class="strand minus">−</span>` : `<span class="strand plus">+</span>`;
      const preview = x.error ? "" : (x.seq || "").slice(0, 40) + ((x.seq || "").length > 40 ? "…" : "");
      return `<tr class="rrow" data-i="${i}">
        <td>${i + 1}</td>
        <td class="mono ellip" title="${_esc(x.src)}">${_esc(x.src)}</td>
        <td class="mono">${_esc(x.region || "")}</td>
        <td class="mono">${coord}</td>
        <td>${x.error ? "—" : strand}</td>
        <td class="mono">${x.error ? "—" : (x.len || 0)}</td>
        <td class="mono mini">${_esc(preview)}</td>
      </tr>` +
      `<tr class="detail" data-d="${i}" style="display:none"><td colspan="7"></td></tr>`;
    }).join("");

    $("#repBody").innerHTML = `<table class="r-tbl"><thead><tr>
      <th style="width:40px">#</th><th style="width:180px">来源</th><th style="width:110px">区间</th>
      <th style="width:120px">坐标</th><th style="width:60px">链</th><th style="width:80px">长度</th>
      <th>序列预览</th></tr></thead><tbody>${rows}</tbody></table>`;

    $$("#repBody tr.rrow").forEach(tr => {
      tr.onclick = () => toggleRow(parseInt(tr.dataset.i, 10));
    });
  }

  function toggleRow(i) {
    const r = (S.rep && S.rep.results && S.rep.results[i]) || null;
    if (!r) return;
    const tr = $(`#repBody tr.rrow[data-i="${i}"]`);
    const det = $(`#repBody tr.detail[data-d="${i}"]`);
    if (!tr || !det) return;
    const open = det.style.display !== "none";
    $$("#repBody tr.detail").forEach(x => { x.style.display = "none"; });
    $$("#repBody tr.rrow").forEach(x => x.classList.remove("sel"));
    if (open) return;

    tr.classList.add("sel");
    det.style.display = "";
    const cell = det.querySelector("td");
    if (r.error) {
      cell.innerHTML = `<div class="err">✕ ${_esc(r.error)}</div>`;
      return;
    }
    const seq = r.seq || "";
    cell.innerHTML =
      `<div class="toolbar" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:8px">
         <span class="note">${_esc(r.src)} · <b>${_esc(r.label)}</b> · ${seq.length} bp` +
      (r.src_len ? ` · 来源全长 ${r.src_len} bp` : "") + `</span>
         <span style="flex:1"></span>
         <button class="btn btn-o btn-sm" data-copy="1">复制序列</button>
         <button class="btn btn-o btn-sm" data-copyfa="1">复制 FASTA</button>
       </div>
       <pre class="seqbox2">${_esc(wrapText(seq, 60))}</pre>`;
    const copyBtn = cell.querySelector('[data-copy]');
    if (copyBtn) copyBtn.onclick = (e) => { e.stopPropagation(); copyText(seq); };
    const copyFaBtn = cell.querySelector('[data-copyfa]');
    if (copyFaBtn) copyFaBtn.onclick = (e) => {
      e.stopPropagation();
      copyText(fastaText([r]));
    };
  }

  function wrapText(s, w) {
    if (!w) return s;
    const out = [];
    for (let i = 0; i < s.length; i += w) out.push(s.slice(i, i + w));
    return out.join("\n");
  }

  function fastaText(list) {
    return list.filter(r => !r.error && r.seq).map(r => {
      const head = `>${r.src}:${r.start}-${r.end}(${r.strand}) len=${r.len}` +
        (r.src_desc ? " " + r.src_desc.slice(0, 90) : "");
      return head + "\n" + wrapText(r.seq, 60);
    }).join("\n");
  }

  async function copyText(t) {
    try {
      await navigator.clipboard.writeText(t);
      toast("已复制 " + t.length + " 字符");
    } catch (e) {
      const ta = document.createElement("textarea");
      ta.value = t; ta.style.cssText = "position:fixed;left:-9999px";
      document.body.appendChild(ta); ta.select();
      try { document.execCommand("copy"); toast("已复制 " + t.length + " 字符"); }
      catch (e2) { toast("复制失败，请手动选择"); }
      ta.remove();
    }
  }

  // ---------------------------------------------------------------- 下载
  function updateLinks(r) {
    const rid = (r && r.run_id) || S.runId || "";
    if (!rid) { updateMainLinks(); return; }
    const q = `?run_id=${encodeURIComponent(rid)}`;
    $("#dlFasta").href = "javascript:void(0)";
    $("#dlCsv").href = withToken(`/api/tools/${TID}/report.csv${q}`);
    $("#dlFasta").onclick = (e) => { e.preventDefault(); downloadFasta(rid); };
  }

  function updateMainLinks() {
    const rid = S.lastRunId || S.runId || "";
    if (!rid) { $("#dlFastaMain").removeAttribute("href"); $("#dlCsvMain").removeAttribute("href"); return; }
    $("#dlFastaMain").href = "javascript:void(0)";
    $("#dlFastaMain").onclick = (e) => { e.preventDefault(); downloadFasta(rid); };
    $("#dlCsvMain").href = withToken(`/api/tools/${TID}/report.csv?run_id=${encodeURIComponent(rid)}`);
  }

  async function downloadFasta(rid) {
    const r = await api(`/api/tools/${TID}/x/fasta?run_id=${encodeURIComponent(rid)}`);
    if (!r || !r.ok) return toast("下载失败：" + ((r && r.error) || "没有可导出的 FASTA"));
    const blob = new Blob([r.text || ""], { type: "text/plain;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = (r.name || "seq_extract.fasta");
    document.body.appendChild(a); a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
  }

  // ---------------------------------------------------------------- 事件绑定
  function bind() {
    $("#inMode").onchange = syncMode;
    $("#inAcc").oninput = updateSrcStat;
    $("#inSeq").oninput = updateSrcStat;
    $("#inRegions").oninput = updateSrcStat;
    $("#btnRun").onclick = startRun;
    $("#btnStop").onclick = stopRun;

    $("#btnExample").onclick = () => {
      $("#inSeq").value = SAMPLE;
      $("#inRegions").value = "1-30\n100-150 rc";
      updateSrcStat();
      toast("已载入示例：2 条序列 + 2 个区间");
    };
    $("#btnClearSeq").onclick = () => { $("#inSeq").value = ""; updateSrcStat(); };
    $("#btnCopyAll").onclick = () => {
      const list = ((S.rep && S.rep.results) || []).filter(r => r.seq);
      if (!list.length) return toast("还没有可复制的结果");
      copyText(fastaText(list));
    };
    $("#fileInput").onchange = (e) => {
      const f = e.target.files && e.target.files[0];
      if (!f) return;
      const fr = new FileReader();
      fr.onload = () => {
        $("#inSeq").value = String(fr.result || "");
        $("#inMode").value = "paste";
        syncMode();
        toast("已读入 " + f.name);
      };
      fr.readAsText(f);
    };
  }

  // ---------------------------------------------------------------- 生命周期
  let _mounted = false;
  async function mount(host, shell) {
    bindShell(shell);
    if (_mounted) return;
    _mounted = true;
    bind();
    updateMainLinks();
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
      updateMainLinks();
    },
    goView,
  };
})();
