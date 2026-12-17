# -*- coding: utf-8 -*-
"""名称检索索引：NCBI 全量英文名 + Wikidata 中文名，支持精确 / 前缀 / 包含 / 近似。

为什么不用原来的 zh_alias.json
------------------------------
旧索引只有 1200 多条中文写法（人工清单 + 少量 Wikidata），「人」搜不到尼安德特人、
「葡萄球菌」搜不到绝大多数种。现在换成两张表：

    taxon_meta.tsv   taxid → 学名 / 等级 / 英文俗名 / 中文主名
    taxon_names.tsv  名称 → taxid（英文的学名·俗名·异名 + 全部中文写法）

由 `_build_taxon_names.py` 从 NCBI taxdump + Wikidata 构建，覆盖十万级 taxid。

内存与速度
----------
全量 names.dmp 有 400 多万行，装不进内存也没必要（绝大多数是菌株编号和作者引证）。
构建脚本已经按「有中文名 / 有分类意义的等级 / 有英文俗名」裁过一轮，
实测约 30 万 taxid、60–80 万条名称，进程内常驻 150 MB 左右。

查询策略：精确走 dict，前缀走有序表 + bisect，包含/近似走线性扫描
（几十万条 × `in` 判断，单次几十毫秒，够用；不值得为它上倒排索引）。
"""
from __future__ import annotations

import bisect
import gzip
import os
import re

try:                     # 简繁归一：Wikidata 有些条目只有繁体标签
    import zhconv
except ImportError:
    zhconv = None


def simp(text: str) -> str:
    if not zhconv or not text:
        return text
    try:
        return zhconv.convert(text, "zh-cn")
    except Exception:  # noqa: BLE001
        return text

META_FILE = "taxon_meta.tsv"
NAMES_FILE = "taxon_names.tsv"

CJK_RE = re.compile(r"[\u4e00-\u9fff]")

# 越「具体」的等级越优先展示（用户搜名字多半想要种）
RANK_PRIORITY = {
    "species": 0, "subspecies": 1, "varietas": 2, "forma": 3, "serotype": 4,
    "biotype": 5, "genotype": 6, "clade": 7, "genus": 8, "subgenus": 9,
    "section": 10, "family": 12, "order": 14, "class": 16, "phylum": 18,
    "kingdom": 20, "superkingdom": 22, "no rank": 12,
}


def has_cjk(s: str) -> bool:
    return bool(CJK_RE.search(s or ""))


def _sim(a: str, b: str) -> float:
    """编辑距离相似度（与旧实现同口径，口语名少一个字时最敏感）。"""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    la, lb = len(a), len(b)
    if abs(la - lb) > 3:
        return 0.0
    prev = list(range(lb + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * lb
        for j, cb in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
        prev = cur
    return 1.0 - prev[lb] / float(max(la, lb))


class TaxonIndex:
    def __init__(self, data_dir: str) -> None:
        self.data_dir = data_dir
        self.meta_path = os.path.join(data_dir, META_FILE)
        self.names_path = os.path.join(data_dir, NAMES_FILE)
        self.meta: dict[str, tuple] = {}
        self.zh_exact: dict[str, list] = {}
        self.en_exact: dict[str, list] = {}
        self.zh_list: list = []          # [(name, taxid)]
        self.en_list: list = []          # [(name_lower, name_orig, taxid, kind)]
        self.en_sorted: list = []        # 去重后的 name_lower，用于前缀二分
        self.counts = {}
        self.ready = False

    # ------------------------------------------------------------ 加载
    def _path(self, name: str) -> str:
        """.tsv.gz 优先（部署包里就是压缩版），开发时也支持未压缩。"""
        gz = os.path.join(self.data_dir, name + ".gz")
        if os.path.exists(gz):
            return gz
        return os.path.join(self.data_dir, name)

    @staticmethod
    def _open(path: str):
        if path.endswith(".gz"):
            import io
            return io.TextIOWrapper(gzip.open(path, "rb"), encoding="utf-8",
                                    errors="replace", newline="")
        return open(path, encoding="utf-8", errors="replace")

    def ensure(self) -> bool:
        if self.ready:
            return True
        if not (os.path.exists(self._path(META_FILE)) and os.path.exists(self._path(NAMES_FILE))):
            return False
        self._load()
        return True

    def _load(self) -> None:
        meta: dict[str, tuple] = {}
        with self._open(self._path(META_FILE)) as f:
            for line in f:
                if line.startswith("#") or not line.strip():
                    continue
                p = line.rstrip("\n").split("\t")
                if len(p) < 5 or not p[0].isdigit():
                    continue
                meta[p[0]] = (p[1], p[2], p[3], p[4])   # sci, rank, common, zh

        zh_exact: dict[str, list] = {}
        en_exact: dict[str, list] = {}
        zh_list: list = []
        en_list: list = []
        with self._open(self._path(NAMES_FILE)) as f:
            for line in f:
                p = line.rstrip("\n").split("\t")
                if len(p) < 4:
                    continue
                name, tid, kind, lang = p[0], p[1], p[2], p[3]
                if not tid.isdigit() or not name:
                    continue
                if lang == "zh":
                    arr = zh_exact.get(name)
                    if arr is None:
                        zh_exact[name] = [tid]
                        zh_list.append((name, tid))
                    else:
                        arr.append(tid)
                else:
                    low = name.lower()
                    arr = en_exact.get(low)
                    if arr is None:
                        en_exact[low] = [tid]
                        en_list.append((low, name, tid, kind))
                    else:
                        arr.append(tid)
        self.en_sorted = sorted(en_exact.keys())

        # 人工名录（口语叫法 / 单位内部习惯叫法）优先级最高：
        # 它能补上 Wikidata 没有的东西——「人」「猫」「狗」这些日常词在 Wikidata 上
        # 是独立条目而不是某个学名的标签，靠自动收割永远补不齐。
        manual = os.path.join(os.path.dirname(self.meta_path), "manual_zh.tsv")
        manual_n = 0
        manual_ids: set[str] = set()
        try:
            with open(manual, encoding="utf-8-sig", errors="replace") as f:
                for line in f:
                    if line.startswith("#") or "\t" not in line:
                        continue
                    p = line.rstrip("\n").split("\t")
                    if len(p) < 2:
                        continue
                    zh, sci = p[0].strip(), p[1].strip()
                    if not zh or not sci:
                        continue
                    tids = en_exact.get(sci.lower())
                    if not tids:
                        continue
                    # 人工名录是「我们单位就这么叫」的权威口径，必须排在同名冷门条目之前：
                    # 「老鼠」在 Wikidata 里还挂着好几种䲗科鱼类，不顶到前面永远查不到小鼠。
                    manual_ids.add(tids[0])
                    if zh in zh_exact:
                        if tids[0] not in zh_exact[zh]:
                            zh_exact[zh].insert(0, tids[0])
                    else:
                        zh_exact[zh] = [tids[0]]
                        zh_list.append((zh, tids[0]))
                        manual_n += 1
        except OSError:
            pass

        self.meta = meta
        self.zh_exact = zh_exact
        self.en_exact = en_exact
        self.zh_list = zh_list
        self.en_list = en_list
        # 每个 taxid 有多少条中文写法：写法越多说明越「常用」（尼安德特人有 6 条别名，
        # 冷门植物往往只有 1 条），用来在同名长度时打破平局
        alias_n: dict[str, int] = {}
        for _, tid in zh_list:
            alias_n[tid] = alias_n.get(tid, 0) + 1
        self.zh_alias_n = alias_n
        self.manual_ids = manual_ids
        self.counts = {"taxids": len(meta), "zh": len(zh_list), "en": len(en_list),
                       "manual": manual_n}
        self.ready = True

    # ------------------------------------------------------------ 查询
    def lookup_abbrev(self, initial: str, epithet: str, limit: int = 8) -> list[dict]:
        """属名缩写补全：B. henselae → Bartonella henselae。

        索引里存的是完整学名，缩写不会命中；NCBI 的分类库同样不认缩写
        （实测 esearch "B. henselae" 返回 0 条）。所以这里按「属名首字母 + 种加词」
        扫一遍 meta（约 70 万条，0.1–0.2 秒，只在输入像缩写且原查询无果时触发）。
        没有严格匹配时退回「学名里含这个种加词」的候选，让用户自己认是哪一个。
        """
        ini, ep = (initial or "").strip().upper(), (epithet or "").strip().lower()
        if len(ini) != 1 or len(ep) < 3:
            return []
        strict, loose = [], []
        for tid, info in self.meta.items():
            try:
                sci, rank, common, zh = info
            except (TypeError, ValueError):
                continue
            parts = sci.split()
            if len(parts) < 2 or parts[0][:1].upper() != ini:
                continue
            if parts[1].lower() == ep:
                strict.append((sci, tid, rank, common, zh))
            elif ep in sci.lower() and len(loose) < limit * 3:
                loose.append((sci, tid, rank, common, zh))
        strict.sort(key=lambda x: (len(x[0]), x[0]))
        rows = []
        for sci, tid, rank, common, zh in (strict or loose)[:limit]:
            rows.append({
                "taxid": tid, "sci": sci, "common": common or "",
                "rank": rank or "", "zh": zh or "", "via": "",
                "match": "缩写补全" if strict else "学名含该种加词",
                "exact": bool(strict) and len(sci.split()) == 2,
            })
        return rows

    def lookup(self, q: str, limit: int = 8, stats: dict | None = None) -> list[dict]:
        """返回候选（按相关度排序），每项含 taxid/sci/rank/common/zh/match/exact。

        `stats` 非空时回填 `total`（去重后的命中总数），供界面显示
        「显示前 12 个 / 共 212 个匹配」—— 否则用户会以为「就这些」。
        """
        q = (q or "").strip()
        if not q or len(q) > 64:
            return []
        rows = (self._lookup_zh(q, limit, stats) if has_cjk(q)
                else self._lookup_en(q, limit, stats))
        out, seen = [], set()
        for r in rows:
            if r["taxid"] in seen:
                continue
            seen.add(r["taxid"])
            out.append(r)
        if stats is not None and "total" not in stats:
            stats["total"] = len(out)
        return out[:limit]

    def _rows_for(self, taxid: str, how: str, exact: bool, score: float,
                  via: str = "") -> dict | None:
        m = self.meta.get(taxid)
        if not m:
            return None
        sci, rank, common, zh = m
        return {"taxid": taxid, "sci": sci, "rank": rank, "common": common, "zh": zh,
                "match": how, "exact": exact, "via": via, "_score": score}

    def _lookup_zh(self, q: str, limit: int, stats: dict | None = None) -> list[dict]:
        out: list[dict] = []
        # 精确同名可能命中一堆冷门条目（「老鼠」在某些鱼类的别名里也用），
        # 按「等级越具体越优先、中文写法越多越常用」排一下，别让冷门条目占满前几名
        exact_ids = sorted(
            self.zh_exact.get(q, []),
            key=lambda t: (0 if t in self.manual_ids else 1,
                           RANK_PRIORITY.get((self.meta.get(t) or ("", "", "", ""))[1], 12),
                           -self.zh_alias_n.get(t, 1)))
        for tid in exact_ids[:limit]:
            r = self._rows_for(tid, "中文名精确", True, 0.0, q)
            if r:
                out.append(r)

        # 包含 / 前后缀：单字查询（「人」）全靠这一段
        if len(out) < limit:
            cand = []
            # 中文里单字查询几乎都是「中心词」：搜「人」想要的是「尼安德特人 / 丹尼索瓦人」，
            # 而不是「人型支原体」这种修饰语在前的名字 —— 所以单字时让「以它结尾」排前面。
            # 1–2 个字的查询基本都是「中心词」（鹦鹉 → 虎皮鹦鹉 / 金刚鹦鹉），
            # 让以它结尾的名字排前面；3 字以上则前缀更有信息量（大肠 → 大肠杆菌）
            short = len(q) <= 2
            for name, tid in self.zh_list:
                if len(name) > len(q) + 12:
                    continue                     # 超长名称基本是描述性写法，先排除
                if q == name:
                    continue                     # 上面已处理
                if q not in name:
                    continue
                if name.startswith(q):
                    base = 1.25 if short else 1.0
                elif name.endswith(q):
                    base = 1.0 if short else 1.6
                else:
                    base = 1.8 if short else 2.2
                # 越短越接近本体（「虎皮鹦鹉」优于「帝王亚马逊鹦鹉」）
                base += len(name) * 0.04
                m = self.meta.get(tid) or ("", "", "", "")
                base += RANK_PRIORITY.get(m[1], 12) * 0.05
                # 常用度：写法多 + 有英文俗名 的优先。
                # 「人」这类单字查询下，否则会被「丽人 / 七贤人 / 火星人」这种
                # 三字冷门名压在尼安德特人前面。
                # 别名数量只是「常用度」的弱信号，权重太高会把
                # 「虎皮鹦鹉」（别名少）压到「非洲灰鹦鹉」（别名多）后面
                base -= min(self.zh_alias_n.get(tid, 1), 4) * 0.06
                if m[2]:
                    base -= 0.35
                # 命中「正式中文名」比命中冷僻别名重要得多：
                # 搜「人」应该先给尼安德特人，而不是棕熊的别名「人熊」。
                mz = simp(m[3]) if m[3] else ""
                if mz and simp(name) == mz:
                    base -= 0.6
                elif mz:
                    base += 0.4
                cand.append((base, name, tid))
            cand.sort(key=lambda x: x[0])
            if stats is not None:      # 真实命中数（不受展示条数限制）
                stats["total"] = len({x[2] for x in cand} | set(exact_ids))
            for _, name, tid in cand[:limit * 6]:
                r = self._rows_for(tid, "中文名包含", False, 0.0, name)
                if r:
                    out.append(r)
        return out

    def _lookup_en(self, q: str, limit: int, stats: dict | None = None) -> list[dict]:
        ql = q.lower()
        out: list[dict] = []
        for tid in self.en_exact.get(ql, [])[:limit]:
            r = self._rows_for(tid, "英文精确", True, 0.0)
            if r:
                out.append(r)
        if len(out) >= limit:
            return out

        # 前缀：bisect 定位区间，比全表扫描快得多
        i = bisect.bisect_left(self.en_sorted, ql)
        cand = []
        while i < len(self.en_sorted) and self.en_sorted[i].startswith(ql):
            name = self.en_sorted[i]
            if name != ql:
                for tid in self.en_exact.get(name, [])[:2]:
                    r = self._rows_for(tid, "学名" if "." in name else "英文前缀", False, 0.0, name)
                    if r:
                        cand.append((RANK_PRIORITY.get(r["rank"], 12), len(name), r))
            i += 1
            if len(cand) > limit * 6:
                break
        # 同一前缀下「属」应排在「科」前面：staphylo 先给 Staphylococcus 再给 Staphylococcaceae
        cand.sort(key=lambda x: (x[0], x[1]))
        out.extend(x[2] for x in cand)

        # 包含（限制候选量，避免全表扫太多次）
        if len(out) < limit:
            n = 0
            for low, orig, tid, kind in self.en_list:
                if ql not in low or low == ql:
                    continue
                r = self._rows_for(tid, "英文包含", False, 0.0, orig)
                if r:
                    out.append(r)
                    n += 1
                    if n >= limit * 3:
                        break

        if stats is not None and "total" not in stats:
            stats["total"] = len({r["taxid"] for r in out})
        # 近似（拼写错误）：只对首字母相同、长度接近的候选算编辑距离
        if len(out) < 2 and len(ql) >= 4:
            head = ql[0]
            cand = []
            for low, orig, tid, kind in self.en_list:
                if not low.startswith(head) or abs(len(low) - len(ql)) > 2:
                    continue
                s = _sim(ql, low)
                if s >= 0.82:
                    cand.append((s, len(low), low, tid))
            cand.sort(key=lambda x: (-x[0], x[1]))
            for _, _, low, tid in cand[:limit]:
                r = self._rows_for(tid, "英文近似", False, 0.0, low)
                if r:
                    out.append(r)

        return out
