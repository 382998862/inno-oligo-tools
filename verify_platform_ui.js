#!/usr/bin/env node
/* 平台界面验收（CDP，零 npm 依赖）
 * 用法： node verify_platform_ui.js [admin密码] [截图输出目录]
 * 口令：优先命令行参数 → 项目根的口令留档文件（部署改密后不再有默认口令）
 * 覆盖：登录页 / 外壳菜单 / 工具门户 / CrossRx 工作区与重进 / 内嵌式工具 iframe /
 *       查看报告 / 我的任务列表与分组 / 设置页与角色权限 / 只读角色收敛 / 表单型工具 /
 *       运行期 JS 异常 / 截图落盘与帧唯一性
 */
"use strict";

const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const http = require("http");
const os = require("os");
const { spawn } = require("child_process");

const BASE = "http://127.0.0.1:8123";
const PORT = 9333;
const CHROME = "C:/Program Files/Google/Chrome/Application/chrome.exe";

// ---------------------------------------------------------------- 口令
let PWD = process.argv[2] || "";
if (!PWD) {
  try {
    const note = path.join(__dirname, "_admin_password_公网部署.txt");
    for (const line of fs.readFileSync(note, "utf-8").split(/\r?\n/)) {
      if (line.startsWith("密码：")) { PWD = line.split("：")[1].trim(); break; }
    }
  } catch (e) { /* ignore */ }
}
if (!PWD) { console.error("找不到管理员口令"); process.exit(1); }

const OUT = path.resolve(process.argv[3] || "_ui_shots");
fs.mkdirSync(OUT, { recursive: true });

// ---------------------------------------------------------------- 结果
const RESULTS = [];
function check(name, cond, detail) {
  RESULTS.push([name, !!cond, detail]);
  console.log((cond ? "  [PASS] " : "  [FAIL] ") + name + (detail ? "  -> " + detail : ""));
}
function summary() {
  const bad = RESULTS.filter(r => !r[1]);
  console.log("\n" + "=".repeat(60));
  console.log(bad.length ? `结果：${bad.length} 项失败` : "结果：全部通过");
  for (const [n, , d] of bad) console.log("  -", n, d ? `(${String(d).slice(0, 120)})` : "");
  console.log("截图目录:", OUT);
  console.log("=".repeat(60));
  process.exitCode = bad.length ? 1 : 0;
}

// ---------------------------------------------------------------- 小工具
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
function httpJson(m, u, b, tok) {
  return new Promise((res, rej) => {
    const x = new URL(u);
    const data = b ? JSON.stringify(b) : null;
    const headers = { "Content-Type": "application/json" };
    if (tok) headers["X-Auth-Token"] = tok;
    const r = http.request({
      hostname: x.hostname, port: x.port || 80, path: x.pathname + x.search,
      method: m, headers,
    }, rs => {
      let t = ""; rs.on("data", c => t += c);
      rs.on("end", () => { try { res(JSON.parse(t || "{}")); } catch (e) { res({}); } });
    });
    r.on("error", rej);
    if (data) r.write(data);
    r.end();
  });
}

let ws, seq = 0;
const pend = new Map();
function send(method, params) {
  return new Promise((res, rej) => {
    const id = ++seq;
    pend.set(id, { res, rej });
    ws.send(JSON.stringify({ id, method, params: params || {} }));
    setTimeout(() => { if (pend.has(id)) { pend.delete(id); rej(new Error("CDP 超时: " + method)); } }, 25000);
  });
}
async function ev(expr) {
  try {
    const r = await send("Runtime.evaluate", { expression: expr, returnByValue: true });
    return r.result ? r.result.value : "(无返回)";
  } catch (e) { return "(异常:" + e.message + ")"; }
}
async function txt(sel) {
  const v = await ev(`(document.querySelector(${JSON.stringify(sel)})||{}).innerText||""`);
  return String(v).replace(/\s+/g, " ").trim();
}
async function click(sel, wait) {
  const ok = await ev(`(()=>{const e=document.querySelector(${JSON.stringify(sel)});if(!e)return false;e.click();return true;})()`);
  await sleep(wait || 800);
  return ok;
}
const shotHashes = [];
let shotIdx = 0;
async function shot(name, unique = true) {
  const s = await send("Page.captureScreenshot", { format: "png", fromSurface: true });
  const buf = Buffer.from(s.data, "base64");
  fs.writeFileSync(path.join(OUT, name), buf);
  if (unique) shotHashes.push(crypto.createHash("md5").update(buf).digest("hex"));
  shotIdx++;
}

// ---------------------------------------------------------------- 主流程
(async function main() {
  const chrome = spawn(CHROME, [
    "--headless=new", "--disable-gpu", "--remote-debugging-port=" + PORT,
    // profile 目录按 pid 隔离：同一台机器上并发跑两次验收时不会互相抢 Chrome，
    // 也不会因为复用 profile 而偶发拿到上一个实例的页面（表现为莫名其妙的断言失败）
    "--user-data-dir=" + path.join(os.tmpdir(), "platform-ui-verify-" + process.pid),
    "--no-first-run", "--window-size=1560,1040", "--hide-scrollbars", "about:blank",
  ], { stdio: "ignore" });
  process.on("exit", () => { try { chrome.kill(); } catch (e) { /* 忽略 */ } });

  let target = null;
  for (let i = 0; i < 50; i++) {
    try {
      const l = await httpJson("GET", `http://127.0.0.1:${PORT}/json/list`);
      const pages = (l || []).filter(t => t.type === "page");
      if (pages.length) { target = pages[0]; break; }
    } catch (e) { /* Chrome 未就绪 */ }
    await sleep(300);
  }
  if (!target) { console.error("[X] 连不上 headless Chrome"); process.exit(1); }

  ws = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
  ws.onmessage = ev2 => {
    const m = JSON.parse(ev2.data);
    if (m.id && pend.has(m.id)) {
      const p = pend.get(m.id); pend.delete(m.id);
      m.error ? p.rej(m.error) : p.res(m.result);
    }
  };
  await send("Page.enable");
  await send("Runtime.enable");
  await send("Emulation.setDeviceMetricsOverride", { width: 1560, height: 1040, deviceScaleFactor: 1, mobile: false });
  // 每次导航都注入：①「新窗口打开」换成同页跳转（深链 /?tool=.. 可在同一 target 里连续断言）
  //               ② JS 异常采集器（第 12 节断言用）
  await send("Page.addScriptToEvaluateOnNewDocument", { source:
    "window.__jsErrors=[];" +
    "window.addEventListener('error',function(e){window.__jsErrors.push(String(e.message||e));});" +
    "window.addEventListener('unhandledrejection',function(e){window.__jsErrors.push('rejection:'+String(e.reason));});" +
    "window.open=function(u){location.href=String(u);return null;};" });

  const goto = async (url, wait) => {
    await send("Page.navigate", { url });
    await sleep(wait || 2000);
    // 强制重绘：headless 下不重排会反复截到同一张陈旧帧
    await send("Emulation.setDeviceMetricsOverride", { width: 1560, height: 1039, deviceScaleFactor: 1, mobile: false });
    await sleep(250);
    await send("Emulation.setDeviceMetricsOverride", { width: 1560, height: 1040, deviceScaleFactor: 1, mobile: false });
  };

  // 管理员令牌（供接口建号/清理用）
  const login = await httpJson("POST", BASE + "/api/auth/login", { username: "admin", password: PWD });
  check("管理员可登录（口令正确）", !!login.token, login.error || "ok");

  // ================================================== 1. 登录页
  console.log("== 1. 登录页 ==");
  await goto(BASE + "/login.html", 2500);
  const lt = await txt("title");
  check("登录页可打开（品牌为 Inno-Oligo）", /Inno-Oligo/.test(lt), lt);
  check("登录页含品牌标题与功能徽章",
    /分析平台/.test(await txt(".brand h1")) && Number(await ev("document.querySelectorAll('.brand .chip').length")) >= 3,
    await txt(".brand .sub"));
  await shot("01-login.png");

  // ================================================== 2. 登录进入外壳
  console.log("== 2. 登录进入外壳（左侧菜单） ==");
  await ev(`localStorage.setItem("crossrx_token", ${JSON.stringify(login.token)}); "ok"`);
  await goto(BASE + "/", 3200);
  const menuLinks = await ev("[...document.querySelectorAll('#menu a')].filter(a=>a.style.display!=='none').map(a=>a.dataset.v).join(',')");
  const meBox = await txt("#meBox");
  console.log("  菜单:", menuLinks, "· 用户区:", meBox);
  check("管理员菜单三项齐全", menuLinks === "tools,tasks,settings", menuLinks);
  check("用户区已渲染并显示角色名", /超级管理员|admin/.test(meBox || ""), meBox);
  await shot("02-shell-tools.png");

  // ================================================== 3. 分析工具门户
  console.log("== 3. 分析工具门户（工具卡片） ==");
  const cards = await ev("[...document.querySelectorAll('.tool-card')].map(c=>c.dataset.tid).join(',')");
  const cardN = (cards || "").split(",").filter(Boolean).length;
  console.log("  工具卡:", cards);
  check("工具门户已渲染出全部工具", cardN >= 8, "cards=" + cardN);
  check("包含内嵌式新工具", ["kmer_primer", "msa_rt_primer", "msa_primer_probe",
    "msa_box_design", "ppi_interference", "single_primer", "seq_taxid"]
    .every(t => (cards || "").includes(t)), cards);

  // ================================================== 4. CrossRx 工作区
  console.log("== 4. 进入 CrossRx 工作区 ==");
  await click('.tool-card[data-tid="crossrx"] [data-act="open"]', 4500);
  const crumb = await txt(".crumb");
  console.log("  面包屑:", crumb.slice(0, 90));
  check("进入工作区（面包屑含工具名）", /CrossRx|物种交叉/.test(crumb), crumb.slice(0, 80));
  check("外壳二级导航为空（工具无 nav）",
    Number(await ev("document.querySelectorAll('#toolHost #nav [data-v]').length")) === 0, "nav=0");
  const cfgReady0 = await ev(`(()=>{const v=document.querySelector('#view-config.on');
      return !!v && !!v.querySelector('#sub-seq') && !!v.querySelector('#paramsForm');})()`);
  check("配置页已激活且含序列输入与参数表单", cfgReady0 === true, `ready=${cfgReady0}`);
  const oligoRows = await ev("document.querySelectorAll('#tblOligos tbody tr').length");
  check("序列表已渲染", Number(oligoRows) > 0, "rows=" + oligoRows);
  await shot("03-crossrx-config.png");

  // 重进同一工具：页面片段不重建、脚本不重复执行（防重复绑事件）
  await click("#crumbBack", 2200);
  await click('.tool-card[data-tid="crossrx"] [data-act="open"]', 4500);
  const againRows = await ev("document.querySelectorAll('#tblOligos tbody tr').length");
  check("重进同一工具后配置页正常", Number(againRows) > 0, "rows=" + againRows);
  // 重进同一工具 = 同一页面同一状态，截图与 03 相同属预期，不参与唯一性比对
  await shot("04-crossrx-reopen.png", false);

  // ================================================== 4.5 内嵌式工具
  console.log("== 4.5 内嵌式工具（iframe 装原单文件应用） ==");
  const EMBED = [
    { tid: "kmer_primer",      title: /k-mer|引物/ },
    { tid: "ppi_interference", title: /干扰|引物/ },
    { tid: "single_primer",    title: /引物/ },
  ];
  await click("#crumbBack", 2200);   // 上一节停在 CrossRx 工作区，先回门户
  for (const e of EMBED) {
    await click(`.tool-card[data-tid="${e.tid}"] [data-act="open"]`, 4500);
    const embState = await ev(`(()=>{
        const f = document.querySelector('#toolHost #appFrame');
        if (!f) return 'no-iframe';
        const r = { src: (f.src||'').split('/').pop(), loaded: false, title: '' };
        try { r.loaded = !!f.contentWindow && f.contentDocument.readyState === 'complete';
              r.title = (f.contentDocument && f.contentDocument.title) || ''; } catch(err) { r.err = String(err); }
        return JSON.stringify(r);
      })()`);
    console.log(`  [${e.tid}] iframe:`, String(embState).slice(0, 100));
    const emb = JSON.parse(String(embState).startsWith("{") ? embState : "{}");
    check(`[${e.tid}] 内嵌工具装进了 iframe`, !!emb.src, embState);
    check(`[${e.tid}] iframe 里的原应用已加载且标题匹配`,
      emb.loaded === true && e.title.test(emb.title || ""), emb.title || "(空)");
    check(`[${e.tid}] 令牌已带到 iframe src 上`,
      await ev(`!!document.querySelector('#toolHost #appFrame') && /[?&](xauth|token)=/.test(document.querySelector('#toolHost #appFrame').src)`),
      "token-in-query");
    await shot(`05-embed-${e.tid}.png`);
    await click("#crumbBack", 2200);
  }

  // ================================================== 4.6 任务型工具（seq_taxid）
  console.log("== 4.6 任务型工具：序列物种基因识别（配置页 / 报告页） ==");
  await click('.tool-card[data-tid="seq_taxid"] [data-act="open"]', 4500);
  const sqReady = await ev(`JSON.stringify({
      on: !!document.querySelector('#view-config.on'),
      ta: !!document.querySelector('#inSeq'),
      db: document.querySelectorAll('#inDb option').length,
      run: !!document.querySelector('#btnRun'),
      sub: document.querySelectorAll('#nav button[data-sub]').length,
    })`);
  console.log("  配置页:", sqReady);
  const sq = JSON.parse(sqReady || "{}");
  check("任务型工具配置页渲染（序列输入 + 参数 + 开始按钮）",
    sq.on && sq.ta && sq.run && sq.db >= 10 && sq.sub === 3, sqReady);
  await click("#btnExample", 600);
  const sqStat = await txt("#seqStat");
  check("载入示例序列后有序列统计", /条序列/.test(sqStat || ""), sqStat);
  await click('#nav button[data-sub="report"]', 2800);
  const sqRep = await ev(`JSON.stringify({
      on: !!document.querySelector('#view-report.on'),
      hint: ((document.querySelector('#repHint') || {}).textContent || '').slice(0, 60),
      stat: (document.querySelector('#repStat') || {}).textContent || '',
      kpis: document.querySelectorAll('#repKpis .kpi').length,
      cols: document.querySelectorAll('#repBody table.hit-tbl thead th').length,
      rows: document.querySelectorAll('#repBody tr.hitrow').length,
    })`);
  console.log("  报告页:", sqRep);
  const sr = JSON.parse(sqRep || "{}");
  check("报告页可切换（无任务时给出提示而不是白屏）", sr.on === true && !!sr.hint, sr.hint);
  if (sr.rows > 0) {
    // 展示口径对齐线下单机版：KPI 四张 + 10 列表头 + 行内下钻
    check("报告 KPI 为单机版四张（Top1 物种 / 基因 / 一致性 / 涉及物种数）",
      sr.kpis === 4, "kpis=" + sr.kpis + " stat=" + sr.stat);
    check("命中表 10 列且口径同单机版（物种/基因/Accession/描述/覆盖率/一致性/E值/Bits/NCBI注释）",
      sr.cols === 10, "cols=" + sr.cols);
    const d0 = await ev(`(()=>{const t=document.querySelector('#repBody tr.hitrow'); if(!t) return 'no-row'; t.click(); return 'ok';})()`);
    await sleep(700);
    const detail = await ev(`JSON.stringify({
        n: document.querySelectorAll('#repBody tr.detail').length,
        pills: document.querySelectorAll('#repBody tr.detail .pill').length,
        pre: ((document.querySelector('#repBody tr.detail pre.raw') || {}).textContent || '').slice(0, 60),
      })`);
    console.log("  下钻:", detail);
    const dt = JSON.parse(detail || "{}");
    check("点命中行展开比对细节（3 个字段 pill + 深色比对块）",
      dt.n === 1 && dt.pills === 3 && /Score|Identities/.test(dt.pre || ""), detail.slice(0, 120));
    // 再点一次应收起
    await ev("(()=>{const t=document.querySelector('#repBody tr.sel'); if(t) t.click(); return true;})()");
    await sleep(400);
    check("再点一次收起该行",
      (await ev("document.querySelectorAll('#repBody tr.detail').length")) === 0, "collapsed");
  } else {
    console.log("  （当前暂无已完成任务，跳过 KPI/表头/下钻断言）");
  }
  await shot("05-task-tool-seq_taxid.png");
  const bad = await ev("JSON.stringify((window.__jsErrors||[]).slice(0,2))");
  check("任务型工具页面无 JS 异常", bad === "[]" || bad === "[]", bad);
  await click("#crumbBack", 2200);

  // ================================================== 6. 我的任务（统一列表 + 查看报告）
  console.log("== 6. 返回工具列表 → 我的任务（统一列表） ==");
  await click('#menu a[data-v="tasks"]', 2600);
  const kpis = await txt("#taskKpis");
  const listTxt = await txt("#tasksWrap");
  console.log("  任务 KPI:", kpis.slice(0, 90));
  check("我的任务页可用", /任务总数|已完成/.test(kpis || ""), kpis.slice(0, 80));
  check("统一任务列表已渲染", /查看报告|已完成|任务/.test(listTxt || ""), listTxt.slice(0, 80));

  // 专挑 CrossRx 那一行的「查看报告」（列表按时间倒序，最新一条可能是别的工具）
  await ev(`(()=>{const b=[...document.querySelectorAll('#tasksWrap [data-a="view"]')]
      .find(x=>x.dataset.t==='crossrx'); if(b){b.click(); return true;} return false;})()`);
  await sleep(4200);
  const repState = await ev(`JSON.stringify({
      reportOn: !!document.querySelector('#view-report.on'),
      reportVisible: (()=>{const e=document.querySelector('#view-report');return !!e && e.offsetParent!==null;})(),
      workspaceOn: !!document.querySelector('#view-workspace.on'),
      matrixRows: document.querySelectorAll('#matrixWrap tbody tr').length
    })`);
  console.log("  报告状态:", repState);
  const rs = JSON.parse(repState || "{}");
  check("查看报告：报告页已激活且可见（工作区没被关掉）",
    rs.reportOn === true && rs.reportVisible === true, repState);
  check("查看报告：矩阵已渲染出行", Number(rs.matrixRows) > 0, "rows=" + rs.matrixRows);
  await shot("06-crossrx-report.png");

  // ================================================== 7. 分组视图
  console.log("== 7. 我的任务（按工具分组视图） ==");
  await click('#menu a[data-v="tasks"]', 2600);   // 等列表视图先渲染完，避免两次 loadTasks 竞态
  await ev(`(()=>{const s=document.querySelector('#fView');if(s){s.value='group';s.dispatchEvent(new Event('change'));}return true;})()`);
  await sleep(2000);
  // 分组视图渲染在 #groupWrap（#tasksWrap 是统一列表的表体）
  const groupTxt = await txt("#groupWrap");
  const groupOn = await ev("document.querySelector('#tasksGroupCard').style.display !== 'none'");
  console.log("  分组:", groupTxt.slice(0, 160), "· 分组卡可见:", groupOn);
  check("分组视图已渲染", /共 \d+ 个|最近/.test(groupTxt || "") && groupOn === true,
    groupTxt.slice(0, 100));
  await shot("07-tasks-group.png");

  // ================================================== 8. 设置页
  console.log("== 8. 设置页（用户列表 + 审核列表 + 管理员功能） ==");
  const tmpName = "ui_" + Date.now().toString().slice(-6);
  const created = await httpJson("POST", BASE + "/api/admin/users",
    { username: tmpName, password: "UiTest12345", display_name: "界面验收临时用户",
      role: "analyst", status: "pending" }, login.token);
  const tmpUid = (created.user || {}).uid || "";
  check("可直接创建用户（绕过审核）", !!tmpUid, tmpUid || JSON.stringify(created).slice(0, 80));

  await click('#menu a[data-v="settings"]', 2000);
  const setKpis = await txt("#setKpis");
  const userTbl = await txt("#tblUsers");
  const pendTxt = await txt("#pendingWrap");
  console.log("  设置 KPI:", setKpis.slice(0, 80));
  check("设置页可用", /用户总数/.test(setKpis || ""), setKpis.slice(0, 60));
  check("用户列表已渲染", (userTbl || "").includes(tmpName), userTbl.slice(0, 80));
  check("待审核用户出现在审核区", (pendTxt || "").includes(tmpName), pendTxt.slice(0, 80));
  check("管理员操作按钮齐全（批准/拒绝/改角色/重置/删除）",
    /批准/.test(userTbl || "") && /拒绝/.test(userTbl || "") &&
    /改角色/.test(userTbl || "") && /重置密码/.test(userTbl || "") && /删除/.test(userTbl || ""),
    (userTbl.match(/✓ 批准[\s\S]{0,80}/) || [""])[0]);
  check("新建用户表单存在", (await ev("!!document.querySelector('#newForm')")) === true, "newForm");
  check("全平台任务（审计）区块存在", (await ev("!!document.querySelector('#admTool')")) === true, "admTool");
  await shot("08-settings.png");

  // ================================================== 9. 角色与权限（RBAC）
  console.log("== 9. 设置页 · 角色与权限（RBAC） ==");
  const rolesCard = await ev("(()=>{const c=document.querySelector('#cardRoles');return !!c && c.style.display!=='none';})()");
  const rolesTxt = await txt("#rolesWrap");
  const roleRows = await ev("document.querySelectorAll('#rolesWrap tr.role-row').length");
  console.log("  角色区块可见:", rolesCard, "· 角色行数:", roleRows);
  check("角色与权限区块可见", rolesCard === true, String(rolesCard));
  check("内置 4 角色都在表里", Number(roleRows) >= 4, "rows=" + roleRows);
  check("角色摘要含菜单/工具/权限三类信息",
    /分析工具/.test(rolesTxt || "") && /全部工具/.test(rolesTxt || "") && /启动任务/.test(rolesTxt || ""),
    (rolesTxt || "").slice(0, 100));
  await ev(`(()=>{const b=[...document.querySelectorAll('#rolesWrap [data-ra="edit"]')]
      .find(x=>x.dataset.rid==='analyst'); if(b) b.click(); return !!b;})()`);
  await sleep(700);
  const editor = await ev(`(()=>{
      const box = document.querySelector('#row_analyst .role-editor');
      if (!box) return 'no-editor';
      return JSON.stringify({
        menus: box.querySelectorAll('input[data-m]').length,
        tools: box.querySelectorAll('input[data-t]').length,
        perms: box.querySelectorAll('input[data-p]').length,
        allTools: !!box.querySelector('input[data-all]'),
        save: !!box.querySelector('[data-ra="save"]'),
      });
    })()`);
  console.log("  分析员编辑器:", editor);
  const ed = JSON.parse(editor === "no-editor" ? "{}" : (editor || "{}"));
  check("编辑器含菜单/工具/动作三类勾选 + 全部工具开关",
    Number(ed.menus) >= 3 && Number(ed.tools) >= 1 && Number(ed.perms) >= 5 && ed.allTools && ed.save,
    editor);
  await shot("09-roles.png");
  await ev(`(()=>{const b=[...document.querySelectorAll('#rolesWrap [data-ra="edit"]')]
      .find(x=>x.dataset.rid==='admin'); if(b) b.click(); return !!b;})()`);
  await sleep(500);
  const adminLocked = await ev(`(()=>{const box=document.querySelector('#row_admin .role-editor');
      if(!box) return 'no'; return !box.querySelector('[data-ra="save"]')
        && box.querySelectorAll('input:not([disabled])').length===0;})()`);
  check("管理员角色编辑器只读（防自锁）", adminLocked === true, String(adminLocked));

  // ================================================== 10. 换只读角色登录
  console.log("== 10. 换「只读」角色登录：菜单与工具按角色收敛 ==");
  const rbUser = "ui_rb_" + Date.now().toString().slice(-6);
  let rbUid = "";
  {
    const r = await httpJson("POST", BASE + "/api/admin/users",
      { username: rbUser, password: "RbTest12345", display_name: "界面验收·只读",
        role: "viewer", status: "active" }, login.token);
    rbUid = (r.user || {}).uid || "";
  }
  check("创建只读角色账号", !!rbUid, rbUid || "创建失败");
  const rbLogin = await httpJson("POST", BASE + "/api/auth/login", { username: rbUser, password: "RbTest12345" });
  check("只读账号可登录", !!rbLogin.token, rbLogin.error || "ok");
  check("只读账号角色=viewer 且无 settings 菜单",
    rbLogin.role === "viewer" && !(rbLogin.menus || []).includes("settings"),
    `role=${rbLogin.role} menus=${JSON.stringify(rbLogin.menus)}`);

  await ev(`localStorage.setItem("crossrx_token", ${JSON.stringify(rbLogin.token)}); "ok"`);
  await goto(BASE + "/", 3200);
  const rbMenu = await ev("[...document.querySelectorAll('#menu a')].filter(a=>a.style.display!=='none').map(a=>a.dataset.v).join(',')");
  const rbMe = await txt("#meBox");
  const rbCards = await ev("[...document.querySelectorAll('.tool-card')].map(c=>c.dataset.tid).join(',')");
  console.log("  只读可见菜单:", rbMenu, "· 用户区:", rbMe);
  console.log("  只读可见工具:", rbCards);
  check("只读角色看不到「设置」菜单", !/(^|,)settings(,|$)/.test(rbMenu || ""), rbMenu);
  check("只读角色菜单只剩 分析工具/我的任务", rbMenu === "tools,tasks", rbMenu);
  // 门户卡片顺序 = 注册表扫描顺序，与角色清单顺序无关，按集合比对
  const rbWant = (rbLogin.tools && rbLogin.tools !== "*") ? [...rbLogin.tools].sort().join(",") : "";
  const rbGot = (rbCards || "").split(",").filter(Boolean).sort().join(",");
  check("只读角色只看到被授权的工具", rbGot === rbWant, `实际=${rbGot} 期望=${rbWant}`);
  check("用户区显示角色名", /只读/.test(rbMe || ""), rbMe);
  await shot("10-role-viewer-tools.png");

  await click('.tool-card[data-tid="crossrx"] [data-act="open"]', 4500);
  const notice = await txt("#permNotice");
  const runDisabled = await ev("(()=>{const b=document.querySelector('#btnRun');return !!b && b.disabled;})()");
  const saveDisabled = await ev("(()=>{const b=document.querySelector('#btnSaveOligos');return !!b && b.disabled;})()");
  const cfgReady = await ev("!!document.querySelector('#view-config.on') && !!document.querySelector('#tblOligos') && !!document.querySelector('#layersBox')");
  console.log("  受限提示:", (notice || "").slice(0, 130));
  check("受限角色看到权限说明条", /受限模式/.test(notice || ""), (notice || "").slice(0, 80));
  check("启动评估按钮被禁用", runDisabled === true, String(runDisabled));
  check("保存配置按钮被禁用", saveDisabled === true, String(saveDisabled));
  check("受限角色仍能正常查看配置页（不是白屏）", cfgReady === true, `ready=${cfgReady}`);
  await shot("11-role-viewer-workspace.png");

  await ev(`localStorage.setItem("crossrx_token", ${JSON.stringify(login.token)}); "ok"`);
  await goto(BASE + "/", 3200);
  const backAdmin = await ev("[...document.querySelectorAll('#menu a')].filter(a=>a.style.display!=='none').map(a=>a.dataset.v).join(',')");
  check("切回管理员后菜单恢复三项", backAdmin === "tools,tasks,settings", backAdmin);

  // ================================================== 11. 表单型工具
  console.log("== 11. 表单型工具（外壳自动生成参数表单） ==");
  await click('.tool-card[data-tid="example"] [data-act="open"]', 4500);
  const fields = await ev("document.querySelectorAll('#formToolBody label').length");
  const hasSeq = await ev("!!document.querySelector('#formToolBody textarea, #formToolBody input[type=text]')");
  const hasRun = await ev("!!document.querySelector('#btnFormRun')");
  console.log("  自动生成字段数:", fields);
  check("表单型工具自动生成参数表单", Number(fields) >= 3, "fields=" + fields);
  check("含序列输入域与运行按钮", hasSeq === true && hasRun === true, `textarea=${hasSeq} run=${hasRun}`);
  await shot("12-form-tool.png");

  // ================================================== 12. 运行期 JS 报错
  console.log("== 12. 运行期 JS 报错 ==");
  const jsErrors = await ev("JSON.stringify(window.__jsErrors || [])");
  let errArr = [];
  try { errArr = JSON.parse(jsErrors || "[]"); } catch (e) { errArr = [String(jsErrors)]; }
  check("无未捕获 JS 异常", errArr.length === 0, errArr.slice(0, 3).join(" | ") || "clean");

  // 清理验收账号
  if (tmpUid) {
    const del1 = await httpJson("DELETE", BASE + "/api/admin/users/" + tmpUid + "?purge=1", null, login.token);
    check("清理界面验收临时用户", !!(del1 && del1.ok), JSON.stringify(del1).slice(0, 100));
  }
  if (rbUid) {
    const del2 = await httpJson("DELETE", BASE + "/api/admin/users/" + rbUid + "?purge=1", null, login.token);
    check("清理只读角色验收账号", !!(del2 && del2.ok), JSON.stringify(del2).slice(0, 100));
  }

  // ================================================== 13. 截图落盘与帧唯一性
  console.log("== 13. 截图落盘与帧唯一性 ==");
  const files = fs.readdirSync(OUT).filter(f => f.endsWith(".png"));
  const sizes = files.map(f => fs.statSync(path.join(OUT, f)).size);
  check("截图全部落盘且非空", files.length === shotIdx && sizes.every(s => s > 1000),
    `${files.length}/${shotIdx} 张`);
  const uniq = new Set(shotHashes).size;
  check("各视图截图为不同帧（防陈旧合成帧）", uniq === shotHashes.length,
    `${uniq}/${shotHashes.length} 张互不相同`);

  summary();
  try { chrome.kill(); } catch (e) { /* 忽略 */ }
  setTimeout(() => process.exit(process.exitCode || 0), 300);
})().catch(e => {
  console.error("[X] 验收脚本异常：", e && e.message);
  summary();
  process.exit(1);
});
