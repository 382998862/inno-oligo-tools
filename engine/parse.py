# -*- coding: utf-8 -*-
"""
engine.parse — blastn XML -> QueryResult 解析（标准库 ElementTree，零第三方依赖）。

⚠️ 方向语义说明（务必先读，涉及判读正确性）：
- NCBI blastn XML 中每条 HSP 有 Hsp_hit-frame ∈ {1, -1}（短序列 blastn 中
  Hsp_query-frame 常为 1，因此方向必须以 hit-frame 为准）。
  hit-frame=1  : 引物与库正链 5'->3' 同向 => “正向命中”，
                 3' 端对应库正链坐标的**大端**(s_hi)。
  hit-frame=-1 : 引物与库正链反向互补结合 => “反向命中”，
                 3' 端对应库正链坐标的**小端**(s_lo)。
- 3' 端覆盖判定：qseq 永远按 query 5'->3' 书写，3' 端在文本右端，
  因此统一用 Hsp_query-to == len(query) 判断 HSP 是否覆盖到引物 3' 端；
  3' 端错配也统一取对齐文本最右 5 个有效列。
- 错配列统计以 Hsp_midline 空格为准，排除 gap 列（q/h 任一侧为 '-'）。
- 该方向判读是本工具最敏感的单点假设：真实数据首次运行后必须人工抽查
  2~3 条命中与网页 BLAST 对照（README「首次运行抽查清单」）。
"""
from __future__ import annotations

import xml.etree.ElementTree as ET

from .models import Hit, Hsp, QueryResult

try:
    from defusedxml import ElementTree as SafeET
    _XML_NS = {"", "http://www.w3.org/1999/xhtml"}
    _parse = SafeET.fromstring
except Exception:  # defusedxml 未装则退回 stdlib（仅本地离线数据，风险可控）
    _parse = ET.fromstring


def parse_blast_xml(xml_text: str, query_len: int) -> QueryResult | None:
    """解析传统 BLAST XML（<BlastOutput> 根）。失败返回 None（非标准结构/空文档）。"""
    if not xml_text or "<BlastOutput" not in xml_text[:200]:
        return None
    try:
        root = _parse(xml_text.encode("utf-8"))
    except Exception:
        return None
    if root.tag != "BlastOutput":
        return None

    qr = QueryResult(
        oligo_id="", layer_id="", target_id="",
        program=_txt(root, "BlastOutput_program"),
        db=_txt(root, "BlastOutput_db"),
        db_len=_int(_txt(root, "BlastOutput_db-len")) or 0,
    )
    # db-len 通常位于 Statistics 节点
    for st in root.iter("Statistics"):
        v = _txt(st, "Statistics_db-len")
        if v:
            qr.db_len = _int(v) or 0

    hits = []
    for it in root.iter("Iteration"):
        for hit_node in it.findall("Iteration_hits/Hit"):
            hit_id = _txt(hit_node, "Hit_id").strip()
            hit_def = _txt(hit_node, "Hit_def").strip()
            if not hit_id:
                continue
            hsps = []
            for hsp in hit_node.findall("Hit_hsps/Hsp"):
                parsed = _parse_hsp(hsp, query_len)
                if parsed is not None:
                    parsed.accession = _clean_acc(hit_id)
                    hsps.append(parsed)
            if hsps:
                hits.append(Hit(accession=_clean_acc(hit_id), hit_def=hit_def, hsps=hsps))
    qr.hits = hits
    return qr


def _parse_hsp(hsp: ET.Element, query_len: int) -> Hsp | None:
    qseq = _txt(hsp, "Hsp_qseq")
    hseq = _txt(hsp, "Hsp_hseq")
    # midline 的含义位就是空格，必须保留首尾空格（见 _txt_align）；
    # 若因此对不齐（XML 文本被缩进等），退回普通 strip 以兼容旧导出器。
    midline = _txt_align(hsp, "Hsp_midline")
    if len(midline) != len(qseq):
        midline = _txt(hsp, "Hsp_midline")
    if not (qseq and hseq and midline) or len(qseq) != len(hseq) or len(midline) != len(qseq):
        return None

    # blastn 方向由 Hsp_hit-frame 决定（Hsp_query-frame 在短序列 blastn 中常为 1）
    frame = _int(_txt(hsp, "Hsp_hit-frame"))
    if frame not in (1, -1):
        return None
    s_from = _int(_txt(hsp, "Hsp_hit-from")) or 1
    s_to = _int(_txt(hsp, "Hsp_hit-to")) or 1
    q_from = _int(_txt(hsp, "Hsp_query-from")) or 1
    q_to = _int(_txt(hsp, "Hsp_query-to")) or 1
    s_lo, s_hi = min(s_from, s_to), max(s_from, s_to)
    q_lo, q_hi = min(q_from, q_to), max(q_from, q_to)
    evalue = _float(_txt(hsp, "Hsp_evalue")) or 0.0

    # 逐列统计有效比对列（gap 排除）与错配（midline 空格）
    valid = [i for i in range(len(qseq)) if qseq[i] != "-" and hseq[i] != "-"]
    mm_cols = [i for i in valid if midline[i] == " "]
    mm_total = len(mm_cols)

    # 3' 端：qseq 永远按 query 5'->3' 书写，3' 端在文本最右，统一取尾部 5 个有效列
    end_valid = [i for i in valid if i >= (valid[-1] - 12)]  # 尾部候选窗
    tail = end_valid[-5:]
    last_col = valid[-1]
    mm_3end = sum(1 for i in tail if midline[i] == " ")
    last_base_ok = bool(tail) and (midline[last_col] != " ")

    # 3' 端覆盖判定：HSP 必须对齐到 query 的 3' 末端（q_to == query_len）
    covers = (q_to == query_len)

    identity = _float(_txt(hsp, "Hsp_identity")) / max(1.0, _float(_txt(hsp, "Hsp_align-len")) or 1.0)

    return Hsp(
        accession="",  # 由外层 parse_blast_xml 回填（同一 Hit 的所有 HSP 共享）
        s_lo=s_lo, s_hi=s_hi,
        dir_plus=(frame == 1),
        anchor3=s_hi if frame == 1 else s_lo,
        mm_total=mm_total, mm_3end=mm_3end,
        last_base_ok=last_base_ok, covers_3end=covers,
        identity=identity, evalue=evalue, midline=midline,
        qseq=qseq, hseq=hseq,
    )


def _clean_acc(hit_id: str) -> str:
    """Hit_id 形如 'gi|123|ref|NC_001.1|' -> 取最后的 accession；无则原样。"""
    if hit_id.startswith("lcl|"):
        return hit_id
    parts = [p for p in hit_id.split("|") if p.strip()]
    if len(parts) >= 3:
        return parts[-1] if parts[-1].split(".")[0].strip() else parts[-2]
    return hit_id


def _txt(node: ET.Element, path: str) -> str:
    el = node.find(path)
    return (el.text or "").strip() if el is not None else ""


def _txt_align(node: ET.Element, path: str) -> str:
    """读取比对文本（midline）：**只**剥掉格式化用的换行/制表，保留空格。

    midline 以空格表示错配，首列或末列错配时该文本就以空格开头/结尾。
    若照常用 .strip() 会把这一位吃掉 -> len(midline) != len(qseq) ->
    `_parse_hsp` 判定为脏数据而**静默丢弃整个 HSP**（症状是该 accession
    显示"无命中"，而不是"3' 末端错配不可延伸"）。
    """
    el = node.find(path)
    return (el.text or "").strip("\r\n\t") if el is not None else ""


def _int(s: str) -> int | None:
    try:
        return int(float(s))
    except (TypeError, ValueError):
        return None


def _float(s: str) -> float | None:
    try:
        return float(s)
    except (TypeError, ValueError):
        return None
