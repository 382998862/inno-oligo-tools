# -*- coding: utf-8 -*-
"""序列截取 —— 平台任务版适配器。

功能
------------------------------------------------
按坐标区间截取序列，三种输入来源：

  1) **NCBI accession**（如 `NC_076911.1`）——联网抓取
  2) **粘贴序列 / FASTA**（可直接把 .fa 文件内容粘进来）
  3) **上传 .fa 文件**（前端读取后按「粘贴」处理）

坐标口径
------------------------------------------------
* `1closed`（默认）：1-based 闭区间。`100-200` = 第 100..200 位，共 101 bp。
* `0half`：0-based 半开区间（Python / samtools 口径）。`100-200` 共 100 bp。
* 支持负数（从末端计数）：`-100--1` 表示最后 100 bp。
* **反向区间自动取反向互补**：`200-100` ⇒ 取 100..200 的反向互补链。
* 支持书写形式：`100-200` / `100..200` / `100:200` / `100 200`，
  并可加 `rc` 后缀强制反向（如 `100-200 rc`）。

性能设计（accession 模式）
------------------------------------------------
人类 1 号染色体有 248 Mb，直接 efetch 整条序列会拖垮服务。
所以 accession 模式**先用 esummary 取长度与描述，再对每个区间用
efetch 的 seq_start/seq_stop/strand 只取需要的片段**：
请求小、速度快，也不会因为超大基因组超时。

设计要点
------------------------------------------------
* 网络 I/O 全部丢进 `asyncio.to_thread`，不阻塞平台事件循环。
* 支持协作式中断：逐个区间之间检查 `ctx.is_cancelled()`。
* 结果同时写入 state.json（报告页）与 out.fasta（可下载）。
"""
from __future__ import annotations

import asyncio
import csv as _csv
import io as _io
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

from engine.tools import RunContext, ToolBase, ToolError

# ================================================================ 常量

EFETCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
ESUMMARY = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"

UA = "Inno-Oligo-SeqExtract/1.0 (internal research tool)"

MAX_ACCESSIONS = 50             # 一次最多抓取多少个 accession
MAX_LOCAL_SEQ = 200             # 本地序列（粘贴/上传）最多多少条
MAX_REGIONS = 100               # 一次最多截多少个区间
MAX_OUT_TOTAL = 200_000_000     # 输出总碱基上限（防呆）

COORD_1CLOSED = "1closed"
COORD_0HALF = "0half"


# ================================================================ HTTP 小工具

def _ctx_ssl() -> ssl.SSLContext:
    return ssl.create_default_context()


def _explain_http_error(e: urllib.error.HTTPError) -> str:
    """把 NCBI 的错误说明挖出来——只报 "HTTP 400" 等于没说。"""
    try:
        body = e.read().decode("utf-8", "replace")
    except Exception:
        body = ""
    m = re.search(r"<error>([\s\S]*?)</error>", body or "")
    msg = re.sub(r"\s+", " ", m.group(1)).strip() if m else re.sub(r"\s+", " ", (body or "")).strip()[:200]
    return f"HTTP {e.code}" + (f"：{msg}" if msg else "")


def _open(req: urllib.request.Request, timeout: float) -> bytes:
    """带一次"关校验"重试的请求：本机走代理时偶发吊销检查失败。"""
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ctx_ssl()) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        raise ToolError(_explain_http_error(e))
    except urllib.error.URLError as e:
        msg = str(getattr(e, "reason", e))
        if "CERT" not in msg.upper() and "SSL" not in msg.upper():
            raise ToolError(f"网络不可达：{msg}")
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


def _get_retry(url: str, timeout: float = 90, tries: int = 4,
               gap: float = 2.5, what: str = "请求") -> str:
    """网络抖动退避重试；4xx（参数问题）不重试。"""
    last = None
    for k in range(tries):
        try:
            return _get(url, timeout)
        except Exception as e:
            last = e
            if isinstance(e, ToolError) and "HTTP 4" in str(e):
                raise
            if k + 1 < tries:
                time.sleep(gap * (k + 1) * 0.6)
    raise ToolError(f"{what}连续 {tries} 次失败：{last}")


# ================================================================ 序列解析

def parse_fasta(text: str) -> list[dict]:
    """解析 FASTA 或纯序列；返回 [{"name","desc","seq"}]（大写、去空白）。"""
    text = (text or "").replace("\r", "")
    out: list[dict] = []
    if ">" in text:
        name, desc, buf = None, "", []
        for line in text.split("\n"):
            line = line.strip()
            if not line:
                continue
            if line.startswith(">"):
                if name is not None:
                    out.append({"name": name, "desc": desc, "seq": "".join(buf).upper()})
                head = line[1:].strip()
                name = head.split()[0] if head else f"seq{len(out)+1}"
                desc = head[len(name):].strip()
                buf = []
            else:
                buf.append(re.sub(r"[^A-Za-z]", "", line))
        if name is not None:
            out.append({"name": name, "desc": desc, "seq": "".join(buf).upper()})
    else:
        seq = re.sub(r"[^A-Za-z]", "", text).upper()
        if seq:
            out.append({"name": "seq1", "desc": "", "seq": seq})
    return [x for x in out if x["seq"]]


def _norm_accession(s: str) -> str:
    """规范化 accession：去空白、大写；保留版本号。"""
    return re.sub(r"\s+", "", (s or "")).upper()


def parse_accessions(text: str) -> list[str]:
    """从多行/逗号/分号/空格分隔的文本里取出 accession 列表（去重保序）。"""
    raw = re.split(r"[\s,;、，；]+", (text or "").strip())
    seen, out = set(), []
    for x in raw:
        x = _norm_accession(x)
        if not x or x.startswith(">"):
            continue
        if not re.match(r"^[A-Z]{1,6}_?[0-9]{3,12}(\.[0-9]+)?$", x):
            raise ToolError(f"accession 格式可疑：{x!r}（示例：NC_076911.1 或 NM_000546.6）")
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


# ================================================================ 坐标区间

class Region:
    """一个截取区间（原始书写 + 规范化后的 1-based 闭区间）。"""

    __slots__ = ("raw", "start", "end", "reverse")

    def __init__(self, raw: str, start: int, end: int, reverse: bool):
        self.raw = raw
        self.start = start      # 1-based 闭区间左端（允许负值，调用方按长度归一化）
        self.end = end
        self.reverse = reverse

    def resolve(self, length: int, style: str, flank: int = 0) -> tuple[int, int, bool]:
        """把坐标归一化成实际 1-based 闭区间 (s, e, reverse)；越界返回裁剪后的结果。"""
        s, e, rev = self.start, self.end, self.reverse
        if s < 0:
            s = length + s + 1          # -1 → 最后一位
        if e < 0:
            e = length + e + 1
        if style == COORD_0HALF:
            s, e = s + 1, e            # 0-based half-open [s, e) → 1-based closed [s+1, e]
        if s > e:
            s, e, rev = e, s, (not rev)
        if flank:
            s, e = s - flank, e + flank
        s = max(1, s)
        e = min(length, e)
        return s, e, rev

    def label(self, s: int, e: int, rev: bool) -> str:
        return f"{s}-{e}" + ("(-)" if rev else "(+)")


def parse_regions(text: str, style: str = COORD_1CLOSED) -> list[Region]:
    """解析区间列表。每行/每个逗号分隔项一个区间。"""
    out: list[Region] = []
    for chunk in re.split(r"[\n,;、，；]+", (text or "").strip()):
        c = chunk.strip()
        if not c:
            continue
        rev = bool(re.search(r"(?i)\b(rc|rev|reverse)\b", c))
        c2 = re.sub(r"(?i)\b(rc|rev|reverse)\b", " ", c).strip()
        m = re.match(r"^(-?\d+)\s*(?:-|\.\.|:|~|to|\s)\s*(-?\d+)$", c2)
        if not m:
            m = re.match(r"^(-?\d+)$", c2)          # 只给一个数 → 单个碱基
            if not m:
                raise ToolError(f"无法识别的坐标区间：{c!r}（示例：100-200 / -100--1 / 200-100 rc）")
            a = b = int(m.group(1))
        else:
            a, b = int(m.group(1)), int(m.group(2))
        out.append(Region(c, a, b, rev))
        if len(out) > MAX_REGIONS:
            raise ToolError(f"一次最多 {MAX_REGIONS} 个区间")
    if not out:
        raise ToolError("请至少输入 1 个坐标区间（示例：100-200）")
    return out


# ================================================================ 反向互补

_RC = {"A": "T", "T": "A", "G": "C", "C": "G", "U": "A", "N": "N",
       "R": "Y", "Y": "R", "S": "S", "W": "W", "K": "M", "M": "K",
       "B": "V", "D": "H", "H": "D", "V": "B"}


def revcomp(s: str) -> str:
    """反向互补（支持 IUPAC 简并码）。"""
    return "".join(_RC.get(c, "N") for c in reversed(s.upper()))


def apply_case(s: str, mode: str) -> str:
    if mode == "upper":
        return s.upper()
    if mode == "lower":
        return s.lower()
    return s


def wrap_fasta(seq: str, width: int) -> str:
    if not width or width <= 0:
        return seq
    return "\n".join(seq[i:i + width] for i in range(0, len(seq), width))


# ================================================================ NCBI 抓取

def esummary_meta(ids: list[str], api_key: str = "") -> dict:
    """一次取多个 accession 的标题与序列长度（esummary 很轻）。"""
    q = {"db": "nuccore", "id": ",".join(ids), "retmode": "json"}
    if api_key:
        q["api_key"] = api_key
    txt = _get_retry(ESUMMARY + "?" + urllib.parse.urlencode(q), timeout=60,
                     what="NCBI esummary")
    import json
    try:
        data = json.loads(txt)
    except Exception:
        raise ToolError("NCBI esummary 返回的不是 JSON，可能是网络错误页")
    res = (data.get("result") or {})
    out = {}
    for uid in (res.get("uids") or []):
        item = res.get(uid) or {}
        acc = item.get("accessionversion") or item.get("caption") or uid
        out[str(acc)] = {
            "acc": str(acc),
            "title": item.get("title") or "",
            "slen": int(item.get("slen") or 0),
            "organism": item.get("organism") or "",
        }
    # 允许调用方用「不带版本号」的 accession 也能命中
    for acc, meta in list(out.items()):
        base = acc.split(".")[0]
        out.setdefault(base, meta)
    return out


def efetch_slice(acc: str, s: int, e: int, rev: bool, api_key: str = "") -> str:
    """只取 acc 的 [s, e] 段（1-based 闭区间）；rev=True 走 strand=2 直接拿反向互补。"""
    q = {"db": "nuccore", "id": acc, "rettype": "fasta", "retmode": "text",
         "seq_start": str(s), "seq_stop": str(e), "strand": "2" if rev else "1"}
    if api_key:
        q["api_key"] = api_key
    txt = _get_retry(EFETCH + "?" + urllib.parse.urlencode(q), timeout=120,
                     what=f"NCBI efetch（{acc} {s}-{e}）")
    recs = parse_fasta(txt)
    if not recs:
        raise ToolError(f"NCBI 未返回 {acc} 的 {s}-{e} 序列（坐标可能超出范围）")
    return recs[0]


# ================================================================ 工具实现

class SeqExtractTool(ToolBase):

    # ---------------- 1) 参数校验 ----------------
    def validate(self, cfg: dict) -> None:
        mode = (cfg.get("source_mode") or "accession").strip()
        if mode not in ("accession", "paste"):
            raise ToolError("序列来源只能是 accession 或 paste")
        if mode == "accession":
            accs = parse_accessions(cfg.get("accessions", ""))
            if not accs:
                raise ToolError("请填写至少 1 个 NCBI accession（示例：NC_076911.1）")
            if len(accs) > MAX_ACCESSIONS:
                raise ToolError(f"一次最多 {MAX_ACCESSIONS} 个 accession（当前 {len(accs)} 个）")
        else:
            recs = parse_fasta(cfg.get("seq_text", ""))
            if not recs:
                raise ToolError("请粘贴序列 / FASTA 内容，或上传 .fa 文件")
            if len(recs) > MAX_LOCAL_SEQ:
                raise ToolError(f"本地序列最多 {MAX_LOCAL_SEQ} 条（当前 {len(recs)} 条）")
        parse_regions(cfg.get("regions", ""), cfg.get("coord_style") or COORD_1CLOSED)
        style = (cfg.get("coord_style") or COORD_1CLOSED).strip()
        if style not in (COORD_1CLOSED, COORD_0HALF):
            raise ToolError("坐标口径只能是 1closed 或 0half")

    # ---------------- 2) 工作量估算 ----------------
    def estimate(self, cfg: dict) -> dict:
        mode = (cfg.get("source_mode") or "accession").strip()
        try:
            regions = parse_regions(cfg.get("regions", ""), cfg.get("coord_style") or COORD_1CLOSED)
        except ToolError:
            regions = []
        if mode == "accession":
            try:
                n_src = len(parse_accessions(cfg.get("accessions", "")))
            except ToolError:
                n_src = 0
        else:
            n_src = len(parse_fasta(cfg.get("seq_text", "")))
        total = max(1, n_src * max(1, len(regions)))
        return {"total": total, "groups": [f"{n_src} 个来源 × {len(regions)} 个区间"]}

    # ---------------- 3) 执行 ----------------
    async def execute(self, ctx: RunContext) -> None:
        await asyncio.to_thread(self._run_blocking, ctx)

    def _run_blocking(self, ctx: RunContext) -> None:
        cfg = ctx.cfg or {}
        mode = (cfg.get("source_mode") or "accession").strip()
        style = (cfg.get("coord_style") or COORD_1CLOSED).strip()
        api_key = (cfg.get("api_key") or "").strip()
        case_mode = (cfg.get("case") or "keep").strip()
        try:
            wrap = int(str(cfg.get("unwrap") or "60"))
        except Exception:
            wrap = 60
        try:
            flank = int(str(cfg.get("flank") or "0"))
        except Exception:
            flank = 0
        flank = max(0, min(10000, flank))

        regions = parse_regions(cfg.get("regions", ""), style)

        # ---------- 阶段 1：准备来源序列 ----------
        ctx.write_state(total=0, done=0, error=0, running=True, finished=False,
                        cancel=False, jobs=[], message="正在准备序列来源…")
        t0 = time.time()
        sources: list[dict] = []

        if mode == "accession":
            accs = parse_accessions(cfg.get("accessions", ""))
            ctx.log(f"NCBI 抓取 {len(accs)} 个 accession：{', '.join(accs[:8])}"
                    + (" …" if len(accs) > 8 else ""))
            meta = {}
            try:
                meta = esummary_meta(accs, api_key)
            except ToolError as e:
                ctx.log(f"esummary 失败（将退回逐条抓取）：{e}")
            for i, acc in enumerate(accs):
                if ctx.is_cancelled():
                    ctx.write_state(running=False, finished=True, message="已被用户停止")
                    return
                m = meta.get(acc) or meta.get(acc.split(".")[0]) or {}
                sources.append({"name": acc, "desc": m.get("title", ""),
                                "length": int(m.get("slen") or 0), "from": "ncbi",
                                "organism": m.get("organism", "")})
                ctx.write_state(message=f"已识别 {i+1}/{len(accs)}：{acc}")
        else:
            recs = parse_fasta(cfg.get("seq_text", ""))
            for r in recs:
                sources.append({"name": r["name"], "desc": r.get("desc", ""),
                                "length": len(r["seq"]), "from": "local",
                                "_seq": r["seq"]})

        total = len(sources) * len(regions)
        jobs = [{"name": f"{s['name']} · {rg.raw}", "len": rg.raw and (abs(rg.end - rg.start) + 1),
                 "status": "queued", "job_id": "", "elapsed": 0.0, "n_hits": 0, "message": ""}
                for s in sources for rg in regions]
        ctx.write_state(total=total, jobs=jobs, done=0, error=0,
                        message=f"共 {len(sources)} 个来源 × {len(regions)} 个区间 = {total} 段")

        # ---------- 阶段 2：逐个来源 × 区间截取 ----------
        results: list[dict] = []
        n_err = 0
        k = 0
        out_bases = 0
        for si, src in enumerate(sources):
            if ctx.is_cancelled():
                ctx.write_state(running=False, finished=True, message="已被用户停止")
                return
            if mode == "accession" and not src.get("length"):
                # esummary 没拿到长度：再试一次 esummary；仍拿不到就按原始坐标直接问 efetch
                src["length"] = _probe_length(src["name"], api_key)
                if not src["length"]:
                    ctx.log(f"{src['name']} 长度未知（将按原始坐标直接抓取）")

            for rg in regions:
                k += 1
                if ctx.is_cancelled():
                    ctx.write_state(running=False, finished=True, message="已被用户停止")
                    return
                jobs[k - 1]["status"] = "running"
                ctx.write_state(jobs=jobs,
                                message=f"[{k}/{total}] {src['name']} · {rg.raw}")
                try:
                    item = self._slice_one(src, rg, style, flank, api_key, case_mode)
                    out_bases += item["len"]
                    if out_bases > MAX_OUT_TOTAL:
                        raise ToolError(f"输出总量超过 {MAX_OUT_TOTAL} bp，请缩小区间")
                    results.append(item)
                    jobs[k - 1].update(status="done", n_hits=item["len"],
                                       elapsed=round(time.time() - t0, 1),
                                       name=f"{src['name']} · {item['label']}")
                    ctx.write_state(jobs=jobs, done=k, error=n_err,
                                    message=f"[{k}/{total}] {src['name']} · {item['label']} → {item['len']} bp")
                except Exception as e:
                    n_err += 1
                    results.append({"src": src["name"], "src_len": src.get("length") or 0,
                                    "region": rg.raw, "label": rg.label(0, 0, rg.reverse).split("(")[0],
                                    "start": None, "end": None, "strand": "+", "len": 0,
                                    "seq": "", "error": str(e)[:200],
                                    "from": src.get("from", "")})
                    jobs[k - 1].update(status="error", message=str(e)[:200],
                                       elapsed=round(time.time() - t0, 1))
                    ctx.write_state(jobs=jobs, done=k, error=n_err,
                                    message=f"[{k}/{total}] 失败：{str(e)[:80]}")
                    ctx.log(f"{src['name']} {rg.raw} 失败: {e}")

            # 本地序列用完就释放，别把大序列一直挂在内存里
            src.pop("_seq", None)

        # ---------- 阶段 3：落盘 + 汇总 ----------
        fasta = self._build_fasta(results, wrap)
        try:
            with open(ctx.path("out.fasta"), "w", encoding="utf-8") as f:
                f.write(fasta)
        except Exception as e:
            ctx.log(f"写出 out.fasta 失败（不影响报告）：{e}")

        ok = [r for r in results if not r.get("error")]
        ctx.write_state(
            running=False, finished=True, done=total, error=n_err, jobs=jobs,
            message=(f"完成：{len(ok)} 段成功" + (f" · {n_err} 段失败" if n_err else "")
                     + f" · 共 {out_bases} bp"),
            result={
                "options": {"source_mode": mode, "coord_style": style, "flank": flank,
                            "case": case_mode, "unwrap": wrap,
                            "n_sources": len(sources), "n_regions": len(regions)},
                "sources": sources,
                "regions": [{"raw": r.raw, "start": r.start, "end": r.end, "reverse": r.reverse}
                            for r in regions],
                "results": results,
                "n_ok": len(ok), "n_err": n_err, "total_bp": out_bases,
            },
        )
        ctx.log(f"任务结束：{len(ok)} 段成功 / {n_err} 段失败 / {out_bases} bp")

    # ---------------- 单段截取 ----------------
    def _slice_one(self, src: dict, rg: Region, style: str, flank: int,
                   api_key: str, case_mode: str) -> dict:
        name = src["name"]
        if src.get("from") == "ncbi":
            length = int(src.get("length") or 0)
            if length:
                s, e, rev = rg.resolve(length, style, flank)
                if s > e:
                    raise ToolError(f"坐标超出序列范围（{name} 全长 {length} bp）")
            else:
                # 长度未知：按原始坐标直接抓，越界由 efetch 报错
                s, e, rev = rg.start, rg.end, rg.reverse
                if style == COORD_0HALF:
                    s, e = s + 1, e
                if s < 0 or e < 0:
                    raise ToolError(f"{name} 的序列长度未知，暂不支持负坐标（请改用绝对坐标）")
                if s > e:
                    s, e, rev = e, s, (not rev)
                s = max(1, s)
            rec = efetch_slice(name, s, e, rev, api_key)
            seq = rec["seq"]
            label = rg.label(s, e, rev)
            return {"src": name, "src_desc": src.get("desc", ""), "src_len": length,
                    "region": rg.raw, "label": label, "start": s, "end": e,
                    "strand": "-" if rev else "+", "len": len(seq),
                    "seq": apply_case(seq, case_mode), "from": "ncbi",
                    "header": rec["name"], "error": None}

        # 本地序列
        full = src.get("_seq") or ""
        length = len(full)
        s, e, rev = rg.resolve(length, style, flank)
        if s > length or e < 1:
            raise ToolError(f"坐标超出序列范围（{name} 全长 {length} bp）")
        s = max(1, s)
        e = min(length, e)
        sub = full[s - 1:e]
        if rev:
            sub = revcomp(sub)
        return {"src": name, "src_desc": src.get("desc", ""), "src_len": length,
                "region": rg.raw, "label": rg.label(s, e, rev), "start": s, "end": e,
                "strand": "-" if rev else "+", "len": len(sub),
                "seq": apply_case(sub, case_mode), "from": "local",
                "header": f"{name}:{s}-{e}({'-' if rev else '+'})", "error": None}

    # ---------------- FASTA 输出 ----------------
    def _build_fasta(self, results: list[dict], wrap: int = 60) -> str:
        lines = []
        for r in results:
            if r.get("error") or not r.get("seq"):
                continue
            desc = (r.get("src_desc") or "").strip()
            head = f">{r['src']}:{r['start']}-{r['end']}({r['strand']}) len={r['len']}"
            if desc:
                head += f" {desc[:90]}"
            lines.append(head)
            lines.append(wrap_fasta(r["seq"], wrap))
        if not lines:
            return ""
        return "\n".join(lines) + "\n"

    # ---------------- 4) 报告 / 导出 ----------------
    def report(self, ctx: RunContext) -> dict | None:
        st = ctx.read_state()
        r = st.get("result")
        if not isinstance(r, dict):
            return None
        return {"ok": True,
                "options": r.get("options", {}),
                "sources": r.get("sources", []),
                "regions": r.get("regions", []),
                "results": r.get("results", []),
                "n_ok": r.get("n_ok", 0),
                "n_err": r.get("n_err", 0),
                "total_bp": r.get("total_bp", 0),
                "jobs": st.get("jobs", [])}

    def jobs(self, ctx: RunContext) -> dict | None:
        return {"jobs": ctx.read_state().get("jobs", [])}

    def csv(self, ctx: RunContext) -> str | None:
        rep = self.report(ctx)
        if not rep:
            return None
        buf = _io.StringIO()
        w = _csv.writer(buf)
        w.writerow(["来源", "来源类型", "序列全长", "区间(原样)", "坐标(1-based)", "链",
                    "截取长度", "序列", "备注"])
        for r in rep["results"]:
            coord = f"{r.get('start')}-{r.get('end')}" if r.get("start") else ""
            w.writerow([r.get("src", ""), "NCBI" if r.get("from") == "ncbi" else "本地",
                        r.get("src_len", ""), r.get("region", ""), coord,
                        r.get("strand", ""), r.get("len", 0),
                        r.get("seq", ""), r.get("error") or ""])
        return buf.getvalue()

    def extra(self, ctx: RunContext, action: str, params: dict) -> dict:
        """x/{action} 接口：下载 FASTA / 单段序列。"""
        if action == "fasta":
            p = ctx.path("out.fasta")
            if not os.path.exists(p):
                raise ToolError("本次任务没有生成 FASTA（可能全部失败）")
            with open(p, encoding="utf-8") as f:
                return {"name": "seq_extract.fasta", "text": f.read()}
        raise ToolError(f"工具 {self.manifest.id} 未提供接口：{action}")


def _probe_length(acc: str, api_key: str = "") -> int:
    """esummary 拿不到长度时的兜底：逐段放大探测（很少走到）。"""
    try:
        meta = esummary_meta([acc], api_key)
        m = meta.get(acc) or {}
        return int(m.get("slen") or 0)
    except Exception:
        return 0


# 注册表扫描时导入本模块，取这个模块级实例作为工具对象
TOOL = SeqExtractTool()


# ================================================================ 自检
if __name__ == "__main__":
    print("== 坐标区间解析 ==")
    for txt, style in [("100-200", COORD_1CLOSED), ("100..200", COORD_1CLOSED),
                       ("100:200", COORD_1CLOSED), ("100 200", COORD_1CLOSED),
                       ("200-100", COORD_1CLOSED), ("100-200 rc", COORD_1CLOSED),
                       ("-100--1", COORD_1CLOSED), ("100-200", COORD_0HALF),
                       ("50", COORD_1CLOSED), ("1-100, 200-300", COORD_1CLOSED)]:
        rs = parse_regions(txt, style)
        info = [(r.start, r.end, r.reverse, r.resolve(1000, style)) for r in rs]
        print(f"  {txt!r:22s} [{style}] -> {info}")

    print("\n== 本地序列截取 ==")
    seq = "".join("ACGT"[(i * 7) % 4] for i in range(100))
    src = {"name": "demo", "desc": "测试序列", "length": len(seq), "from": "local", "_seq": seq}
    tool = SeqExtractTool()
    for txt in ["1-10", "10-1", "-10--1", "1-100"]:
        rg = parse_regions(txt)[0]
        try:
            r = tool._slice_one(src, rg, COORD_1CLOSED, 0, "", "keep")
            print(f"  {txt:10s} -> {r['label']:14s} len={r['len']:3d} {r['seq'][:30]}")
        except Exception as e:
            print(f"  {txt:10s} -> 错误：{e}")

    print("\n== accession 解析 ==")
    print("  ", parse_accessions("NC_076911.1, NM_000546.6\nNC_076911.1"))
    try:
        parse_accessions("hello world")
    except ToolError as e:
        print("  非法输入被拦：", e)

    print("\n== 反向互补 ==")
    print("  rc(ATGC) =", revcomp("ATGC"), "| rc(RYSW) =", revcomp("RYSW"))
    print("\n自检完成")
