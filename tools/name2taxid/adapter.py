# -*- coding: utf-8 -*-
"""名称 → TaxID（中英文名反查 NCBI 分类单元）

输入一个或多个名称（中文名 / 英文学名 / 英文俗名），返回对应 NCBI TaxID 与候选列表。

为什么中文要单独建索引
----------------------
NCBI 的 taxonomy 库**只有英文学名与英文俗名，没有中文**
（实测 `esearch db=taxonomy term=大肠杆菌` 返回 0 条）。
而能访问到的公共接口里也没有「中文名 → 条目」的检索：
QLever 按 P225 建的索引只能「学名 → 标签」这个方向（反向查询 502），
GBIF 的 `q=` 会拿中文去做学名模糊匹配（`大肠杆菌` 会返回真菌），
Catalogue of Life 同样不相干。

所以中文名靠**自建索引**（`data/zh_alias.json`）：
  * A：`_harvest_zh_names.py` 从 Wikidata（经 QLever）批量收割 + 内置 ZH_DICT
  * B：`data/manual_zh.tsv` 人工清单（本单位常用叫法、口语别名），优先级最高
索引命中后再拿学名去 NCBI 换 TaxID —— 这样 TaxID 永远是 NCBI 的权威值，不是猜的。

英文名直接走 NCBI esearch（它的 taxonomy 库确实索引了俗名，human / mouse / fruit fly 都行）。
"""
from __future__ import annotations

import json
import os
import re
import ssl
import sys
import time
import urllib.parse
import urllib.request

from engine.tools import ToolBase, ToolError

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
UA = "Inno-Oligo/2.0 (name2taxid)"
HERE = os.path.dirname(os.path.abspath(__file__))
INDEX = os.path.join(HERE, "data", "zh_alias.json")
DATA_DIR = os.path.join(HERE, "data")

# 新版检索索引（NCBI 全量英文名 + Wikidata 中文名）。放在同目录下按普通模块导入：
# 工具目录不一定是 Python 包，用相对导入会在某些加载路径下失败。
if HERE not in sys.path:
    sys.path.insert(0, HERE)
try:
    from taxon_index import TaxonIndex, has_cjk as _idx_has_cjk  # noqa: E402
except Exception:  # noqa: BLE001 - 索引模块缺失时退回旧逻辑，工具不至于起不来
    TaxonIndex = None
    _idx_has_cjk = None

_taxon_index = None
_local_stats: dict = {}   # 上一次本地查询的统计（命中总数）

CACHE_TTL = 6 * 3600      # 名称 → 结果缓存
MAX_NAMES = 20            # 一次最多查多少个名称
MAX_PER_NAME = 12         # 每个名称最多给几个候选（中文短词会命中几十上百个，给太少会漏）

RANK_ZH = {
    "superkingdom": "超界", "kingdom": "界", "phylum": "门", "class": "纲",
    "order": "目", "family": "科", "genus": "属", "species": "种",
    "subspecies": "亚种", "strain": "株", "no rank": "未定级",
    "serotype": "血清型", "genotype": "基因型", "isolate": "分离株",
}
# 排序时更「具体」的等级优先（用户搜名字多半想要物种）
RANK_PRIORITY = {"species": 0, "subspecies": 1, "strain": 2, "isolate": 3,
                 "serotype": 4, "genotype": 5, "genus": 6, "family": 7}

_index: dict = {"mtime": 0, "aliases": {}, "sources": {}, "sci2zh": {}}
_cache: dict = {}


def _ctx():
    c = ssl.create_default_context()
    c.check_hostname = False
    c.verify_mode = ssl.CERT_NONE
    return c


def _has_cjk(s: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", s or ""))


def _load_index() -> dict:
    """中文索引按文件 mtime 热加载（重新收割后不用重启服务）。"""
    try:
        mt = os.path.getmtime(INDEX)
    except OSError:
        return _index
    if mt == _index["mtime"] and _index["aliases"]:
        return _index
    try:
        d = json.load(open(INDEX, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return _index
    aliases = d.get("aliases") or {}
    sources = d.get("sources") or {}
    # 一个学名常对应好几个中文名（Canis lupus familiaris 同时挂着「狗」「家犬」「狗狗」
    # 「博美犬」…）。反查时不能简单取第一个，否则会显示成「博美犬」这种品种名，
    # 甚至显示成拉丁名本身。按「来源可信度 + 名称长度」挑一个：
    #   manual（人工维护）> dict（内置词典）> cache > wikidata；同级取最短的。
    src_rank = {"manual": 0, "dict": 1, "cache": 2, "wikidata": 3}
    sci2zh: dict = {}
    best: dict = {}
    for zh, scis in aliases.items():
        if not zh or not _has_cjk(zh):
            continue          # Wikidata 有些条目的 zh 标签就是拉丁名，跳过
        key = (src_rank.get(sources.get(zh, ""), 9), len(zh))
        for s in scis:
            cur = best.get(s)
            if cur is None or key < cur:
                best[s] = key
                sci2zh[s] = zh
    # 人工清单里同一学名的第一行作为正式名（狗 / 家犬 / 狗狗 → 用「狗」）
    for s, zh in (d.get("preferred") or {}).items():
        if zh and _has_cjk(zh):
            sci2zh[s] = zh
    _index.update({"mtime": mt, "aliases": aliases,
                   "sources": d.get("sources") or {}, "sci2zh": sci2zh})
    return _index


def _idx():
    """新版名称索引（懒加载：首次查询才读进内存，约 70 万条名称 / 1–2 秒）。

    索引文件缺失（还没跑构建脚本）时返回 None，调用方自动退回旧的
    zh_alias.json + NCBI 在线检索路径 —— 保证工具永远可用。
    """
    global _taxon_index
    if _taxon_index is None:
        if TaxonIndex is None:
            _taxon_index = False
        else:
            try:
                ix = TaxonIndex(DATA_DIR)
                ix.ensure()
                _taxon_index = ix if ix.ready else False
            except Exception:  # noqa: BLE001 - 索引坏了也不能让工具挂掉
                _taxon_index = False
    return _taxon_index or None


_ABBR_CACHE: dict = {}


def _local_abbrev(name: str) -> list:
    """本地全量索引做「属名缩写补全」：B. henselae → Bartonella henselae。

    走本地而不是 NCBI：分类库不认缩写，本地表却是全量学名，按
    「首字母 + 种加词」扫一遍就能命中，还省一次网络请求。
    结果按 (首字母, 种加词) 缓存 —— 同一个缩写反复查不重复扫表。
    """
    ix = _idx()
    if not ix:
        return []
    m = _ABBR_RE.match((name or "").strip())
    if not m:
        return []
    ini, ep = m.group(1).upper(), m.group(2).lower()
    key = (ini, ep)
    if key in _ABBR_CACHE:
        _local_stats.clear()
        _local_stats["total"] = len(_ABBR_CACHE[key])
        return _ABBR_CACHE[key]
    try:
        cands = ix.lookup_abbrev(ini, ep, MAX_PER_NAME)
    except Exception:  # noqa: BLE001
        return []
    out = []
    for c in cands:
        rank = (c.get("rank") or "").lower()
        out.append({
            "taxid": c["taxid"], "sci": c.get("sci") or "",
            "common": c.get("common") or "", "rank": c.get("rank") or "",
            "rank_zh": RANK_ZH.get(rank, c.get("rank") or ""),
            "match": c.get("match") or "缩写补全", "exact": bool(c.get("exact")),
            "zh": c.get("zh") or "", "via": "",
        })
    _ABBR_CACHE[key] = out
    _local_stats.clear()
    _local_stats["total"] = len(out)
    return out


def _local_rows(name: str) -> list:
    """本地索引命中。返回的字段与 _hit() 对齐，后面直接进 _rank_sort。"""
    ix = _idx()
    if not ix:
        return []
    _local_stats.clear()
    try:
        cands = ix.lookup(name, limit=MAX_PER_NAME, stats=_local_stats)
    except Exception:  # noqa: BLE001
        return []
    out = []
    for c in cands:
        rank = (c.get("rank") or "").lower()
        zh = c.get("zh") or ""
        # 用户输入的中文词本身命中这条时，显示他用的词（搜「狗」别显示「家犬」）
        if c.get("exact") and _has_cjk(name):
            zh = name
        out.append({
            "taxid": c["taxid"], "sci": c.get("sci") or "",
            "common": c.get("common") or "", "rank": c.get("rank") or "",
            "rank_zh": RANK_ZH.get(rank, c.get("rank") or ""),
            "match": c.get("match") or "名称", "exact": bool(c.get("exact")),
            "zh": zh,
            # 命中的具体写法（可能是别名）：搜「人」出现棕熊是因为它有个别名「人熊」，
            # 不告诉用户就会显得莫名其妙
            "via": (c.get("via") or ""),
        })
    return out


def _get_json(url: str, timeout: int = 15):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout, context=_ctx()) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _esearch(term: str, retmax: int = 10) -> list:
    u = (EUTILS + "/esearch.fcgi?db=taxonomy&retmode=json&retmax=%d&term=%s"
         % (retmax, urllib.parse.quote(term)))
    d = _get_json(u).get("esearchresult") or {}
    return list(d.get("idlist") or [])


def _esummary(ids: list) -> dict:
    if not ids:
        return {}
    u = EUTILS + "/esummary.fcgi?db=taxonomy&retmode=json&id=" + ",".join(ids)
    res = (_get_json(u).get("result") or {})
    return {i: (res.get(i) or {}) for i in ids}


def _hit(uid: str, info: dict, how: str, exact: bool, extra: dict | None = None) -> dict:
    rank = (info.get("rank") or "").lower()
    idx = _load_index()
    sci2zh = idx["sci2zh"]
    cur = info.get("scientificname") or ""
    # 中文名要回退到「查询用的原学名」：ICTV 这几年大规模改名（Rabies lyssavirus →
    # Lyssavirus rabies、Hepatitis C virus → Orthohepacivirus hominis），索引里存的是
    # 旧名，若只按 NCBI 返回的新名去查，中文名会变成空白。
    zh = sci2zh.get(cur) or ""
    via = (extra or {}).get("via") or ""
    if not zh and via:
        zh = sci2zh.get(via) or ""
    # 用户搜的词本身就是这个学名的别名时，就显示用户用的那个词：
    # 搜「金黄葡萄球菌」不该显示成「金葡菌」，搜「狗」也不该显示成「犬」。
    prefer = (extra or {}).get("prefer") or ""
    if prefer and _has_cjk(prefer):
        cands = idx["aliases"].get(prefer) or []
        if cur in cands or via in cands:
            zh = prefer
    row = {
        "taxid": uid,
        "sci": cur,
        "common": info.get("commonname") or "",
        "rank": info.get("rank") or "",
        "rank_zh": RANK_ZH.get(rank, info.get("rank") or ""),
        "match": how,          # 学名 / 俗名 / 中文名 / 模糊
        "exact": bool(exact),
        "zh": zh,
    }
    if extra:
        # prefer 只用于决定中文名显示，不必进返回值
        row.update({k: v for k, v in extra.items() if k != "prefer"})
    return row


def _sim(a: str, b: str) -> float:
    """名称相似度 = 1 - 编辑距离/较长长度。

    用编辑距离而不是最长公共子串：口语名常常是**少一个字**（金黄[色]葡萄球菌），
    这种差异在公共子串上只能拿到 4/7，在编辑距离上只有 1 次插入，更符合人的直觉。
    """
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    la, lb = len(a), len(b)
    prev = list(range(lb + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * lb
        for j, cb in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
        prev = cur
    return 1.0 - prev[lb] / float(max(la, lb))


def _rank_sort(rows: list) -> list:
    """去重（同一 TaxID 只留最优）+ 排序：精确 > 具体等级 > 名称短。"""
    best: dict = {}
    for r in rows:
        k = r["taxid"]
        cur = best.get(k)
        if cur is None:
            best[k] = r
            continue
        # 同一个 TaxID 出现两次（例如「金黄色葡萄球菌」同时映射到种与亚种名），保留更精确的那条
        if r["exact"] and not cur["exact"]:
            best[k] = r
    out = list(best.values())
    out.sort(key=lambda r: (0 if r["exact"] else 1,
                            RANK_PRIORITY.get((r["rank"] or "").lower(), 9),
                            len(r["sci"])))
    return out


def _resolve_sci(sci: str, how: str) -> list:
    """学名 → NCBI TaxID（先精确匹配，再退到 All Names）。"""
    out = []
    try:
        ids = _esearch('"%s"[Scientific Name]' % sci, 3) or _esearch(sci, 3)
    except Exception:  # noqa: BLE001
        return out
    sm = _esummary(ids[:3])
    target = sci.strip().lower()
    for i in ids[:3]:
        info = sm.get(i) or {}
        name = (info.get("scientificname") or "").strip()
        if not name:
            continue
        exact = name.lower() == target
        out.append(_hit(i, info, how, exact, {"via": sci}))
    return out


def _cn_candidates(name: str) -> tuple:
    """中文名 → (候选学名列表, 匹配方式, 提示)。

    只算「中文名 → 学名」这一步，**不查 NCBI** —— 学名到 TaxID 的解析放到后面统一批量做，
    否则一个中文名要打两轮 NCBI 请求，20 个名字就要 50 秒。
    """
    idx = _load_index()
    aliases = idx["aliases"]
    key = name.strip()

    scis = aliases.get(key)
    if scis:
        return list(scis[:4]), "中文名精确", ""

    # 短词（1~2 字）单独走一套：
    #   「猫」→ 家猫 / 猫咪，「猪」→ 家猪 / 野猪，「鼠」→ 小鼠 / 大鼠
    # 这类词用编辑距离毫无意义（「猫」和「家猫」只差一个字，相似度 0.5，过不了阈值），
    # 而它们恰恰是日常最常输入的。改用「包含 + 长度差 ≤ 2」的补全策略。
    short = len(key) <= 2
    cand = []
    if short:
        for k in aliases:
            if key not in k or len(k) > len(key) + 2:
                continue
            # 越短越接近本体（「家猫」优于「猫白血病病毒」这种长词，后者已被长度差挡掉）
            cand.append((0.9 - 0.05 * (len(k) - len(key)), len(k), k))
    else:
        for k in aliases:
            if len(k) < 3:
                continue
            s = _sim(key, k)
            if key in k or k in key:
                s = min(1.0, s + 0.08)
            if s >= 0.7:
                cand.append((s, len(k), k))
    cand.sort(key=lambda x: (-x[0], x[1]))

    # 学名按「被多少个候选别名指向」排序：别称越多说明越常用。
    # 「猫」的候选里 家猫 / 猫咪 / 猫猫 都指向 Felis catus，野猫指向 Felis silvestris，
    # 前者自然排在前面。
    votes: dict = {}
    rank_in: dict = {}
    for score, _, k in cand[:8]:
        for sci in aliases[k][:2]:
            if sci not in votes:
                votes[sci] = 0.0
                rank_in[sci] = len(rank_in)
            votes[sci] += score
    out = sorted(votes, key=lambda s: (-round(votes[s], 3), rank_in[s]))[:5]
    if out:
        return out, "中文名近似", ""
    return [], "未命中", ("中文名录里没有这个词。可以改用学名（如 Escherichia coli），"
                          "或把常用叫法加进 tools/name2taxid/data/manual_zh.tsv 后重新收割。")


# 属名缩写：B. henselae / B.henselae / E. coli / S. aureus / B. henselae str. Houston-1
_ABBR_RE = re.compile(r"^([A-Z])\.\s*([A-Za-z][A-Za-z\-]{2,})(?:\s+.*)?$")


def _en_candidates(name: str) -> tuple:
    """英文名 → (候选 TaxID 列表, 匹配方式, 提示)。这里直接问 NCBI。"""
    term = name.strip()
    try:
        ids = _esearch(term, 10)
    except Exception as e:  # noqa: BLE001
        raise ToolError("NCBI 检索失败：%s" % str(e)[:80])
    if not ids:
        return [], "未命中", ("NCBI 分类库里没有这个名称。它可能是**疾病名**而不是物种名"
                              "（例如 tuberculosis → Mycobacterium tuberculosis），请改用学名或俗名；"
                              "属名缩写（B. henselae）会先在本地索引里补全，补不到时请写全属名。")
    return ids[:10], "NCBI 检索", ""


def _or_esearch(scis: list) -> list:
    """一批学名用 OR 塞进一次 esearch，返回所有候选 TaxID。"""
    ids: list = []
    todo = [s for s in dict.fromkeys(scis) if s]
    for i in range(0, len(todo), 6):
        chunk = todo[i:i + 6]
        # 用 [All Names] 而不是 [Scientific Name]：改名后的物种（如 Hepatitis C virus
        # → Orthohepacivirus hominis）只在 All Names 里命中，用学名字段会一条都查不到
        term = " OR ".join('"%s"[All Names]' % s.replace('"', "") for s in chunk)
        try:
            ids.extend(_esearch(term, 6 * len(chunk)))
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.12)
    return list(dict.fromkeys(ids))


def _names_of(sm: dict) -> dict:
    """esummary 结果 → {学名小写: [TaxID]}"""
    out: dict = {}
    for uid, info in (sm or {}).items():
        name = (info.get("scientificname") or "").strip().lower()
        if name:
            out.setdefault(name, []).append(uid)
    return out


def search(payload) -> dict:
    if isinstance(payload, str):
        raw = payload
    elif isinstance(payload, (list, tuple)):
        raw = "\n".join(str(x) for x in payload)
    else:
        raise ToolError("names 参数应为名称列表")

    names, seen = [], set()
    for tok in re.split(r"[\n,;，；]+", raw or ""):
        tok = tok.strip()
        if not tok or tok in seen:
            continue
        seen.add(tok)
        names.append(tok)
    if not names:
        raise ToolError("请填入至少一个名称")
    if len(names) > MAX_NAMES:
        raise ToolError("一次最多查 %d 个名称（当前 %d 个）" % (MAX_NAMES, len(names)))

    now = time.time()
    out: list = [None] * len(names)
    errs: list = []
    extra_local: dict = {}   # 索引里有、但要走 NCBI 兜底的候选（短英文缩写场景）
    todo: list = []          # (索引, 名称, 中文候选 或 英文 ids, how, suggest)

    for i, n in enumerate(names):
        hit = _cache.get(n)
        if hit and now - hit[0] < CACHE_TTL:
            out[i] = hit[1]
            continue
        # 只写了属名首字母（B. / B）时没有种加词可用，直接给指引，别拿近似项凑数
        if re.fullmatch(r"[A-Za-z]\.?", n.strip()):
            res = {"input": n, "how": "未命中", "rows": [], "total": 0,
                   "suggest": "属名缩写要带上种加词，例如 B. henselae（汉氏巴尔通体）。"}
            out[i] = res
            _cache[n] = (now, res)
            continue
        # 先查本地大索引：命中就不必联网，也天然支持「人 → 尼安德特人」这种模糊搜索
        # 「B. henselae」这类属名缩写：本地全量学名表按「首字母 + 种加词」补全。
        # 严格命中优先于「本地近似」—— 否则 P. falciparum 会被近似项抢走，
        # 标签显示成"本地近似"，用户看不出是缩写补出来的。
        ab = _local_abbrev(n)
        local = ab if (ab and ab[0].get("exact")) else _local_rows(n)
        if not local:
            local = ab
        # 短英文（HIV / HCV / HBV 这类缩写）本地容易误命中前缀（hiv → Hivaagrion 昆虫），
        # 这种就让 NCBI 在线兜底，再把本地候选接在后面。
        # 「包含命中」不够格单独作为结果：tuberculosis 会命中 Yersinia pseudotuberculosis
        # 这类学名的片段，却漏掉用户真正想要的结核分枝杆菌。这种情况走 NCBI + 合并。
        # 太短的英文（HIV / HCV / PCR 这类缩写）连前缀都不可靠：
        # hiv 会前缀命中 Hivaagrion（一种昆虫）。交给 NCBI 判定，本地只做补充。
        trust_local = bool(local) and (
            _has_cjk(n) or local[0]["exact"]
            or (len(n) >= 5 and local[0]["match"] in ("英文前缀", "学名", "英文近似")))
        if trust_local:
            # 这里**不要**再走 _rank_sort：索引已经按相关度（精确 > 正式名命中 >
            # 常用度 > 短名）排好序，再用「等级 + 学名长度」重排会把尼安德特人
            # 这类亚种排到美人蕉后面。
            res = {"input": n, "how": local[0]["match"],
                   "rows": local[:MAX_PER_NAME], "suggest": "",
                   "total": _local_stats.get("total", len(local))}
            out[i] = res
            _cache[n] = (now, res)
            continue
        if local:
            extra_local[i] = local
        try:
            if _has_cjk(n):
                scis, how, sug = _cn_candidates(n)
                todo.append({"i": i, "name": n, "scis": scis, "ids": [], "how": how, "sug": sug})
            else:
                ids, how, sug = _en_candidates(n)
                todo.append({"i": i, "name": n, "scis": [], "ids": ids, "how": how, "sug": sug})
        except ToolError as e:
            errs.append({"input": n, "error": str(e)})
        except Exception as e:  # noqa: BLE001
            errs.append({"input": n, "error": "%s: %s" % (type(e).__name__, str(e)[:80])})

    # 中文候选 → TaxID：整批一次 OR 检索 + 一次 esummary，再按学名回填
    all_scis = []
    for t in todo:
        all_scis.extend(t["scis"])

    sm: dict = {}
    sci_ids: dict = {}
    if all_scis:
        ids0 = _or_esearch(all_scis)
        sm.update(_esummary(ids0[:80]))
        by_name = _names_of(sm)
        for s in all_scis:
            sci_ids[s] = by_name.get(s.strip().lower(), [])
        # OR 查询可能漏掉个别学名（例如带亚种后缀的），补一次精确检索
        for s in all_scis:
            if sci_ids.get(s):
                continue
            try:
                one = _esearch('"%s"[All Names]' % s.replace('"', ""), 2)
            except Exception:  # noqa: BLE001
                one = []
            if one:
                sm.update(_esummary(one))
                sci_ids[s] = one
            time.sleep(0.1)

    # 英文名：把各自的候选 TaxID 详情补齐
    all_ids = []
    for t in todo:
        all_ids.extend(t["ids"])
    need = [x for x in dict.fromkeys(all_ids) if x and x not in sm]
    if need:
        sm.update(_esummary(need[:60]))

    idx = _load_index()
    for t in todo:
        rows = []
        if t["scis"]:
            target = {s.strip().lower() for s in t["scis"]}
            for s in t["scis"]:
                for uid in sci_ids.get(s, []):
                    info = sm.get(uid) or {}
                    name = (info.get("scientificname") or "").strip()
                    if not name:
                        continue
                    rows.append(_hit(uid, info, "中文名" if t["how"].endswith("精确") else "中文名（近似）",
                                     name.lower() in target, {"via": s, "prefer": t["name"]}))
        else:
            low = t["name"].strip().lower()
            for uid in t["ids"]:
                info = sm.get(uid) or {}
                sci = (info.get("scientificname") or "").strip()
                common = (info.get("commonname") or "").strip()
                if not sci:
                    continue
                if sci.lower() == low:
                    rows.append(_hit(uid, info, "学名", True))
                elif common.lower() == low:
                    rows.append(_hit(uid, info, "俗名", True))
                elif low in common.lower():
                    rows.append(_hit(uid, info, "俗名（近似）", False))
                elif sci.lower().startswith(low) or low in sci.lower():
                    rows.append(_hit(uid, info, "学名（近似）", False))
                else:
                    rows.append(_hit(uid, info, "NCBI 模糊匹配", False))
        rows = _rank_sort(rows)
        # 接上本地候选（NCBI 结果优先，本地补充别名/旁支）
        seen = {r["taxid"] for r in rows}
        for r in extra_local.get(t["i"], []):
            if r["taxid"] not in seen:
                rows.append(r)
                seen.add(r["taxid"])
        how, sug = t["how"], t["sug"]
        if rows and t["how"] == "未命中":
            # NCBI 没查到时本地补上了候选：标题不能说「未命中」，但也要讲清
            # 这些只是「名称里含这个词」的近似项（例如 tuberculosis → 含该词的学名）
            how = "本地近似"
            sug = t["sug"] or "下面只是名称里含该词的分类单元，未必是你要的物种。"
        res = {"input": t["name"], "how": how,
               "rows": rows[:MAX_PER_NAME], "suggest": sug, "total": len(rows)}
        if not res["rows"] and how != "未命中":
            res["how"] = "未命中"
            res["suggest"] = sug or "没有在 NCBI 找到对应分类单元。"
        out[t["i"]] = res
        _cache[t["name"]] = (time.time(), res)

    results = [x for x in out if x]
    ix = _idx()
    stats = {"aliases": len(idx["aliases"]), "sci": len(idx["sci2zh"]),
             "updated": time.strftime("%Y-%m-%d", time.localtime(idx["mtime"]))
             if idx["mtime"] else "未生成"}
    if ix:
        stats.update(ix.counts)
    return {"ok": True, "asked": len(names), "results": results, "errors": errs,
            "index": stats}


class Name2TaxidTool(ToolBase):
    """即时查询型工具：只提供 query()，不产生后台任务。"""

    def execute(self, ctx) -> None:
        ctx.write_state(finished=True, total=0, done=0, error=0,
                        message="该工具为即时查询，不产生后台任务。")

    def query(self, action: str, params: dict) -> dict:
        if action == "search":
            return search(params.get("names") or "")
        raise ToolError(f"未知查询动作：{action}")


TOOL = Name2TaxidTool()
