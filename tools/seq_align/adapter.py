# -*- coding: utf-8 -*-
"""多序列比对 —— 平台任务版适配器。

做什么
------------------------------------------------
输入一批 FASTA 序列 → 做多序列比对（MSA）→ 输出**带 gap 的等长比对矩阵**，
网页上直接看图（碱基着色、不一致突出、底部简并行、一致性曲线），并可导出
比对后 FASTA / Clustal / CSV。

比对引擎
------------------------------------------------
用 `pyfamsa`（FAMSA —— Fast and Accurate Multiple Sequence Alignment 的
官方 Python 绑定，内含编译好的 C++ 引擎）：

* **本地计算**，不走 EBI/NCBI 队列 —— 实测 EBI 的 mafft/clustalo 服务高峰期
  排队可超 40 分钟，而这个工具毫秒级出结果；
* 核酸（含 IUPAC 简并码 N/R/Y/K/M/S/W…）与蛋白都能处理；
* 可选评分矩阵 PFASUM31/43/60（默认自动）与线程数。

坐标与输出
------------------------------------------------
* 输出是标准 MSA：所有行等长，缺失位点为 `-`；
* 直接可作为「MSA 框选引物探针设计」的输入（复制 FASTA 粘过去即可）；
* 报告里同时给出每列简并码（IUPAC 并集）、多数共识、每列多态率，
  以及保守区段（连续、无 gap、多态率 ≤ 阈值）——方便挑引物落位区。

规模保护
------------------------------------------------
* 序列数 ≤ `MAX_SEQ`，输入总碱基 ≤ `MAX_TOTAL_BP`；
* 比对矩阵过大时报告只带回前若干条（其余仍完整写入 aligned.fasta 供下载），
  避免 JSON 报告把浏览器拖死。

设计要点
------------------------------------------------
* 比对是 CPU 密集的同步计算，整个流程丢进 `asyncio.to_thread`，不阻塞事件循环。
* 中间检查 `ctx.is_cancelled()`，支持用户停止。
"""
from __future__ import annotations

import asyncio
import csv as _csv
import io as _io
import os
import re
import time
import unicodedata

from engine.tools import RunContext, ToolBase, ToolError

# ================================================================ 常量

MAX_SEQ = 1000                  # 一次最多多少条序列
MAX_TOTAL_BP = 5_000_000        # 输入总碱基上限（≈3 个细菌基因组）
MIN_LEN = 2
REPORT_MAX_CELLS = 8_000_000    # 报告里最多回传多少个比对字符（超出则截断序列条数）
REPORT_MAX_SEQ = 400            # 报告最多回传多少条序列
CONS_KEEP_RATIO = 0.95          # 保守区段判定：该列多态率 ≤ 这个值
CONS_MIN_LEN = 15               # 保守区段最短长度
CONS_MAX_RUNS = 40              # 报告里最多列出多少段

# 核酸字母：ACGTU + IUPAC 简并码
_NUC = set("ACGTUNRYKMSWBDHV")
# 这 9 个字母**不在**核酸字母表内，一旦出现就说明是蛋白序列
# （注意 U 是核酸也有的，所以不算；O/J 是特殊氨基酸）
_PROT_ONLY = set("EFILPQZJO")


# ================================================================ 序列解析

def parse_fasta(text: str) -> list[dict]:
    """解析 FASTA / 纯序列；返回 [{"name","desc","seq"}]（大写、去空白）。"""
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


def uniquify(records: list[dict]) -> list[dict]:
    """保证序列名唯一（FAMSA 用 id 对齐，重名会串）。"""
    seen: dict[str, int] = {}
    for r in records:
        n = r["name"]
        if n in seen:
            seen[n] += 1
            r["name"] = f"{n}_{seen[n]}"
        else:
            seen[n] = 1
    return records


# ================================================================ 引物 / 探针定位
#
# 为什么不把引物直接丢给 FAMSA：
#   引物是 18–30 nt 的寡核苷酸，不是全长同源序列。FAMSA 会把它们当成长度差异
#   极大的同源序列去对齐，短序列容易被放在「看起来像」的随机位置（尤其反链
#   引物，必须先反向互补才与参考同向），所以经常对不准。
#
# 这里的做法（锚定投影）：
#   1) 只对**参考序列**跑 FAMSA，得到可靠的 MSA；
#   2) 每条引物在每条参考的**正链 / 反链**上做 IUPAC 感知的定位，取最佳位点；
#   3) 把该位点按「参考未 gapped 坐标 → 比对列」的映射投影到 MSA 列上，
#      其余列补 gap。这样引物一定落在它真正的结合位点，且方向（正/反链）明确。

MAX_PRIMER = 200
PRIMER_MIN_LEN = 5
PRIMER_MAX_LEN = 200
PRIMER_MAX_MM_DEFAULT = 2

_COMP = {"A": "T", "C": "G", "G": "C", "T": "A", "U": "A",
         "R": "Y", "Y": "R", "S": "S", "W": "W", "K": "M", "M": "K",
         "B": "V", "V": "B", "D": "H", "H": "D", "N": "N"}
_IUPAC_SETS = {"A": "A", "C": "C", "G": "G", "T": "T", "U": "T",
               "R": "AG", "Y": "CT", "S": "CG", "W": "AT", "K": "GT", "M": "AC",
               "B": "CGT", "D": "AGT", "H": "ACT", "V": "ACG", "N": "ACGT"}


def revcomp_iupac(seq: str) -> str:
    return "".join(_COMP.get(c, "N") for c in reversed(seq.upper()))


def _base_match(q: str, r: str) -> bool:
    """引物碱基 q 是否认得参考碱基 r（IUPAC 集合相交）；参考 N 视为未知、不算匹配。"""
    if r == "N":
        return False
    sq = _IUPAC_SETS.get(q)
    sr = _IUPAC_SETS.get(r)
    if not sq or not sr:
        return False
    return any(c in sr for c in sq)


def _mismatches(seq: str, start: int, pat: str, cap: int) -> int:
    mm = 0
    for i, q in enumerate(pat):
        if not _base_match(q, seq[start + i]):
            mm += 1
            if mm > cap:
                return mm
    return mm


def _longest_acgt(seg: str, base_off: int) -> tuple[int, str]:
    """取一段里最长的纯 ACGT 子串（种子），返回 (offset, seed)。"""
    best_run, best_off = "", base_off
    run_start = 0
    for j in range(len(seg) + 1):
        if j == len(seg) or seg[j] not in "ACGT":
            if j - run_start > len(best_run):
                best_run = seg[run_start:j]
                best_off = base_off + run_start
            run_start = j + 1
    return best_off, best_run


def best_site(seq: str, pat: str, max_mm: int) -> tuple[int, int] | None:
    """在 seq 正链上找 pat 的最佳位点（IUPAC 感知，≤ max_mm 个错配）。

    返回 (错配数, 0-based start)；找不到返回 None。
    鸽巢分段种子：≤ max_mm 个错配时，把 pat 分成 max_mm+1 段，至少有一段完全匹配，
    所以只需对每段的 ACGT 子串做 str.find，再回验整条 pat —— 既准确又不用全滑窗。
    """
    n, m = len(seq), len(pat)
    if not m or m > n:
        return None
    seq = seq.upper().replace("U", "T")
    pat = pat.upper().replace("U", "T")

    pos = seq.find(pat)
    if pos >= 0 and "N" not in seq[pos:pos + m] and all(c in "ACGT" for c in pat):
        return (0, pos)
    if max_mm <= 0 and all(c in "ACGT" for c in pat):
        # 纯 ACGT 且不允许错配：上面的精确查找已覆盖；没找到就是没有
        return None

    k = min(max_mm + 1, m)
    seeds: list[tuple[int, str]] = []
    for i in range(k):
        s = i * m // k
        e = (i + 1) * m // k
        off, run = _longest_acgt(pat[s:e], s)
        if len(run) >= 3:       # 短引物（≤10 nt）分段后可能只有 3 nt 种子
            seeds.append((off, run))

    if not seeds:
        # 全是简并码 / 段太短：回退全滑窗（只对小参考做，避免卡死）
        if n > 200_000:
            return None
        best = None
        for p0 in range(0, n - m + 1):
            mm = _mismatches(seq, p0, pat, max_mm)
            if mm <= max_mm and (best is None or mm < best[0] or (mm == best[0] and p0 < best[1])):
                best = (mm, p0)
        return best

    best = None
    seen: set[int] = set()
    for off, seed in seeds:
        start = 0
        hits = 0
        while True:
            j = seq.find(seed, start)
            if j < 0:
                break
            hits += 1
            if hits > 50_000:       # 重复序列保护：单个种子最多看 5 万个落点
                break
            p0 = j - off
            if 0 <= p0 and p0 + m <= n and p0 not in seen:
                seen.add(p0)
                mm = _mismatches(seq, p0, pat, max_mm)
                if mm <= max_mm and (best is None or mm < best[0] or (mm == best[0] and p0 < best[1])):
                    best = (mm, p0)
            start = j + 1
    return best


def locate_primer(seq: str, pat: str, max_mm: int) -> tuple[int, int, str] | None:
    """返回 (错配数, 0-based start, 链向)；链向 '+'=引物与参考正链同向，'-'=结合反链。

    反链的判据：引物的反向互补序列能在参考正链上找到位点 —— 这正是「引物结合
    在参考的反义链上」的物理含义。
    """
    plus = best_site(seq, pat, max_mm)
    minus = best_site(seq, revcomp_iupac(pat), max_mm)
    if plus is None and minus is None:
        return None
    if minus is None:
        return (plus[0], plus[1], "+")
    if plus is None:
        return (minus[0], minus[1], "-")
    # 错配更少者优先；打平取正链（更常见、也便于解释）
    if minus[0] < plus[0]:
        return (minus[0], minus[1], "-")
    return (plus[0], plus[1], "+")


def build_primer_rows(refs: list[dict], aligned: list[dict], primers: list[dict],
                      max_mm: int) -> list[dict]:
    """把引物/探针投影成 MSA 行：每条引物 × 每个链向一行，行名带 (正链)/(反链)。"""
    if not primers or not aligned:
        return []
    ncol = len(aligned[0]["seq"])
    row_by_ref = {a["name"]: a["seq"] for a in aligned}

    # 参考未 gapped 坐标 → 比对列
    posmaps: dict[int, list[int]] = {}
    for i, r in enumerate(refs):
        ar = row_by_ref.get(r["name"])
        if ar is None:
            continue
        pm = [col for col, ch in enumerate(ar) if ch != "-"]
        posmaps[i] = pm

    out: list[dict] = []
    for p in primers:
        pat = p["seq"]
        lim = 0 if max_mm <= 0 else (1 if len(pat) < 12 else max_mm)
        sites: dict[str, list[tuple[int, int]]] = {"+": [], "-": []}
        for i, r in enumerate(refs):
            loc = locate_primer(r["seq"], pat, lim)
            if loc is None:
                continue
            _mm, start0, strand = loc
            sites[strand].append((i, start0))

        if not sites["+"] and not sites["-"]:
            out.append({"name": f"{p['name']} (未匹配)", "desc": "",
                        "seq": "-" * ncol, "kind": "primer", "strand": ""})
            continue

        for strand in ("+", "-"):
            lst = sites[strand]
            if not lst:
                continue
            row = ["-"] * ncol
            oriented = pat if strand == "+" else revcomp_iupac(pat)
            for (i, start0) in lst:
                pm = posmaps.get(i)
                if not pm:
                    continue
                # 结合区必须落在一段**连续**的比对列上；若参考在该区内有 indel
                # （列不连续 / 越界），这条参考上就不放 —— 否则同一行会把不同参考
                # 的移位碱基叠在一起，出现多一个碱基的假象。
                cols = []
                ok = True
                for t in range(len(oriented)):
                    rp = start0 + t
                    if rp >= len(pm):
                        ok = False
                        break
                    cols.append(pm[rp])
                if not ok or any(cols[j + 1] != cols[j] + 1 for j in range(len(cols) - 1)):
                    continue
                for t, base in enumerate(oriented):
                    row[cols[t]] = base
            out.append({
                "name": p["name"] + (" (正链)" if strand == "+" else " (反链)"),
                "desc": "", "seq": "".join(row),
                "kind": "primer", "strand": strand,
            })
    return out


def parse_primers(cfg: dict) -> list[dict]:
    """解析并校验引物/探针输入；空输入返回 []。"""
    txt = (cfg.get("primer_text") or "").strip()
    if not txt:
        return []
    precs = uniquify(parse_fasta(txt))
    if len(precs) > MAX_PRIMER:
        raise ToolError(f"引物/探针最多 {MAX_PRIMER} 条（当前 {len(precs)} 条）")
    for p in precs:
        seq = p["seq"]
        if is_protein_like(seq):
            raise ToolError(f"引物/探针必须是核酸序列：{p['name']} 含蛋白字母")
        bad = sorted(set(seq) - _NUC)
        if bad:
            raise ToolError(f"引物/探针 {p['name']} 含不支持字符：{''.join(bad[:8])}")
        if len(seq) < PRIMER_MIN_LEN:
            raise ToolError(f"引物/探针 {p['name']} 过短（<{PRIMER_MIN_LEN} nt）")
        if len(seq) > PRIMER_MAX_LEN:
            raise ToolError(f"引物/探针 {p['name']} 过长（>{PRIMER_MAX_LEN} nt）")
    return precs


def primer_mm_of(cfg: dict) -> int:
    try:
        v = int(str(cfg.get("primer_mm") or PRIMER_MAX_MM_DEFAULT))
    except Exception:
        v = PRIMER_MAX_MM_DEFAULT
    return max(0, min(5, v))


def is_protein_like(seq: str) -> bool:
    """序列里出现核酸字母表之外的字母（E/F/I/L/P/Q/Z/J/O）→ 判定为蛋白。

    核酸（含 IUPAC 简并码）永远不会包含这 9 个字母，所以这个判据很干净。
    """
    return any(ch in _PROT_ONLY for ch in seq)


def guess_alphabet(records: list[dict]) -> str:
    """整体字母表：只要有蛋白特征就算蛋白。"""
    for r in records:
        if is_protein_like(r["seq"]):
            return "protein"
    return "nucleotide"


# ================================================================ 比对引擎

def famsa_available() -> bool:
    try:
        import pyfamsa  # noqa: F401
        return True
    except Exception:
        return False


def engine_info() -> dict:
    """引擎版本信息（报告里展示，便于排查环境差异）。"""
    try:
        import pyfamsa
        info = {"pyfamsa": getattr(pyfamsa, "__version__", "?"), "py": None}
        try:
            fi = pyfamsa.famsa_info()
            info["py"] = getattr(fi, "version", None)
        except Exception:
            pass
        return info
    except Exception as e:
        return {"error": str(e)[:120]}


def run_align(records: list[dict], matrix: str = "auto", threads: int = 0
              ) -> tuple[list[dict], float, str]:
    """用 FAMSA 做多序列比对。

    返回 ([{"name","desc","seq"(带 gap)}], 用时秒, 引擎说明)。
    不同平台的 pyfamsa 版本差异较大（0.5.x 不支持 threads / scoring_matrix），
    所以这里对可选参数做**优雅降级**：老的构造签名不被接受就退回默认参数，
    而不是让整个任务失败。
    """
    try:
        import pyfamsa
    except Exception as e:  # pragma: no cover
        raise ToolError(f"比对引擎不可用（pyfamsa 未安装）：{e}")

    ver = getattr(pyfamsa, "__version__", "?")
    kwargs: dict = {}
    ignored: list[str] = []
    if threads and int(threads) > 0:
        kwargs["threads"] = int(threads)
    if matrix and matrix != "auto":
        m = getattr(pyfamsa, matrix, None)
        if m is None:
            ignored.append(f"矩阵 {matrix}（该版本无此矩阵）")
        else:
            kwargs["scoring_matrix"] = m

    aligner = None
    if kwargs:
        try:
            aligner = pyfamsa.Aligner(**kwargs)
        except TypeError:
            # 老版本签名不认这些参数 → 退回默认构造
            ignored = [k for k in kwargs] if not ignored else ignored + [k for k in kwargs]
            aligner = None
    if aligner is None:
        try:
            aligner = pyfamsa.Aligner()
        except Exception as e:
            raise ToolError(f"比对引擎初始化失败（pyfamsa {ver}）：{e}")
    note = f"pyfamsa {ver}"
    if ignored:
        note += "（当前引擎版本不支持 " + "、".join(ignored) + "，已用默认参数）"

    seqs = [pyfamsa.Sequence(r["name"].encode("utf-8", "replace"), r["seq"].encode("ascii", "replace"))
            for r in records]
    t0 = time.time()
    try:
        msa = aligner.align(seqs)
        result = list(msa)
    except ValueError as e:
        # 出现矩阵不认的字符：核酸退化为 N、蛋白退化为 X 再试一次
        alpha = guess_alphabet(records)
        filler = "X" if alpha == "protein" else "N"
        allow = None if alpha == "protein" else _NUC
        cleaned = []
        for r in records:
            s = "".join(ch if (allow is None or ch in allow) else filler for ch in r["seq"])
            cleaned.append(pyfamsa.Sequence(r["name"].encode(), s.encode()))
        try:
            result = list(aligner.align(cleaned))
        except Exception as e2:
            raise ToolError(f"比对失败（{e}）；转义重试也失败：{e2}")
    except RuntimeError as e:
        raise ToolError(f"比对引擎内部错误：{e}")
    elapsed = time.time() - t0

    # 按输入顺序重排（FAMSA 输出顺序不保证）
    by_id: dict[str, str] = {}
    for g in result:
        by_id[g.id.decode("utf-8", "replace")] = g.sequence.decode("ascii", "replace")
    aligned: list[dict] = []
    for r in records:
        s = by_id.get(r["name"])
        if s is None:
            raise ToolError(f"比对结果里找不到序列 {r['name']}（引擎输出异常）")
        aligned.append({"name": r["name"], "desc": r.get("desc", ""), "seq": s})

    ncol = len(aligned[0]["seq"]) if aligned else 0
    for a in aligned:
        if len(a["seq"]) != ncol:
            raise ToolError("比对结果长度不一致（引擎输出异常）")
    return aligned, elapsed, note


# ================================================================ 比对结果统计

_DEG = {1: "A", 2: "C", 4: "G", 8: "T", 3: "M", 5: "R", 6: "S", 9: "W",
        10: "Y", 12: "K", 7: "V", 11: "H", 13: "D", 14: "B", 15: "N"}
_BIT = {"A": 1, "C": 2, "G": 4, "T": 8, "U": 8}


def col_stats(aligned: list[dict]) -> dict:
    """逐列统计：IUPAC 简并码、多数共识、多态率、gap 率。"""
    n = len(aligned)
    ncol = len(aligned[0]["seq"]) if n else 0
    degen: list[str] = []
    cons: list[str] = []
    varf: list[float] = []
    gapf: list[float] = []
    n_var_cols = 0
    for c in range(ncol):
        mask = 0
        gap = 0
        cnt = {"A": 0, "C": 0, "G": 0, "T": 0}
        for a in aligned:
            ch = a["seq"][c]
            if ch == "-" or ch == ".":
                gap += 1
                continue
            b = _BIT.get(ch)
            if b:
                mask |= b
                if ch in cnt:
                    cnt[ch] += 1
        dch = _DEG.get(mask, "-") if mask else "-"
        degen.append(dch)
        modal, mn = "N", -1
        for x in ("A", "C", "G", "T"):
            if cnt[x] > mn:
                mn, modal = cnt[x], x
        cons.append(modal if mn > 0 else "-")
        non_gap = n - gap
        n_diff = non_gap - (cnt.get(modal, 0) if mn > 0 else 0)
        v = (n_diff / non_gap) if non_gap else 0.0
        varf.append(round(v, 4))
        gapf.append(round(gap / n, 4) if n else 0.0)
        if v > 0:
            n_var_cols += 1
    # 整体一致率：所有非 gap 字符中，与该列多数碱基一致的比例
    tot_ok = tot = 0
    for c in range(ncol):
        if cons[c] == "-":
            continue
        for a in aligned:
            ch = a["seq"][c]
            if ch in ("-", "."):
                continue
            tot += 1
            if ch == cons[c]:
                tot_ok += 1
    ident = round(100.0 * tot_ok / tot, 2) if tot else 0.0
    return {"degen": "".join(degen), "cons": "".join(cons),
            "varf": varf, "gapf": gapf, "n_var_cols": n_var_cols, "ident_pct": ident}


def conserved_runs(varf: list[float], gapf: list[float],
                   max_var: float = 1.0 - CONS_KEEP_RATIO,
                   min_len: int = CONS_MIN_LEN) -> list[dict]:
    """连续、无 gap、多态率 ≤ max_var 的区段（1-based 闭区间）。"""
    out: list[dict] = []
    s = -1
    for c, v in enumerate(varf):
        ok = (v <= max_var) and (gapf[c] <= 0)
        if ok and s < 0:
            s = c
        if (not ok or c == len(varf) - 1) and s >= 0:
            e = c if (ok and c == len(varf) - 1) else c - 1
            if e - s + 1 >= min_len:
                out.append({"s": s + 1, "e": e + 1, "len": e - s + 1})
            s = -1
    out.sort(key=lambda x: -x["len"])
    return out[:CONS_MAX_RUNS]


# ================================================================ 输出格式

def wrap(seq: str, width: int) -> str:
    if not width or width <= 0:
        return seq
    return "\n".join(seq[i:i + width] for i in range(0, len(seq), width))


def to_fasta(aligned: list[dict], width: int = 60) -> str:
    lines = []
    for a in aligned:
        head = ">" + a["name"] + ((" " + a["desc"]) if a.get("desc") else "")
        lines.append(head)
        lines.append(wrap(a["seq"], width))
    return "\n".join(lines) + "\n"


def to_clustal(aligned: list[dict], block: int = 60, ignore: set | None = None) -> str:
    """Clustal 格式（便于导入 MEGA / Jalview / BioEdit）。

    ignore：不参与保守标记计算的行名（引物/探针行只显示、不参与 */. 判定）。
    名字里的空格替换为下划线，否则 Clustal 会把 "(正链)" 当成序列。
    """
    if not aligned:
        return ""
    names = [re.sub(r"\s+", "_", a["name"]) for a in aligned]
    w = max(len(n) for n in names)
    w = min(max(w, 10), 40)
    ncol = len(aligned[0]["seq"])
    out = ["CLUSTAL W multiple sequence alignment (Inno-Oligo seq_align)", ""]
    for start in range(0, ncol, block):
        for i, a in enumerate(aligned):
            chunk = a["seq"][start:start + block]
            out.append(f"{names[i][:w]:<{w}}  {chunk}  {start + len(chunk)}")
        # 保守标记：* 全同、. 强相似、空格 其他（核酸按完全一致判定）
        marks = []
        for c in range(start, min(start + block, ncol)):
            col = [a["seq"][c] for a in aligned if not (ignore and a["name"] in ignore)]
            nongap = [x for x in col if x not in ("-", ".")]
            if len(nongap) == len(col) and len(set(nongap)) == 1:
                marks.append("*")
            elif len(set(nongap)) == 1 and len(nongap) > 0:
                marks.append(".")
            else:
                marks.append(" ")
        out.append(" " * (w + 2) + "".join(marks))
        out.append("")
    return "\n".join(out) + "\n"


# ================================================================ 工具实现

class SeqAlignTool(ToolBase):

    # ---------------- 1) 参数校验 ----------------
    def validate(self, cfg: dict) -> None:
        recs = parse_fasta(cfg.get("seq_text", ""))
        if not recs:
            raise ToolError("请粘贴 FASTA 序列，或上传 .fa 文件")
        if len(recs) < 2:
            raise ToolError(f"多序列比对至少需要 2 条序列（当前 {len(recs)} 条）")
        if len(recs) > MAX_SEQ:
            raise ToolError(f"一次最多 {MAX_SEQ} 条序列（当前 {len(recs)} 条），请分批")
        total = sum(len(r["seq"]) for r in recs)
        if total > MAX_TOTAL_BP:
            raise ToolError(f"输入总长 {total:,} bp 超过上限 {MAX_TOTAL_BP:,} bp，请分批比对")
        short = [r["name"] for r in recs if len(r["seq"]) < MIN_LEN]
        if short:
            raise ToolError(f"序列过短（<{MIN_LEN} nt）：{', '.join(short[:3])}")

        # 字母表判定：核酸序列绝不能含 E/F/I/L/P/Q/Z/J/O；两类混用直接拦下
        prot_idx = [i for i, r in enumerate(recs) if is_protein_like(r["seq"])]
        if prot_idx and len(prot_idx) < len(recs):
            nuc_names = [recs[i]["name"] for i in range(len(recs)) if i not in prot_idx]
            raise ToolError(
                "检测到核酸与蛋白序列混在一起，无法同框比对："
                f"疑似蛋白 {', '.join(recs[i]['name'] for i in prot_idx[:3])}；"
                f"疑似核酸 {', '.join(nuc_names[:3])} —— 请分成两次比对")
        if not prot_idx:
            bad = []
            for r in recs:
                chars = set(r["seq"]) - _NUC
                if chars:
                    bad.append(f"{r['name']}({''.join(sorted(chars))[:8]})")
            if bad:
                raise ToolError("核酸序列含不支持的字符：" + "、".join(bad[:3])
                                + "（支持 ACGTU 与 IUPAC 简并码 NRYKMSWBDHV）")
        # 引物/探针（可选）：必须是核酸，且不能与蛋白参考混用
        precs = parse_primers(cfg)
        if precs and guess_alphabet(recs) == "protein":
            raise ToolError("参考序列是蛋白，引物/探针是核酸，无法同框比对（请改用核酸参考）")
        matrix = (cfg.get("matrix") or "auto").strip()
        if matrix not in ("auto", "PFASUM31", "PFASUM43", "PFASUM60", "MIQS"):
            raise ToolError(f"未知评分矩阵：{matrix}")
        if matrix != "auto":
            # 早失败：不同平台装到的 pyfamsa 版本矩阵集合不同（MIQS 需较新版本）
            try:
                import pyfamsa
                if not hasattr(pyfamsa, matrix):
                    raise ToolError(
                        f"当前比对引擎（pyfamsa {getattr(pyfamsa, '__version__', '?')}）"
                        f"不支持矩阵 {matrix}，请改用「自动」")
            except ImportError:
                pass

    # ---------------- 2) 工作量估算 ----------------
    def estimate(self, cfg: dict) -> dict:
        recs = parse_fasta(cfg.get("seq_text", ""))
        precs = parse_primers(cfg)
        total = sum(len(r["seq"]) for r in recs)
        grp = f"{len(recs)} 条序列 · 总长 {total:,} bp"
        if precs:
            grp += f" · 引物 {len(precs)} 条"
        return {"total": len(recs), "groups": [grp]}

    # ---------------- 3) 执行 ----------------
    async def execute(self, ctx: RunContext) -> None:
        await asyncio.to_thread(self._run_blocking, ctx)

    def _run_blocking(self, ctx: RunContext) -> None:
        cfg = ctx.cfg or {}
        recs = uniquify(parse_fasta(cfg.get("seq_text", "")))
        n = len(recs)
        precs = parse_primers(cfg)
        primer_mm = primer_mm_of(cfg)
        matrix = (cfg.get("matrix") or "auto").strip()
        try:
            threads = int(str(cfg.get("threads") or "0"))
        except Exception:
            threads = 0
        try:
            width = int(str(cfg.get("unwrap") or "60"))
        except Exception:
            width = 60
        case_mode = (cfg.get("case") or "keep").strip()

        alphabet = guess_alphabet(recs)
        lengths = [len(r["seq"]) for r in recs]
        ctx.write_state(total=n, done=0, error=0, running=True, finished=False, cancel=False,
                        jobs=[{"name": r["name"], "len": len(r["seq"]), "status": "queued",
                               "job_id": "", "elapsed": 0.0, "n_hits": 0, "message": ""}
                              for r in recs],
                        message=f"共 {n} 条序列（{alphabet}）· 总长 {sum(lengths):,} bp · 开始比对…")
        ctx.log(f"开始比对：{n} 条 / 总长 {sum(lengths):,} bp / 字母表={alphabet} / 矩阵={matrix}")
        t0 = time.time()

        if ctx.is_cancelled():
            ctx.write_state(running=False, finished=True, message="已被用户停止")
            return

        # 进度：先标 running
        jobs = ctx.read_state().get("jobs") or []
        for j in jobs:
            j["status"] = "running"
        ctx.write_state(jobs=jobs, message="比对计算中（FAMSA）…")

        try:
            aligned, elapsed, engine_note = run_align(recs, matrix, threads)
        except ToolError as e:
            for j in jobs:
                j["status"] = "error"
                j["message"] = str(e)[:200]
            ctx.write_state(running=False, finished=True, error=n, done=n, jobs=jobs,
                            message=f"比对失败：{str(e)[:120]}")
            ctx.log(f"比对失败：{e}")
            return

        ncol = len(aligned[0]["seq"]) if aligned else 0
        ctx.log(f"比对完成：{ncol} 列，用时 {elapsed:.2f}s · 引擎 {engine_note}")

        if case_mode == "upper":
            for a in aligned:
                a["seq"] = a["seq"].upper()
        elif case_mode == "lower":
            for a in aligned:
                a["seq"] = a["seq"].lower()

        st = col_stats([{**a, "seq": a["seq"].upper()} for a in aligned])
        runs = conserved_runs(st["varf"], st["gapf"])

        gap_total = sum(a["seq"].count("-") for a in aligned)   # 只统计参考行
        prim_rows = build_primer_rows(recs, aligned, precs, primer_mm) if precs else []
        primer_meta = {
            "n": len(precs), "rows": len(prim_rows), "mm": primer_mm,
            "plus": sum(1 for r in prim_rows if r.get("strand") == "+"),
            "minus": sum(1 for r in prim_rows if r.get("strand") == "-"),
            "unmatched": sum(1 for r in prim_rows if r.get("strand") == ""),
        }
        if precs:
            ctx.log(f"引物定位：{len(precs)} 条（允许错配 ≤ {primer_mm}）→ {len(prim_rows)} 行"
                    f"（正链 {primer_meta['plus']} / 反链 {primer_meta['minus']}"
                    + (f" / 未匹配 {primer_meta['unmatched']}" if primer_meta["unmatched"] else "") + "）")

        # 落盘：完整比对（含引物行；不受报告截断影响）
        all_rows = list(aligned) + prim_rows
        try:
            with open(ctx.path("aligned.fasta"), "w", encoding="utf-8") as f:
                f.write(to_fasta(all_rows, width))
            with open(ctx.path("aligned.aln"), "w", encoding="utf-8") as f:
                f.write(to_clustal(all_rows, ignore={a["name"] for a in prim_rows}))
        except Exception as e:
            ctx.log(f"写出比对文件失败（不影响报告）：{e}")

        for j, a in zip(jobs, aligned):
            j.update(status="done", n_hits=len(a["seq"]) - a["seq"].count("-"),
                     elapsed=round(time.time() - t0, 1), name=a["name"],
                     message=f"{len(a['seq'])} 列 · {a['seq'].count('-')} gap")

        # 报告裁剪（大比对只带前若干条；完整结果在 aligned.fasta）
        truncated = False
        shown = aligned
        if len(aligned) * ncol > REPORT_MAX_CELLS or len(aligned) > REPORT_MAX_SEQ:
            keep = min(REPORT_MAX_SEQ, max(1, REPORT_MAX_CELLS // max(1, ncol)))
            shown = aligned[:keep]
            truncated = True
        shown = list(shown) + prim_rows          # 引物行始终带上（即使参考被截断）
        ctx.write_state(
            running=False, finished=True, done=n, error=0, jobs=jobs,
            message=(f"完成：{n} 条序列"
                     + (f" + {len(precs)} 条引物" if precs else "")
                     + f" → 比对后 {ncol} 列 · 一致率 {st['ident_pct']}% · "
                     f"多态列 {st['n_var_cols']} · 用时 {elapsed:.2f}s"),
            result={
                "options": {"matrix": matrix, "threads": threads, "unwrap": width,
                            "case": case_mode, "alphabet": alphabet,
                            "engine": engine_note, "engine_info": engine_info()},
                "n_seq": n, "ncol": ncol, "elapsed": round(elapsed, 3),
                "ident_pct": st["ident_pct"], "n_var_cols": st["n_var_cols"],
                "gap_total": gap_total,
                "min_len": min(lengths), "max_len": max(lengths),
                "total_bp_in": sum(lengths),
                "aligned": shown, "truncated": truncated, "shown": len(shown),
                "cons": st["cons"], "degen": st["degen"],
                "varf": st["varf"], "gapf": st["gapf"],
                "conserved": runs,
                "primer_meta": primer_meta,
                "jobs": jobs,
            },
        )
        ctx.log(f"任务结束：{n} 条 → {ncol} 列 / 一致率 {st['ident_pct']}% / {elapsed:.2f}s")

    # ---------------- 4) 报告 / 导出 ----------------
    def report(self, ctx: RunContext) -> dict | None:
        st = ctx.read_state()
        r = st.get("result")
        if not isinstance(r, dict):
            return None
        return {"ok": True,
                "options": r.get("options", {}),
                "n_seq": r.get("n_seq", 0), "ncol": r.get("ncol", 0),
                "elapsed": r.get("elapsed", 0),
                "ident_pct": r.get("ident_pct", 0), "n_var_cols": r.get("n_var_cols", 0),
                "gap_total": r.get("gap_total", 0),
                "min_len": r.get("min_len", 0), "max_len": r.get("max_len", 0),
                "total_bp_in": r.get("total_bp_in", 0),
                "aligned": r.get("aligned", []), "truncated": r.get("truncated", False),
                "shown": r.get("shown", 0),
                "cons": r.get("cons", ""), "degen": r.get("degen", ""),
                "varf": r.get("varf", []), "gapf": r.get("gapf", []),
                "conserved": r.get("conserved", []),
                "primer_meta": r.get("primer_meta", {}),
                "jobs": st.get("jobs", [])}

    def jobs(self, ctx: RunContext) -> dict | None:
        return {"jobs": ctx.read_state().get("jobs", [])}

    def csv(self, ctx: RunContext) -> str | None:
        rep = self.report(ctx)
        if not rep:
            return None
        buf = _io.StringIO()
        w = _csv.writer(buf)
        w.writerow(["#", "序列名", "比对后长度", "gap 数", "有效长度", "原始长度", "比对后序列"])
        raw = {r["name"]: len(r["seq"]) for r in parse_fasta((ctx.cfg or {}).get("seq_text", ""))}
        for a in rep["aligned"]:
            if a.get("kind") == "primer":
                s = a.get("seq", "")
                raw[a.get("name", "")] = len(s) - s.count("-")
        for i, a in enumerate(rep["aligned"], 1):
            seq = a.get("seq", "")
            w.writerow([i, a.get("name", ""), len(seq), seq.count("-"),
                        len(seq) - seq.count("-"), raw.get(a.get("name", ""), ""), seq])
        w.writerow([])
        w.writerow(["共识(多数碱基)", rep.get("cons", "")])
        w.writerow(["简并(IUPAC 并集)", rep.get("degen", "")])
        w.writerow([])
        w.writerow(["保守区段(1-based)", "起", "止", "长度"])
        for c in rep.get("conserved", []):
            w.writerow(["", c["s"], c["e"], c["len"]])
        return buf.getvalue()

    def extra(self, ctx: RunContext, action: str, params: dict) -> dict:
        """x/{action}：下载比对后的 FASTA / Clustal。"""
        if action in ("fasta", "clustal"):
            fn = "aligned.fasta" if action == "fasta" else "aligned.aln"
            p = ctx.path(fn)
            if not os.path.exists(p):
                raise ToolError(f"本次任务没有生成 {fn}（可能比对失败）")
            with open(p, encoding="utf-8") as f:
                text = f.read()
            # Clustal 必须是纯文本且 LF，避免下游工具（MEGA/Jalview）读不了
            if action == "clustal":
                text = text.replace("\r\n", "\n")
            return {"name": fn, "text": text}
        raise ToolError(f"工具 {self.manifest.id} 未提供接口：{action}")


# 注册表扫描时导入本模块，取这个模块级实例作为工具对象
TOOL = SeqAlignTool()


# ================================================================ 自检
if __name__ == "__main__":
    print("引擎可用:", famsa_available(), "| 引擎信息:", engine_info())

    print("\n== 序列解析 ==")
    recs = parse_fasta(">a 第一条\nATGC\n>b\nATGC\n>a\nTTTT")
    print("  条数:", len(recs), "| 去重后:", [r["name"] for r in uniquify(recs)])

    print("\n== 比对（含 indel / SNP） ==")
    demo = [
        {"name": "Ref", "desc": "", "seq": "ATGCGTACGTAGCTAGCTAGCATCGATCGATCGTAGCTAGCATCGATCGTAGCTAGCTAGCAT"},
        {"name": "A", "desc": "", "seq": "ATGCGTACGTAGCTAGCTAGCATCGATCGATCGTAGCTAGCATCGATCGTAGCTAGCTAGCAT"},
        {"name": "B", "desc": "", "seq": "ATGCGTACGTAGCTAGCTAGCATCGATC--TCGTAGCTAGCATCGATCGTAGCTAGCTAGCAT"},
        {"name": "C", "desc": "", "seq": "ATGCGTACGAAGCTAGCTAGCATCGATCGATCGTAGCTAGCATCGATCGTAGCTAGCTAGCAT"},
    ]
    al, el, note = run_align(demo, "auto", 2)
    print(f"  用时 {el:.3f}s, 列数 {len(al[0]['seq'])} · {note}")
    for a in al:
        print("   ", a["name"], a["seq"])
    s = col_stats(al)
    print("  共识:", s["cons"])
    print("  简并:", s["degen"])
    print("  一致率:", s["ident_pct"], "% | 多态列:", s["n_var_cols"])
    print("  保守区段:", conserved_runs(s["varf"], s["gapf"])[:3])

    print("\n== 输出格式 ==")
    print(to_fasta(al, 30))
    print(to_clustal(al)[:400])

    print("== 校验 ==")
    t = SeqAlignTool()
    for label, cfg in [
        ("空输入", {"seq_text": ""}),
        ("只有1条", {"seq_text": ">a\nACGT"}),
        ("非法字符", {"seq_text": ">a\nACGTXZ\n>b\nACGT"}),
        ("正常", {"seq_text": ">a\nACGT\n>b\nACGA", "matrix": "auto"}),
    ]:
        try:
            t.validate(cfg)
            print(f"  [通过] {label}")
        except ToolError as e:
            print(f"  [拦截] {label} -> {e}")
    print("\n自检完成")
