# -*- coding: utf-8 -*-
"""基因序列下载（TaxID + 基因名 → 基因组区段 / CDS / 转录本 FASTA）

用户输入「物种 TaxID + 基因名」，返回候选基因供确认，确认后按需要取三种序列之一：

* **基因组区段**：含内含子，可向上下游各延伸若干 bp（启动子、侧翼、扩增子设计）
* **CDS**：RefSeq 记录里的编码区，`rettype=fasta_cds_na` 直接给**已拼接**的核酸序列
* **转录本**：RefSeq NM_/XM_ 全长 mRNA

数据来源
--------
* 基因定位：`esearch db=gene` + `esummary db=gene`
  - `term=SYMBOL[gene] AND txid<taxid>[Organism]`。NCBI 的 `[gene]` 字段**包含别名**，
    实测 `p53[gene]` 能命中 TP53(7157) 以及两个假基因，所以必须做候选消歧。
  - `txid` 检索是**含子树的**：填 562（大肠杆菌）会命中最常见菌株（K-12 MG1655, 511145）
    的注释。结果里必须显示真实来源物种，否则用户会以为坐标错了。
  - 坐标来自 `esummary` 的 `genomicinfo[0]`：chraccver / chrstart / chrstop / exoncount。
    ⚠️ `chrstart > chrstop` 表示**负链**，不是数据错误。
* 取序列：`efetch db=nuccore`（`seq_start` / `seq_stop` 为 1-based 闭区间，`strand=2` 取负链）
* RefSeq 转录本：`esearch db=nuccore` 加 `biomol_mrna[prop] AND srcdb_refseq[prop]` 过滤，
  再按 NM_ > XM_ > NR_ 排序挑最权威的一条。

为什么不用 Gene XML 解析外显子
------------------------------
`efetch db=gene retmode=xml` 对 BRCA1 返回 **40 MB**（含全部参考文献与序列比对），
解析成本远超收益，而 `fasta_cds_na` 已经给拼接好的 CDS，足够用。

几个边界
--------
* 非模式物种的 Gene 注释很稀疏（虎皮鹦鹉 13146 有 GAPDH，但没有 COI）。
  线粒体基因常直接挂在序列记录上、不进 Gene 库，所以保留 **accession 直取**兜底。
* 基因名只认 NCBI symbol 与别名，**中文基因名不支持**。
* 单次区间上限 5 Mb（DMD 2.2 Mb 实测 2 秒返回；再大改走 seq_extract 或基因组下载）。
"""
from __future__ import annotations

import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

from engine.tools import ToolBase, ToolError

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
DATASETS = "https://api.ncbi.nlm.nih.gov/datasets/v2alpha"
UA = "Inno-Oligo/2.0 (gene-seq)"

CACHE_TTL = 6 * 3600          # 基因元信息 / 序列缓存 6 小时
MAX_CANDIDATES = 20           # 一次最多返回多少个候选基因
MAX_SPAN = 5_000_000          # 单次 efetch 区间上限（bp）
MAX_FLANK = 20_000            # 上下游延伸上限（bp）
MAX_WHOLE_TEXT = 16_000_000   # 整基因组直传上限（bp），超过改用 NCBI 官方 zip（酵母 12.1 Mb 能过）
WRAP = 70                     # FASTA 换行宽度

LEVEL_ZH = {"Complete Genome": "完成图", "Chromosome": "染色体",
            "Scaffold": "支架", "Contig": "重叠群"}
LEVEL_RANK = {"Complete Genome": 0, "Chromosome": 1, "Scaffold": 2, "Contig": 3}
# NCBI Datasets 的 assembly_level 筛选用小写枚举
LEVEL_API = {"Complete Genome": "complete", "Chromosome": "chromosome",
             "Scaffold": "scaffold", "Contig": "contig"}

_cache: dict = {}


# ---------------------------------------------------------------- 低层请求
def _ctx():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _get(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    last = None
    for i in range(2):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_ctx()) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")[:180]
            except Exception:  # noqa: BLE001
                pass
            last = ToolError("NCBI 返回 %s：%s" % (e.code, body or e.reason))
            if e.code < 500:
                break
        except Exception as e:  # noqa: BLE001
            last = ToolError("连接 NCBI 失败：%s: %s" % (type(e).__name__, str(e)[:120]))
        time.sleep(0.6)
    raise last or ToolError("连接 NCBI 失败")


def _json(url: str, timeout: int = 30) -> dict:
    raw = _get(url, timeout).decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        raise ToolError("NCBI 返回的不是 JSON（前 80 字：%s）" % raw[:80].replace("\n", " "))


def _cache_get(key: str):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]
    return None


def _cache_put(key: str, val):
    # 简单上限，防长跑进程无限涨
    if len(_cache) > 500:
        for k in list(_cache.keys())[:150]:
            _cache.pop(k, None)
    _cache[key] = (time.time(), val)


def _q(term: str, **kw) -> str:
    """拼 esearch 查询串。"""
    parts = [term] + ["%s=%s" % (k, urllib.parse.quote(str(v))) for k, v in kw.items()]
    return "&".join(parts)


# ---------------------------------------------------------------- NCBI 基础
def _esearch(db: str, term: str, retmax: int = 20) -> dict:
    url = "%s/esearch.fcgi?db=%s&retmode=json&sort=relevance&retmax=%d&term=%s" % (
        EUTILS, db, retmax, urllib.parse.quote(term))
    d = _json(url)
    res = (d.get("esearchresult") or {})
    return {"ids": [x for x in (res.get("idlist") or []) if x],
            "count": int(res.get("count") or 0)}


def _esummary(db: str, ids: list) -> dict:
    if not ids:
        return {}
    url = "%s/esummary.fcgi?db=%s&retmode=json&id=%s" % (EUTILS, db, ",".join(ids[:60]))
    return _json(url).get("result") or {}


def _taxon(taxid: str) -> dict:
    """确认 TaxID 有效并取学名；属/科级会明确提示。"""
    key = "tax:" + taxid
    hit = _cache_get(key)
    if hit:
        return hit
    url = "%s/esummary.fcgi?db=taxonomy&retmode=json&id=%s" % (EUTILS, taxid)
    d = _json(url)
    r = (d.get("result") or {}).get(taxid) or {}
    if not r or r.get("error"):
        raise ToolError("TaxID %s 在 NCBI Taxonomy 里不存在，请检查数字是否填错" % taxid)
    info = {
        "taxid": taxid,
        "sci": r.get("scientificname") or "",
        "common": r.get("commonname") or "",
        "rank": r.get("rank") or "",
        "lineage": (r.get("lineage") or "")[:160],
    }
    _cache_put(key, info)
    return info


RANK_ZH = {
    "superkingdom": "超界", "kingdom": "界", "phylum": "门", "class": "纲",
    "order": "目", "family": "科", "genus": "属", "species": "种",
    "subspecies": "亚种", "strain": "株", "no rank": "未定级", "clade": "分支",
}


# ---------------------------------------------------------------- 全基因组
def _datasets(path: str, timeout: int = 60) -> dict:
    return _json(DATASETS + path, timeout)


def _asm_download_url(acc: str) -> str:
    """NCBI 官方打包下载（zip，含 FASTA，按需带注释）。前端直接跳这个地址。"""
    return ("%s/genome/accession/%s/download?include_annotation_type=GENOME_FASTA"
            % (DATASETS, urllib.parse.quote(acc)))


def _asm_row(r: dict) -> dict:
    info = r.get("assembly_info") or {}
    st = r.get("assembly_stats") or {}
    lvl = info.get("assembly_level") or ""
    try:
        total = int(st.get("total_sequence_length") or 0)
    except (TypeError, ValueError):
        total = 0
    return {
        "assembly": r.get("accession") or "",
        "name": info.get("assembly_name") or "",
        "level": lvl,
        "level_zh": LEVEL_ZH.get(lvl, lvl),
        "category": info.get("refseq_category") or "",
        "category_zh": {"reference genome": "参考基因组",
                        "representative genome": "代表基因组"}.get(info.get("refseq_category") or "", ""),
        "total_length": total,
        "contigs": st.get("number_of_contigs") or 0,
        "chromosomes": st.get("total_number_of_chromosomes") or 0,
        "gc": st.get("gc_percent") or "",
        "submitter": info.get("submitter") or "",
        "date": info.get("release_date") or "",
        "organism": r.get("organism", {}).get("organism_name") or "",
        "infraspecific": r.get("organism", {}).get("infraspecific_names") or {},
        "zip": _asm_download_url(r.get("accession") or ""),
    }


def genomes(taxid: str, ref_only: bool = True, level: str = "") -> dict:
    """列出一个 TaxID 下可下载的基因组组装（NCBI Datasets）。

    为什么走 Datasets 而不是 nuccore：nuccore 里没有"组装"这个概念，
    一个种下几十个菌株的完成图混在一起无法区分版本；Datasets 的 assembly 报告
    带组装水平、参考/代表基因组标记、contig 数与总长，正好是选基因组要看的几列。
    """
    taxid = re.sub(r"\D", "", str(taxid or ""))
    if not taxid:
        raise ToolError("请填写物种 TaxID（纯数字，例如 562）")
    info = _taxon(taxid)

    key = "asm:%s:%s:%s" % (taxid, int(bool(ref_only)), level or "")
    hit = _cache_get(key)
    if hit:
        return hit

    def _call(only_ref: bool, lv: str) -> list:
        q = ["page_size=40"]
        if only_ref:
            q.append("filters.reference_only=true")
        if lv:
            q.append("filters.assembly_level=" + urllib.parse.quote(lv))
        d = _datasets("/genome/taxon/%s/dataset_report?%s" % (taxid, "&".join(q)))
        return d.get("reports") or []

    lv_api = LEVEL_API.get(level, "")
    reports = _call(ref_only, lv_api)
    relaxed = ""
    if not reports and ref_only:
        reports = _call(False, lv_api)
        if reports:
            relaxed = "该 TaxID 下没有「参考/代表基因组」，已改为列出全部组装。"
    if not reports and lv_api:
        reports = _call(ref_only, "")
        if reports:
            relaxed = "这个组装水平下没有记录，已改为列出全部水平。"

    rows = [_asm_row(r) for r in reports]
    rows = [r for r in rows if r["assembly"]]
    # 稳定排序：先组装水平，再「参考/代表基因组」，再 RefSeq(GCF) 优先；
    # 其余**保留 NCBI 原始顺序** —— 自己按长度排会把 K-12 MG1655 换成 O157:H7。
    rows.sort(key=lambda r: (
        LEVEL_RANK.get(r["level"], 9),
        0 if r["category"] in ("reference genome", "representative genome") else 1,
        0 if r["assembly"].startswith("GCF_") else 1,
    ))
    # 完全相同的组装名去重（同一 accession 可能因注释版本重复出现）
    seen, uniq = set(), []
    for r in rows:
        if r["assembly"] in seen:
            continue
        seen.add(r["assembly"])
        uniq.append(r)

    out = {
        "ok": True,
        "query": {"taxid": taxid},
        "taxon": {**info, "rank_zh": RANK_ZH.get(info["rank"], info["rank"])},
        "assemblies": uniq[:30],
        "n": len(uniq),
        "hint": relaxed if uniq else (
            "NCBI 上没有这个 TaxID 的组装记录。若是病毒/质粒，请改用「按 accession 取序列」"
            "（例如 MN908947.3）；若是很冷门的物种，可能只有原始测序数据（SRA）而没有组装。"),
    }
    _cache_put(key, out)
    return out


def assembly_seqs(acc: str) -> dict:
    """组装编号 → 该组装的序列清单（只取 Primary Assembly，避开 ALT/PATCH 补丁）。"""
    acc = (acc or "").strip()
    if not re.match(r"^GC[AF]_[0-9]+\.[0-9]+$", acc):
        raise ToolError("组装编号格式不对（应形如 GCF_000005845.2 或 GCA_000001405.29）")
    key = "asmsq:" + acc
    hit = _cache_get(key)
    if hit:
        return hit

    d = _datasets("/genome/accession/%s/sequence_reports?page_size=1000" % urllib.parse.quote(acc))
    rows = d.get("reports") or []
    if not rows:
        raise ToolError("组装 %s 取不到序列清单（可能已撤稿，或只有注释没有序列）" % acc)

    # 只取主装配 + 细胞器（non-nuclear，人类的 MT 就在这一类）；
    # ALT_REF_LOCI / PATCHES 是补丁与替代位点，混进来会让"整基因组"重复计数
    keep_units = ("Primary Assembly", "non-nuclear")
    prim = [r for r in rows if (r.get("assembly_unit") or "") in keep_units]
    use = prim or rows
    seqs = []
    for r in use:
        a = r.get("refseq_accession") or r.get("genbank_accession") or ""
        if not a:
            continue
        try:
            ln = int(r.get("length") or 0)
        except (TypeError, ValueError):
            ln = 0
        seqs.append({
            "acc": a,
            "name": (r.get("chr_name") or r.get("sequence_name") or "").strip(),
            "length": ln,
            "role": r.get("role") or "",
            "unit": r.get("assembly_unit") or "",
        })
    total = sum(s["length"] for s in seqs)
    out = {
        "ok": True, "assembly": acc,
        "seqs": seqs, "n": len(seqs), "total": total,
        "filtered": len(rows) - len(seqs),
        "note": ("" if prim else "该组装没有 Primary Assembly 标记，已取全部序列。"),
    }
    _cache_put(key, out)
    return out


def _parse_multi_fasta(text: str) -> list:
    recs, head, buf = [], None, []
    for line in text.splitlines():
        if line.startswith(">"):
            if head is not None:
                recs.append((head, "".join(buf)))
            head, buf = line[1:].strip(), []
        else:
            buf.append(line.strip())
    if head is not None:
        recs.append((head, "".join(buf)))
    return [(h, re.sub(r"[^A-Za-z]", "", s).upper().replace("U", "T")) for h, s in recs if s]


def _efetch_batch(accs: list) -> str:
    """一次 efetch 多条记录，返回多记录 FASTA 文本。"""
    url = "%s/efetch.fcgi?db=nuccore&id=%s&rettype=fasta&retmode=text" % (
        EUTILS, urllib.parse.quote(",".join(accs)))
    return _get(url, timeout=180).decode("utf-8", "replace")


def _fetch_whole(payload: dict) -> dict:
    """按组装编号取整基因组（或其中一条序列）。"""
    acc = (payload.get("assembly") or "").strip()
    if not acc:
        # 只给了 TaxID：自动挑最合适的参考组装
        g = genomes(payload.get("taxid") or "", ref_only=True)
        if not g["assemblies"]:
            raise ToolError(g["hint"] or "这个 TaxID 下没有可下载的组装")
        acc = g["assemblies"][0]["assembly"]

    key = "whole:%s:%s" % (acc, (payload.get("seq") or "").strip())
    hit = _cache_get(key)
    if hit:
        return hit

    meta_list = assembly_seqs(acc)
    want = (payload.get("seq") or "").strip()
    if want:
        pick = [s for s in meta_list["seqs"] if s["acc"] == want]
        if not pick:
            raise ToolError("%s 里没有 %s 这条序列" % (acc, want))
    else:
        pick = meta_list["seqs"]

    total = sum(s["length"] for s in pick)
    if total > MAX_WHOLE_TEXT:
        if len(pick) == 1:
            raise ToolError(
                "这条序列有 %.1f Mb，超过直传上限 %d Mb。请用下面的「下载官方压缩包」，"
                "或到「序列截取」按坐标分段取。"
                % (total / 1e6, MAX_WHOLE_TEXT // 1_000_000))
        raise ToolError(
            "这个基因组共 %.1f Mb（%d 条序列），超过直传上限 %d Mb。请用下面的「下载官方压缩包」；"
            "也可以在上方只选其中一条序列（例如只取线粒体 / 质粒）。"
            % (total / 1e6, len(pick), MAX_WHOLE_TEXT // 1_000_000))

    # 分批取，单批最多 10 条，避免 URL 过长与单次响应过大
    recs = []
    for i in range(0, len(pick), 10):
        chunk = [s["acc"] for s in pick[i:i + 10]]
        recs.extend(_parse_multi_fasta(_efetch_batch(chunk)))
    if not recs:
        raise ToolError("NCBI 没有返回序列，请稍后重试")

    full, joined = [], 0
    for head, seq in recs:
        full.append(">%s\n%s" % (head, _wrap(seq)))
        joined += len(seq)
    fasta = "\n".join(full) + "\n"
    allseq = "".join(s for _, s in recs)
    gc = round(100.0 * (allseq.count("G") + allseq.count("C")) / len(allseq), 1) if allseq else 0.0

    asm_name = ""
    try:
        g = genomes(payload.get("taxid") or "", ref_only=False)
        for a in g["assemblies"]:
            if a["assembly"] == acc:
                asm_name = a["name"]
                break
    except Exception:  # noqa: BLE001
        pass

    out = {
        "ok": True,
        # 预览只带前 1200 bp：整基因组动辄几 Mb，把全文再塞一份会让响应翻倍
        "seq": recs[0][1][:1200],
        "preview": True,
        "fasta": fasta,
        "meta": {
            "mode": "whole", "label": "whole genome",
            "assembly": acc, "assembly_name": asm_name,
            "taxid": re.sub(r"\D", "", str(payload.get("taxid") or "")),
            "symbol": acc, "accession": acc,
            "organism": "", "length": joined, "gc": gc,
            "n_seq": len(recs), "seqs": pick,
            "fasta_header": recs[0][0][:160],
            "zip": _asm_download_url(acc),
            "note": ("整基因组，%d 条序列（Primary Assembly）" % len(recs))
                    if len(recs) > 1 else "整基因组（单条序列）",
        },
    }
    # 大对象别进缓存，否则几百 MB 的引用会一直挂着
    if joined < 3_000_000:
        _cache_put(key, out)
    return out


# ---------------------------------------------------------------- 候选基因
def _gene_row(gid: str, raw: dict, want: str) -> dict:
    gi = (raw.get("genomicinfo") or [{}])[0] or {}
    a = gi.get("chrstart")
    b = gi.get("chrstop")
    try:
        start, end = int(a), int(b)
    except (TypeError, ValueError):
        start = end = 0
    org = raw.get("organism") or {}
    symbol = raw.get("name") or ""
    aliases = [x for x in (raw.get("otheraliases") or "").split(",") if x.strip()]
    return {
        "gene_id": gid,
        "symbol": symbol,
        "description": raw.get("description") or "",
        "organism": org.get("scientificname") or "",
        "organism_common": org.get("commonname") or "",
        "taxid": str(org.get("taxid") or ""),
        "chromosome": raw.get("chromosome") or "",
        "map_location": raw.get("maplocation") or "",
        "accession": gi.get("chraccver") or "",
        "start": start,
        "end": end,
        "strand": "+" if (start and end and start <= end) else ("-" if start and end else ""),
        "span": (max(start, end) - min(start, end) + 1) if (start and end) else 0,
        "exons": gi.get("exoncount") or "",
        "aliases": aliases[:12],
        "type": raw.get("type") or "",
        "summary": (raw.get("summary") or "")[:400],
        "_exact": symbol.lower() == want.lower(),
    }


def _rank_gene(rows: list, want: str) -> list:
    """只把「不精确」和「没有坐标」的往后挪，其余保持 NCBI 的相关度原序。

    为什么不自己按 gene_id / 长度重排：NCBI 的 relevance 对同源多拷贝是有判断的
    —— 搜 `lacZ` + txid562 时它把 K-12 MG1655（945006）排在第一位，而 O157:H7
    的 gene_id 更小（914499）。自己排反而会把教科书菌株挤下去。
    Python 的 sort 是稳定的，所以 key 相同就保留原序。
    """
    def key(r):
        return (
            0 if r["_exact"] else 1,
            0 if r["accession"] and r["span"] else 1,   # 没坐标的取不到基因组序列
            0 if r["symbol"].lower().replace("-", "").startswith(want.lower()) else 1,
        )
    rows.sort(key=key)
    return rows


def search(taxid: str, gene: str) -> dict:
    taxid = re.sub(r"\D", "", str(taxid or ""))
    gene = (gene or "").strip()
    if not taxid:
        raise ToolError("请填写物种 TaxID（纯数字，例如 9606）")
    if not gene:
        raise ToolError("请填写基因名称（NCBI 的 symbol 或别名，例如 BRCA1 / p53）")
    if len(gene) > 60:
        raise ToolError("基因名过长，请只填 symbol 或别名")

    info = _taxon(taxid)
    key = "gene:%s:%s" % (taxid, gene.lower())
    hit = _cache_get(key)
    if hit:
        return hit

    terms = [
        "%s[gene] AND txid%s[Organism]" % (gene, taxid),
        # 别名/旧名不在 [gene] 字段时，退回全字段，但只保留 symbol 或描述里含该词的行
        "%s AND txid%s[Organism]" % (gene, taxid),
    ]
    ids, used, total = [], "", 0
    for t in terms:
        r = _esearch("gene", t, retmax=60)
        ids, total = r["ids"], r["count"]
        if ids:
            used = t
            break

    rows = []
    if ids:
        summ = _esummary("gene", ids)
        for gid in ids:
            raw = summ.get(gid) or {}
            if not raw or raw.get("error"):
                continue
            rows.append(_gene_row(gid, raw, gene))
        rows = _rank_gene(rows, gene)
        # 全字段检索会带进一堆「描述里提到该词」的旁支，限制一下
        if used == terms[1]:
            keep = [r for r in rows
                    if r["_exact"]
                    or gene.lower() in r["symbol"].lower()
                    or gene.lower() in r["description"].lower()]
            rows = keep or rows

    for r in rows:
        # 保留给前端做「精确匹配 / 别名或描述命中」标记，消歧时很有用
        r["exact"] = bool(r.pop("_exact", False))

    out = {
        "ok": True,
        "query": {"taxid": taxid, "gene": gene},
        "taxon": {**info, "rank_zh": RANK_ZH.get(info["rank"], info["rank"])},
        "candidates": rows[:MAX_CANDIDATES],
        "n": len(rows),
        "total": total or len(rows),
        "hint": "",
    }
    if not rows:
        out["hint"] = (
            "「%s」在该物种的 NCBI Gene 里没有注释。常见原因：①这类基因（尤其线粒体基因）"
            "直接挂在序列记录上、不进 Gene 库；②该物种只有基因组、没做基因注释。"
            "可以在上方切到「按 accession 取序列」直接填 NC_/MN_ 号。" % gene)
    elif len(rows) > 1:
        out["hint"] = (
            "同名或含该词的有 %d 个，请看清「来源物种」和「染色体」再选 —— "
            "同一基因在不同菌株里坐标完全不同。" % (total or len(rows)))
    _cache_put(key, out)
    return out


# ---------------------------------------------------------------- RefSeq 转录本
def _refseq_ids(symbol: str, taxid: str, mrna_only: bool) -> list:
    extra = " AND biomol_mrna[prop]" if mrna_only else ""
    terms = [
        "%s[gene] AND txid%s[Organism]%s AND srcdb_refseq[prop]" % (symbol, taxid, extra),
        "%s[gene] AND txid%s[Organism]%s" % (symbol, taxid, extra),
    ]
    for t in terms:
        ids = _esearch("nuccore", t, retmax=15)["ids"]
        if ids:
            return ids
    return []


def _pick_refseq(ids: list) -> list:
    """按 NM_ > XM_ > NR_ 排序（NM_ 是人工审校的，XM_ 是自动预测）。"""
    summ = _esummary("nuccore", ids)
    rows = []
    for i in ids:
        r = summ.get(i) or {}
        acc = r.get("accessionversion") or ""
        if not acc:
            continue
        pref = {"NM_": 0, "XM_": 1, "NR_": 2, "XR_": 3}.get(acc[:3], 9)
        rows.append({"id": i, "acc": acc, "prefix": pref,
                     "len": int(r.get("length") or 0),
                     "title": r.get("title") or ""})
    # 同前缀优先取最长（通常是 canonical 全长转录本）
    rows.sort(key=lambda x: (x["prefix"], -x["len"]))
    return rows


def _ncbi_batch(acc: str, rettype: str) -> str:
    url = "%s/efetch.fcgi?db=nuccore&id=%s&rettype=%s&retmode=text" % (
        EUTILS, urllib.parse.quote(acc), rettype)
    return _get(url, timeout=60).decode("utf-8", "replace")


def _parse_fasta(text: str) -> tuple:
    """返回 (header, seq)。序列里只保留字母。"""
    head, buf = "", []
    for line in text.splitlines():
        if line.startswith(">"):
            if not head:
                head = line[1:].strip()
            continue
        buf.append(line.strip())
    seq = re.sub(r"[^A-Za-z]", "", "".join(buf))
    return head, seq


# ---------------------------------------------------------------- 取序列
def fetch(payload: dict) -> dict:
    mode = (payload.get("mode") or "genome").strip()
    flank_up = _clamp_int(payload.get("flank_up"), 0, MAX_FLANK, 0)
    flank_down = _clamp_int(payload.get("flank_down"), 0, MAX_FLANK, 0)

    # ⓪ 整基因组下载：按组装编号（GCF_/GCA_），或只给 TaxID 时自动挑参考组装
    if mode == "whole":
        return _fetch_whole(payload)

    # ① accession 直取（兜底路径：线粒体、无注释物种、用户已知道自己要哪条）
    acc = (payload.get("accession") or "").strip()
    if acc:
        return _fetch_accession(acc, payload.get("mode") or "transcript")

    gene_id = re.sub(r"\D", "", str(payload.get("gene_id") or ""))
    if not gene_id:
        raise ToolError("请先选一个候选基因，或直接填 accession")

    key = "seq:%s:%s:%d:%d" % (gene_id, mode, flank_up, flank_down)
    hit = _cache_get(key)
    if hit:
        return hit

    summ = _esummary("gene", [gene_id])
    raw = summ.get(gene_id) or {}
    if not raw or raw.get("error"):
        raise ToolError("基因 %s 查不到，可能已被 NCBI 合并或删除" % gene_id)
    symbol = raw.get("name") or ""
    org = (raw.get("organism") or {}).get("scientificname") or ""
    hit_tid = str((raw.get("organism") or {}).get("taxid") or "")
    gi = (raw.get("genomicinfo") or [{}])[0] or {}

    if mode == "genome":
        return _fetch_genome(gene_id, symbol, org, hit_tid, gi, flank_up, flank_down, key)

    # CDS / 转录本：走 RefSeq
    ids = _refseq_ids(symbol, hit_tid or str(payload.get("taxid") or ""), mrna_only=(mode == "cds"))
    picks = _pick_refseq(ids)
    if not picks:
        raise ToolError(
            "基因 %s（%s）在 RefSeq 里没有%s记录。可以改用「基因组区段」，"
            "或到 NCBI 用 accession 直取。" % (symbol, org, "mRNA" if mode == "cds" else "转录本"))

    last_err = None
    for p in picks[:4]:
        rettype = "fasta_cds_na" if mode == "cds" else "fasta"
        try:
            text = _ncbi_batch(p["acc"], rettype)
        except ToolError as e:
            last_err = e
            continue
        _, seq = _parse_fasta(text)
        if seq:
            out = _pack(symbol, org, hit_tid, p["acc"], mode, seq,
                        {"transcript": p["acc"], "title": p["title"],
                         "note": "RefSeq %s，%d nt" % (p["acc"], len(seq))})
            _cache_put(key, out)
            return out
        last_err = ToolError("%s 的 %s 为空（该记录可能不是编码基因）" % (p["acc"], rettype))

    raise last_err or ToolError("取序列失败，请稍后重试")


def _fetch_genome(gene_id, symbol, org, taxid, gi, up, down, key) -> dict:
    acc = gi.get("chraccver") or ""
    try:
        a, b = int(gi.get("chrstart")), int(gi.get("chrstop"))
    except (TypeError, ValueError):
        raise ToolError(
            "基因 %s（%s）没有基因组坐标（可能只存在于质粒/构建体记录上）。"
            "请改用「CDS / 转录本」，或按 accession 直取。" % (symbol, org))

    lo, hi = min(a, b), max(a, b)
    minus = a > b
    # 上游/下游按**基因方向**算：负链的「上游」是坐标增大方向
    lo_ext = lo - (down if minus else up)
    hi_ext = hi + (up if minus else down)
    if lo_ext < 1:
        lo_ext = 1
    span = hi_ext - lo_ext + 1
    if span > MAX_SPAN:
        raise ToolError(
            "这个区间有 %.1f Mb，超过单次上限 %d Mb。请改用「CDS / 转录本」，"
            "或到「序列截取」按坐标分段取。" % (span / 1e6, MAX_SPAN // 1_000_000))

    url = "%s/efetch.fcgi?db=nuccore&id=%s&rettype=fasta&retmode=text&seq_start=%d&seq_stop=%d&strand=%d" % (
        EUTILS, urllib.parse.quote(acc), lo_ext, hi_ext, 2 if minus else 1)
    text = _get(url, timeout=90).decode("utf-8", "replace")
    _, seq = _parse_fasta(text)
    if not seq:
        raise ToolError("NCBI 没有返回序列，请稍后重试")

    out = _pack(symbol, org, taxid, acc, "genome", seq, {
        "region": "%s:%d-%d" % (acc, lo_ext, hi_ext),
        "gene_region": "%s:%d-%d" % (acc, lo, hi),
        "strand": "-" if minus else "+",
        "exons": gi.get("exoncount") or "",
        "up": up, "down": down,
        "note": "含内含子%s" % ("，已按负链取反向互补" if minus else ""),
    })
    _cache_put(key, out)
    return out


def _fetch_accession(acc: str, mode: str) -> dict:
    if not re.match(r"^[A-Za-z]{1,4}_?[A-Za-z0-9]{4,}(\.[0-9]+)?$", acc):
        raise ToolError("accession 格式不像 NCBI 编号（例如 NM_007294.4 / NC_000017.11）")
    key = "acc:%s" % acc
    hit = _cache_get(key)
    if hit:
        return hit
    rettype = "fasta_cds_na" if mode == "cds" else "fasta"
    text = _ncbi_batch(acc, rettype)
    head, seq = _parse_fasta(text)
    if not seq:
        raise ToolError("%s 取不到序列（编号可能已过期，或该记录没有这种序列）" % acc)
    out = _pack(acc, "", "", acc, "accession", seq,
                {"transcript": acc, "title": head[:160], "note": "直接按 accession 取"})
    _cache_put(key, out)
    return out


def _clamp_int(v, lo: int, hi: int, default: int) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _wrap(seq: str, width: int = WRAP) -> str:
    return "\n".join(seq[i:i + width] for i in range(0, len(seq), width))


def _pack(symbol, org, taxid, acc, mode, seq, extra: dict) -> dict:
    seq = seq.upper().replace("U", "T")
    gc = round(100.0 * (seq.count("G") + seq.count("C")) / len(seq), 1) if seq else 0.0
    label = {"genome": "genomic region", "cds": "CDS", "transcript": "mRNA",
             "accession": "sequence"}.get(mode, mode)
    bits = [symbol or acc]
    if org:
        bits.append(org.replace(" ", "_"))
    if extra.get("region"):
        bits.append(extra["region"].replace(":", "_"))
    header = " ".join(bits) + " | " + label + (" | " + acc if acc and acc not in bits[0] else "")
    meta = {
        "symbol": symbol, "organism": org, "taxid": taxid, "accession": acc,
        "mode": mode, "label": label, "length": len(seq), "gc": gc,
        "fasta_header": header, **extra,
    }
    return {"ok": True, "seq": seq, "fasta": ">%s\n%s\n" % (header, _wrap(seq)), "meta": meta}


class GeneSeqTool(ToolBase):
    """即时查询型：只提供 query()，不产生后台任务。"""

    def execute(self, ctx) -> None:
        ctx.write_state(finished=True, total=0, done=0, error=0,
                        message="该工具为即时查询，不产生后台任务。")

    def query(self, action: str, params: dict) -> dict:
        if action == "search":
            return search(params.get("taxid") or "", params.get("gene") or "")
        if action == "genomes":
            return genomes(params.get("taxid") or "",
                           ref_only=bool(params.get("ref_only", True)),
                           level=(params.get("level") or "").strip())
        if action == "seqs":
            return assembly_seqs(params.get("assembly") or "")
        if action == "fetch":
            return fetch(params or {})
        raise ToolError("未知查询动作：%s" % action)


TOOL = GeneSeqTool()
