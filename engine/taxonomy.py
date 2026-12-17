# -*- coding: utf-8 -*-
"""
engine.taxonomy — accession -> NCBI 分类注释（下钻报告"分组"维度的数据来源）。

为什么需要它
------------
blastn XML 的 Hit_def 只是自由文本，**不含 taxid / lineage**；下钻报告若要按
"谱系/宿主"给命中株分组，必须按 accession 反查 NCBI：
  1) nuccore esummary  -> taxid / organism / title
  2) taxonomy esummary -> lineage（界门纲目科属种）/ rank / scientificname

⚠️ 关键语义（务必向使用者说清，勿混淆）
--------------------------------------
nuccore 条目的 taxid 指向 **病毒自身** 的分类位置，lineage 是 **病毒分类谱系**
（例：Viruses → Riboviria → ... → Betacoronavirus → Sarbecovirus），
**并非宿主生物**。NCBI taxonomy 不直接提供病毒宿主。
本模块因此把"分组键"定义为 **病毒分类谱系中的属（genus，退而求其次 family/species）**，
另从 species 名 + 原始 def 文本提取"宿主线索词"（bat/human/rat/...）作为 **启发式附注**，
报告层必须标注其不可靠性，不得当作宿主定论。

可靠性分级（报告需展示 source）
--------------------------------
  source="ncbi"     : 联网取到 taxonomy（lineage/rank 可追溯）
  source="hostword" : 仅从文本命中宿主线索词（无 taxonomy）
  source="fallback" : 完全无法注释，分组归入 "未注释"

缓存与限速
----------
结果写 data/taxonomy_cache.json，避免重复请求；NCBI 无 key 限速约 3 qps，
批量按 <=100 id/次 分组，调用之间 sleep 间隔。任何网络异常一律降级，不抛。
"""
from __future__ import annotations

import json
import os
import time
import urllib.parse
import xml.etree.ElementTree as ET

from . import net

_EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
_UA = "Mozilla/5.0 (CrossRx-taxonomy/1.0; python-urllib)"
_TIMEOUT = 25
_MAX_IDS_PER_CALL = 100
_GAP_S = 0.4          # 无 API key：<=3 req/s

# 宿主线索词（英文 -> 中文展示）；顺序无关，取首个命中
_HOST_WORDS = [
    ("raccoon dog", "貉"),
    ("pangolin", "穿山甲"),
    ("human", "人"),
    ("patient", "人"),
    ("bat", "蝙蝠"),
    ("mouse", "小鼠"),
    ("murine", "小鼠"),
    ("rat", "鼠"),
    ("civet", "果子狸"),
    ("camel", "骆驼"),
    ("swine", "猪"),
    ("pig", "猪"),
    ("bovine", "牛"),
    ("cattle", "牛"),
    ("chicken", "鸡"),
    ("avian", "禽"),
    ("duck", "鸭"),
    ("goose", "鹅"),
    ("parrot", "鹦鹉"),
    ("psittacine", "鹦鹉"),
    ("psittaciform", "鹦鹉"),
    ("dog", "犬"),
    ("canine", "犬"),
    ("feline", "猫"),
    ("cat ", "猫"),
    ("mink", "水貂"),
    ("ferret", "雪貂"),
    ("environment", "环境"),
]


# ---------------------------------------------------------------- 对外入口


def annotate_accessions(accessions, cache_path: str | None = None,
                        defs: dict | None = None) -> dict:
    """批量注释 accession -> {taxid, rank, sci_name, lineage, group_key, host, source}。

    accessions : 可迭代 accession（去重后使用）
    cache_path : 缓存文件路径（None 则不落盘）
    defs       : {accession: hit_def}，用于 taxonomy 失败时的宿主线索回退
    返回 dict；任何异常都降级，不抛出。
    """
    accs = [a for a in dict.fromkeys(accessions or []) if a]
    defs = defs or {}
    out: dict[str, dict] = {}
    cache = _load_cache(cache_path)

    # 1) 缓存命中
    todo = []
    for a in accs:
        c = cache.get(a)
        if isinstance(c, dict) and c.get("source") == "ncbi":
            out[a] = c
        else:
            todo.append(a)

    # 2) 联网补全
    if todo:
        fetched = _fetch_many(todo)
        for a, rec in fetched.items():
            if rec:
                out[a] = rec
                cache[a] = rec
        if cache_path:
            _save_cache(cache_path, cache)

    # 3) 未取到的，用文本启发式兜底
    for a in accs:
        if a not in out:
            out[a] = _fallback(a, defs.get(a, ""))

    # 4) 统一宿主展示名：缓存存原始学名，展示时才归一（映射表更新后可即时生效）
    norm: dict = {}
    for a in accs:
        rec = dict(out[a])
        rec["host"] = _host_zh(rec.get("host", ""))
        norm[a] = rec
    return norm


def group_key_of(rec: dict) -> str:
    """分组键：优先属（genus），其次科/种/其他，最后"未注释"。"""
    return (rec or {}).get("group_key") or "未注释"


# ---------------------------------------------------------------- 内部实现


def _fetch_many(accs: list[str]) -> dict:
    """nuccore -> taxid/host，再 taxonomy -> lineage；分批 + 限速 + 全异常吞掉。

    注意：esummary 返回的 result 以 **uid**（数字）为键，不以 accession 为键，
    因此必须靠节点内的 extra/caption 反查回 accession（见 _pick_node）。
    """
    result: dict[str, dict] = {}
    taxid_of: dict[str, int] = {}
    for i in range(0, len(accs), _MAX_IDS_PER_CALL):
        chunk = accs[i:i + _MAX_IDS_PER_CALL]
        try:
            res = _esummary("nuccore", chunk)
        except Exception:
            res = {}
            time.sleep(_GAP_S)
        for acc in chunk:
            node = _pick_node(res, acc)
            tx = node.get("taxid")
            try:
                tx = int(tx)
            except (TypeError, ValueError):
                tx = 0
            if tx > 0:
                taxid_of[acc] = tx
                result[acc] = {  # 占位，稍后补 lineage
                    "taxid": tx, "rank": "", "sci_name": node.get("organism", ""),
                    "lineage": [], "group_key": "",
                    "host": _extract_host(node),   # 存原始学名；展示时由 _host_zh 归一
                    "source": "ncbi",
                }
        if len(accs) > _MAX_IDS_PER_CALL:
            time.sleep(_GAP_S)

    # taxonomy 批量：efetch XML（esummary JSON 的 lineage 字段为 None，不可用）
    txids = sorted({t for t in taxid_of.values()})
    tax_info: dict[int, dict] = {}
    for i in range(0, len(txids), _MAX_IDS_PER_CALL):
        chunk = txids[i:i + _MAX_IDS_PER_CALL]
        try:
            tax_info.update(_efetch_taxonomy(chunk))
        except Exception:
            pass
        if len(txids) > _MAX_IDS_PER_CALL:
            time.sleep(_GAP_S)

    # 合并
    for acc, rec in result.items():
        info = tax_info.get(rec["taxid"])
        if info:
            rec.update({k: v for k, v in info.items() if v and k != "resolved_ranks"})
        # 宿主补齐：esummary host 字段优先；没有则从谱系/学名文本启发式
        if not rec.get("host"):
            rec["host"] = _host_hint(" ".join(rec.get("lineage") or []) + " " + (rec.get("sci_name") or ""))
        if not rec.get("group_key"):
            rec["group_key"] = rec.get("sci_name") or "未注释"
    return {a: (r if r.get("taxid") else None) for a, r in result.items()}


def _pick_node(res: dict, acc: str) -> dict:
    """在 esummary 结果中按 accession 找回节点（result 以 uid 为键）。"""
    target = acc.lower()
    for k, v in (res or {}).items():
        if k == "uids" or not isinstance(v, dict):
            continue
        extra = (v.get("extra") or "").lower()
        caption = (v.get("caption") or "").lower()
        if target in extra or caption == target or caption == target.split(".")[0]:
            return v
    return {}


def _extract_host(node: dict) -> str:
    """从 nuccore esummary 的 subtype/subname 平行数组里取 host 字段值。"""
    subtype = [s.strip() for s in (node.get("subtype") or "").split("|")]
    subname = [s.strip() for s in (node.get("subname") or "").split("|")]
    if "host" in subtype:
        i = subtype.index("host")
        if i < len(subname):
            return subname[i]
    return ""


def _pick_group_key(names: list[str], rank: str, sci: str) -> str:
    """从 lineage 里选一个稳定的分组层级：属 > 科 > 种 > 末级。"""
    # taxonomy esummary 的 lineage 只给名称串，无逐级 rank；用名称启发式：
    # 常见病毒科名以 -viridae 结尾，属名以 -virus 结尾。
    fam = [n for n in names if n.lower().endswith("viridae")]
    genus = [n for n in names if n.lower().endswith("virus") and n not in fam]
    if genus:
        return genus[-1]
    if fam:
        return fam[-1]
    return sci or (names[-1] if names else "未注释")


def _host_hint(text: str) -> str:
    low = " " + (text or "").lower() + " "
    for w, zh in _HOST_WORDS:
        if w in low:
            return zh
    return ""


# 宿主学名（esummary host 字段常见值）-> 中文展示；无映射则原样返回学名（保持可追溯）
_HOST_SCI = [
    ("homo sapiens", "人"), ("h. sapiens", "人"), ("sapiens", "人"), ("human", "人"),
    ("rhinolophus", "蝙蝠"), ("bat", "蝙蝠"),
    ("nyctereutes", "貉"), ("raccoon dog", "貉"),
    ("mus musculus", "小鼠"), ("mouse", "小鼠"), ("murine", "小鼠"),
    ("mesocricetus", "仓鼠"), ("cricetulus", "仓鼠"), ("hamster", "仓鼠"),
    ("rattus", "鼠"),
    ("sus scrofa", "猪"), ("swine", "猪"),
    ("gallus", "鸡"), ("chicken", "鸡"),
    ("mustela", "水貂"), ("neovison", "水貂"), ("mink", "水貂"),
    ("manis", "穿山甲"), ("pangolin", "穿山甲"),
    ("camelus", "骆驼"), ("camel", "骆驼"),
    ("felis", "猫"), ("feline", "猫"),
    ("canis", "犬"), ("canine", "犬"), ("dog", "犬"),
    ("macaca", "猴"), ("chlorocebus", "猴"),
    ("civet", "果子狸"), ("paguma", "果子狸"), ("paradoxurus", "果子狸"),
    ("chaerephon", "蝙蝠"), ("rhinilophus", "蝙蝠"), ("hipposideros", "蝙蝠"),
    ("myotis", "蝙蝠"), ("rousettus", "蝙蝠"), ("pteropus", "蝙蝠"),
    ("eidolon", "蝙蝠"), ("phyllostomus", "蝙蝠"), ("desmodus", "蝙蝠"),
    ("artibeus", "蝙蝠"), ("molossus", "蝙蝠"), ("miniopterus", "蝙蝠"),
    ("oryctolagus", "兔"), ("rabbit", "兔"), ("equus", "马"), ("horse", "马"),
    ("environment", "环境"), ("sewage", "污水"), ("wastewater", "污水"),
]


def _host_zh(sci: str) -> str:
    s = (sci or "").strip()
    if not s:
        return ""
    low = s.lower()
    for w, zh in _HOST_SCI:
        if w in low:
            return zh
    return s


def _fallback(acc: str, hit_def: str) -> dict:
    host = _host_hint(hit_def)
    return {
        "taxid": 0, "rank": "", "sci_name": "", "lineage": [],
        "group_key": "未注释", "host": host,
        "source": "hostword" if host else "fallback",
    }


def _esummary(db: str, ids: list[str]) -> dict:
    params = {
        "db": db, "id": ",".join(ids), "retmode": "json",
        "tool": "CrossRx", "email": "crossrx@local",
    }
    url = f"{_EUTILS}/esummary.fcgi?" + urllib.parse.urlencode(params)
    data = json.loads(net.fetch(url, timeout=_TIMEOUT, retries=3))
    return data.get("result") or {}


def _efetch_taxonomy(txids: list[int]) -> dict:
    """efetch taxonomy XML -> {taxid: {rank, sci_name, lineage, group_key}}。

    用 efetch 而非 esummary：NCBI taxonomy esummary(JSON) 的 `lineage` 字段返回 None，
    只有 efetch XML 的 <Lineage>/<LineageEx> 才带完整谱系与逐级 rank。
    """
    params = {
        "db": "taxonomy", "id": ",".join(str(t) for t in txids), "retmode": "xml",
        "tool": "CrossRx", "email": "crossrx@local",
    }
    url = f"{_EUTILS}/efetch.fcgi?" + urllib.parse.urlencode(params)
    raw = net.fetch(url, timeout=_TIMEOUT, retries=3)
    root = ET.fromstring(raw)
    out: dict[int, dict] = {}
    # 只取顶层 <Taxon>（<TaxaSet> 的直接子）。不可用 root.iter()：LineageEx 内嵌套的
    # 祖先 <Taxon> 会被一并匹配并通过 out[tid] 覆盖同名条目（后写胜出），
    # 使某些 taxid 的 group_key 退化成种名、丢失属级分组。
    for taxon in root.findall("Taxon"):
        tid = _int(_txt(taxon, "TaxId"))
        if not tid:
            continue
        sci = _txt(taxon, "ScientificName")
        rank = _txt(taxon, "Rank").lower()
        names = [x.strip() for x in _txt(taxon, "Lineage").split(";") if x.strip()]
        by_rank: dict[str, str] = {}
        for t in taxon.findall("LineageEx/Taxon"):
            r = _txt(t, "Rank").lower()
            n = _txt(t, "ScientificName")
            if r and n:
                by_rank[r] = n
        gk = (by_rank.get("genus") or by_rank.get("subgenus")
              or by_rank.get("family") or by_rank.get("species")
              or _pick_group_key(names, rank, sci))
        out[tid] = {
            "rank": rank, "sci_name": sci, "lineage": names,
            "group_key": gk, "resolved_ranks": by_rank,
        }
    return out


def _txt(node: ET.Element, path: str) -> str:
    el = node.find(path)
    return (el.text or "").strip() if el is not None else ""


def _int(s) -> int | None:
    try:
        return int(str(s).strip())
    except (TypeError, ValueError):
        return None


def _load_cache(path: str | None) -> dict:
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_cache(path: str, cache: dict) -> None:
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception:
        pass
