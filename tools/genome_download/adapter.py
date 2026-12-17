# -*- coding: utf-8 -*-
"""代表基因组下载（TaxID → 代表/参考基因组 + 直链）

用户输入一个或多个 NCBI TaxID，返回该物种的**代表性组装**以及可直接点击下载的文件直链。

数据来源
--------
* 组装信息：**NCBI Datasets v2 API**
  `GET https://api.ncbi.nlm.nih.gov/datasets/v2alpha/genome/taxon/{taxid}/dataset_report`
  - 先带 `filters.reference_only=true` 只取参考/代表基因组；
  - 取不到时**再查一次不带过滤**，本地按 refseq_category → assembly_level → 长度 打分挑最好的，
    因为大量物种只有 GCA（不在 RefSeq 里）。
  - ⚠️ v2 起**不再返回 ftp_path**，下载目录必须用 accession + assembly_name 自己拼：
      GCF_000005845.2 + ASM584v2
      → /genomes/all/GCF/000/005/845/GCF_000005845.2_ASM584v2/
* 等级与学名：**efetch db=taxonomy retmode=xml（POST 批量）**。用 esummary 不行 ——
  被合并过的旧 TaxID（如 11051 → 3044782）在 esummary 里查不到，就不知道它是属还是种了。
* 文件大小：对文件直链发 **HEAD** 取 Content-Length（浏览器侧 HEAD 会被 CORS 挡，只能服务端做）。

两条硬规则（都是踩过的坑）
--------------------------
1. **一个物种可能有多个 reference genome**（大肠杆菌 K-12 和 O157:H7 都是），
   随便挑一个会误导人，所以主组装给推荐 + 再列 2–4 个备选。
2. **属级/科级 TaxID 没有「代表基因组」**，NCBI 会把下级物种的组装都返回来。
   这种情况必须明确告诉用户「这是属，请用物种级 TaxID」，而不是拿某个下级物种冒充。

平台不中转文件：只生成 NCBI 直链，由用户浏览器直接下载。
"""
from __future__ import annotations

import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

from engine.tools import ToolBase, ToolError

DATASETS = "https://api.ncbi.nlm.nih.gov/datasets/v2alpha/genome"
EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
FTP = "https://ftp.ncbi.nlm.nih.gov/genomes/all"
UA = "Inno-Oligo/2.0 (genome-download)"

MAX_TAXIDS = 20           # 单次最多查多少个 TaxID
MAX_ALTS = 4              # 除推荐外，最多再列几个备选组装
CACHE_TTL = 6 * 3600      # 组装信息缓存 6 小时
SIZE_TTL = 7 * 86400      # 文件大小缓存 7 天（文件本身不会变）

RANK_ZH = {
    "superkingdom": "超界", "kingdom": "界", "phylum": "门", "class": "纲",
    "order": "目", "family": "科", "genus": "属", "species": "种",
    "subspecies": "亚种", "strain": "株", "no rank": "未定级",
    "serotype": "血清型", "genotype": "基因型", "isolate": "分离株",
    "biotype": "生物型", "clade": "分支",
}
# 这些等级没有「单一代表基因组」
ABOVE_SPECIES = {"genus", "family", "order", "class", "phylum", "kingdom", "superkingdom"}

LEVEL_ORDER = {"Complete Genome": 0, "Chromosome": 1, "Scaffold": 2, "Contig": 3}
CAT_ORDER = {"reference genome": 0, "representative genome": 1}

_cache: dict = {}
_size_cache: dict = {}


# ---------------------------------------------------------------- 低层请求
def _ctx():
    c = ssl.create_default_context()
    c.check_hostname = False
    c.verify_mode = ssl.CERT_NONE
    return c


def _get_json(url: str, timeout: int = 20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout, context=_ctx()) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _post_text(url: str, data: dict, timeout: int = 20) -> str:
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, headers={
        "User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=timeout, context=_ctx()) as r:
        return r.read().decode("utf-8", "replace")


def _head_size(url: str) -> int:
    """取文件大小（字节）；取不到返回 0（文件不存在/无注释）。

    取到 0 只缓存 10 分钟：一次网络抖动不该让某个文件「消失」一整周。
    """
    now = time.time()
    hit = _size_cache.get(url)
    if hit:
        ttl = SIZE_TTL if hit[1] > 0 else 600
        if now - hit[0] < ttl:
            return hit[1]
    size = 0
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=12, context=_ctx()) as r:
            size = int(r.headers.get("Content-Length") or 0)
    except Exception:  # noqa: BLE001
        size = 0
    _size_cache[url] = (now, size)
    return size


def _ftp_dir(acc: str, asm_name: str) -> str:
    """GCF_000005845.2 → https://.../genomes/all/GCF/000/005/845/GCF_000005845.2_ASM584v2/"""
    try:
        prefix, rest = acc.split("_", 1)
        num = rest.split(".")[0].zfill(9)
        return "%s/%s/%s/%s/%s/%s_%s/" % (
            FTP, prefix, num[0:3], num[3:6], num[6:9], acc, asm_name)
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------- 分类学
def _taxon_info(taxids: list, _retry: bool = True) -> dict:
    """批量取学名与等级。返回 {requested_taxid: {name, rank, rank_zh, current_taxid}}

    `_retry` 只给顶层用：条数对不上时逐个补查。补查本身要是再对不上就会无限递归，
    所以进去之后一律关掉重试。
    """
    out: dict = {}
    if not taxids:
        return out
    try:
        xml = _post_text(EUTILS + "/efetch.fcgi",
                         {"db": "taxonomy", "id": ",".join(taxids), "retmode": "xml"})
        recs = []
        for tax in ET.fromstring(xml).findall("Taxon"):
            recs.append({
                "current_taxid": tax.findtext("TaxId") or "",
                "name": tax.findtext("ScientificName") or "",
                "rank": tax.findtext("Rank") or "",
            })
        if len(recs) == len(taxids):
            # NCBI 按请求顺序返回；被合并的旧 TaxID 会给出合并后的记录
            for want, rec in zip(taxids, recs):
                out[want] = dict(rec, rank_zh=RANK_ZH.get(rec["rank"].lower(), rec["rank"]))
            return out
        by_id = {r["current_taxid"]: r for r in recs}
        for tid in taxids:
            r = by_id.get(tid)
            if r:
                out[tid] = dict(r, rank_zh=RANK_ZH.get(r["rank"].lower(), r["rank"]))
        if _retry and len(taxids) > 1:
            for tid in taxids:
                if tid in out:
                    continue
                try:
                    one = _taxon_info([tid], _retry=False)
                    if tid in one:
                        out[tid] = one[tid]
                except Exception:  # noqa: BLE001
                    pass
    except Exception:  # noqa: BLE001 - 拿不到等级也不影响下载
        pass
    return out


def _reports(taxid: str, ref_only: bool) -> list:
    url = "%s/taxon/%s/dataset_report?page_size=50" % (DATASETS, taxid)
    if ref_only:
        url += "&filters.reference_only=true"
    try:
        return _get_json(url).get("reports") or []
    except Exception:  # noqa: BLE001
        return []


def _score(rep: dict) -> tuple:
    ai = rep.get("assembly_info") or {}
    st = rep.get("assembly_stats") or {}
    return (CAT_ORDER.get(ai.get("refseq_category") or "", 9),
            LEVEL_ORDER.get(ai.get("assembly_level") or "", 9),
            -(int(st.get("total_sequence_length") or 0)))


def _files_for(acc: str, asm: str) -> tuple:
    """返回 (下载目录, 文件列表[带大小])"""
    dir_url = _ftp_dir(acc, asm)
    if not dir_url:
        return "", []
    base = "%s%s_%s" % (dir_url, acc, asm)
    cand = [("genome", "基因组 FASTA", "_genomic.fna.gz"),
            ("protein", "蛋白 FASTA", "_protein.faa.gz"),
            ("gff", "GFF 注释", "_genomic.gff.gz")]
    with ThreadPoolExecutor(max_workers=3) as ex:
        sizes = list(ex.map(lambda c: _head_size(base + c[2]), cand))
    files = []
    for (key, label, suf), size in zip(cand, sizes):
        if size > 0:
            files.append({"key": key, "label": label, "url": base + suf,
                          "size": size, "file": acc + "_" + asm + suf})
    return dir_url, files


def _samples(taxid: str) -> list:
    """属/科级 TaxID：给几个下级物种当参考（去重后最多 4 个）。"""
    reps = _reports(taxid, False)
    out, seen = [], set()
    for r in reps:
        org = r.get("organism") or {}
        oid = str(org.get("tax_id") or "")
        if not oid or oid == taxid or oid in seen:
            continue
        seen.add(oid)
        out.append({"taxid": oid, "organism": org.get("organism_name") or ""})
        if len(out) >= 4:
            break
    return out


def _row(taxid: str, info: dict) -> dict:
    rank = (info.get("rank") or "").lower()
    base = {"taxid": taxid, "current_taxid": info.get("current_taxid") or taxid,
            "organism": info.get("name") or "", "rank": info.get("rank") or "",
            "rank_zh": info.get("rank_zh") or ""}

    # 属/科/目…：没有单一代表基因组，直接说清楚
    if rank in ABOVE_SPECIES:
        base.update({"note": "not_species", "files": [], "alts": [],
                     "samples": _samples(taxid)})
        return base

    refs = _reports(taxid, True)
    note = "reference"
    if not refs:
        refs = _reports(taxid, False)
        note = "fallback" if refs else "none"
        # 回退批次里混着各种组装，才需要自己打分；
        # reference_only 的结果保持 NCBI 自己的顺序（他们把最权威的排第一，
        # 例如大肠杆菌 K-12 在 O157:H7 之前，自己按长度排反而会选错）
        refs.sort(key=_score)
    if not refs:
        base.update({"note": "none", "files": [], "alts": []})
        return base

    main = refs[0]
    ai = main.get("assembly_info") or {}
    st = main.get("assembly_stats") or {}
    org = main.get("organism") or {}
    acc = main.get("accession") or main.get("current_accession") or ""
    asm = ai.get("assembly_name") or ""
    cat = ai.get("refseq_category") or ""
    if cat not in CAT_ORDER:
        note = "fallback"

    dir_url, files = _files_for(acc, asm)

    # 备选：同一物种其它 reference/representative 组装（截断到 MAX_ALTS）
    alts, seen = [], {acc}
    for r in refs[1:]:
        a2 = r.get("accession") or ""
        if not a2 or a2 in seen:
            continue
        seen.add(a2)
        ai2 = r.get("assembly_info") or {}
        st2 = r.get("assembly_stats") or {}
        o2 = r.get("organism") or {}
        d2 = _ftp_dir(a2, ai2.get("assembly_name") or "")
        gsize = _head_size("%s%s_%s_genomic.fna.gz" % (d2, a2, ai2.get("assembly_name") or "")) if d2 else 0
        alts.append({"accession": a2, "assembly_name": ai2.get("assembly_name") or "",
                     "assembly_level": ai2.get("assembly_level") or "",
                     "refseq_category": ai2.get("refseq_category") or "",
                     "organism": o2.get("organism_name") or "",
                     "length": int(st2.get("total_sequence_length") or 0),
                     "genome_size": gsize, "url": d2})
        if len(alts) >= MAX_ALTS:
            break

    base.update({
        "note": note,
        "organism": org.get("organism_name") or base["organism"],
        "accession": acc, "assembly_name": asm,
        "assembly_level": ai.get("assembly_level") or "",
        "refseq_category": cat,
        "release_date": ai.get("release_date") or "",
        "length": int(st.get("total_sequence_length") or 0),
        "gc": st.get("gc_percent"), "contigs": st.get("number_of_contigs"),
        "n50": st.get("contig_n50"),
        "dir_url": dir_url, "files": files, "alts": alts,
        "zip_url": ("%s/accession/%s/download?include_annotation_type="
                    "GENOME_FASTA,PROTEIN_FASTA,GENOME_GFF" % (DATASETS, acc)) if acc else "",
        "cli": ("datasets download genome accession %s --include genome,protein,gff3 "
                "--filename %s.zip" % (acc, acc)) if acc else "",
    })
    return base


# ---------------------------------------------------------------- 入口
def fetch(payload) -> dict:
    if isinstance(payload, str):
        raw = payload
    elif isinstance(payload, (list, tuple)):
        raw = " ".join(str(x) for x in payload)
    else:
        raise ToolError("taxids 参数应为 TaxID 列表")

    ids, seen, bad = [], set(), []
    for tok in raw.replace(",", " ").replace(";", " ").replace("，", " ").replace("\n", " ").split():
        tok = tok.strip()
        if not tok:
            continue
        if not tok.isdigit():
            bad.append(tok)
            continue
        if tok not in seen:
            seen.add(tok)
            ids.append(tok)
    if not ids:
        raise ToolError("请填入至少一个纯数字 TaxID（例如 562 或 9606）")
    if len(ids) > MAX_TAXIDS:
        raise ToolError("一次最多查 %d 个 TaxID（当前 %d 个），请分批查询" % (MAX_TAXIDS, len(ids)))

    tin = _taxon_info(ids)
    rows, errs = [], []
    now = time.time()
    for tid in ids:
        hit = _cache.get(tid)
        if hit and now - hit[0] < CACHE_TTL:
            rows.append(hit[1])
            continue
        try:
            row = _row(tid, tin.get(tid) or {})
            rows.append(row)
            _cache[tid] = (time.time(), row)
        except ToolError as e:
            errs.append({"taxid": tid, "error": str(e)})
        except Exception as e:  # noqa: BLE001
            errs.append({"taxid": tid, "error": "%s: %s" % (type(e).__name__, str(e)[:90])})
        time.sleep(0.1)   # 对公共接口客气一点

    return {"ok": True, "asked": len(ids), "rows": rows, "errors": errs,
            "bad_input": bad, "max": MAX_TAXIDS}


class GenomeDownloadTool(ToolBase):
    """即时查询型工具：只提供 query()，不产生后台任务。"""

    def execute(self, ctx) -> None:
        ctx.write_state(finished=True, total=0, done=0, error=0,
                        message="该工具为即时查询，不产生后台任务。")

    def query(self, action: str, params: dict) -> dict:
        if action == "fetch":
            return fetch(params.get("taxids") or "")
        raise ToolError(f"未知查询动作：{action}")


TOOL = GenomeDownloadTool()
