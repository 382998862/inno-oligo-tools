# -*- coding: utf-8 -*-
"""引物探针 · BLAST 定位比对 —— 平台任务版适配器。

与单机版（primer-probe-定位比对工具.html）的关系
------------------------------------------------
原工具在浏览器里直连 EBI/NCBI，快但**没有任务记录**：关掉页面结果就没了。
这里把它做成**平台任务**：提交后写入「我的任务」，跑完点「查看报告」看结果、导 CSV。
算法口径与原工具一致（同一套 EBI 参数、同一套文本解析、同一套组合共定位逻辑），
并额外做了服务端级别的 NCBI 速度优化：

  1) 比对：EBI Job Dispatcher `ncbiblast`（NCBI BLAST+，库为 ENA/EMBL 镜像）
     POST /run          {email, program=blastn/megablast, stype=dna, database, sequence,
                         exp, alignments, scores, gapalign=true, align=0, wordsize, task}
     GET  /status/{id}  轮询 QUEUED → RUNNING → FINISHED
     GET  /result/{id}/out   取文本格式 BLAST 输出
     默认使用 megablast：对 20–30 bp 引物/探针比对速度显著快于普通 blastn。

  2) 解析：逐 hit 取 accession / 描述 / bits / E 值 / 一致性 / Query-Sbjct 区间
     → 合并区间算覆盖度；与原工具同口径提取物种。

  3) 组合共定位（in-silico PCR）：同一 accession 上若存在正向（+）与反向（−）命中，
     且间距在 20–5000 bp 之间，则判定为潜在扩增子；若中间还夹着一条正向探针命中，
     则标记为 F+R+P 共定位。

  4) 上下文序列：用 NCBI E-utilities efetch 取命中位置 ±40 nt。为了优化速度：
     * 优先批量请求（单次最多 10 个 accession）
     * 使用 NCBI API key（用户填写后并发限制从 3/s 提升到 10/s）
     * 本地文件缓存（按 accession+起止坐标）避免重复拉取
     * 并发控制：用线程池同时处理多个批量请求，但严格限制每秒请求数

设计要点
------------------------------------------------
* **绝不在事件循环里做网络 I/O**：整个流程丢进 `asyncio.to_thread`，
  否则一次几分钟的 BLAST 会卡死整个平台的 HTTP 服务。
* 支持协作式中断：轮询间隙检查 `ctx.is_cancelled()`。
* 原始 BLAST 输出按序列落盘（raw_1.txt…），报告页可回看。
"""
from __future__ import annotations

import asyncio
import csv as _csv
import gzip
import io as _io
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from engine.tools import RunContext, ToolBase, ToolError

EBI = "https://www.ebi.ac.uk/Tools/services/rest/ncbiblast"
EFETCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"

UA = "Inno-Oligo-PrimerProbeLocate/1.0 (internal research tool)"
MAX_SEQ = 90                    # 一次最多 90 条（≈30 套 F/R/P，支持直接导入设计报告 CSV）
MAX_TAXIDS = 8                  # 一次最多同时比对 8 个 TaxID
DEFAULT_EBI_EMAIL = "382998862@qq.com"   # 自动降级到 EBI 在线比对时的默认联系邮箱
POLL_INTERVAL = 10.0            # 轮询间隔（秒）；多条序列并行轮询，10s 已足够且对 EBI 更礼貌
POLL_TIMEOUT = 60 * 60          # 单条序列最长等待 60 分钟
                                # （实测 EBI 高峰期排队可超 40 分钟才转 RUNNING，过短会把能跑完的任务误杀）
POLL_STUCK = 60 * 40            # QUEUED 状态 40 分钟没变化才视为队列卡死，主动放弃
FLANK = 40                      # 上下文侧翼长度
DEFAULT_WORDSIZE = 6            # 短序列模式
DEFAULT_PROGRAM = "megablast"   # 短引物/探针推荐：比 blastn 快很多

# EBI ncbiblast 的合法库名（照搬原工具取值）
DATABASES = [
    ("em_all", "ENA 全库（≈NCBI nt，特异性检查首选，较慢）"),
    ("em_vrl", "病毒 Viruses"),
    ("em_pro", "原核 Prokaryotes"),
    ("em_fun", "真菌 Fungi"),
    ("em_pln", "植物 Plants"),
    ("em_hum", "人类 Human"),
    ("em_mam", "哺乳动物 Mammals"),
    ("em_vrt", "脊椎动物 Vertebrates"),
    ("em_rod", "啮齿类 Rodents"),
    ("em_phg", "噬菌体 Phage"),
    ("em_syn", "人工合成 Synthetic"),
]
DB_VALUES = {v for v, _ in DATABASES}
DEFAULT_DB = "em_all"

# NCBI 速率限制（无 key 3/s；有 key 10/s）
NCBI_RPS_NO_KEY = 3.0
NCBI_RPS_WITH_KEY = 10.0
EFETCH_BATCH = 10               # 单次 efetch 最多 accession 数


# ================================================================ HTTP 小工具

def _ctx_ssl() -> ssl.SSLContext:
    return ssl.create_default_context()


def _explain_http_error(e: urllib.error.HTTPError) -> str:
    """把 EBI/NCBI 的错误说明挖出来——只报 "HTTP 400" 等于没说。"""
    try:
        body = e.read().decode("utf-8", "replace")
    except Exception:
        body = ""
    m = re.search(r"<description>([\s\S]*?)</description>", body or "")
    msg = re.sub(r"\s+", " ", m.group(1)).strip() if m else (body or "").strip()[:200]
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


def _post_form(url: str, fields: dict, timeout: float = 60,
               tries: int = 3, gap: float = 2.0) -> str:
    """提交表单，带抖动重试（应对偶发 SSL EOF / 连接重置）。"""
    body = urllib.parse.urlencode(fields).encode()
    last = None
    for k in range(tries):
        req = urllib.request.Request(url, data=body, headers={
            "User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"})
        try:
            return _open(req, timeout).decode("utf-8", "replace")
        except Exception as e:
            last = e
            if isinstance(e, ToolError) and "HTTP 4" in str(e):
                raise
            if k + 1 < tries:
                time.sleep(gap * (k + 1) * 0.7)
    raise ToolError(f"提交 EBI 连续 {tries} 次失败：{last}")


def _get_retry(url: str, timeout: float = 90, tries: int = 5,
               gap: float = 5.0, what: str = "请求") -> str:
    """网络抖动退避重试；4xx 不重试。"""
    last = None
    for k in range(tries):
        try:
            return _get(url, timeout)
        except Exception as e:
            last = e
            if isinstance(e, ToolError) and "HTTP 4" in str(e):
                raise
            time.sleep(gap * (k + 1) * 0.6)
    raise ToolError(f"{what}连续 {tries} 次失败：{last}")


# ================================================================ 序列解析

class ReferenceTooLarge(Exception):
    """参考基因组超出本地下载预算：调用方应自动转为在线比对。"""


def parse_taxids(raw) -> list[str]:
    """解析「多个 TaxID」：支持逗号 / 分号 / 空格 / 换行分隔，去重并保持输入顺序。"""
    s = str(raw or "").strip()
    if not s:
        return []
    out: list[str] = []
    for x in re.split(r"[,;，；\s]+", s):
        x = x.strip()
        if not x:
            continue
        if not re.match(r"^\d{1,9}$", x):
            raise ValueError(f"TaxID 必须是数字（NCBI Taxonomy ID）：{x}")
        if x not in out:
            out.append(x)
    return out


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


def rc(s: str) -> str:
    """反向互补。"""
    m = {"A": "T", "T": "A", "G": "C", "C": "G", "U": "A",
         "R": "N", "Y": "N", "N": "N"}
    return "".join(m.get(c, "N") for c in reversed(s.upper()))


# ================================================================ TaxID 模式
#
# 用户输入 NCBI TaxID：
#   * rank=genus   → 属内物种定位：在该属的所有核酸序列里按「物种」抽样，尽量覆盖不同种；
#   * rank=species → 种内定位：在该种的所有株/分离株里取样；
#   * 其它 rank（isolate / subspecies / family…）→ 按该 taxon 取样（标注实际 rank）。
# 取回序列后不再走 EBI BLAST，而是在本地做 IUPAC 感知的定位（正/反链）——
# 短引物比远程 BLAST 更可控、更快，也能给出逐位比对细节。

ESEARCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
ESUMMARY = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
MAX_TAX_SEQ = 50
MAX_ASM_RECORDS = 200           # 单个组装最多保留多少条记录（染色体+质粒/节段）
MAX_TAX_MB = 300                # 单次总长上限（人类最大染色体 ≈249 Mb，需留余量）
TAX_FLANK = 20                  # 组合明细里参考序列两侧各留多少 nt


def parse_fasta_records(text: str) -> list[dict]:
    """解析 FASTA（保留完整 header），返回 [{"name","seq"}]。"""
    out: list[dict] = []
    name, buf = None, []
    for line in (text or "").replace("\r", "").split("\n"):
        line = line.strip()
        if not line:
            continue
        if line.startswith(">"):
            if name is not None:
                out.append({"name": name, "seq": "".join(buf).upper()})
            name = line[1:].strip()
            buf = []
        elif name is not None:
            buf.append(re.sub(r"[^A-Za-z]", "", line))
    if name is not None:
        out.append({"name": name, "seq": "".join(buf).upper()})
    return [x for x in out if x["seq"]]


def _eutils(url: str, params: dict, api_key: str = "", timeout: float = 60) -> str:
    p = dict(params)
    if api_key:
        p["api_key"] = api_key
    # NCBI 限流：无 key 3/s，有 key 10/s，留一点余量
    time.sleep(0.12 if api_key else 0.36)
    return _get_retry(url + "?" + urllib.parse.urlencode(p), timeout=timeout,
                      what="NCBI E-utilities")


def resolve_taxon(taxid: str, api_key: str = "") -> dict:
    raw = _eutils(ESUMMARY, {"db": "taxonomy", "id": str(taxid), "retmode": "json"}, api_key)
    d = json.loads(raw)
    item = (d.get("result") or {}).get(str(taxid)) or {}
    if not item.get("scientificname"):
        raise ToolError(f"NCBI 找不到 TaxID {taxid}（请填数字 TaxID，而不是物种名）")
    rank = (item.get("rank") or "").lower()
    scope = "genus" if rank == "genus" else ("species" if rank == "species" else "taxon")
    return {"taxid": str(taxid), "name": item["scientificname"], "rank": rank,
            "lineage": item.get("lineage") or "", "scope": scope}


def _species_key(org: str) -> str:
    """物种名归一：'Carnivore protoparvovirus 1' 保留三段；普通双名取前两段。"""
    w = (org or "").split()
    if len(w) >= 3 and w[2].isdigit():
        return " ".join(w[:3])
    return " ".join(w[:2])


# ================================================================ 快速通道：UCSC BLAT
#
# 真核宿主基因组几 Gb，本地下载不可行、EBI 全库比对又要十几分钟。
# UCSC BLAT 专为短序列设计（tileSize 11），20–30 nt 引物通常 1–3 秒返回，
# 直接给出「染色体 + 坐标 + 链向 + 错配」，正好是定位要的结果。
# 局限：只覆盖 UCSC 有组装的物种；不支持 IUPAC；<20 nt 无效。

UCSC_DB = {
    "homo sapiens": "hg38",
    "mus musculus": "mm39",
    "rattus norvegicus": "rn7",
    "sus scrofa": "susScr11",
    "bos taurus": "bosTau9",
    "canis lupus familiaris": "canFam6",
    "felis catus": "felCat9",
    "gallus gallus": "galGal6",
    "oryctolagus cuniculus": "oryCun2",
    "macaca mulatta": "rheMac10",
    "macaca fascicularis": "macFas5",
    "equus caballus": "equCab3",
    "ovis aries": "oviAri4",
    "danio rerio": "danRer11",
    "drosophila melanogaster": "dm6",
    "caenorhabditis elegans": "ce11",
    "saccharomyces cerevisiae": "sacCer3",
}
BLAT = "https://genome.ucsc.edu/cgi-bin/hgBlat"

# UCSC 里这几个组装都是数百 Mb～3 Gb 的真核大基因组：下载不可行，
# 直接走 BLAT，连 NCBI Assembly 都不用查（省十几秒，也避免 E-utilities 卡住）。
UCSC_BIG = {
    "hg38", "mm39", "rn7", "susScr11", "bosTau9", "canFam6", "felCat9",
    "galGal6", "oryCun2", "rheMac10", "macFas5", "equCab3", "oviAri4", "danRer11",
}


def ucsc_db_of(taxon_name: str) -> str:
    """物种学名 → UCSC 组装名；没有则返回空串（调用方回落 EBI）。"""
    return UCSC_DB.get((taxon_name or "").strip().lower(), "")


def ebi_db_of(taxon: dict) -> str:
    """按 lineage 选更窄的 EBI 库：窄库比 em_all 快 5–10 倍。"""
    name = (taxon.get("name") or "").strip().lower()
    lin = (taxon.get("lineage") or "").lower()
    if name == "homo sapiens":
        return "em_hum"
    for kw, db in (("mammalia", "em_mam"), ("primates", "em_mam"),
                   ("aves", "em_vrt"), ("reptilia", "em_vrt"),
                   ("amphibia", "em_vrt"), ("vertebrata", "em_vrt"),
                   ("viridiplantae", "em_pln"), ("streptophyta", "em_pln"),
                   ("fungi", "em_fun"), ("bacteria", "em_pro"),
                   ("viruses", "em_vrl")):
        if kw in lin:
            return db
    return "em_all"


def _blat_get(url: str, timeout: float = 45) -> str:
    """UCSC 专用请求：必须用极简 UA。

    实测带完整 Chrome UA 会被 Cloudflare Turnstile 拦成人机验证页（返回 HTML），
    而 `Mozilla/5.0` 能直接拿到 JSON；拿不到 JSON 时由调用方回落 EBI。
    """
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    return _open(req, timeout).decode("utf-8", "replace")


_IUPAC_SETS = {
    "A": "A", "C": "C", "G": "G", "T": "T", "U": "T",
    "R": "AG", "Y": "CT", "S": "CG", "W": "AT", "K": "GT", "M": "AC",
    "B": "CGT", "D": "AGT", "H": "ACT", "V": "ACG", "N": "ACGT",
}
DEG_LIMIT = 64          # 单条序列最多展开 64 种（≈3 个 N 或 6 个双选位点）


def expand_iupac(seq: str, limit: int = DEG_LIMIT) -> tuple[list[str], bool]:
    """把 IUPAC 简并序列展开成具体序列。

    BLAT 不认识 R/Y/N 这类简并码（会把整条查不到），所以含简并位点的引物
    必须先展开成若干条具体序列分别比对。返回 (变体列表, 是否因超限被截断)。
    """
    s = (seq or "").upper().replace("U", "T")
    if not re.search(r"[^ACGT]", s):
        return [s], False
    out = [""]
    for ch in s:
        opts = _IUPAC_SETS.get(ch)
        if not opts:
            return [s], False          # 含非核酸字符，原样返回，交由上层报错
        nxt: list[str] = []
        truncated = False
        for p in out:
            for c in opts:
                nxt.append(p + c)
                if len(nxt) >= limit:
                    truncated = True
                    break
            if truncated:
                break
        out = nxt
        if truncated:
            return out, True
    return out, False


def _blat_one(seq: str, db: str, organism: str, max_items: int = 100) -> list[dict]:
    """对单个物种组装做一次 BLAT（序列必须是纯 ACGT）。"""
    params = {
        "userSeq": seq, "type": "DNA", "db": db, "output": "json",
        "maxItems": str(max_items), "minScore": "16", "oneOff": "1",
    }
    url = BLAT + "?" + urllib.parse.urlencode(params)
    last = None
    for attempt in range(3):
        try:
            txt = _blat_get(url, timeout=20)
            if not txt.lstrip().startswith("{"):
                raise ToolError("BLAT 返回了人机验证页（不是 JSON）")
            data = json.loads(txt)
            break
        except Exception as e:
            last = e
            time.sleep(1.2 * (attempt + 1))
    else:
        raise ToolError(f"BLAT 请求失败：{str(last)[:140]}")
    rows = data.get("blat") or []
    hits: list[dict] = []
    qsize = len(seq)
    for r in rows:
        # 列序固定：matches, misMatches, repMatches, nCount, qNumInsert, qBaseInsert,
        #          tNumInsert, tBaseInsert, strand, qName, qSize, qStart, qEnd,
        #          tName, tSize, tStart, tEnd, blockCount, ...
        matches, mism = int(r[0]), int(r[1])
        strand, qsize = r[8], int(r[10])
        qs, qe = int(r[11]), int(r[12])
        chrom, tsize = r[13], int(r[14])
        ts, te = int(r[15]), int(r[16])
        aln = matches + mism
        ident_pct = round(matches / aln * 100, 1) if aln else 0.0
        span = [ts + 1, te]                     # BLAT 是 0-based，转 1-based 闭区间
        hsp = {
            "bits": float(matches), "e": 0.0,
            "ident": [matches, aln], "ident_pct": ident_pct,
            "strand": strand, "strand_set": True,
            "qs": [[qs + 1, qe]], "ss": [span],
            "span": span,
            "cov": round((qe - qs) / qsize * 100, 1) if qsize else 0.0,
        }
        hits.append({
            "def": f"{db} {chrom}:{span[0]}-{span[1]} ({strand})",
            "acc": f"{db}:{chrom}",             # 带库前缀，避免不同物种同名染色体被误配
            "desc": f"{db} {chrom}",
            "raw": [], "sp": organism,
            "hsps": [hsp], "ident": hsp["ident"], "ident_pct": ident_pct,
            "strand": strand, "span": span, "cov": hsp["cov"],
            "mm": mism, "n_hsp": 1,
        })
    hits.sort(key=lambda h: (-h["ident_pct"], h["mm"]))
    return hits


def blat_search(seq: str, db: str, organism: str, max_items: int = 100) -> list[dict]:
    """对单个物种组装做 BLAT；含简并碱基时先展开成多条具体序列再合并命中。"""
    variants, truncated = expand_iupac(seq)
    if len(variants) == 1:
        return _blat_one(variants[0], db, organism, max_items)

    from concurrent.futures import ThreadPoolExecutor, as_completed

    lists: list[list[dict]] = []
    errs = 0
    with ThreadPoolExecutor(max_workers=min(4, len(variants))) as pool:
        futs = [pool.submit(_blat_one, v, db, organism, max_items) for v in variants]
        for f in as_completed(futs):
            try:
                lists.append(f.result())
            except Exception:
                errs += 1
    if errs == len(variants):
        raise ToolError("BLAT 简并展开后全部查询失败")

    seen: set[tuple] = set()
    merged: list[dict] = []
    for hs in lists:
        for h in hs:
            k = (h["acc"], h["span"][0], h["span"][1], h["strand"])
            if k in seen:
                continue
            seen.add(k)
            merged.append(h)
    merged.sort(key=lambda h: (-h["ident_pct"], h["mm"]))
    if truncated:
        merged = merged[:max_items]
    return merged


def _select_entries(entries: list[dict], rank: str, max_seq: int) -> list[dict]:
    """属：按物种轮转抽样，尽量覆盖不同种；种/其它：按顺序取。"""
    if rank != "genus":
        return entries[:max_seq]
    by: dict[str, list[dict]] = {}
    for e in entries:
        key = _species_key(e.get("organism")) or e.get("acc", "")
        by.setdefault(key, []).append(e)
    keys = list(by.keys())
    out: list[dict] = []
    while len(out) < max_seq and any(by[k] for k in keys):
        for k in keys:
            if by[k]:
                out.append(by[k].pop(0))
            if len(out) >= max_seq:
                break
    return out


def _get_bytes(url: str, timeout: float = 120) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    return _open(req, timeout)


def _head_size(url: str, timeout: float = 30) -> int:
    """下载前先看压缩包大小：超大基因组直接跳过，避免白下载几百 MB。"""
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout, context=_ctx_ssl()) as r:
            return int(r.headers.get("Content-Length") or 0)
    except Exception:
        return 0


# ---- 染色体 / contig 过滤 ----

_CHROM_SPLIT = re.compile(r"[,;、，\s]+")
# NCBI accession：1–2 个字母 + 可选下划线 + ≥5 位数字（NC_000001、CM000663、JQ268284）；
# 数字太短的（chr1、NODE_12）不是 accession，不能走单条直取。
_ACC_KEY_RE = re.compile(r"^[A-Za-z]{1,2}_?\d{5,}(?:\.\d+)?$")

# 罗马数字染色体名（酵母 S288C 用 chromosome I…XVI，很多新组装改用 chromosome 1…16）
_ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8,
          "ix": 9, "x": 10, "xi": 11, "xii": 12, "xiii": 13, "xiv": 14, "xv": 15,
          "xvi": 16, "xvii": 17, "xviii": 18, "xix": 19, "xx": 20, "xxi": 21,
          "xxii": 22, "xxiii": 23, "xxiv": 24}
_CHROM_TOKEN_RE = re.compile(r"(?:chromosome|chr)\s*([ivxlcdm]+|\d+)(?![0-9a-z])")
_BARE_CHROM_RE = re.compile(r"^(?:chromosome|chr)?\s*([ivxlcdm]+|\d+)$")
_INT_TO_ROMAN = {v: k.upper() for k, v in _ROMAN.items()}

MAX_ACC = 20                    # 「指定 Accession」模式一次最多几个参考序列
# 用户手填的 accession 校验（比染色体判断宽松：允许 M1 这种老记录）
_ACC_LOOSE_RE = re.compile(r"^[A-Za-z]{1,6}_?\d+(?:\.\d+)?$")


def parse_accessions(text: str) -> list[str]:
    """从多行 / 逗号 / 空格分隔的文本里抽 accession，去重保序。"""
    toks = [t for t in re.split(r"[,;、，\s]+", (text or "").strip()) if t]
    out: list[str] = []
    seen: set[str] = set()
    for t in toks:
        k = t.upper()
        if k in seen:
            continue
        seen.add(k)
        out.append(t)
    return out


def _norm_chrom_token(tok: str) -> str:
    """染色体编号归一化：I / i / 1 / 01 → "1"。"""
    t = (tok or "").strip().lower()
    if t in _ROMAN:
        return str(_ROMAN[t])
    if t.isdigit():
        return str(int(t))
    return t


def _split_chrom(chrom: str) -> list[str]:
    """把「chr1, NC_000001.11 NODE_12」拆成多个关键词。"""
    return [k for k in _CHROM_SPLIT.split((chrom or "").strip()) if k]


def _is_accession_key(key: str) -> bool:
    return bool(_ACC_KEY_RE.match(key or ""))


def _chrom_title_variants(key: str) -> list[str]:
    """chr1 / chromosome I 这类名字在核酸库标题里可能的写法（字母形式 + 数字形式）。"""
    kl = (key or "").strip()
    low = kl.lower()
    m = _BARE_CHROM_RE.match(low)
    if m and (low.isdigit() or low in _ROMAN or low.startswith(("chr", "chromosome"))):
        tok = m.group(1).lower()
        out = [f"chromosome {tok}"]
        n = _norm_chrom_token(tok)
        if n.isdigit():
            if n != tok:
                out.append(f"chromosome {n}")
            roman = _INT_TO_ROMAN.get(int(n))
            if roman and roman.lower() != tok:
                out.append(f"chromosome {roman.lower()}")
        return out
    return [kl]


def _chrom_match(name: str, key: str) -> bool:
    """记录头（FASTA 描述行 / 核酸库标题）是否匹配某个染色体 / contig 名称。

    支持三类写法，且数字/字母按边界匹配（"1" 不会误命中 "11"、"21"）：
      - accession：NC_001133 / NC_001133.9 / CM000663
      - 染色体：chr1 / chrI / chromosome 1 / chromosome I / 1
      - contig：NODE_12 / contig00007 / CTG123 / JHEU01000001

    染色体编号会把罗马数字与阿拉伯数字视为等价：填 chrI 也能匹配
    「chromosome 1」（不同菌株/组装的命名不统一，S288C 用 I…XVI，新组装常用 1…16）。
    """
    hl = (name or "").lower()
    kl = (key or "").strip().lower()
    if not hl or not kl:
        return False
    acc = (hl.split() or [""])[0]
    if acc.split(".")[0] == kl.split(".")[0]:        # 第一列就是 accession
        return True

    # 线粒体别名：chrm / chrmt / mt / mtdna / mitochondrion（标题里写的是 mitochondrion）
    if kl in ("chrm", "chrmt", "chr_m", "chr_mt", "mt", "mtdna", "mtdna",
              "mitochondrion", "mitochondria"):
        return "mitochondri" in hl

    # 染色体编号：chrI / chr1 / chromosome I / chromosome 1 / 1
    bare = _BARE_CHROM_RE.match(kl)
    if bare and (kl.isdigit() or kl in _ROMAN or kl.startswith(("chr", "chromosome"))):
        raw_tok = bare.group(1).lower()
        # 先按字母/数字原样比（chrX 只认 chromosome X，不会被当成罗马数字 10）；
        # 再按编号归一化兜底（chr1 能匹配 S288C 的 chromosome I，chrIV 匹配 chromosome 4）。
        for mt in _CHROM_TOKEN_RE.finditer(hl):
            if mt.group(1).lower() == raw_tok:
                return True
        if raw_tok in ("x", "y"):
            return False        # 性染色体 X/Y：不做罗马数字兜底，否则 chrX 会命中 10 号
        want = _norm_chrom_token(raw_tok)
        for mt in _CHROM_TOKEN_RE.finditer(hl):
            if _norm_chrom_token(mt.group(1)) == want:
                return True
        # 纯编号 / chrN 形到这里就结束，不能再走下面的子串兜底
        # （否则 chr11 会命中 "NC_000001.11" 里的 .11）
        return False

    variants = {kl}
    if kl.startswith("chromosome"):
        rest = kl[len("chromosome"):].strip()
        if rest:
            variants.add(rest)
    if kl.startswith("chr") and len(kl) > 3:
        variants.add(kl[3:])
    for v in variants:
        v = v.strip()
        if not v:
            continue
        if len(v) == 1:
            # 单字母（酵母 chromosome I）：只认「chromosome I」，否则太容易误中
            if re.search(r"chromosome\s+" + re.escape(v) + r"(?![0-9a-z])", hl):
                return True
            continue
        if re.search(r"(?<![0-9a-z])" + re.escape(v) + r"(?![0-9a-z])", hl):
            return True
    return False


def _pick_records(recs: list[dict], keys: list[str]) -> list[dict]:
    """按关键词过滤记录（任一关键词命中即可）；keys 为空表示全部保留。"""
    if not keys:
        return recs
    return [r for r in recs if any(_chrom_match(r.get("name") or r.get("title") or "", k)
                                   for k in keys)]


def _assembly_genomes(taxon: dict, max_seq: int, max_mb: int,
                      api_key: str, ctx: RunContext,
                      chrom: str = "", diag: dict | None = None) -> list[dict]:
    """NCBI Assembly 库 → Complete Genome → genomic.fna.gz（真正的完整基因组）。

    chrom 非空时只保留名称匹配该染色体 / contig 的记录（下载的是整包，过滤在解析后做），
    这样大基因组（几十条染色体）只把目标那条带进比对。
    """
    taxid = taxon["taxid"]
    keys = _split_chrom(chrom)
    ids: list[str] = []
    for status in ("Complete Genome", "Chromosome"):
        # 很多真核生物（如果蝇）最高只有 Chromosome 级组装；Complete Genome 没有时用它，
        # 比回退核酸库拿到 20 kb 的「complete genome」伪记录可靠得多。
        term = f'txid{taxid}[Organism:exp] AND "{status}"[Assembly Status]'
        raw = _eutils(ESEARCH, {"db": "assembly", "term": term,
                                "retmax": str(min(300, max(max_seq * 10, 20))),
                                "retmode": "json"}, api_key)
        ids = ((json.loads(raw).get("esearchresult") or {}).get("idlist") or [])
        if ids:
            break
    if not ids:
        return []

    meta: dict[str, dict] = {}
    for i in range(0, len(ids), 200):
        chunk = ids[i:i + 200]
        raw = _eutils(ESUMMARY, {"db": "assembly", "id": ",".join(chunk), "retmode": "json"}, api_key)
        res = (json.loads(raw).get("result") or {})
        for uid in chunk:
            it = res.get(uid) or {}
            if not it:
                continue
            ftp = (it.get("ftppath_refseq") or it.get("ftppath_genbank") or "").strip()
            if not ftp:
                continue
            meta[uid] = {"uid": uid,
                         "acc": it.get("assemblyaccession") or uid,
                         "assembly": it.get("assemblyaccession") or uid,
                         "organism": it.get("organism") or "",
                         "title": (it.get("assemblydescription") or it.get("assemblyname")
                                   or it.get("assemblyaccession") or ""),
                         "status": it.get("assemblystatus") or "",
                         "ftp": ftp}
    entries = [meta[u] for u in ids if u in meta]
    if not entries:
        return []

    select_limit = min(len(entries), max(max_seq * 2, 8))
    selected = _select_entries(entries, taxon.get("rank", ""), select_limit)
    budget = max(1, int(max_mb)) * 1_000_000
    out: list[dict] = []
    total = 0
    n_asm = 0
    tried = 0
    for e in selected:
        if n_asm >= max_seq or total >= budget:
            break
        # 指定了染色体时，同一 taxon 各组装命名基本一致；试 3 个还没命中就停，
        # 免得上百 MB 的组装一个个白下。
        if keys and tried >= 3:
            ctx.log(f"已尝试 {tried} 个组装都没有匹配「{chrom}」的记录，停止继续下载")
            break
        if getattr(ctx, "is_cancelled", lambda: False)():
            break
        base = e["ftp"].replace("ftp://", "https://").rstrip("/")
        name = base.split("/")[-1]
        url = f"{base}/{name}_genomic.fna.gz"
        size = _head_size(url)
        # 只取包内少数几条记录时，压缩包上限放宽到 2× 预算，否则大基因组整包会被预算直接挡掉；
        # 但仍然要防 OOM：包越大解压后越大，不能无上限下载。
        limit = budget - total
        if keys:
            limit = max(limit, budget * 2)
        if size and size > limit:
            ctx.log(f"Assembly {e['acc']} 压缩包 {size / 1e6:.1f} MB，超出上限，跳过")
            if diag is not None:
                diag.setdefault("too_big", []).append((e["acc"], round(size / 1e6, 1)))
            continue
        tried += 1
        try:
            data = _get_bytes(url, timeout=180)
            try:
                text = gzip.decompress(data).decode("utf-8", "replace")
            except OSError:
                text = data.decode("utf-8", "replace")
            recs = parse_fasta_records(text)
        except Exception as ex:
            ctx.log(f"Assembly {e['acc']} 基因组下载失败：{str(ex)[:100]}")
            continue
        if not recs:
            continue
        recs = sorted(recs, key=lambda x: -len(x["seq"]))
        if keys:
            picked = _pick_records(recs, keys)
            if not picked:
                if diag is not None and "names" not in diag:
                    diag["names"] = [(r["name"] or "")[:80] for r in recs[:12]]
                    diag["assembly"] = e["acc"]
                ctx.log(f"Assembly {e['acc']} 内没有名称匹配「{chrom}」的记录（共 {len(recs)} 条），跳过")
                continue
            ctx.log(f"Assembly {e['acc']}：{len(recs)} 条记录中命中「{chrom}」{len(picked)} 条")
            recs = picked
        if len(recs) > MAX_ASM_RECORDS:
            ctx.log(f"Assembly {e['acc']} 有 {len(recs)} 条记录，仅保留最长的 {MAX_ASM_RECORDS} 条")
        # 完整基因组 assembly 可能含多条记录（细菌染色体+质粒、分节段病毒的各节段），
        # 全部保留（按长度降序），否则引物靶在较小记录上会被漏掉。
        added = 0
        for ri, rec in enumerate(recs):
            if ri >= MAX_ASM_RECORDS or total >= budget:
                break
            L = len(rec["seq"])
            if total + L > budget:
                continue
            head = (rec["name"] or "").split()
            nucc = head[0] if head and re.match(r"^[A-Za-z]{1,6}_?\d", head[0]) else e["acc"]
            desc = rec["name"] or ""
            out.append({"uid": e["uid"], "acc": nucc, "assembly": e["assembly"],
                        "organism": e["organism"], "status": e.get("status", ""),
                        "title": (e["title"] + " · " + desc).strip(" ·"),
                        "length": L, "seq": rec["seq"], "source": "assembly"})
            total += L
            added += 1
        if added:
            n_asm += 1
        ctx.write_state(message=f"已从 NCBI Assembly 取回 {n_asm}/{max_seq} 个基因组"
                               f"（{len(out)} 条记录，{total / 1e6:.2f} Mb）…")
    return out


def _nuccore_refs(taxon: dict, max_seq: int, max_mb: int,
                  api_key: str, ctx: RunContext,
                  seq_type: str, gene: str, chrom: str = "") -> list[dict]:
    """核酸库路径：特定基因，或 Assembly 没有时的 complete genome/sequence 回退。"""
    taxid = taxon["taxid"]
    base = f"txid{taxid}[Organism:exp]"
    gene = (gene or "").strip()
    if seq_type == "gene":
        terms = [
            base + f' AND "{gene}"[Title]',
            base + f' AND "{gene}"[Gene Name]',
        ]
    else:
        terms = [
            # 只要完整基因组/完整序列；用二元 NOT（NCBI 不接受 "AND NOT"）排除部分组装记录。
            base + ' AND "complete genome"[Title] NOT "genome assembly"[Title]',
            base + ' AND "complete sequence"[Title] NOT "genome assembly"[Title]',
        ]
    ids: list[str] = []
    for term in terms:
        raw = _eutils(ESEARCH, {"db": "nuccore", "term": term,
                                "retmax": str(min(300, max_seq * 10)), "retmode": "json"}, api_key)
        ids = ((json.loads(raw).get("esearchresult") or {}).get("idlist") or [])
        if ids:
            break
    if not ids:
        if seq_type == "gene":
            raise ToolError(f"TaxID {taxid}（{taxon['name']}）下没有找到「{gene}」相关序列；"
                            f"请检查基因名，或改用「完整基因组」")
        raise ToolError(f"TaxID {taxid}（{taxon['name']}）下没有找到完整基因组/完整序列；"
                        f"请改用「特定基因」并填写基因名")

    meta: dict[str, dict] = {}
    for i in range(0, len(ids), 200):
        chunk = ids[i:i + 200]
        raw = _eutils(ESUMMARY, {"db": "nuccore", "id": ",".join(chunk), "retmode": "json"}, api_key)
        res = (json.loads(raw).get("result") or {})
        for uid in chunk:
            it = res.get(uid) or {}
            if not it:
                continue
            meta[uid] = {"uid": uid,
                         "acc": it.get("accessionversion") or uid,
                         "organism": it.get("organism") or "",
                         "title": it.get("title") or "",
                         "length": int(it.get("slen") or 0)}
    entries = [meta[u] for u in ids if u in meta]
    if not entries:
        raise ToolError("NCBI 返回了序列 ID，但取不到摘要信息")

    keys = _split_chrom(chrom) if seq_type != "gene" else []
    if keys:
        kept = [e for e in entries
                if any(_chrom_match(f"{e.get('acc', '')} {e.get('title', '')}", k) for k in keys)]
        if kept:
            ctx.log(f"核酸库路径按「{chrom}」过滤：{len(entries)} → {len(kept)} 条")
            entries = kept
        else:
            # 核酸库回退时每条记录本来就是「整条基因组」，名字里未必写染色体名；
            # 这里不硬报错，保持可用，只在日志里说明。
            ctx.log(f"核酸库路径没有名称匹配「{chrom}」的记录，保持全部 {len(entries)} 条")

    # 多取一些候选：WGS 主记录 efetch 可能为空，跳过后续补上
    select_limit = min(len(entries), max(max_seq * 3, 8))
    selected = _select_entries(entries, taxon.get("rank", ""), select_limit)
    budget = max(1, int(max_mb)) * 1_000_000
    # 超大记录（如 3 Gb 基因组）不要进 efetch，避免白下载
    selected = [e for e in selected if not e.get("length") or e["length"] <= budget]
    out: list[dict] = []
    total = 0
    for i in range(0, len(selected), 10):
        batch = selected[i:i + 10]
        raw = _eutils(EFETCH, {"db": "nuccore",
                               "id": ",".join(e["uid"] for e in batch),
                               "rettype": "fasta", "retmode": "text"}, api_key, timeout=90)
        recs = parse_fasta_records(raw)
        by_acc = {}
        for rec in recs:
            acc = (rec["name"].split()[0] if rec["name"] else "").split(".")[0]
            if acc:
                by_acc[acc] = rec
        for e in batch:
            if len(out) >= max_seq:
                break
            rec = by_acc.get(e["acc"].split(".")[0])
            if not rec:
                continue
            if e.get("length") and len(rec["seq"]) < e["length"] * 0.9:
                continue      # 取回的不是完整记录（部分序列 / WGS 主记录）
            if total + len(rec["seq"]) > budget:
                continue
            out.append({**e, "seq": rec["seq"], "source": "nuccore"})
            total += len(rec["seq"])
        ctx.write_state(message=f"已取回 {len(out)}/{max_seq} 条参考序列（{total / 1e6:.2f} Mb）…")
        if len(out) >= max_seq or total >= budget:
            break
    if not out:
        if seq_type == "gene":
            raise ToolError(f"取回的「{gene}」序列为空（可能都超过总长上限，请调大「最大总长」）")
        raise ToolError("取回的完整基因组为空（可能都超过总长上限，请调大「最大总长」）")
    return out


def _accession_refs(taxon: dict, accs: list[str], max_seq: int, max_mb: int,
                    api_key: str, ctx: RunContext) -> list[dict]:
    """按 accession 直取单条序列（如 NC_000001.11）。

    只指定某条染色体时走这条路，不必下载整个组装包（果蝇包 40+ MB、人 900+ MB），
    几条引物的定位也更小。先用 esearch 校验 accession 属于该 taxid，避免手误拿到别的物种。
    """
    taxid = taxon["taxid"]
    base = f"txid{taxid}[Organism:exp]"
    terms = [" OR ".join(f"{a.split('.')[0]}[Accession]" for a in accs)]
    raw = _eutils(ESEARCH, {"db": "nuccore", "term": base + " AND (" + terms[0] + ")",
                            "retmax": str(min(50, max(len(accs) * 2, 5))), "retmode": "json"}, api_key)
    ids = ((json.loads(raw).get("esearchresult") or {}).get("idlist") or [])
    if not ids:
        ctx.log(f"accession {', '.join(accs)} 在 TaxID {taxid} 下检索不到，改走 Assembly 下载")
        return []

    raw = _eutils(ESUMMARY, {"db": "nuccore", "id": ",".join(ids[:50]), "retmode": "json"}, api_key)
    res = (json.loads(raw).get("result") or {})
    entries: list[dict] = []
    for uid in ids[:50]:
        it = res.get(uid) or {}
        if not it:
            continue
        entries.append({"uid": uid,
                        "acc": it.get("accessionversion") or uid,
                        "organism": it.get("organism") or "",
                        "title": it.get("title") or "",
                        "length": int(it.get("slen") or 0)})
    want = {a.split(".")[0].upper() for a in accs}
    entries = [e for e in entries if e["acc"].split(".")[0].upper() in want] or entries
    if not entries:
        return []

    budget = max(1, int(max_mb)) * 1_000_000
    entries = [e for e in entries if not e.get("length") or e["length"] <= budget]
    if not entries:
        raise ToolError(f"指定的染色体超过「最大总长 {max_mb} Mb」，请调大该上限后再试"
                        f"（或改用「特定基因」只取目标基因）")
    entries = entries[:max(1, max_seq)]
    ctx.write_state(message=f"按 accession 直取 {len(entries)} 条序列…")

    out: list[dict] = []
    for i in range(0, len(entries), EFETCH_BATCH):
        batch = entries[i:i + EFETCH_BATCH]
        raw = _eutils(EFETCH, {"db": "nuccore",
                               "id": ",".join(e["uid"] for e in batch),
                               "rettype": "fasta", "retmode": "text"},
                      api_key, timeout=300)
        recs = parse_fasta_records(raw)
        by_acc = {(r["name"].split()[0] if r["name"] else "").split(".")[0]: r for r in recs}
        for e in batch:
            rec = by_acc.get(e["acc"].split(".")[0])
            if not rec:
                continue
            if len(rec["seq"]) < (e.get("length") or 0) * 0.9:
                ctx.log(f"{e['acc']} 取回长度 {len(rec['seq'])} < 摘要 {e['length']}，跳过")
                continue
            out.append({**e, "length": len(rec["seq"]), "seq": rec["seq"],
                        "source": "accession", "assembly": ""})
        if len(out) >= max_seq:
            break
    if not out:
        ctx.log("按 accession 直取没有拿到序列，改走 Assembly 下载")
    return out


def fetch_accession_refs(accs: list[str], max_seq: int, max_mb: int,
                         api_key: str, ctx: RunContext) -> list[dict]:
    """直接按 accession 取参考序列（不依赖 TaxID）。

    版本号可有可无：填 NC_000913 会取到 NC_000913.3（该 accession 的最新版本）。
    多条按提交顺序返回，重复的去掉。
    """
    base: list[str] = []
    for a in accs:
        b = a.split(".")[0]
        if b.upper() not in {x.upper() for x in base}:
            base.append(b)
    term = " OR ".join(f"{a}[Accession]" for a in base)
    raw = _eutils(ESEARCH, {"db": "nuccore", "term": term,
                            "retmax": str(min(200, max(len(base) * 4, 20))), "retmode": "json"}, api_key)
    ids = ((json.loads(raw).get("esearchresult") or {}).get("idlist") or [])
    if not ids:
        raise ToolError(f"NCBI 查不到这些 accession：{', '.join(accs[:5])}；请检查拼写")

    meta: dict[str, dict] = {}
    for i in range(0, len(ids), 200):
        chunk = ids[i:i + 200]
        raw = _eutils(ESUMMARY, {"db": "nuccore", "id": ",".join(chunk), "retmode": "json"}, api_key)
        res = (json.loads(raw).get("result") or {})
        for uid in chunk:
            it = res.get(uid) or {}
            acc = it.get("accessionversion") or ""
            if not acc:
                continue
            meta[uid] = {"uid": uid, "acc": acc,
                         "organism": it.get("organism") or "",
                         "title": it.get("title") or "",
                         "length": int(it.get("slen") or 0)}
    entries = [meta[u] for u in ids if u in meta]
    want = {b.upper() for b in base}

    def _ver(acc: str) -> int:
        p = acc.split(".")
        return int(p[1]) if len(p) > 1 and p[1].isdigit() else 0

    by: dict[str, dict] = {}
    for e in entries:
        key = e["acc"].split(".")[0].upper()
        if key not in want:
            continue
        if key not in by or _ver(e["acc"]) > _ver(by[key]["acc"]):
            by[key] = e
    ordered = [by[b.upper()] for b in base if b.upper() in by]
    if not ordered:
        raise ToolError(f"NCBI 没有返回这些 accession 的序列：{', '.join(accs[:5])}")

    budget = max(1, int(max_mb)) * 1_000_000
    too_long = [e for e in ordered if e.get("length") and e["length"] > budget]
    ordered = [e for e in ordered if not e.get("length") or e["length"] <= budget]
    if not ordered:
        mb = round(max(e["length"] for e in too_long) / 1e6, 1)
        raise ToolError(f"参考序列长 {mb} Mb，超过「最大总长 {max_mb} Mb」，请调大该上限")
    if too_long:
        ctx.log(f"跳过 {len(too_long)} 条超过总长上限的序列")
    ordered = ordered[:max(1, max_seq)]
    ctx.write_state(message=f"正在下载 {len(ordered)} 条参考序列…")

    out: list[dict] = []
    for i in range(0, len(ordered), EFETCH_BATCH):
        batch = ordered[i:i + EFETCH_BATCH]
        raw = _eutils(EFETCH, {"db": "nuccore",
                               "id": ",".join(e["uid"] for e in batch),
                               "rettype": "fasta", "retmode": "text"},
                      api_key, timeout=300)
        recs = parse_fasta_records(raw)
        by_acc = {(r["name"].split()[0] if r["name"] else "").split(".")[0].upper(): r
                  for r in recs}
        for e in batch:
            rec = by_acc.get(e["acc"].split(".")[0].upper())
            if not rec:
                continue
            if e.get("length") and len(rec["seq"]) < e["length"] * 0.9:
                ctx.log(f"{e['acc']} 取回长度 {len(rec['seq'])} < 摘要 {e['length']}，跳过")
                continue
            out.append({**e, "length": len(rec["seq"]), "seq": rec["seq"],
                        "source": "accession", "assembly": ""})
        ctx.write_state(message=f"已下载 {len(out)}/{len(ordered)} 条参考序列…")
    if not out:
        raise ToolError("参考序列下载为空（可能记录本身为空或已撤销），请换一个 accession")
    return out


def _accession_refs_by_name(taxon: dict, keys: list[str],
                            api_key: str, ctx: RunContext) -> list[dict]:
    """把 chr1 / chromosome I 这类名字先反查成 accession。

    为什么要这一步：人的 GRCh38 整包 fna.gz 近 1 GB，只为一两条染色体下载整包太浪费；
    核酸库里「Homo sapiens chromosome 1」这条记录本身就能单条 efetch（约 250 MB）。

    怎么做：直接按 accession 前缀把整批参考染色体捞回来（NC_* 最规范），本地再用
    _chrom_match 精确匹配标题。不能靠 "chromosome 1"[Title] 检索 —— 那个会把
    「... RefSeqGene on chromosome 1」这类基因片段（NG_）排到前面，抓出来不是染色体。
    """
    taxid = taxon["taxid"]
    base = f"txid{taxid}[Organism:exp]"
    pool: dict[str, dict] = {}
    mt_keys = {"chrm", "chrmt", "chr_m", "chr_mt", "mt", "mtdna",
               "mitochondrion", "mitochondria"}
    rounds = ["NC_*[Accession]"]
    if any(k.lower() in mt_keys for k in keys):
        rounds.append("mitochondrion[Title] AND refseq[Filter]")
    # 果蝇这类没有 NC_/NT_ 染色体的物种，靠染色体标题 + refseq 过滤（CM_ 记录）兜底
    rounds.append('"chromosome"[Title] AND refseq[Filter]')
    for acc_filter in rounds:
        raw = _eutils(ESEARCH, {"db": "nuccore", "term": base + " AND " + acc_filter,
                                "retmax": "300", "retmode": "json"}, api_key)
        ids = ((json.loads(raw).get("esearchresult") or {}).get("idlist") or [])
        if not ids:
            continue
        for i in range(0, len(ids), 200):
            chunk = ids[i:i + 200]
            raw = _eutils(ESUMMARY, {"db": "nuccore", "id": ",".join(chunk), "retmode": "json"}, api_key)
            res = (json.loads(raw).get("result") or {})
            for uid in chunk:
                it = res.get(uid) or {}
                acc = it.get("accessionversion") or ""
                if not acc:
                    continue
                pool[acc] = {"uid": uid, "acc": acc,
                             "organism": it.get("organism") or "",
                             "title": it.get("title") or "",
                             "length": int(it.get("slen") or 0)}
        if all(any(_chrom_match(f"{e['acc']} {e['title']}", k) for e in pool.values())
               for k in keys):
            break
    if not pool:
        return []

    out: list[dict] = []
    sp = (taxon.get("name") or "").strip().lower()
    for k in keys:
        hits = [e for e in pool.values() if _chrom_match(f"{e['acc']} {e['title']}", k)]
        if not hits:
            return []

        def _key(x):
            t = (x["title"] or "").lower()
            # 先要标题里写着本物种（避免抓到 Homo sp. Altai 这类近缘/古 DNA 参考）；
            # 线粒体再优先「<物种> mitochondrion」这种标准参考（不要亚种 M. m. musculus）。
            if sp and f"{sp} mitochondrion" in t:
                return (0, -x["length"])
            return (0 if sp and sp in t else 1, -x["length"])
        out.append(sorted(hits, key=_key)[0])
    names = {k: v["acc"] for k, v in zip(keys, out)}
    ctx.log("染色体名反查到 accession：" + "、".join(f"{k}={v}" for k, v in names.items()))
    return out


def fetch_taxon_sequences(taxon: dict, max_seq: int, max_mb: int,
                          api_key: str, ctx: RunContext,
                          seq_type: str = "genome", gene: str = "",
                          chrom: str = "") -> list[dict]:
    """完整基因组优先 NCBI Assembly 库（Complete Genome），没有则回退核酸库；特定基因走核酸库。

    chrom 非空时只取名称匹配的染色体 / contig（默认空 = 整基因组全部记录）。
    chrom 全是 accession 时先按 accession 直取；是 chr1 / chromosome I 这类名字时
    先反查 accession 再单条直取（大基因组不必下载整包），都失败才回退 Assembly 下载 + 过滤。
    """
    chrom = (chrom or "").strip()
    if seq_type == "gene":
        return _nuccore_refs(taxon, max_seq, max_mb, api_key, ctx, "gene", gene)
    keys = _split_chrom(chrom)
    if keys:
        if all(_is_accession_key(k) for k in keys):
            refs = _accession_refs(taxon, keys, max_seq, max_mb, api_key, ctx)
            if refs:
                return refs
        else:
            found = _accession_refs_by_name(taxon, keys, api_key, ctx)
            if found:
                refs = _accession_refs(taxon, [e["acc"] for e in found],
                                       max_seq, max_mb, api_key, ctx)
                if refs:
                    return refs
    diag: dict = {}
    refs = _assembly_genomes(taxon, max_seq, max_mb, api_key, ctx, chrom, diag)
    # 主组装整包超出下载预算时，即使捞到几条零碎小记录（质粒 / 片段），
    # 也不足以代表整个基因组，继续本地比对会误判「无命中」→ 直接转在线。
    if diag.get("too_big") and not keys:
        got = sum(len(r["seq"]) for r in refs) if refs else 0
        if got < 2_000_000:
            acc, mb = diag["too_big"][0]
            raise ReferenceTooLarge(
                f"TaxID {taxon['taxid']}（{taxon['name']}）的基因组包约 {mb} MB，"
                f"超出本地下载上限，已自动改为在线比对")
    if refs:
        return refs
    if keys and diag.get("names"):
        sample = "、".join(diag["names"][:6])
        raise ToolError(f"TaxID {taxon['taxid']}（{taxon['name']}）的组装 "
                        f"{diag.get('assembly', '')} 里没有名称匹配「{chrom}」的记录；"
                        f"可用记录名示例：{sample or '—'}")
    if keys and diag.get("too_big"):
        acc, mb = diag["too_big"][0]
        raise ToolError(f"组装 {acc} 的基因组包约 {mb} MB，超过当前总长上限，未下载；"
                        f"请改用 accession（如 NC_000001.11）或「特定基因」，或调大「最大总长」")
    if diag.get("too_big"):
        # 整个 taxon 的基因组都超出下载预算（真核大基因组）→ 上层改为在线比对
        acc, mb = diag["too_big"][0]
        raise ReferenceTooLarge(
            f"TaxID {taxon['taxid']}（{taxon['name']}）的基因组包约 {mb} MB，"
            f"超出本地下载上限，已自动改为在线比对")
    ctx.log("NCBI Assembly 没有可用的 Complete Genome，回退核酸库 complete genome/complete sequence")
    return _nuccore_refs(taxon, max_seq, max_mb, api_key, ctx, "genome", "", chrom)


# ---- 本地 IUPAC 定位（与「多序列比对」同一套鸽巢分段种子算法） ----

_LOC_COMP = {"A": "T", "C": "G", "G": "C", "T": "A", "U": "A",
             "R": "Y", "Y": "R", "S": "S", "W": "W", "K": "M", "M": "K",
             "B": "V", "V": "B", "D": "H", "H": "D", "N": "N"}
_LOC_SETS = {"A": "A", "C": "C", "G": "G", "T": "T", "U": "T",
             "R": "AG", "Y": "CT", "S": "CG", "W": "AT", "K": "GT", "M": "AC",
             "B": "CGT", "D": "AGT", "H": "ACT", "V": "ACG", "N": "ACGT"}


def _revcomp_iupac(seq: str) -> str:
    return "".join(_LOC_COMP.get(c, "N") for c in reversed(seq.upper()))


def _base_match(q: str, r: str) -> bool:
    if r == "N":
        return False
    sq, sr = _LOC_SETS.get(q), _LOC_SETS.get(r)
    if not sq or not sr:
        return False
    return any(c in sr for c in sq)


def _mism(seq: str, start: int, pat: str, cap: int) -> int:
    mm = 0
    for i, q in enumerate(pat):
        if not _base_match(q, seq[start + i]):
            mm += 1
            if mm > cap:
                return mm
    return mm


def _longest_acgt(seg: str, base_off: int) -> tuple[int, str]:
    best_run, best_off = "", base_off
    run_start = 0
    for j in range(len(seg) + 1):
        if j == len(seg) or seg[j] not in "ACGT":
            if j - run_start > len(best_run):
                best_run, best_off = seg[run_start:j], base_off + run_start
            run_start = j + 1
    return best_off, best_run


MAX_SITES = 4                   # 每条引探在每条参考上最多保留几个结合位点


def _sites(seq: str, pat: str, max_mm: int, limit: int = 1) -> list[tuple[int, int]]:
    """在 seq 正链上找 pat 的所有候选位点（≤ max_mm 错配），按 (错配, 位置) 排序取前 limit 个。

    为什么要返回多个：引物可能在参考上有多个结合位点（诱饵/同源区）。只取「最优一个」
    会让组合共定位错过真正的 F/R 配对，所以这里保留前几个候选，由组合分析去挑。
    """
    n, m = len(seq), len(pat)
    if not m or m > n or limit <= 0:
        return []
    seq = seq.upper().replace("U", "T")
    pat = pat.upper().replace("U", "T")

    exact: dict[int, int] = {}
    if all(c in "ACGT" for c in pat):
        # 全 ACGT 引物先做一次 C 级 str.find：大基因组（几十 Mb）也能瞬间找到精确位点
        pos = seq.find(pat)
        while pos >= 0 and len(exact) < limit:
            if "N" not in seq[pos:pos + m]:
                exact[pos] = 0
            pos = seq.find(pat, pos + 1)
        if max_mm <= 0 or len(exact) >= limit:
            ordered = sorted(exact.items(), key=lambda kv: (kv[1], kv[0]))[:limit]
            return [(mm, p) for p, mm in ordered]

    k = min(max_mm + 1, m)
    seeds: list[tuple[int, str]] = []
    for i in range(k):
        s, e = i * m // k, (i + 1) * m // k
        off, run = _longest_acgt(pat[s:e], s)
        if len(run) >= 3:
            seeds.append((off, run))

    if not seeds:
        if n > 200_000:
            ordered = sorted(exact.items(), key=lambda kv: (kv[1], kv[0]))[:limit]
            return [(mm, p) for p, mm in ordered]
        cand = dict(exact)
        for p0 in range(0, n - m + 1):
            mm = _mism(seq, p0, pat, max_mm)
            if mm <= max_mm:
                cand[p0] = mm
        ordered = sorted(cand.items(), key=lambda kv: (kv[1], kv[0]))[:limit]
        return [(mm, pos) for pos, mm in ordered]

    cand = dict(exact)
    for off, seed in seeds:
        start, hits = 0, 0
        while True:
            j = seq.find(seed, start)
            if j < 0:
                break
            hits += 1
            if hits > 50_000:
                break
            p0 = j - off
            if 0 <= p0 and p0 + m <= n and p0 not in cand:
                mm = _mism(seq, p0, pat, max_mm)
                if mm <= max_mm:
                    cand[p0] = mm
            start = j + 1
    ordered = sorted(cand.items(), key=lambda kv: (kv[1], kv[0]))[:limit]
    return [(mm, pos) for pos, mm in ordered]


def _best_site(seq: str, pat: str, max_mm: int) -> tuple[int, int] | None:
    r = _sites(seq, pat, max_mm, 1)
    return r[0] if r else None


def _locate_all(seq: str, pat: str, max_mm: int,
                limit: int = MAX_SITES) -> list[tuple[int, int, str]]:
    """正/反链合并后的候选位点列表：[(错配, 0-based start, '+/-')]。"""
    plus = [(mm, pos, "+") for mm, pos in _sites(seq, pat, max_mm, limit)]
    minus = [(mm, pos, "-") for mm, pos in _sites(seq, _revcomp_iupac(pat), max_mm, limit)]
    out: list[tuple[int, int, str]] = []
    seen: set[tuple[int, str]] = set()
    for mm, pos, st in sorted(plus + minus,
                              key=lambda x: (x[0], x[1], 0 if x[2] == "+" else 1)):
        key = (pos, st)
        if key in seen:
            continue
        seen.add(key)
        out.append((mm, pos, st))
        if len(out) >= limit:
            break
    return out


def _locate(seq: str, pat: str, max_mm: int) -> tuple[int, int, str] | None:
    r = _locate_all(seq, pat, max_mm, 1)
    return r[0] if r else None


def _role(name: str) -> str:
    """从引探名称猜角色：F=正向、R=反向、P=探针；猜不出返回 '?'。"""
    n = (name or "").strip().upper()
    if re.search(r"PROBE|探针|(^|[-_ ])P\d*($|[-_ ])", n):
        return "P"
    if re.search(r"REVERSE|REV|反向|下游|(^|[-_ ])R\d*($|[-_ ])", n):
        return "R"
    if re.search(r"FORWARD|FWD|正向|上游|(^|[-_ ])F\d*($|[-_ ])", n):
        return "F"
    return "?"


def taxid_results(queries: list[dict], refs: list[dict], max_mm: int) -> list[dict]:
    """每条引探 × 每条参考：本地定位（正/反链），生成与 BLAST 报表兼容的 hit。"""
    results: list[dict] = []
    for q in queries:
        L = len(q["seq"])
        lim = 0 if max_mm <= 0 else (1 if L < 12 else max_mm)
        hits: list[dict] = []
        for ref in refs:
            for (mm, start0, strand) in _locate_all(ref["seq"], q["seq"], lim, MAX_SITES):
                end0 = start0 + L
                oriented = q["seq"] if strand == "+" else _revcomp_iupac(q["seq"])
                seg = ref["seq"][start0:end0]
                marks = "".join("|" if _base_match(a, b) else "." for a, b in zip(oriented, seg))
                cs = max(0, start0 - FLANK)
                ce = min(len(ref["seq"]), end0 + FLANK)
                hits.append({
                    "acc": ref["acc"], "sp": ref["organism"], "desc": ref["title"],
                    "strand": strand, "span": [start0 + 1, end0],
                    "ident": [L - mm, L], "ident_pct": round(100 * (L - mm) / L, 1),
                    "mm": mm, "cov": 100.0, "e": 0.0, "bits": 0, "n_hsp": 1,
                    "raw": [f"Query  1 {oriented} {L}",
                            f"       {marks}",
                            f"Sbjct  {start0 + 1} {seg} {end0}"],
                    "context": {"start": cs + 1, "end": ce, "seq": ref["seq"][cs:ce]},
                    "local": True, "start0": start0, "end0": end0,
                })
        hits.sort(key=lambda h: (h["mm"], h["acc"], h["start0"]))
        results.append({"name": q["name"], "q_len": L, "n_hits": len(hits), "hits": hits})
    return results


def enrich_combos(combos: list[dict], queries: list[dict], refs: list[dict]) -> list[dict]:
    """给组合补上「参考片段 + F/P/R 行」的逐位比对明细。"""
    by_acc = {r["acc"]: r for r in refs}
    for c in combos:
        ref = by_acc.get(c.get("acc"))
        if not ref:
            continue
        fh, rh = c["f"]["h"], c["r"]["h"]
        a0, a1 = fh["start0"], rh["end0"]
        rs = max(0, a0 - TAX_FLANK)
        re_ = min(len(ref["seq"]), a1 + TAX_FLANK)
        detail = {"ref_start": rs + 1, "ref_end": re_,
                  "ref_seq": ref["seq"][rs:re_],
                  "amp_start": a0 - rs + 1, "amp_end": a1 - rs, "rows": []}
        items = [("F", c["f"]["qi"], fh)]
        if c.get("p"):
            items.append(("P", c["p"]["qi"], c["p"]["h"]))
        items.append(("R", c["r"]["qi"], rh))
        for role, qi, h in items:
            q = queries[qi]
            oriented = q["seq"] if h["strand"] == "+" else _revcomp_iupac(q["seq"])
            detail["rows"].append({"role": role, "name": q["name"], "strand": h["strand"],
                                   "start": h["start0"] - rs, "seq": oriented, "mm": h["mm"]})
        c["detail"] = detail
    return combos


# ================================================================ 物种启发式提取

_EN_STOP = {"virus", "isolate", "strain", "clone", "complete", "partial", "segment",
            "genome", "protein", "gene", "sequence", "chain", "fragment", "mrna"}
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


# ================================================================ BLAST 文本解析

_ACC_PREFIX = re.compile(r"^(?:gb|emb|dbj|ena|ref|tpg|tpe|lcl)\|([^|]+)", re.I)
RAW_MAX = 80


def _keep_raw(cur: dict, ln: str) -> None:
    buf = cur.get("raw")
    if buf is not None and len(buf) <= RAW_MAX:
        buf.append(ln)


def parse_blast(text: str) -> dict:
    """解析文本格式 BLAST 输出 → {q_len, hits[]}（按 HSP 拆分，与原工具同口径）。"""
    lines = (text or "").replace("\r", "").split("\n")
    q_len = 0
    m = re.search(r"Query\s*=?\s*\S*[\s\S]*?Length\s*=\s*(\d+)", "\n".join(lines))
    if m:
        q_len = int(m.group(1))

    hits: list[dict] = []
    cur = None
    hsp = None
    in_aln = False

    def close_hsp():
        if not hsp or not cur:
            return
        s0, s1 = float("inf"), -float("inf")
        for a, b in hsp["ss"]:
            s0, s1 = min(s0, a, b), max(s1, a, b)
        hsp["span"] = [s0, s1] if hsp["ss"] else None
        if hsp["span"] and not hsp["strand_set"]:
            hsp["strand"] = "-"
        if not hsp["qs"]:
            hsp["cov"] = 0.0
        else:
            ivs = sorted(hsp["qs"], key=lambda x: x[0])
            merged = [list(ivs[0])]
            for a, b in ivs[1:]:
                last = merged[-1]
                if a <= last[1] + 1:
                    last[1] = max(last[1], b)
                else:
                    merged.append([a, b])
            covered = sum(x[1] - x[0] + 1 for x in merged)
            hsp["cov"] = round(min(100.0, covered / q_len * 100), 1) if q_len else 0.0
        cur["hsps"].append(hsp)

    for ln in lines:
        if ln.startswith(">"):
            if cur:
                close_hsp()
                hits.append(cur)
            definition = ln[1:].strip()
            first = definition.split()[0] if definition.split() else ""
            acc = first
            mp = _ACC_PREFIX.match(acc)
            if mp:
                acc = mp.group(1)
            elif ":" in acc and not acc.startswith("AC:"):
                parts = acc.split(":")
                if re.match(r"^[A-Z]{2}_[A-Z0-9]{3}$", parts[0]) or parts[0].startswith(("ENA", "EM_PAT", "EM_")):
                    acc = ":".join(parts[1:])
            cur = {
                "def": definition, "acc": acc,
                "desc": definition[len(first):].strip(),
                "raw": [], "sp": guess_species(definition),
                "hsps": [],
            }
            in_aln = False
            continue
        if cur is None:
            continue

        m = re.match(r"^\s*Score\s*=\s*([\d.]+)\s*bits\s*\((\d+)\)\s*,?\s*Expect\s*=\s*(\S+)", ln)
        if m:
            close_hsp()
            e_raw = m.group(3)
            hsp = {
                "bits": float(m.group(1)),
                "e": float("1" + e_raw) if e_raw.startswith("e") else float(e_raw),
                "ident": None, "ident_pct": 0,
                "strand": "+", "strand_set": False,
                "ss": [], "qs": [],
            }
            _keep_raw(cur, ln)
            in_aln = True
            continue
        if not in_aln:
            continue

        m = re.search(r"Strand\s*=\s*(\w+)\/(\w+)", ln)
        if m and hsp:
            hsp["strand"] = "+" if m.group(2).lower() == "plus" else "-"
            hsp["strand_set"] = True
            _keep_raw(cur, ln)
            continue
        m = re.search(r"Identities\s*=\s*(\d+)\/(\d+)\s*\((\d+)%\)", ln)
        if m and hsp:
            hsp["ident"] = [int(m.group(1)), int(m.group(2))]
            hsp["ident_pct"] = int(m.group(3))
            _keep_raw(cur, ln)
            continue
        m = re.match(r"^\s*Query\s+(\d+)\s+\S+\s+(\d+)", ln)
        if m and hsp:
            hsp["qs"].append([int(m.group(1)), int(m.group(2))])
            _keep_raw(cur, ln)
            continue
        if re.match(r"^\s*Sbjct\s", ln):
            m = re.match(r"^\s*Sbjct\s+(\d+)\s+\S+\s+(\d+)", ln)
            if m:
                a, b = int(m.group(1)), int(m.group(2))
                hsp["ss"].append([min(a, b), max(a, b)])
            _keep_raw(cur, ln)
            continue
        if re.match(r"^ (Lambda|Gapped|Matrix|Gap Penalties|Effective)", ln):
            in_aln = False

    if cur:
        close_hsp()
        hits.append(cur)

    # hit 级字段取最优 HSP
    for h in hits:
        best = h["hsps"][0] if h["hsps"] else {
            "bits": 0.0, "e": float("inf"), "ident": None, "ident_pct": 0,
            "strand": "+", "span": None, "cov": 0.0,
        }
        h["bits"] = best["bits"]
        h["e"] = best["e"]
        h["ident"] = best["ident"]
        h["ident_pct"] = best["ident_pct"]
        h["strand"] = best["strand"]
        h["span"] = best["span"]
        h["cov"] = best["cov"]
        h["mm"] = (best["ident"][1] - best["ident"][0]) if best["ident"] else None
        h["n_hsp"] = len(h["hsps"])
        if len(h["raw"]) > RAW_MAX:
            h["raw"] = h["raw"][:RAW_MAX] + ["…（比对过长，已截断）"]

    return {"q_len": q_len, "hits": hits, "raw": text or ""}


# ================================================================ 上下文序列（NCBI efetch，带优化）

class ContextFetcher:
    """带缓存、批量、并发、限速的 NCBI efetch 取上下文序列器。"""

    def __init__(self, api_key: str = "", cache_dir: str = ""):
        self.api_key = (api_key or "").strip()
        self.cache_dir = cache_dir
        self.rps = NCBI_RPS_WITH_KEY if self.api_key else NCBI_RPS_NO_KEY
        self._last_req = 0.0
        self._lock = None  # 线程内串行即可，线程间由 executor 控制并发数
        if self.cache_dir:
            os.makedirs(self.cache_dir, exist_ok=True)

    def _cache_key(self, acc: str, s: int, e: int) -> str:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", acc.lower())
        return f"{safe}_{s}_{e}.fasta"

    def _cached(self, acc: str, s: int, e: int) -> dict | None:
        if not self.cache_dir:
            return None
        p = os.path.join(self.cache_dir, self._cache_key(acc, s, e))
        if not os.path.exists(p):
            return None
        try:
            with open(p, "r", encoding="utf-8") as f:
                txt = f.read()
            lines = txt.splitlines()
            header = lines[0] if lines else ""
            seq = "".join(lines[1:]).upper()
            return {"header": header, "seq": seq, "start": s, "end": e}
        except Exception:
            return None

    def _save_cache(self, acc: str, s: int, e: int, text: str) -> None:
        if not self.cache_dir:
            return
        try:
            p = os.path.join(self.cache_dir, self._cache_key(acc, s, e))
            with open(p, "w", encoding="utf-8") as f:
                f.write(text)
        except Exception:
            pass

    def _rate_limited_get(self, url: str, timeout: float = 60) -> str:
        """全局限速 sleep。"""
        now = time.time()
        gap = 1.0 / self.rps
        wait = gap - (now - self._last_req)
        if wait > 0:
            time.sleep(wait)
        try:
            return _get_retry(url, timeout=timeout, tries=3, what="NCBI efetch")
        finally:
            self._last_req = time.time()

    def _fetch_batch(self, batch: list[tuple[str, int, int, int, dict]]) -> list[dict]:
        """取一个批量：batch = [(acc, s, e, hit_index, hit), ...]。"""
        if not batch:
            return []
        # 同一批用逗号分隔 id，seq_start/stop 取这批的最小/最大范围（NCBI 会返回完整记录，
        # 但我们只截取各自需要的区间；若区间差异太大则拆成单条更省流量）。
        ids = []
        ranges = {}
        for acc, s, e, idx, hit in batch:
            if acc not in ranges:
                ranges[acc] = [s, e]
                ids.append(acc)
            else:
                ranges[acc][0] = min(ranges[acc][0], s)
                ranges[acc][1] = max(ranges[acc][1], e)

        # 如果区间差异超过 5000，拆成单条请求（避免拉取过长无用序列）
        if len(ids) == 1 or all(ranges[ids[0]][1] - ranges[ids[0]][0] == ranges[a][1] - ranges[a][0] for a in ids):
            return self._fetch_one_batch(ids, ranges, batch)

        # 拆单条
        out = []
        for item in batch:
            out.extend(self._fetch_batch([item]))
        return out

    def _fetch_one_batch(self, ids: list[str], ranges: dict,
                         batch: list[tuple[str, int, int, int, dict]]) -> list[dict]:
        # 批量时只能用一个 seq_start/stop，取并集
        s0 = min(ranges[a][0] for a in ids)
        e0 = max(ranges[a][1] for a in ids)
        id_part = urllib.parse.quote(",".join(ids))
        url = f"{EFETCH}?db=nuccore&id={id_part}&rettype=fasta&retmode=text&seq_start={s0}&seq_stop={e0}"
        if self.api_key:
            url += f"&api_key={urllib.parse.quote(self.api_key)}"
        text = self._rate_limited_get(url, timeout=60)
        self._parse_and_save(text, ids, ranges, batch, s0, e0)
        return [item for item in batch]

    def _parse_and_save(self, text: str, ids: list[str], ranges: dict,
                        batch: list[tuple[str, int, int, int, dict]], s0: int, e0: int) -> None:
        """解析批量 fasta，保存缓存，并把上下文信息回填到 hit。"""
        recs = []
        cur_header, cur_seq = "", []
        for ln in text.splitlines():
            if ln.startswith(">"):
                if cur_header:
                    recs.append((cur_header, "".join(cur_seq).upper()))
                cur_header = ln
                cur_seq = []
            else:
                cur_seq.append(ln.strip())
        if cur_header:
            recs.append((cur_header, "".join(cur_seq).upper()))

        # 为每个请求项回填
        for acc, s, e, idx, hit in batch:
            # 找匹配的 record（按 accession 近似匹配）
            seq = ""
            for header, rseq in recs:
                if acc.lower() in header.lower():
                    # 批量返回的是 s0..e0，需要截取到各自的 s..e
                    offset = s - s0
                    length = e - s + 1
                    seq = rseq[offset:offset + length]
                    break
            if not seq:
                # 回退：把整个文本当缓存，但不回填
                continue
            self._save_cache(acc, s, e, f">{acc} {s}-{e}\n{seq}")
            hit["context"] = {"acc": acc, "start": s, "end": e, "seq": seq}

    def fetch_for_hits(self, hits: list[dict]) -> None:
        """为所有命中的 hit 拉取上下文序列并回填 hit['context']。"""
        # 收集需要拉取的项，先读缓存
        todo: list[tuple[str, int, int, int, dict]] = []
        for hi, h in enumerate(hits):
            if not h.get("span"):
                continue
            acc = h.get("acc") or ""
            if not acc:
                continue
            s = max(1, h["span"][0] - FLANK)
            e2 = h["span"][1] + FLANK
            cached = self._cached(acc, s, e2)
            if cached:
                h["context"] = cached
                continue
            todo.append((acc, s, e2, hi, h))

        if not todo:
            return

        # 按 accession 分组批量
        by_acc: dict[str, list[tuple[str, int, int, int, dict]]] = {}
        for item in todo:
            by_acc.setdefault(item[0].lower(), []).append(item)

        batches: list[list[tuple[str, int, int, int, dict]]] = []
        for items in by_acc.values():
            for i in range(0, len(items), EFETCH_BATCH):
                batches.append(items[i:i + EFETCH_BATCH])

        # 限速并发：线程池大小 = rps（保证不会超速）
        max_workers = max(1, int(self.rps))
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            list(ex.map(self._fetch_batch, batches))


# ================================================================ 组合共定位

def build_combinations(results: list[dict], roles: list[str] | None = None) -> list[dict]:
    """in-silico PCR：同一 accession 上 F(+) + R(−) 夹持， optionally 中间有 P(+)。

    roles 给出时按角色收敛（F/R/P），避免把「探针」误当成正向引物参与夹持；
    roles 为 None 时保持原通用逻辑。
    """
    by_acc: dict[str, dict] = {}
    for qi, r in enumerate(results):
        for h in r.get("hits", []):
            if not h.get("span"):
                continue
            key = (h.get("acc") or "").lower()
            if not key:
                continue
            entry = by_acc.setdefault(key, {"acc": h["acc"], "sp": h.get("sp", ""), "per": {}})
            entry["per"].setdefault(qi, []).append(h)

    rows = []
    seen = set()
    for key, entry in by_acc.items():
        qis = list(entry["per"].keys())
        if len(qis) < 2:
            continue
        for a in qis:
            if roles and roles[a] != "F":
                continue
            for b in qis:
                if a == b or (roles and roles[b] != "R"):
                    continue
                for ha in entry["per"][a]:
                    for hb in entry["per"][b]:
                        if ha["strand"] != "+" or hb["strand"] != "-":
                            continue
                        if hb["span"][1] <= ha["span"][1]:
                            continue
                        amp = hb["span"][1] - ha["span"][0] + 1
                        if amp < 20 or amp > 5000:
                            continue
                        probe = None
                        for c in qis:
                            if c == a or c == b or probe:
                                continue
                            if roles and roles[c] not in ("P", "?"):
                                continue
                            for hc in entry["per"].get(c, []):
                                ok_strand = hc["strand"] == "+" or (roles is not None and hc["strand"] == "-")
                                if ok_strand and hc["span"][0] >= ha["span"][0] and hc["span"][1] <= hb["span"][1]:
                                    probe = {"qi": c, "h": hc}
                                    break
                        rk = f"{key}#{a}#{b}#{amp}"
                        if rk in seen:
                            continue
                        seen.add(rk)
                        rows.append({
                            "acc": entry["acc"], "sp": entry["sp"],
                            "f": {"qi": a, "h": ha},
                            "r": {"qi": b, "h": hb},
                            "p": probe, "amp": amp, "full": bool(probe),
                        })
    rows.sort(key=lambda x: (not x["full"], x["amp"]))
    return rows[:30]


# ================================================================ 适配器

class PrimerProbeLocateTool(ToolBase):

    def validate(self, cfg: dict) -> None:
        seqs = parse_sequences(cfg.get("seq_text", ""))
        if not seqs:
            raise ValueError("请至少输入 1 条序列（FASTA 或纯序列）")
        if len(seqs) > MAX_SEQ:
            raise ValueError(f"一次最多 {MAX_SEQ} 条序列（当前 {len(seqs)} 条），请分批提交")
        short = [s["name"] for s in seqs if len(s["seq"]) < 12]
        if short:
            raise ValueError(f"序列太短（<12 bp）：{', '.join(short[:3])}")
        bad = [s["name"] for s in seqs if re.search(r"[^ACGTUNRYKMSWBDHV-]", s["seq"])]
        if bad:
            raise ValueError(f"含非核酸字符：{', '.join(bad[:3])}")

        # ---- TaxID 模式：不需要 EBI 邮箱/数据库，校验 taxid 与取序列参数 ----
        if (cfg.get("mode") or "blast").strip() == "taxid":
            taxids = parse_taxids(cfg.get("taxid"))
            if not taxids:
                raise ValueError("请填写 NCBI TaxID（多个用逗号分隔，例如 9606,9823,9913）")
            if len(taxids) > MAX_TAXIDS:
                raise ValueError(f"一次最多 {MAX_TAXIDS} 个 TaxID（当前 {len(taxids)} 个）")
            try:
                mm = int(cfg.get("primer_mm") or 2)
                ms = int(cfg.get("max_seq") or 20)
                mb = int(cfg.get("max_mb") or 20)
            except Exception:
                raise ValueError("最大序列数 / 最大总长 / 允许错配必须是整数")
            if mm < 0 or mm > 5:
                raise ValueError("允许错配只能是 0–5")
            if ms < 1 or ms > MAX_TAX_SEQ:
                raise ValueError(f"最大序列数只能是 1–{MAX_TAX_SEQ}")
            if mb < 1 or mb > MAX_TAX_MB:
                raise ValueError(f"最大总长只能是 1–{MAX_TAX_MB} Mb")
            seq_type = (cfg.get("seq_type") or "genome").strip()
            if seq_type not in ("genome", "gene"):
                raise ValueError("取序列方式只能是「完整基因组」或「特定基因」")
            if seq_type == "gene":
                gene = (cfg.get("gene") or "").strip()
                if not gene:
                    raise ValueError("选择「特定基因」时请填写基因名/关键词（如 VP2、16S rRNA）")
                if len(gene) > 60 or re.search(r'[^\w\s.\-:/]', gene):
                    raise ValueError("基因名含非法字符（只允许字母/数字/空格/._-:/）")
            chrom = (cfg.get("chrom") or "").strip()
            if chrom:
                if len(chrom) > 200 or re.search(r"[^\w\s.,;、，:/\-]", chrom):
                    raise ValueError("染色体/contig 名称含非法字符（只允许字母/数字/空格/.,;:/-）")
                if len(_split_chrom(chrom)) > 20:
                    raise ValueError("染色体/contig 名称最多 20 个")
            return

        # ---- 指定 Accession 模式：直接按 accession 取参考序列，同样走本地定位 ----
        if (cfg.get("mode") or "blast").strip() == "acc":
            accs = parse_accessions(cfg.get("acc_text") or "")
            if not accs:
                raise ValueError("请至少填 1 个参考序列 accession（例如 NC_000913.3、JQ268284.1）")
            if len(accs) > MAX_ACC:
                raise ValueError(f"一次最多 {MAX_ACC} 个 accession（当前 {len(accs)} 个）")
            bad = [a for a in accs if not _ACC_LOOSE_RE.match(a)]
            if bad:
                raise ValueError(f"accession 格式不对：{', '.join(bad[:3])}"
                                 f"（示例 NC_000913.3 / JQ268284.1）")
            try:
                mm = int(cfg.get("primer_mm") or 2)
                ms = int(cfg.get("max_seq") or 20)
                mb = int(cfg.get("max_mb") or 20)
            except Exception:
                raise ValueError("最大序列数 / 最大总长 / 允许错配必须是整数")
            if mm < 0 or mm > 5:
                raise ValueError("允许错配只能是 0–5")
            if ms < 1 or ms > MAX_ACC:
                raise ValueError(f"最大序列数只能是 1–{MAX_ACC}")
            if mb < 1 or mb > MAX_TAX_MB:
                raise ValueError(f"最大总长只能是 1–{MAX_TAX_MB} Mb")
            return

        # ---- BLAST 模式 ----
        if not (cfg.get("email") or "").strip():
            raise ValueError("EBI 要求填联系邮箱（用于限流沟通，不会公开）")
        db = (cfg.get("database") or DEFAULT_DB).strip()
        if db not in DB_VALUES:
            raise ValueError(f"数据库非法：{db}")
        ws = int(cfg.get("wordsize") or DEFAULT_WORDSIZE)
        if ws not in (6, 11):
            raise ValueError("wordsize 只能选 6 或 11")
        prog = (cfg.get("program") or DEFAULT_PROGRAM).strip().lower()
        if prog not in ("blastn", "megablast"):
            raise ValueError("program 只能选 blastn 或 megablast")

    def estimate(self, cfg: dict) -> dict:
        seqs = parse_sequences(cfg.get("seq_text", ""))
        mode = (cfg.get("mode") or "blast").strip()
        if mode == "taxid":
            return {"total": len(seqs),
                    "groups": [f"TaxID {cfg.get('taxid')} · {len(seqs)} 条引探"]}
        if mode == "acc":
            accs = parse_accessions(cfg.get("acc_text") or "")
            return {"total": len(seqs),
                    "groups": [f"参考序列 {len(accs)} 条 · {len(seqs)} 条引探"]}
        return {"total": len(seqs), "groups": [s["name"][:24] for s in seqs]}

    async def execute(self, ctx: RunContext) -> None:
        await asyncio.to_thread(self._run_blocking, ctx)

    def _run_blocking(self, ctx: RunContext, cfg: dict | None = None,
                      seqs: list[dict] | None = None) -> None:
        cfg = cfg if cfg is not None else (ctx.cfg or {})
        seqs = seqs if seqs is not None else parse_sequences(cfg.get("seq_text", ""))
        n = len(seqs)
        mode = (cfg.get("mode") or "blast").strip()
        if mode == "taxid":
            self._run_taxid(ctx, seqs, cfg)
            return
        if mode == "acc":
            self._run_acc(ctx, seqs, cfg)
            return
        opt = {
            "database": cfg.get("database") or DEFAULT_DB,
            "program": (cfg.get("program") or DEFAULT_PROGRAM).strip().lower(),
            "exp": cfg.get("exp") or "10",
            "n_hits": int(cfg.get("n_hits") or 50),
            "wordsize": int(cfg.get("wordsize") or DEFAULT_WORDSIZE),
            "email": (cfg.get("email") or "").strip(),
            "api_key": (cfg.get("api_key") or "").strip(),
            "context": bool(cfg.get("context", True)),
            "taxids": str(cfg.get("taxids") or "").strip(),
        }

        jobs = [{"name": s["name"][:28], "len": len(s["seq"]),
                 "status": "queued", "job_id": "", "elapsed": 0.0, "n_hits": 0, "message": ""}
                for s in seqs]
        ctx.write_state(total=n, done=0, error=0, running=True, finished=False,
                        cancel=False, jobs=jobs, message="正在提交比对…")
        t0 = time.time()
        results: list[dict] = []
        n_err = 0

        # ---- 阶段 1：把全部序列**一次性提交**（提交本身很快，每条 1–2 秒）----
        # 之前是「提交一条→等它跑完→再提交下一条」，3 条序列排队时间会累加成 3 倍；
        # 改为全部先提交、再并行等待，总时长≈最慢的那一条。
        submitted: list[int] = []
        for i, s in enumerate(seqs):
            if ctx.is_cancelled():
                ctx.log(f"用户停止，已中止提交于第 {i+1} 条")
                ctx.write_state(running=False, finished=True, error=n_err,
                                message="已被用户停止")
                return
            jobs[i]["status"] = "submitting"
            ctx.write_state(jobs=jobs, message=f"提交 {i+1}/{n}：{jobs[i]['name']} …")
            try:
                job_id = self._submit(opt, s)
                jobs[i]["job_id"] = job_id
                jobs[i]["status"] = "running"      # 已提交，等待 EBI 出结果
                submitted.append(i)
                ctx.log(f"{jobs[i]['name']} 已提交：{job_id}")
            except Exception as e:
                n_err += 1
                jobs[i]["status"] = "error"
                jobs[i]["message"] = str(e)[:200]
                jobs[i]["elapsed"] = round(time.time() - t0, 1)
                results.append({"name": s["name"], "q_len": len(s["seq"]), "n_hits": 0,
                                "hits": [], "error": str(e)[:200]})
                ctx.log(f"{jobs[i]['name']} 提交失败: {e}")
        ctx.write_state(jobs=jobs, error=n_err,
                        message=f"已提交 {len(submitted)}/{n} 条，等待 EBI 队列…")

        # ---- 阶段 2：并行等待 EBI 队列（每个 job 独立判定，互不拖累）----
        if submitted:
            self._poll_all(ctx, jobs, t0)

        # ---- 阶段 3：取回并解析结果 ----
        for i in submitted:
            if jobs[i]["status"] != "ready":
                if jobs[i].get("message"):
                    results.append({"name": seqs[i]["name"], "q_len": len(seqs[i]["seq"]),
                                    "n_hits": 0, "hits": [], "error": jobs[i]["message"]})
                continue
            try:
                raw = _get_retry(f"{EBI}/result/{jobs[i]['job_id']}/out", timeout=120,
                                 what="取 BLAST 结果")
                with open(ctx.path(f"raw_{i+1}.txt"), "w", encoding="utf-8") as f:
                    f.write(raw)
                parsed = parse_blast(raw)
                hits = parsed["hits"][:opt["n_hits"]]
                # 前端需要 raw 字段存在
                for h in hits:
                    h.setdefault("raw", [])
                jobs[i]["status"] = "done"
                jobs[i]["n_hits"] = len(hits)
                jobs[i]["elapsed"] = round(time.time() - t0, 1)
                results.append({"name": seqs[i]["name"], "q_len": parsed["q_len"],
                                "n_hits": len(hits), "hits": hits, "raw_file": f"raw_{i+1}.txt"})
                ctx.write_state(jobs=jobs, message=f"{jobs[i]['name']} 命中 {len(hits)} 条")
                ctx.log(f"{jobs[i]['name']}: {len(hits)} hits in {jobs[i]['elapsed']}s")
            except Exception as e:
                n_err += 1
                jobs[i]["status"] = "error"
                jobs[i]["message"] = str(e)[:200]
                jobs[i]["elapsed"] = round(time.time() - t0, 1)
                results.append({"name": seqs[i]["name"], "q_len": len(seqs[i]["seq"]), "n_hits": 0,
                                "hits": [], "error": str(e)[:200]})
                ctx.log(f"{jobs[i]['name']} 结果解析失败: {e}")

        n_err = sum(1 for j in jobs if j["status"] == "error")
        ctx.write_state(jobs=jobs, error=n_err)

        # 上下文序列（带优化）
        if opt["context"] and any(r.get("hits") for r in results):
            ctx.write_state(running=True, message="比对完成，正在获取对应位置序列信息…")
            try:
                self._fetch_contexts(ctx, results, opt["api_key"])
            except Exception as e:
                ctx.log(f"上下文序列获取异常（不影响比对结果）: {e}")

        # 组合共定位
        combos = []
        try:
            combos = build_combinations(results)
        except Exception as e:
            ctx.log(f"组合共定位分析异常: {e}")

        n_hits = sum(r.get("n_hits") or 0 for r in results)
        ctx.write_state(
            running=False, finished=True, done=n, error=n_err, jobs=jobs,
            message=f"完成：{n} 条序列 · 共 {n_hits} 个命中" + (f" · {n_err} 条失败" if n_err else "") +
                    (f" · {len(combos)} 个组合" if combos else ""),
            result={"n_seq": n, "n_hits": n_hits, "sequences": results,
                    "options": opt, "combinations": combos,
                    "auto_online": bool(cfg.get("auto_online")),
                    "taxids": opt.get("taxids", "")},
        )
        ctx.log(f"任务结束：{n} 条序列 / {n_hits} 命中 / {n_err} 失败 / {len(combos)} 组合")

    # ------------------------------------------------------------ TaxID 模式
    def _run_taxid(self, ctx: RunContext, seqs: list[dict], cfg: dict) -> None:
        taxids = parse_taxids(cfg.get("taxid"))
        mm = int(cfg.get("primer_mm") or 2)
        max_seq = max(1, min(MAX_TAX_SEQ, int(cfg.get("max_seq") or 20)))
        max_mb = max(1, min(MAX_TAX_MB, int(cfg.get("max_mb") or 20)))
        api_key = (cfg.get("api_key") or "").strip()
        seq_type = (cfg.get("seq_type") or "genome").strip()
        gene = (cfg.get("gene") or "").strip()
        chrom = (cfg.get("chrom") or "").strip()
        n = len(seqs)
        t0 = time.time()
        jobs = [{"name": s["name"][:28], "len": len(s["seq"]), "status": "running",
                 "job_id": "", "elapsed": 0.0, "n_hits": 0,
                 "message": "等待取参考序列"} for s in seqs]
        ctx.write_state(total=n, done=0, error=0, running=True, finished=False,
                        cancel=False, jobs=jobs,
                        message=f"解析 TaxID {', '.join(taxids)}…")

        # 多个 TaxID 共用一份预算：按个数均分，避免总内存/时间翻倍
        n_tax = max(1, len(taxids))
        per_seq = max(1, max_seq // n_tax)
        per_mb = max(5, max_mb // n_tax)

        all_refs: list[dict] = []
        taxa: list[dict] = []
        too_big = ""
        for ti, tid in enumerate(taxids):
            if ctx.is_cancelled():
                ctx.write_state(running=False, finished=True, message="已被用户停止")
                return
            ctx.write_state(message=f"解析 TaxID {tid}（{ti + 1}/{len(taxids)}）…")
            try:
                tx = resolve_taxon(tid, api_key)
                db_pre = ucsc_db_of(tx.get("name") or "")
                if db_pre in UCSC_BIG and seq_type != "gene" and not chrom:
                    ctx.log(f"TaxID {tid} → {tx['name']}（大基因组 {db_pre}）：跳过下载，直接 BLAT")
                    taxa.append(tx)
                    too_big = f"TaxID {tid}（{tx['name']}）为真核大基因组"
                    break
                taxon = tx
                mode_desc = ("特定基因 " + gene) if seq_type == "gene" else "完整基因组"
                if seq_type != "gene" and chrom:
                    mode_desc += f"（仅 {chrom}）"
                ctx.log(f"TaxID {tid} → {taxon['name']}（{taxon['rank']} / {taxon['scope']}）"
                        f" · 取序列方式={mode_desc}")
                ctx.write_state(message=f"{taxon['name']}（{taxon['rank']}）· 正在取"
                                       f"{'「' + gene + '」基因序列' if seq_type == 'gene' else '参考序列'}…")
                refs = fetch_taxon_sequences(taxon, per_seq, per_mb, api_key, ctx,
                                             seq_type, gene, chrom)
            except ReferenceTooLarge as e:
                too_big = str(e)
                taxa.append(taxon)
                break
            except Exception as e:
                ctx.log(f"TaxID {tid} 取序列失败：{str(e)[:160]}")
                continue
            if not refs:
                ctx.log(f"TaxID {tid} 没有取到参考序列，跳过")
                continue
            for r in refs:
                r["taxid"] = tid
                r.setdefault("organism", taxon.get("name", ""))
            all_refs.extend(refs)
            taxa.append(taxon)
            ctx.log(f"TaxID {tid}：{len(refs)} 条参考，累计 {len(all_refs)} 条")

        # 真核大基因组：整包超出下载预算 → 自动转在线 BLAST（带 taxids，物种精度不丢）
        if too_big:
            self._fallback_online(ctx, seqs, cfg, taxids, too_big, taxa)
            return

        if not all_refs:
            msg = f"TaxID {', '.join(taxids)} 没有取到可用的参考序列"
            ctx.log(msg)
            for j in jobs:
                j.update(status="error", message=msg, elapsed=round(time.time() - t0, 1))
            ctx.write_state(running=False, finished=True, done=0, error=n, jobs=jobs,
                            message=msg + "（请改用「特定基因」或在线比对）")
            return

        n_bp = sum(len(r["seq"]) for r in all_refs)
        genome_source = (all_refs[0].get("source") if all_refs else "")
        n_asm = len({r.get("assembly") for r in all_refs if r.get("assembly")})
        ctx.log(f"取回 {len(all_refs)} 条参考序列（{n_bp / 1e6:.2f} Mb，来源 {genome_source or '—'}）")

        species = sorted({_species_key(r.get("organism"))
                          for r in all_refs if r.get("organism")})
        if len(taxa) == 1:
            headline = taxa[0]
            taxon_out = {**headline, "n_ref": len(all_refs), "n_species": len(species),
                         "n_bp": n_bp, "mm": mm, "seq_type": seq_type,
                         "gene": gene if seq_type == "gene" else "",
                         "chrom": chrom if seq_type != "gene" else "",
                         "genome_source": genome_source, "n_asm": n_asm,
                         "genome_status": (all_refs[0].get("status", "") if all_refs else ""),
                         "taxids": taxids, "names": [headline.get("name", "")]}
        else:
            taxon_out = {"taxid": ",".join(taxids), "name": " 等 ".join(
                             [t.get("name", "") for t in taxa[:3]] + ([f"共 {len(taxa)} 个"] if len(taxa) > 3 else [])),
                         "rank": "multi", "lineage": "", "scope": "multi",
                         "n_ref": len(all_refs), "n_species": len(species),
                         "n_bp": n_bp, "mm": mm, "seq_type": seq_type,
                         "gene": gene if seq_type == "gene" else "",
                         "chrom": chrom if seq_type != "gene" else "",
                         "genome_source": genome_source, "n_asm": n_asm,
                         "genome_status": (all_refs[0].get("status", "") if all_refs else ""),
                         "taxids": taxids, "names": [t.get("name", "") for t in taxa]}
        options = {"mode": "taxid", "taxid": ",".join(taxids), "taxids": taxids, "mm": mm,
                   "max_seq": max_seq, "max_mb": max_mb, "seq_type": seq_type,
                   "chrom": chrom if seq_type != "gene" else "",
                   "gene": gene if seq_type == "gene" else ""}
        self._finish_local(ctx, seqs, all_refs, mm, taxon_out, options, jobs, t0)

    def _fallback_online(self, ctx: RunContext, seqs: list[dict], cfg: dict,
                         taxids: list[str], reason: str,
                         taxa: list[dict] | None = None) -> None:
        """参考基因组超出下载预算时的在线兜底：先试 UCSC BLAT（秒级），不行再走 EBI 窄库。"""
        taxa = taxa or []
        # 降级发生在第 k 个 taxid 时，后面的 taxid 还没 resolve；补齐才能映射到 BLAT 组装
        have = {t.get("taxid") for t in taxa}
        for tid in taxids:
            if tid in have:
                continue
            try:
                taxa.append(resolve_taxon(tid, (cfg.get("api_key") or "").strip()))
            except Exception as e:
                ctx.log(f"TaxID {tid} 解析失败，跳过：{str(e)[:100]}")
        db_map = [(t.get("name") or "", ucsc_db_of(t.get("name") or "")) for t in taxa]
        db_map = [(nm, db) for nm, db in db_map if db]
        if db_map and len(db_map) == len(taxa) and not cfg.get("no_blat"):
            ctx.log(f"{reason}；改用 UCSC BLAT 快速定位（"
                    + "、".join(f"{nm}→{db}" for nm, db in db_map) + "）")
            try:
                self._run_blat(ctx, seqs, cfg, taxids, db_map, reason)
                return
            except Exception as e:
                ctx.log(f"BLAT 通道失败（{str(e)[:120]}），回落到 EBI 在线比对")

        # 不在 UCSC 覆盖范围内 / BLAT 失败 → EBI，按 lineage 选窄库
        dbs = sorted({ebi_db_of(t) for t in taxa}) if taxa else ["em_all"]
        db = dbs[0] if len(dbs) == 1 else "em_all"
        ctx.log(f"{reason}；自动切换为 EBI 在线比对（{db}，taxids={','.join(taxids)}）")
        ctx.write_state(message=f"参考基因组过大，已切换为在线比对（{db}，不下载基因组）…")
        cfg2 = dict(cfg)
        cfg2["mode"] = "blast"
        cfg2["taxids"] = ",".join(taxids)
        cfg2["database"] = db
        # 短引物/探针：blastn + word=11 灵敏度更稳，megablast 的 word size 语义对短序列不利
        cfg2["program"] = "blastn"
        cfg2["wordsize"] = 11
        cfg2["context"] = False
        cfg2["auto_online"] = True
        if not str(cfg2.get("email") or "").strip():
            cfg2["email"] = DEFAULT_EBI_EMAIL
        self._run_blocking(ctx, cfg2, seqs)

    def _run_blat(self, ctx: RunContext, seqs: list[dict], cfg: dict,
                  taxids: list[str], db_map: list[tuple[str, str]], reason: str) -> None:
        """用 UCSC BLAT 对每个宿主组装做短序列定位，产出与 BLAST 同结构的结果。"""
        from concurrent.futures import ThreadPoolExecutor, as_completed

        n = len(seqs)
        t0 = time.time()
        jobs = [{"name": s["name"][:28], "len": len(s["seq"]), "status": "running",
                 "job_id": "", "elapsed": 0.0, "n_hits": 0, "message": "BLAT 定位中"}
                for s in seqs]
        ctx.write_state(total=n, done=0, error=0, running=True, finished=False,
                        cancel=False, jobs=jobs,
                        message="参考基因组过大 → 改用 UCSC BLAT 快速定位…")

        tasks = []
        for qi, s in enumerate(seqs):
            for organism, db in db_map:
                tasks.append((qi, organism, db))

        # BLAT 不认简并码：先把 R/Y/N 等展开成具体序列，否则整条查不到
        deg = []
        for s in seqs:
            variants, tr = expand_iupac(s["seq"])
            if len(variants) > 1:
                deg.append(f"{s['name']}→{len(variants)} 条" + ("（超限已截断）" if tr else ""))
        if deg:
            ctx.log("简并碱基已展开：" + "、".join(deg))

        per_query: dict[int, list[dict]] = {i: [] for i in range(n)}
        errors: dict[int, str] = {}
        done = 0
        with ThreadPoolExecutor(max_workers=min(4, max(1, len(tasks)))) as pool:
            futs = {pool.submit(blat_search, seqs[qi]["seq"], db, organism, 100): (qi, organism, db)
                    for qi, organism, db in tasks}
            for f in as_completed(futs):
                qi, organism, db = futs[f]
                try:
                    per_query[qi].extend(f.result())
                except Exception as e:
                    errors[qi] = str(e)[:160]
                    ctx.log(f"{seqs[qi]['name']} @ {db} 定位失败：{str(e)[:120]}")
                done += 1
                ctx.write_state(done=done, total=len(tasks),
                                message=f"BLAT 定位中 {done}/{len(tasks)}…")

        results = []
        for qi, s in enumerate(seqs):
            hits = sorted(per_query[qi], key=lambda h: (-h["ident_pct"], h["mm"]))[: int(cfg.get("n_hits") or 100)]
            results.append({"name": s["name"], "q_len": len(s["seq"]),
                            "n_hits": len(hits), "hits": hits,
                            **({"error": errors[qi]} if errors.get(qi) and not hits else {})})
            jobs[qi].update(status="done", n_hits=len(hits),
                            elapsed=round(time.time() - t0, 1),
                            message=f"{len(hits)} 命中")

        roles = [_role(s["name"]) for s in seqs]
        combos = []
        try:
            combos = build_combinations(results, roles if ("F" in roles and "R" in roles) else None)
        except Exception as e:
            ctx.log(f"组合共定位分析异常: {e}")

        total_hits = sum(r["n_hits"] for r in results)
        dbs = sorted({db for _, db in db_map})
        ctx.write_state(
            running=False, finished=True, done=n, error=len(errors), jobs=jobs,
            message=f"完成：UCSC BLAT（{'/'.join(dbs)}）· {n} 条序列 · {total_hits} 个命中"
                    + (f" · {len(combos)} 个组合" if combos else ""),
            result={"n_seq": n, "n_hits": total_hits, "sequences": results,
                    "options": {"mode": "blat", "taxids": ",".join(taxids),
                                "database": "/".join(dbs), "engine": "blat"},
                    "combinations": combos, "auto_online": True, "engine": "blat"},
        )
        ctx.log(f"BLAT 完成：{n} 条 × {len(db_map)} 个宿主 · {total_hits} 命中 / {len(combos)} 组合 / "
                f"{time.time() - t0:.1f}s")

    # ------------------------------------------------------------ Accession 模式
    def _run_acc(self, ctx: RunContext, seqs: list[dict], cfg: dict) -> None:
        """直接填 accession（可多个）取参考序列，再走本地 IUPAC 定位。"""
        accs = parse_accessions(cfg.get("acc_text") or "")
        mm = int(cfg.get("primer_mm") or 2)
        max_seq = max(1, min(MAX_ACC, int(cfg.get("max_seq") or 20)))
        max_mb = max(1, min(MAX_TAX_MB, int(cfg.get("max_mb") or 20)))
        api_key = (cfg.get("api_key") or "").strip()
        n = len(seqs)
        t0 = time.time()
        jobs = [{"name": s["name"][:28], "len": len(s["seq"]), "status": "running",
                 "job_id": "", "elapsed": 0.0, "n_hits": 0,
                 "message": "等待下载参考序列"} for s in seqs]
        ctx.write_state(total=n, done=0, error=0, running=True, finished=False,
                        cancel=False, jobs=jobs,
                        message=f"下载参考序列 {len(accs)} 条（{', '.join(accs[:3])}…）…")
        try:
            ctx.log(f"指定参考序列 {len(accs)} 条：{', '.join(accs)}")
            refs = fetch_accession_refs(accs, max_seq, max_mb, api_key, ctx)
        except Exception as e:
            msg = str(e)[:200]
            ctx.log(f"按 accession 取序列失败：{msg}")
            for j in jobs:
                j.update(status="error", message=msg, elapsed=round(time.time() - t0, 1))
            ctx.write_state(running=False, finished=True, done=0, error=n, jobs=jobs,
                            message=f"取参考序列失败：{msg[:140]}")
            return

        n_bp = sum(len(r["seq"]) for r in refs)
        ctx.log(f"取回 {len(refs)} 条参考序列（{n_bp / 1e6:.2f} Mb）")
        species = sorted({_species_key(r.get("organism"))
                          for r in refs if r.get("organism")})
        taxon_out = {"taxid": "", "name": "指定参考序列", "rank": "accession",
                     "lineage": "", "scope": "accession",
                     "n_ref": len(refs), "n_species": len(species), "n_bp": n_bp,
                     "mm": mm, "seq_type": "acc", "gene": "", "chrom": "",
                     "genome_source": "accession", "n_asm": 0, "genome_status": "",
                     "acc_list": [r["acc"] for r in refs]}
        options = {"mode": "acc", "accs": accs, "mm": mm,
                   "max_seq": max_seq, "max_mb": max_mb, "seq_type": "acc"}
        self._finish_local(ctx, seqs, refs, mm, taxon_out, options, jobs, t0, mode="acc")

    def _finish_local(self, ctx: RunContext, seqs: list[dict], refs: list[dict],
                      mm: int, taxon_out: dict, options: dict,
                      jobs: list[dict], t0: float, mode: str = "taxid") -> None:
        """TaxID / Accession 两种模式共用：本地定位 → 组合共定位 → 写报告。"""
        n = len(seqs)
        ctx.write_state(message=f"已取 {len(refs)} 条参考序列 · 正在本地定位 {n} 条引探…")

        results = taxid_results(seqs, refs, mm)
        roles = [_role(s["name"]) for s in seqs]
        use_roles = ("F" in roles and "R" in roles)
        if use_roles:
            ctx.log("引探角色：" + "、".join(f"{s['name']}={r}" for s, r in zip(seqs, roles)))
        combos = []
        try:
            combos = enrich_combos(build_combinations(results, roles if use_roles else None),
                                   seqs, refs)
        except Exception as e:
            ctx.log(f"组合共定位分析异常: {e}")

        n_hits = sum(r["n_hits"] for r in results)
        for j, r in zip(jobs, results):
            j.update(status="done", n_hits=r["n_hits"], elapsed=round(time.time() - t0, 1),
                     message=f"{r['n_hits']} 命中 / {len(refs)} 条参考")

        references = [{"acc": r["acc"], "organism": r["organism"],
                       "species": _species_key(r["organism"]),
                       "taxid": r.get("taxid", ""),
                       "title": r["title"], "length": len(r["seq"]),
                       "source": r.get("source", ""), "assembly": r.get("assembly", ""),
                       "status": r.get("status", "")}
                      for r in refs]
        queries = [{"name": s["name"], "len": len(s["seq"])} for s in seqs]

        ctx.write_state(
            running=False, finished=True, done=n, error=0, jobs=jobs,
            message=(f"完成：{taxon_out.get('name', '')}（{taxon_out.get('rank', '')}）· "
                     f"{len(refs)} 条参考 / {taxon_out['n_species']} 个物种 · "
                     f"{n_hits} 命中 · {len(combos)} 组合"),
            result={"mode": mode, "taxon": taxon_out, "references": references,
                    "queries": queries, "sequences": results, "combinations": combos,
                    "n_seq": n, "n_hits": n_hits, "options": options},
        )
        ctx.log(f"任务结束：{taxon_out.get('name', '')} / {len(refs)} 参考 / "
                f"{n_hits} 命中 / {len(combos)} 组合")

    @staticmethod
    def _submit(opt: dict, rec: dict) -> str:
        # EBI ncbiblast 固定 program=blastn，用 task 区分 blastn/megablast
        task = opt.get("program") or DEFAULT_PROGRAM
        form = {
            "email": opt["email"], "program": "blastn", "stype": "dna",
            "database": opt["database"],
            "sequence": ">" + rec["name"] + "\n" + rec["seq"],
            "exp": str(opt["exp"]), "alignments": str(opt["n_hits"]),
            "scores": str(opt["n_hits"]), "gapalign": "true", "align": "0",
            "wordsize": str(opt["wordsize"]),
            "task": task,
            # 多物种定位：EBI 的 taxids 支持逗号分隔多个 TaxID；
            # 不传时按整库比对，传空串会被当成非法值，所以只在非空时加。
            "filter": "F",
        }
        if opt.get("taxids"):
            form["taxids"] = str(opt["taxids"])
        try:
            text = _post_form(f"{EBI}/run", form, timeout=60)
        except ToolError as e:
            low = str(e).lower()
            if "temporarily blocked" in low or "fair-use" in low:
                raise ToolError(
                    "EBI 临时限流（同一出口提交过密，通常几小时后自动解除）："
                    "请稍后重试，或减少一次提交的引物条数、改用 TaxID/Accession 本地定位") from e
            raise
        if "<error" in text:
            m = re.search(r"<description>([\s\S]*?)</description>", text)
            raise ToolError("EBI 拒绝了任务：" + (re.sub(r"\s+", " ", m.group(1))[:200] if m else text[:200]))
        job_id = text.strip()
        if not re.match(r"^[a-z0-9\-_.]+$", job_id, re.I):
            raise ToolError("EBI 返回的 Job ID 异常：" + job_id[:120])
        return job_id

    @staticmethod
    def _poll_all(ctx: RunContext, jobs: list[dict], t0: float) -> None:
        """并行轮询所有已提交的 job：它们同时在 EBI 排队，总时长≈最慢的一条。
        每个 job 独立判定（超时 / QUEUED 卡死），单条失败不影响其它条。
        到达 FINISHED 的标记 status='ready'，由调用方取结果。"""
        pending = [i for i, j in enumerate(jobs) if j["status"] == "running"]
        last_st = {i: "" for i in pending}
        last_at = {i: time.time() for i in pending}
        deadline = time.time() + POLL_TIMEOUT
        while pending:
            if ctx.is_cancelled():
                raise ToolError("已被用户停止")
            now = time.time()
            for i in list(pending):
                if now > deadline:
                    jobs[i]["status"] = "error"
                    jobs[i]["message"] = (f"等待超时（>{POLL_TIMEOUT // 60} 分钟）——"
                                          f"EBI 队列繁忙，可稍后重试或改用较小数据库")
                    jobs[i]["elapsed"] = round(now - t0, 1)
                    pending.remove(i)
                    continue
                try:
                    raw_st = _get_retry(f"{EBI}/status/{jobs[i]['job_id']}",
                                        timeout=30, what="查询 EBI 状态").strip()
                except Exception as e:
                    # 单次状态查询失败不判死，下一轮继续（避免网络抖动误杀）
                    jobs[i]["message"] = f"状态查询失败（将重试）：{str(e)[:80]}"
                    continue
                st = raw_st.upper()
                jobs[i]["elapsed"] = round(now - t0, 1)
                if st == "FINISHED":
                    jobs[i]["status"] = "ready"
                    jobs[i]["message"] = ""
                    pending.remove(i)
                    continue
                if st in ("ERROR", "FAILURE", "NOT_FOUND"):
                    jobs[i]["status"] = "error"
                    jobs[i]["message"] = f"EBI 返回 {raw_st}（可能是库/参数不匹配或序列问题）"
                    pending.remove(i)
                    continue
                if not st:
                    jobs[i]["status"] = "error"
                    jobs[i]["message"] = "EBI 状态返回为空，任务可能已失效"
                    pending.remove(i)
                    continue
                if st == "RUNNING":
                    jobs[i]["status"] = "running"      # EBI 已开始计算
                    last_st[i], last_at[i] = st, now
                    continue
                # 卡死检测：仅针对 QUEUED。RUNNING 说明 EBI 已在计算，不判死，由总超时兜底。
                if st == "QUEUED":
                    jobs[i]["status"] = "queued"
                    if st == last_st[i]:
                        if now - last_at[i] > POLL_STUCK:
                            jobs[i]["status"] = "error"
                            jobs[i]["message"] = (f"EBI 排队 {POLL_STUCK // 60} 分钟仍未开始计算——"
                                                  f"EBI 队列严重拥堵，建议稍后重试或换用较小数据库")
                            pending.remove(i)
                            continue
                    else:
                        last_st[i], last_at[i] = st, now
            if pending:
                brief = "; ".join(f"{jobs[i]['name']}({last_st[i] or '?'} {int(jobs[i]['elapsed'])}s)"
                                  for i in pending[:4])
                ctx.write_state(jobs=jobs,
                                message=f"等待 EBI 队列 {len(pending)} 条：{brief}")
            time.sleep(POLL_INTERVAL)

    @staticmethod
    def _fetch_contexts(ctx: RunContext, results: list[dict], api_key: str) -> None:
        all_hits = []
        for r in results:
            all_hits.extend(r.get("hits", []))
        if not all_hits:
            return
        cache_dir = ctx.work_dir("ctx_cache")
        fetcher = ContextFetcher(api_key=api_key, cache_dir=cache_dir)
        fetcher.fetch_for_hits(all_hits)
        ctx.write_state(message=f"已获取 {sum(1 for h in all_hits if h.get('context'))}/{len(all_hits)} 条上下文序列")

    # ------------------------------------------------------------ 报告 / 导出
    def report(self, ctx: RunContext) -> dict | None:
        st = ctx.read_state()
        r = st.get("result")
        if not isinstance(r, dict):
            return None
        out = {"ok": True, "n_seq": r.get("n_seq", 0), "n_hits": r.get("n_hits", 0),
               "options": r.get("options", {}),
               "sequences": r.get("sequences", []),
               "combinations": r.get("combinations", []),
               "jobs": st.get("jobs", [])}
        # TaxID 与「指定 Accession」共用同一套本地定位报告结构
        if r.get("mode") in ("taxid", "acc"):
            out.update({"mode": r.get("mode"),
                        "taxon": r.get("taxon", {}),
                        "references": r.get("references", []),
                        "queries": r.get("queries", [])})
        return out

    def jobs(self, ctx: RunContext) -> dict | None:
        return {"jobs": ctx.read_state().get("jobs", [])}

    def csv(self, ctx: RunContext) -> str | None:
        rep = self.report(ctx)
        if not rep:
            return None
        buf = _io.StringIO()
        w = _csv.writer(buf)
        mode = rep.get("mode")
        if mode in ("taxid", "acc"):
            t = rep.get("taxon") or {}
            if mode == "acc":
                accs = t.get("acc_list") or []
                w.writerow(["模式", "指定参考序列", ", ".join(accs[:20]),
                            f"{t.get('n_ref', 0)} 条参考",
                            f"{round((t.get('n_bp') or 0) / 1e6, 3)} Mb"])
            else:
                w.writerow(["模式", "TaxID 定位", t.get("name", ""), t.get("rank", ""),
                            f"{t.get('n_ref', 0)} 条参考", f"{t.get('n_species', 0)} 个物种"])
            w.writerow([])
        w.writerow(["查询", "序号", "Accession", "物种", "位置起", "位置止", "链",
                    "覆盖%", "一致分子", "一致分母", "错配", "E值", "Bits", "描述"])
        for r in rep["sequences"]:
            for i, h in enumerate(r.get("hits", []), 1):
                span = h.get("span") or [None, None]
                ident = h.get("ident") or [None, None]
                w.writerow([r.get("name", ""), i, h.get("acc", ""), h.get("sp", ""),
                            span[0], span[1], h.get("strand", ""),
                            h.get("cov", ""), ident[0], ident[1], h.get("mm", ""),
                            h.get("e", ""), h.get("bits", ""), h.get("desc", "")])
        # 组合表
        combos = rep.get("combinations") or []
        if combos:
            w.writerow([])
            w.writerow(["组合共定位", "Accession", "物种", "正向序列", "反向序列",
                        "中间序列", "扩增子(bp)", "判定"])
            for c in combos:
                w.writerow([
                    "", c.get("acc", ""), c.get("sp", ""),
                    f"F{c['f']['qi']+1} {c['f']['h']['span'][0]}-{c['f']['h']['span'][1]}(+)",
                    f"F{c['r']['qi']+1} {c['r']['h']['span'][0]}-{c['r']['h']['span'][1]}(-)",
                    f"F{c['p']['qi']+1} {c['p']['h']['span'][0]}-{c['p']['h']['span'][1]}(+)" if c.get("p") else "—",
                    c.get("amp", ""), "F+R+P 共定位" if c.get("full") else "正反夹持",
                ])
        return buf.getvalue()

    def extra(self, ctx: RunContext, action: str, params: dict) -> dict:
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


# 注册表扫描时导入本模块，取这个模块级实例作为工具对象
TOOL = PrimerProbeLocateTool()


# ================================================================ 解析器自检
if __name__ == "__main__":
    demo = """
Query= F

Length=21

                                                                      Score     E
Sequences producing significant alignments:                          (Bits)  Value

emb|KU373057.1| Feline calicivirus strain F9, complete genome        42.1     2e-05

>emb|KU373057.1| Feline calicivirus strain F9, complete genome
          Length = 7631

 Score =  42.1 bits (21),  Expect = 2e-05
 Identities = 21/21 (100%), Gaps = 0/21 (0%)
 Strand=Plus/Plus

Query  1    CAGTTGGTTCTAAAGAATGAT  21
             |||||||||||||||||||||
Sbjct  1001 CAGTTGGTTCTAAAGAATGAT  1021
"""
    p = parse_blast(demo)
    assert p["q_len"] == 21, p["q_len"]
    assert len(p["hits"]) == 1
    h = p["hits"][0]
    assert h["acc"] == "KU373057.1"
    assert h["ident_pct"] == 100
    assert h["span"] == [1001, 1021]
    assert h["strand"] == "+"
    assert h["cov"] == 100.0
    print("[OK] primer_probe_locate 解析器自检通过")
