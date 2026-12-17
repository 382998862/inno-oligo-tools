# -*- coding: utf-8 -*-
"""序列比对 · 物种/基因识别 —— 平台任务版适配器。

与"浏览器直连版"（web/app.html）的关系
------------------------------------------------
原单文件工具在浏览器里直连 EBI/NCBI，快但**没有任务记录**：关掉页面结果就没了。
这里把它做成**平台任务**：提交后写入「我的任务」，跑完点「查看报告」看结果、导 CSV。
算法口径与原工具完全一致（同一套 EBI 参数、同一套文本解析、同一套注释匹配）：

  1) 比对：EBI Job Dispatcher `ncbiblast`（NCBI BLAST+ blastn，库为 ENA/EMBL 镜像）
     POST /run          {email, program=blastn, stype=dna, database, sequence,
                         exp, alignments, scores, gapalign=true, align=0}
     GET  /status/{id}  轮询 QUEUED → RUNNING → FINISHED
     GET  /result/{id}/out   取文本格式 BLAST 输出（与原工具同格式）
  2) 解析：逐 hit 取 accession / 描述 / bits / E 值 / 一致性 / Query-Sbjct 区间
     → 合并区间算覆盖度；`OS=` / `GN=` 先做物种与基因的粗猜
  3) 注释：NCBI E-utilities
     esummary（25 条/请求）→ organism / taxid / strain
     efetch rettype=ft（5 条/请求）→ 特征表，用 Sbjct 区间与 gene/CDS 特征求交集精确定位基因

设计要点
------------------------------------------------
* **绝不在事件循环里做网络 I/O**：整个流程丢进 `asyncio.to_thread`，
  否则一次 5 分钟的 BLAST 会把整个平台的 HTTP 服务卡死。
* 支持协作式中断：轮询间隙检查 `ctx.is_cancelled()`，停止后立刻停手。
* 原始 BLAST 输出按序列落盘（raw_1.txt…），报告页可回看，不用重跑。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

from engine.tools import RunContext, ToolBase, ToolError

EBI = "https://www.ebi.ac.uk/Tools/services/rest/ncbiblast"
ESUMMARY = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
EFETCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"

UA = "Inno-Oligo-SeqTaxid/2.0 (internal research tool)"
MAX_SEQ = 5                     # 与原工具一致：一次最多 5 条
POLL_INTERVAL = 5.0             # 轮询间隔（秒）
POLL_TIMEOUT = 60 * 45          # 单条序列最长等待 45 分钟
NCBI_GAP = 0.35                 # NCBI 无 key 限 3 req/s，批次之间留点间隔
BATCH_SUMMARY = 25
BATCH_FEATURE = 5

# EBI ncbiblast 的合法库名（照搬原工具的取值；写错会直接被 EBI 判 400）
DATABASES = [
    ("em_all", "ENA 全库（≈NCBI nt，最全，较慢）"),
    ("em_vrl", "病毒 Viruses"),
    ("em_pro", "原核 Prokaryotes"),
    ("em_fun", "真菌 Fungi"),
    ("em_pln", "植物 Plants"),
    ("em_hum", "人类 Human"),
    ("em_mam", "哺乳动物 Mammals"),
    ("em_vrt", "脊椎动物 Vertebrates"),
    ("em_inv", "无脊椎 Invertebrates"),
    ("em_rod", "啮齿类 Rodents"),
    ("em_phg", "噬菌体 Phage"),
    ("em_syn", "人工合成 Synthetic"),
    ("em_cds", "编码序列 CDS（全类群）"),
    ("em_rrna", "核糖体 RNA（16S/18S 等）"),
]
DB_VALUES = {v for v, _ in DATABASES}
DEFAULT_DB = "em_all"


# ================================================================ HTTP 小工具

def _ctx_ssl() -> ssl.SSLContext:
    return ssl.create_default_context()


def _explain_http_error(e: urllib.error.HTTPError) -> str:
    """把 EBI/NCBI 的错误说明挖出来——只报 "HTTP 400" 等于没说，用户没法自助排查。"""
    try:
        body = e.read().decode("utf-8", "replace")
    except Exception:
        body = ""
    m = re.search(r"<description>([\s\S]*?)</description>", body or "")
    msg = re.sub(r"\s+", " ", m.group(1)).strip() if m else (body or "").strip()[:200]
    return f"HTTP {e.code}" + (f"：{msg}" if msg else "")


def _open(req: urllib.request.Request, timeout: float) -> bytes:
    """带一次"关校验"重试的请求：本机走代理时偶发吊销检查失败（CRYPT_E_REVOCATION_OFFLINE），
    云上不需要。只在这一种失败上降级重试，其他错误照常抛出。"""
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ctx_ssl()) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        raise ToolError(_explain_http_error(e))
    except urllib.error.URLError as e:
        msg = str(getattr(e, "reason", e))
        if "CERT" not in msg.upper() and "SSL" not in msg.upper():
            raise
        insecure = ssl.create_default_context()
        insecure.check_hostname = False
        insecure.verify_mode = ssl.CERT_NONE
        req2 = urllib.request.Request(req.full_url, data=req.data,
                                      headers=dict(req.headers), method=req.get_method())
        with urllib.request.urlopen(req2, timeout=timeout, context=insecure) as r:
            return r.read()


def _get(url: str, timeout: float = 60) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    return _open(req, timeout).decode("utf-8", "replace")


def _post_form(url: str, fields: dict, timeout: float = 60) -> str:
    body = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(url, data=body, headers={
        "User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"})
    return _open(req, timeout).decode("utf-8", "replace")


def _get_retry(url: str, timeout: float = 90, tries: int = 5,
               gap: float = 5.0, what: str = "请求") -> str:
    """公共服务的网络抖动不该判任务失败：失败就退避重试，连续 N 次才放弃。

    实测 EBI /status 偶发 "read operation timed out"（一次就把整个任务判死太苛刻了）。
    """
    last = None
    for k in range(tries):
        try:
            return _get(url, timeout)
        except Exception as e:                      # noqa: BLE001 —— 网络层什么都可能
            last = e
            if isinstance(e, ToolError) and "HTTP 4" in str(e):
                raise                               # 4xx 是参数/权限问题，重试没意义
            time.sleep(gap * (k + 1) * 0.6)
    raise ToolError(f"{what}连续 {tries} 次失败：{last}")


def _get_json(url: str, timeout: float = 60) -> dict:
    try:
        return json.loads(_get(url, timeout) or "{}")
    except Exception:
        return {}


# ================================================================ 序列解析

def parse_sequences(text: str) -> list[dict]:
    """解析 FASTA 或纯序列；返回 [{"name","seq"}]（碱基统一大写、去空白）。"""
    text = (text or "").replace("\r", "")
    out: list[dict] = []
    if ">" in text:
        name, buf = None, []
        for line in text.split("\n"):
            line = line.strip()
            if not line:
                continue
            if line.startswith(">"):
                if name is not None:
                    out.append({"name": name, "seq": "".join(buf).upper()})
                name = line[1:].strip() or f"seq{len(out)+1}"
                buf = []
            else:
                buf.append(re.sub(r"[^A-Za-z]", "", line))
        if name is not None:
            out.append({"name": name, "seq": "".join(buf).upper()})
    else:
        seq = re.sub(r"[^A-Za-z]", "", text).upper()
        if seq:
            out.append({"name": "seq1", "seq": seq})
    return [x for x in out if x["seq"]]


# ================================================================ BLAST 文本解析

_ACC_PREFIX = re.compile(r"^(?:gb|emb|dbj|ena|ref|tpg|tpe|lcl)\|([^|]+)", re.I)
_EN_STOP = {"virus", "isolate", "strain", "clone", "complete", "partial", "segment",
            "genome", "protein", "gene", "sequence", "chain", "fragment", "mRNA".lower()}
_EN_FIRST = {"the", "this", "putative", "unnamed", "human", "mouse", "synthetic", "clone"}


def guess_species(desc: str) -> str:
    m = re.search(r"OS=([^=]+?)(?:\s+(?:OX|GN|PE|SV)=|$)", desc)
    if m:
        return m.group(1).strip()
    m = re.search(r"([A-Z][A-Za-z]{2,}(?:\s+[a-z][a-z\-]{2,}){0,3}\s+virus)", desc)
    if m:
        return re.sub(r"\s+(strain|isolate|clone|breed|spec)\b.*$", "", m.group(1), flags=re.I).strip()
    for pat in (r"\b([A-Z][a-z]{3,})\s+([a-z]{3,})\b", r"\b([A-Z][a-z]{3,})\s+([a-z]{2,})\b"):
        m = re.search(pat, desc)
        if m and m.group(2).lower() not in _EN_STOP and m.group(1).lower() not in _EN_FIRST:
            return f"{m.group(1)} {m.group(2)}"
    return ""


def guess_gene(desc: str) -> str:
    m = re.search(r"GN=([^=\s]+)", desc)
    if m:
        return m.group(1)
    m = re.search(r"[(（]([A-Za-z][A-Za-z0-9\-_]{1,19})[)）]", desc)
    if m and re.search(r"[a-z]", m.group(1)) and re.search(r"[A-Z]", m.group(1)):
        return m.group(1)
    return ""


RAW_MAX = 80          # 单条命中最多留存的比对行数（报告体积与可读性的折中）


def _keep_raw(cur: dict, ln: str) -> None:
    """收集当前命中的比对文本行。

    口径同原工具 JS 版：只收 Score / Identities / Query / Sbjct 四类行 ——
    报告里点开某一行要能直接看到这段比对，而不是让用户去翻整份原始输出。
    """
    buf = cur.get("raw")
    if buf is not None and len(buf) <= RAW_MAX:
        buf.append(ln)


def parse_blast(text: str) -> dict:
    """解析文本格式 BLAST 输出 → {q_len, hits[]}（逐行状态机，口径同原工具的 JS 版）。"""
    lines = (text or "").replace("\r", "").split("\n")
    q_len = 0
    m = re.search(r"Query\s*=?\s*\S*[\s\S]*?Length\s*=\s*(\d+)", "\n".join(lines))
    if m:
        q_len = int(m.group(1))

    hits: list[dict] = []
    cur = None
    in_aln = False
    for ln in lines:
        if ln.startswith(">"):
            if cur:
                hits.append(cur)
            definition = ln[1:].strip()
            first = definition.split()[0] if definition.split() else ""
            acc = first
            mp = _ACC_PREFIX.match(acc)
            if mp:
                acc = mp.group(1)
            elif ":" in acc and not acc.startswith("AC:"):
                parts = acc.split(":")
                if re.match(r"^[A-Z]{2}_[A-Z]{3}$", parts[0]) or parts[0].startswith(("ENA", "EM_PAT", "EM_")):
                    acc = ":".join(parts[1:])
            cur = {"def": definition, "acc": acc,
                   "desc": definition[len(first):].strip(),
                   "bits": 0.0, "e": float("inf"), "ident_pct": 0, "ident": None,
                   "q_iv": [], "s_iv": [],
                   # 该命中自身的比对文本（Score/Identities/Query/Sbjct 行）。
                   # 与原工具 JS 版同口径：报告里点开某一行要能直接看到这段比对，
                   # 而不是让用户去翻整份原始输出。
                   "raw": [],
                   "species": guess_species(definition), "gene": guess_gene(definition)}
            in_aln = False
            continue
        if cur is None:
            continue

        # 空白容错：真实 BLAST 输出是 "Score = 450 bits (243),  Expect = 0.0"，
        # 但不同版本/不同对齐宽度会出现多空格，别把空格数写死
        m = re.match(r"^\s*Score\s*=\s*([\d.]+)\s*bits\s*\((\d+)\)\s*,?\s*Expect\s*=\s*(\S+)", ln)
        if m:
            bits = float(m.group(1))
            if not cur["bits"] or bits > cur["bits"]:
                e_raw = m.group(3)
                cur["bits"] = bits
                cur["e"] = float("1" + e_raw) if e_raw.startswith("e") else float(e_raw)
            _keep_raw(cur, ln)
            in_aln = True
            continue
        if not in_aln:
            continue

        m = re.search(r"Identities\s*=\s*(\d+)/(\d+)\s*\((\d+)%\)", ln)
        if m:
            pct = int(m.group(3))
            if pct > cur["ident_pct"]:
                cur["ident_pct"] = pct
                cur["ident"] = [int(m.group(1)), int(m.group(2))]
            _keep_raw(cur, ln)
            continue
        m = re.match(r"^\s*Query\s+(\d+)\s+\S+\s+(\d+)", ln)
        if m:
            cur["q_iv"].append([int(m.group(1)), int(m.group(2))])
            _keep_raw(cur, ln)
            continue
        if re.match(r"^\s*Sbjct\s", ln):
            m = re.match(r"^\s*Sbjct\s+(\d+)\s+\S+\s+(\d+)", ln)
            if m:
                a, b = int(m.group(1)), int(m.group(2))
                cur["s_iv"].append([min(a, b), max(a, b)])
            _keep_raw(cur, ln)
            continue
        if re.match(r"^ (Lambda|Gapped|Matrix|Gap Penalties|Effective)", ln):
            in_aln = False

    if cur:
        hits.append(cur)

    for h in hits:
        merged: list[list[int]] = []
        for iv in sorted(h["q_iv"], key=lambda x: x[0]):
            if merged and iv[0] <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], iv[1])
            else:
                merged.append(list(iv))
        covered = sum(x[1] - x[0] + 1 for x in merged)
        h["cov"] = round(min(100.0, covered / q_len * 100), 1) if q_len else 0.0
        if len(h["raw"]) > RAW_MAX:            # 极长比对才截断，避免报告被单个命中撑爆
            h["raw"] = h["raw"][:RAW_MAX] + ["…（比对过长，已截断）"]
    return {"q_len": q_len, "hits": hits, "raw": text or ""}


# ================================================================ 特征表（基因定位）

def parse_feature_table(text: str) -> dict[str, list[dict]]:
    """解析 efetch rettype=ft 的特征表 → {accession_lower: [{s,e,gene,product}]}。"""
    out: dict[str, list[dict]] = {}
    for blk in re.split(r"^>Feature", text or "", flags=re.M):
        if not blk.strip():
            continue
        nl = blk.find("\n")
        header = (blk[:nl] if nl >= 0 else blk).strip()
        acc = (header.split("|")[1] if "|" in header else header).strip().lower()
        feats: list[dict] = []
        cur: dict | None = None
        for ln in (blk[nl + 1:] if nl >= 0 else "").split("\n"):
            if not ln.strip():
                continue
            qm = re.match(r"^\t\t\t([A-Za-z_]+)(?:\t(.*))?$", ln)
            if qm:
                if cur is not None:
                    if qm.group(1) == "gene":
                        cur["gene"] = (qm.group(2) or "").strip()
                    elif qm.group(1) == "product":
                        cur["product"] = (qm.group(2) or "").strip()
                continue
            fm = re.match(r"^\s*([^\t]+)\t([^\t]+)(?:\t([^\t]+))?", ln)
            if fm:
                a = re.findall(r"\d+", fm.group(1))
                b = re.findall(r"\d+", fm.group(2))
                if not a or not b:
                    cur = None
                    continue
                cur = {"s": int(a[0]), "e": int(b[0]),
                       "type": (fm.group(3) or "").strip(), "gene": "", "product": ""}
                feats.append(cur)
        if feats:
            out[acc] = feats
    return out


def match_gene(hit: dict, feats: list[dict]) -> dict | None:
    """用 Sbjct 区间与特征区间求交集，命中即取 gene（无则 product）。"""
    if not feats or not hit.get("s_iv"):
        return None
    names: list[str] = []
    products: list[str] = []
    for f in feats:
        if not any(iv[0] <= f["e"] and iv[1] >= f["s"] for iv in hit["s_iv"]):
            continue
        label = f.get("gene") or f.get("product") or ""
        if label and label not in names:
            names.append(label)
        if f.get("product") and f["product"] not in products:
            products.append(f["product"])
    if not names:
        return None
    return {"names": names, "product": products[0] if products else ""}


# ================================================================ 适配器

class SeqTaxidTool(ToolBase):
    # ------------------------------------------------------------ 校验 / 估算
    def validate(self, cfg: dict) -> None:
        seqs = parse_sequences(cfg.get("seq_text", ""))
        if not seqs:
            raise ValueError("请至少输入 1 条序列（FASTA 或纯序列）")
        if len(seqs) > MAX_SEQ:
            raise ValueError(f"一次最多 {MAX_SEQ} 条序列（当前 {len(seqs)} 条），请分批提交")
        short = [s["name"] for s in seqs if len(s["seq"]) < 20]
        if short:
            raise ValueError(f"序列太短（<20 bp）：{', '.join(short[:3])}")
        bad = [s["name"] for s in seqs if re.search(r"[^ACGTUNRYKMSWBDHV]", s["seq"])]
        if bad:
            raise ValueError(f"含非核酸字符：{', '.join(bad[:3])}")
        if not (cfg.get("email") or "").strip():
            raise ValueError("EBI 要求填联系邮箱（用于限流沟通，不会公开）")
        db = (cfg.get("database") or DEFAULT_DB).strip()
        if db not in DB_VALUES:
            raise ValueError(f"数据库非法：{db}（合法取值：{', '.join(sorted(DB_VALUES))}）")

    def estimate(self, cfg: dict) -> dict:
        seqs = parse_sequences(cfg.get("seq_text", ""))
        return {"total": len(seqs), "groups": [s["name"][:24] for s in seqs]}

    # ------------------------------------------------------------ 执行
    async def execute(self, ctx: RunContext) -> None:
        # 网络 I/O 全部丢到线程：BLAST 可能跑几分钟，绝不能在事件循环里阻塞
        await asyncio.to_thread(self._run_blocking, ctx)

    def _run_blocking(self, ctx: RunContext) -> None:
        cfg = ctx.cfg or {}
        seqs = parse_sequences(cfg.get("seq_text", ""))
        n = len(seqs)
        opt = {
            "database": cfg.get("database") or DEFAULT_DB,
            "exp": cfg.get("exp") or "10",
            "n_hits": int(cfg.get("n_hits") or 50),
            "email": (cfg.get("email") or "").strip(),
        }
        do_anno = bool(cfg.get("annotate", True))

        jobs = [{"name": s["name"][:28], "len": len(s["seq"]),
                 "status": "queued", "job_id": "", "elapsed": 0.0, "n_hits": 0, "message": ""}
                for s in seqs]
        ctx.write_state(total=n, done=0, error=0, running=True, finished=False,
                        cancel=False, jobs=jobs, message="正在提交比对…")
        t0 = time.time()
        results: list[dict] = []
        n_err = 0

        for i, s in enumerate(seqs):
            if ctx.is_cancelled():
                ctx.log(f"用户停止，已中止于第 {i+1} 条")
                ctx.write_state(running=False, finished=True, error=n_err,
                                message="已被用户停止")
                return
            jobs[i]["status"] = "submitting"
            ctx.write_state(jobs=jobs, message=f"[{i+1}/{n}] 提交 {jobs[i]['name']} …")
            try:
                job_id = self._submit(opt, s)
                jobs[i]["job_id"] = job_id
                jobs[i]["status"] = "running"
                ctx.write_state(jobs=jobs, message=f"[{i+1}/{n}] 比对中（EBI 队列）…")
                self._poll(ctx, jobs, i, t0)
                raw = _get_retry(f"{EBI}/result/{job_id}/out", timeout=120,
                                 what="取 BLAST 结果")
                with open(ctx.path(f"raw_{i+1}.txt"), "w", encoding="utf-8") as f:
                    f.write(raw)
                parsed = parse_blast(raw)
                hits = parsed["hits"][:opt["n_hits"]]
                jobs[i]["status"] = "done"
                jobs[i]["n_hits"] = len(hits)
                jobs[i]["elapsed"] = round(time.time() - t0, 1)
                results.append({"name": s["name"], "q_len": parsed["q_len"],
                                "n_hits": len(hits), "hits": hits, "raw_file": f"raw_{i+1}.txt"})
                ctx.write_state(jobs=jobs, done=i + 1,
                                message=f"[{i+1}/{n}] 命中 {len(hits)} 条")
                ctx.log(f"{jobs[i]['name']}: {len(hits)} hits in {jobs[i]['elapsed']}s")
            except Exception as e:
                n_err += 1
                jobs[i]["status"] = "error"
                jobs[i]["message"] = str(e)[:200]
                jobs[i]["elapsed"] = round(time.time() - t0, 1)
                results.append({"name": s["name"], "q_len": len(s["seq"]), "n_hits": 0,
                                "hits": [], "error": str(e)[:200]})
                ctx.write_state(jobs=jobs, done=i + 1, error=n_err,
                                message=f"[{i+1}/{n}] 失败：{str(e)[:80]}")
                ctx.log(f"{jobs[i]['name']} 失败: {e}")

        # 注释阶段（物种 / 基因）
        if do_anno and any(r.get("hits") for r in results):
            ctx.write_state(running=True, message="比对完成，正在注释物种与基因…")
            try:
                self._annotate(ctx, results, jobs)
            except Exception as e:
                ctx.log(f"注释阶段异常（不影响比对结果）: {e}")

        n_hits = sum(r.get("n_hits") or 0 for r in results)
        ctx.write_state(
            running=False, finished=True, done=n, error=n_err, jobs=jobs,
            message=f"完成：{n} 条序列 · 共 {n_hits} 个命中" + (f" · {n_err} 条失败" if n_err else ""),
            result={"n_seq": n, "n_hits": n_hits, "sequences": results,
                    "options": opt, "annotated": bool(do_anno)},
        )
        ctx.log(f"任务结束：{n} 条序列 / {n_hits} 命中 / {n_err} 失败")

    # ------------------------------------------------------------ EBI
    @staticmethod
    def _submit(opt: dict, rec: dict) -> str:
        text = _post_form(f"{EBI}/run", {
            "email": opt["email"], "program": "blastn", "stype": "dna",
            "database": opt["database"],
            "sequence": ">" + rec["name"] + "\n" + rec["seq"],
            "exp": str(opt["exp"]), "alignments": str(opt["n_hits"]),
            "scores": str(opt["n_hits"]), "gapalign": "true", "align": "0",
        }, timeout=120)
        if "<error" in text:
            m = re.search(r"<description>([\s\S]*?)</description>", text)
            raise ToolError("EBI 拒绝了任务：" + (re.sub(r"\s+", " ", m.group(1))[:200] if m else text[:200]))
        job_id = text.strip()
        if not re.match(r"^[a-z0-9\-_.]+$", job_id, re.I):
            raise ToolError("EBI 返回的 Job ID 异常：" + job_id[:120])
        return job_id

    @staticmethod
    def _poll(ctx: RunContext, jobs: list[dict], i: int, t0: float) -> None:
        deadline = time.time() + POLL_TIMEOUT
        while True:
            if ctx.is_cancelled():
                raise ToolError("已被用户停止")
            if time.time() > deadline:
                raise ToolError(f"等待超时（>{POLL_TIMEOUT // 60} 分钟），EBI 队列繁忙，请稍后重试")
            st = _get_retry(f"{EBI}/status/{jobs[i]['job_id']}", what="查询 EBI 状态").strip()
            jobs[i]["elapsed"] = round(time.time() - t0, 1)
            if st == "FINISHED":
                return
            if st in ("ERROR", "FAILURE", "NOT_FOUND"):
                raise ToolError(f"EBI 返回 {st}（可能是库/参数不匹配或序列问题）")
            ctx.write_state(jobs=jobs,
                            message=f"[{i+1}/{len(jobs)}] EBI 状态 {st} · 已等待 {int(jobs[i]['elapsed'])}s")
            time.sleep(POLL_INTERVAL)

    # ------------------------------------------------------------ 注释
    @staticmethod
    def _annotate(ctx: RunContext, results: list[dict], jobs: list[dict]) -> None:
        accs: list[str] = []
        for r in results:
            for h in r["hits"]:
                if h.get("acc") and h["acc"] not in accs:
                    accs.append(h["acc"])
        if not accs:
            return
        ctx.write_state(message=f"注释中：{len(accs)} 个命中序列 …")

        # 阶段1：esummary → 物种 / TaxID / strain
        summary: dict[str, dict] = {}
        for k in range(0, len(accs), BATCH_SUMMARY):
            if ctx.is_cancelled():
                return
            batch = accs[k:k + BATCH_SUMMARY]
            try:
                js = json.loads(_get_retry(
                    f"{ESUMMARY}?db=nuccore&id=" + urllib.parse.quote(",".join(batch))
                    + "&retmode=json", tries=3, what="NCBI esummary") or "{}")
            except Exception:
                js = {}
            res = (js or {}).get("result") or {}
            for uid in res.get("uids", []) or []:
                d = res.get(uid) or {}
                key = (d.get("accessionversion") or "").lower()
                if not key:
                    continue
                summary[key] = {"organism": d.get("organism") or "",
                                "taxid": str(d.get("taxid") or ""),
                                "title": d.get("title") or "",
                                "subtype": d.get("subtype") or [],
                                "subname": d.get("subname") or []}
            ctx.write_state(message=f"注释（物种）{min(k + BATCH_SUMMARY, len(accs))}/{len(accs)} …")
            time.sleep(NCBI_GAP)

        for r in results:
            for h in r["hits"]:
                v = summary.get((h.get("acc") or "").lower())
                if not v:
                    continue
                strain = ""
                for t, sn in zip(v["subtype"], v["subname"]):
                    if re.search(r"strain|isolate", t or "", re.I):
                        strain = sn or ""
                        break
                h["species"] = v["organism"] or h.get("species") or ""
                h["taxid"] = v["taxid"]
                h["strain"] = strain
                if not h.get("gene"):
                    h["gene"] = guess_gene(v["title"] or "")

        # 阶段2：efetch 特征表 → 用 Sbjct 区间匹配 gene / CDS
        by_acc: dict[str, list[dict]] = {}
        for r in results:
            for h in r["hits"]:
                by_acc.setdefault((h.get("acc") or "").lower(), []).append(h)
        keys = list(by_acc.keys())
        for k in range(0, len(keys), BATCH_FEATURE):
            if ctx.is_cancelled():
                return
            batch = keys[k:k + BATCH_FEATURE]
            try:
                txt = _get_retry(f"{EFETCH}?db=nuccore&id=" + urllib.parse.quote(",".join(batch))
                                 + "&rettype=ft&retmode=text", timeout=120, tries=3,
                                 what="NCBI efetch")
                table = parse_feature_table(txt)
            except Exception:
                table = {}                     # 注释失败不影响比对结果
            for acc_l, feats in table.items():
                for h in by_acc.get(acc_l, []):
                    g = match_gene(h, feats)
                    if g:
                        h["gene"] = " / ".join(g["names"][:3])
                        h["gene_all"] = g["names"]
                        if g["product"]:
                            h["product"] = g["product"]
            ctx.write_state(message=f"注释（基因）{min(k + BATCH_FEATURE, len(keys))}/{len(keys)} …")
            time.sleep(NCBI_GAP)

    # ------------------------------------------------------------ 报告 / 导出
    def report(self, ctx: RunContext) -> dict | None:
        st = ctx.read_state()
        r = st.get("result")
        if not isinstance(r, dict):
            return None
        return {"ok": True, "n_seq": r.get("n_seq", 0), "n_hits": r.get("n_hits", 0),
                "annotated": r.get("annotated", False),
                "options": r.get("options", {}),
                "sequences": r.get("sequences", []),
                "jobs": st.get("jobs", [])}

    def jobs(self, ctx: RunContext) -> dict | None:
        return {"jobs": ctx.read_state().get("jobs", [])}

    def csv(self, ctx: RunContext) -> str | None:
        import csv as _csv
        import io as _io
        rep = self.report(ctx)
        if not rep:
            return None
        buf = _io.StringIO()
        w = _csv.writer(buf)
        w.writerow(["查询", "序号", "Accession", "物种", "基因", "产物", "描述",
                    "覆盖率%", "一致性%", "E值", "Bits", "TaxID", "查询长度"])
        for r in rep["sequences"]:
            for i, h in enumerate(r.get("hits", []), 1):
                w.writerow([r.get("name", ""), i, h.get("acc", ""), h.get("species", ""),
                            h.get("gene", ""), h.get("product", ""), h.get("desc", ""),
                            h.get("cov", ""), h.get("ident_pct", ""), h.get("e", ""),
                            h.get("bits", ""), h.get("taxid", ""), r.get("q_len", "")])
        return buf.getvalue()

    def extra(self, ctx: RunContext, action: str, params: dict) -> dict:
        """只读接口：`x/raw` 回看原始 BLAST 输出（按序列序号，从 1 开始）。"""
        if action != "raw":
            raise ToolError(f"工具 {self.manifest.id} 未提供接口：{action}")
        idx = int((params or {}).get("seq") or 0)
        if idx < 1:
            raise ToolError("缺少序列序号（seq，从 1 开始）")
        p = ctx.path(f"raw_{idx}.txt")
        if not os.path.exists(p):
            raise ToolError(f"原始输出不存在：第 {idx} 条序列可能没有跑成功")
        with open(p, encoding="utf-8") as f:
            return {"seq": idx, "raw": f.read()}


# 注册表扫描时导入本模块，取这个模块级实例作为工具对象（契约见 engine/tools.py 顶部）
TOOL = SeqTaxidTool()


# ================================================================ 解析器自检
if __name__ == "__main__":
    demo = """
Query= seq1

Length=240

                                                                      Score     E
Sequences producing significant alignments:                          (Bits)  Value

emb|KU373057.1| Feline calicivirus strain F9, complete genome        450     0.0

>emb|KU373057.1| Feline calicivirus strain F9, complete genome
          Length = 7631

 Score =  450 bits (243),  Expect = 0.0
 Identities = 240/240 (100%), Gaps = 0/240 (0%)
 Strand=Plus/Plus

Query  1    ATGTGTGCTAAGTTGGCGACTCCTGTGGAATGC  34
             ||||||||||||||||||||||||||||||||
Sbjct  1    ATGTGTGCTAAGTTGGCGACTCCTGTGGAATGC  34
"""
    p = parse_blast(demo)
    assert p["q_len"] == 240, p["q_len"]
    assert len(p["hits"]) == 1
    h = p["hits"][0]
    assert h["acc"] == "KU373057.1", h["acc"]
    assert h["ident_pct"] == 100
    assert h["cov"] == 14.2, h["cov"]          # 34/240
    assert "Feline calicivirus" in h["species"], h["species"]

    ft = """>Feature KU373057.1
1\t7631\tREFERENCE
\t\t\tgene\tORF1
1\t1764\tCDS
\t\t\tproduct\tnonstructural polyprotein
"""
    feats = parse_feature_table(ft)
    assert "ku373057.1" in feats, feats
    assert feats["ku373057.1"][0]["gene"] == "ORF1"
    g = match_gene(h, feats["ku373057.1"])
    # 与 JS 版同口径：label = gene or product，所以 CDS 的 product 也会进名单，gene 排第一
    assert g and g["names"][0] == "ORF1", g
    assert g["product"] == "nonstructural polyprotein", g
    assert parse_sequences(">a\nACGT\n>b\nTTTT")[1]["name"] == "b"
    print("[OK] seq_taxid 解析器自检通过")
