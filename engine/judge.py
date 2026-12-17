# -*- coding: utf-8 -*-
"""
engine.judge — 成对扩增判定（V1.1「成对命中 + 探针三要件」核心实现）。

判定语义
--------
PCR 要“扩出东西”，必须两条引物在同一模板双链上以 **3' 端相向** 的方式结合：
  正向命中引物(dir_plus=True) 的 3' 端朝模板坐标增大方向延伸；
  反向命中引物(dir_plus=False)的 3' 端朝坐标减小方向延伸。
二者 3' 端相向 <==> 几何条件  plus.anchor3 < minus.anchor3
（plus 引物在左、minus 引物在右；与引物名字 F/R 无关——若数据里 F 反向命中而
 R 正向命中，本函数仍能识别，因为判断只依赖链几何。名字只用于报告展示。）

扩增子跨距近似（est_amp）:
  正向延伸从 plus 引物 5' 端开始，终点在 minus 引物 5' 端互补位。
  当 plus 引物全长命中时，est_amp = minus.anchor3 - plus.anchor3 + len(plus 序列)。
  ⚠️ 近似：未补偿 HSP 未覆盖部分；请以你的 Primer 设计长度范围(amp_min/amp_max)
  过滤，并把该值视为“设计量级”而非精确碱基数。

探针三要件（水解探针法通道）:
  F/R 成对扩增成立 + 探针在同一 accession 上命中、区间落在扩增子内、
  且方向为 minus（探针与扩增正链产物互补，才能被 5' 外切酶水解产生信号）。
  三者齐备 => verdict = signal_chain（潜在交叉反应信号，最高优先湿实验复核）。
  仅引物对成立而探针未齐 => verdict = primer_pair（对该探针通道通常不产信号，
  若为染料/熔解判读通道则该档即构成信号 —— 判读语义由 UI 依据 channel_probe 标注）。

阈值等级：错配 / 3' 端错配 / GAP / 末端配对均为 B 级工程值，随 RunParams 可调，
且**按角色分成两套**——上游引物 F/R 一套（mm_total_max / mm_3end_max / gap_max /
require_last_base），探针 P 一套（probe_mm_total_max / probe_mm_3end_max / probe_gap_max）。
改参数即改判定输出；报告不输出"合格/不合格"，只输出风险档位，供设计筛选用。
"""
from __future__ import annotations

import re

from .models import (
    VD_CHAIN, VD_NONE, VD_PAIR,
    AmpliconCandidate, GroupTargetVerdict, Hit, QueryResult, RunParams,
)

_PROBE_OVERLAP_MIN = 5  # 探针与扩增子区间最小重叠 bp（B 级）


# ---------------------------------------------------------------- 内部步骤


def _bindings(qr: QueryResult | None):
    """把一次检索结果的命中展开为“结合事件”列表。

    只保留通过可延伸性基本筛选的 HSP：
      covers_3end（HSP 覆盖引物 3' 端）
      mm_total <= 阈值（总错配）
      mm_3end  <= 阈值（3' 端 5nt 错配）
      require_last_base 时 3' 末端必须配对
    返回 [(hit, hsp)]，hit 提供 accession/hit_def。
    """
    out = []
    if qr is None:
        return out
    for hit in qr.hits:
        for hsp in hit.hsps:
            if not hsp.covers_3end:
                continue
            out.append((hit, hsp))
    return out


def _extensible(hsp, p: RunParams, is_probe: bool = False) -> bool:
    """该 HSP 是否算"可用结合"。

    阈值按角色分两套（RunParams.limits）：
      引物 F/R —— 总错配 / 3' 端 5nt 错配 / GAP 列数 / 3' 末端必须配对
      探针 P   —— 总错配 / 3' 端 5nt 错配 / GAP 列数（探针不延伸，不套末端配对规则）
    探针此前不做任何错配过滤，会把"勉强搭上"的探针也算成信号链齐备；
    现在两套阈值都由「检索与判定参数」给出，改参数即改输出。
    """
    if not hsp.covers_3end:
        return False
    lim = p.limits(is_probe)
    if hsp.mm_total > lim["mm_total"]:
        return False
    if hsp.mm_3end > lim["mm_3end"]:
        return False
    if hsp.n_gap > lim["gap"]:
        return False
    if lim["require_last_base"] and not hsp.last_base_ok:
        return False
    return True


def _overlap(a_lo: int, a_hi: int, b_lo: int, b_hi: int) -> int:
    lo = max(a_lo, b_lo)
    hi = min(a_hi, b_hi)
    return max(0, hi - lo + 1)


def _cluster_key(def_text: str) -> str:
    """去冗余聚簇键：hit_def 前 ~40 个字母数字字符（近似毒株/物种）。

    精确冗余判定需要 taxonomy id，nt 库 def line 不提供；
    此处为工程近似 —— 同一病毒株的多个 accession 会聚到同簇，报告只夸大抑制不夸大。
    """
    s = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", def_text.lower())
    return s[:40]


# 物种键的“株/段/基因组结构等后缀噪声词”。命中首个即截断（顺序无关，取最靠前者）。
# 词带前导空格，配合调用处的两侧空格包装，避免误伤词内片段。
_SP_NOISE = (
    " isolate", " isolates", " strain", " strains", " clone", " cultivar",
    " subsp.", " subspecies", " str.",
    " chromosome", " genomic scaffold", " contig", " plasmid", " segment",
    " complete genome", " whole genome", " complete cds", " partial genome",
    " partial cds", " mrna", " transcript", " precursor", " gene for",
    " vaccine", " uncultured", " environmental sample", " synthetic construct",
    " taxid",
)


def make_species_key(def_text: str) -> str:
    """从 nt def line 提取“物种级聚簇键”（甲+ 属级命中拆格用；文本启发式 B 级近似）。

    规则：
      1) 全小写后循环剥除括注 —— 株/分离株常括注在种名后（如流感
         'Influenza A virus (A/California/07/2009(H1N1)) segment 4 ...'）；
      2) 在首个“株/段/基因组结构等后缀词”处截断（isolate / strain / segment /
         chromosome / complete genome / ...），保留种名的描述词与数字
         （'type 16' 之类刻意保留：HPV 16/18 在分类上同种但型别需区分，不并）；
      3) 归一空白标点后作键。
    例：'Psittaciform 2 orthobornavirus isolate P11-1178, complete genome'
        -> 'psittaciform 2 orthobornavirus'
    同一物种不同 isolate / strain / RefSeq 条目 -> 同键（供报告归并展示）。
    无法可靠归类（键过短等）时退回前 40 字母数字摘要（与去冗余 _cluster_key 一致）。
    精确种级判定需要 taxonomy；本函数只服务于报告“同属命中拆格”展示，
    首次真实运行仍需人工抽查物种名与原始描述是否相符。
    """
    s = " " + (def_text or "").lower() + " "
    # 1) 循环剥括号（支持嵌套，如 (A/.../2009(H1N1))）
    while "(" in s:
        t = re.sub(r"\([^()]*\)", " ", s)
        if t == s:            # 防括号不成对导致死循环
            s = re.sub(r"[()]", " ", s)
            break
        s = t
    # 2) 首个噪声后缀词截断
    cut = len(s)
    for w in _SP_NOISE:
        i = s.find(w)
        if 0 < i < cut:
            cut = i
    s = s[:cut]
    # 3) 归一化（保留字母数字与 CJK，其余 -> 空格）
    s = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"\s+(?:sp|spp|cf|aff)\s*$", "", s).strip()
    if len(s) < 4:
        return re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", (def_text or "").lower())[:40]
    return s


# ---------------------------------------------------------------- 主入口


def evaluate_group_target(
    group_id: str,
    channel_probe: bool,
    results: dict[str, QueryResult | None],   # key: role("F"/"R"/"P")
    oligo_seqs: dict[str, str],               # key: role -> 序列（est_amp 用）
    p: RunParams,
    layer_id: str = "",
    target_id: str = "",
    target_label: str = "",
) -> GroupTargetVerdict:
    v = GroupTargetVerdict(
        group=group_id, layer_id=layer_id,
        target_id=target_id, target_label=target_label,
    )

    f_events = _bindings(results.get("F"))
    r_events = _bindings(results.get("R"))

    if not f_events or not r_events:
        v.summary = "F/R 至少一侧无命中（或全部未通过可延伸筛选）"
        return v

    plus_events = []   # (role, hit, hsp)
    minus_events = []
    for role, events in (("F", f_events), ("R", r_events)):
        for hit, hsp in events:
            if _extensible(hsp, p):
                (plus_events if hsp.dir_plus else minus_events).append((role, hit, hsp))

    # 按 accession 成对枚举
    accs = {h.accession for _, h, _ in plus_events} | {h.accession for _, h, _ in minus_events}
    # 探针命中同样先过"探针阈值"（错配/GAP 独立于引物），再参与三要件判定
    p_events = {}
    for h, hsp in _bindings(results.get("P")):
        if _extensible(hsp, p, is_probe=True):
            p_events[h.accession] = (h, hsp)

    for acc in sorted(accs):
        ps = [x for x in plus_events if x[1].accession == acc]
        ms = [x for x in minus_events if x[1].accession == acc]
        hit_def = (ps or ms)[0][1].hit_def or acc
        for prole, phit, phsp in ps:
            for mrole, mhit, mhsp in ms:
                if phsp.anchor3 >= mhsp.anchor3:
                    continue          # 3' 端未相向 -> 不成扩增子
                if phsp.s_hi >= mhsp.s_lo:
                    continue          # 两结合区重叠（实为同一区段两个方向），不计
                plus_len = len(oligo_seqs.get(prole, ""))
                est = mhsp.anchor3 - phsp.anchor3 + plus_len
                if not (p.amp_min <= est <= p.amp_max):
                    continue

                # 扩增子正链区间（近似）: 左端起 plus 5' 端，右端至 minus 3' 锚点
                amp_lo = phsp.anchor3 - plus_len + 1
                amp_hi = mhsp.anchor3

                cand = AmpliconCandidate(
                    accession=acc, hit_def=hit_def,
                    plus_oligo=f"{prole}@{phit.accession}", minus_oligo=mrole,
                    amp_span_est=est, plus_hsp=phsp, minus_hsp=mhsp,
                )
                # 探针三要件
                if channel_probe and "P" in results and acc in p_events:
                    phit_p, phsp_p = p_events[acc]
                    if not phsp_p.dir_plus:                      # 探针需与正链产物互补
                        ov = _overlap(amp_lo, amp_hi, phsp_p.s_lo, phsp_p.s_hi)
                        if ov >= _PROBE_OVERLAP_MIN:
                            cand.probe_ok = True
                            cand.probe_hsp = phsp_p
                if cand.probe_ok:
                    cand.note = "F/R/P 三者齐备：潜在交叉反应信号，建议进湿实验复核"
                v.candidates.append(cand)

    if not v.candidates:
        v.summary = "无满足成对几何与扩增子长度范围的命中"
        return v

    # ---- 去冗余聚簇（近似，见 _cluster_key）----
    seen: dict[str, AmpliconCandidate] = {}
    for c in v.candidates:
        k = _cluster_key(c.hit_def)
        if k not in seen:
            seen[k] = c
            c.note = (c.note + "；" if c.note else "") + f"[去冗余代表；同簇 {len([x for x in v.candidates if _cluster_key(x.hit_def)==k])} 条]"
    dedup = list(seen.values())

    probe_ready = any(c.probe_ok for c in dedup)
    if channel_probe and "P" in results and results["P"] is not None:
        if probe_ready:
            v.verdict = VD_CHAIN
            v.needs_wetlab = True
            v.summary = (f"{len(dedup)} 簇潜在扩增，其中 {sum(1 for c in dedup if c.probe_ok)} 簇探针信号链齐备"
                         "（最高优先：建议列入交叉反应湿实验矩阵）")
        else:
            v.verdict = VD_PAIR
            v.summary = (f"{len(dedup)} 簇引物对可扩增，但探针未在扩增子内齐备命中"
                         " —— 该探针通道通常不产生信号；请结合体系人工复核")
    else:
        v.verdict = VD_PAIR
        v.needs_wetlab = True
        v.summary = (f"{len(dedup)} 簇引物对可扩增（染料/熔解判读通道即构成信号，"
                     "建议列入交叉反应湿实验矩阵）")

    v.candidates = dedup
    return v


def role_label(role: str) -> str:
    return {"F": "F", "R": "R", "P": "P"}.get(role, role)
