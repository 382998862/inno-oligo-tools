# -*- coding: utf-8 -*-
"""
selftest — 离线自检（不连 NCBI）。

用构造的 blastn XML fixture 全链路验证：
  parser（frame 方向、3' 端错配、末端配对、3' 端覆盖）
  judge（成对几何、探针三要件、去冗余、B 级阈值）

运行：
  python selftest.py          # 退出码 0 = 全过
  POST /api/selftest          # server 内复用同一函数
"""
from __future__ import annotations

import sys

from engine import parse
from engine.judge import evaluate_group_target, make_species_key
from engine.models import (
    VD_CHAIN, VD_NONE, VD_PAIR,
    Hit, Hsp, QueryResult, RunParams,
)

CASES: list[dict] = []  # 每个 {name, fn}


def case(name):
    def deco(fn):
        CASES.append({"name": name, "fn": fn})
        return fn
    return deco


# ---------------------------------------------------------------- XML 构建

def _xml_doc(db: str = "nt", hits_xml: str = "") -> str:
    inner = hits_xml or ""
    return f"""<?xml version="1.0"?>
<BlastOutput>
  <BlastOutput_program>blastn</BlastOutput_program>
  <BlastOutput_version>BLASTN 2.16.0+</BlastOutput_version>
  <BlastOutput_reference>Zheng Zhang et al.</BlastOutput_reference>
  <BlastOutput_db>{db}</BlastOutput_db>
  <BlastOutput_query-ID>query</BlastOutput_query-ID>
  <BlastOutput_iterations>
    <Iteration>
      <Iteration_iter-num>1</Iteration_iter-num>
      <Iteration_query-ID>query</Iteration_query-ID>
      <Iteration_hits>{inner}</Iteration_hits>
      <Iteration_stat>
        <Statistics><Statistics_db-num>1</Statistics_db-num><Statistics_db-len>10000</Statistics_db-len></Statistics>
      </Iteration_stat>
    </Iteration>
  </BlastOutput_iterations>
</BlastOutput>"""


def _hit_xml(acc: str, hit_def: str, hsps_xml: str) -> str:
    return f"""<Hit>
  <Hit_num>1</Hit_num>
  <Hit_id>gi|1|ref|{acc}|</Hit_id>
  <Hit_def>{hit_def}</Hit_def>
  <Hit_accession>{acc}</Hit_accession>
  <Hit_len>10000</Hit_len>
  <Hit_hsps>{hsps_xml}</Hit_hsps>
</Hit>"""


def _hsp_xml(q_from: int, q_to: int, s_from: int, s_to: int, frame: int,
             qseq: str, mism: list[int], evalue: str = "1e-8",
             hit_len_delta: int = 0, gaps: list[int] | None = None) -> str:
    """hseq = qseq 除 mism 位置外相同；midline 自动（空格=错配）。

    gaps：在下标处插入一个 GAP 列（hseq 侧为 '-'，qseq 侧补一个碱基），
    用于验证"GAP 与错配是两条独立轴"的过滤语义。列插入后 align-len 变长，
    但 Hsp_mism 计数仍只统计有效比对列上的替换（与 parse.py 口径一致）。
    """
    hseq = list(qseq)
    for i in mism:
        if 0 <= i < len(qseq):
            hseq[i] = "G" if qseq[i] != "G" else "A"
    qs, hs = list(qseq), hseq
    n_gap = 0
    for i in sorted(gaps or [], reverse=True):     # 倒序插入，避免下标漂移
        if 0 <= i < len(qs):
            qs.insert(i, qs[i])                     # query 侧多一个碱基（悬空列）
            hs.insert(i, "-")
            n_gap += 1
    q_al, h_al = "".join(qs), "".join(hs)
    matched = sum(1 for i in range(len(q_al))
                  if q_al[i] == h_al[i] and h_al[i] != "-")
    midline = "".join(" " if (q_al[i] != h_al[i] or h_al[i] == "-") else "|"
                      for i in range(len(q_al)))
    return f"""<Hsp>
  <Hsp_num>1</Hsp_num>
  <Hsp_query-from>{q_from}</Hsp_query-from>
  <Hsp_query-to>{q_to}</Hsp_query-to>
  <Hsp_hit-from>{s_from}</Hsp_hit-from>
  <Hsp_hit-to>{s_to}</Hsp_hit-to>
  <Hsp_hit-frame>{frame}</Hsp_hit-frame>
  <Hsp_identity>{matched}</Hsp_identity>
  <Hsp_positive>{matched}</Hsp_positive>
  <Hsp_gaps>{n_gap}</Hsp_gaps>
  <Hsp_align-len>{len(q_al)}</Hsp_align-len>
  <Hsp_qseq>{q_al}</Hsp_qseq>
  <Hsp_hseq>{h_al}</Hsp_hseq>
  <Hsp_midline>{midline}</Hsp_midline>
  <Hsp_evalue>{evalue}</Hsp_evalue>
</Hsp>"""


QF = "ACGTTGCAACGTTAACGTTG"   # 20 nt 正向引物
QR = "TTGCAACGTTGCAACGTTGC"   # 20 nt 反向引物(占位，方向由 frame 表达)
QP = "CGTTGCAACGTTAACGTT"     # 18 nt 探针占位
P = RunParams()               # 默认参数（B 级阈值）


def _parse_one(xml_text: str, qlen: int) -> QueryResult:
    qr = parse.parse_blast_xml(xml_text, qlen)
    assert qr is not None, "XML 解析失败"
    return qr


# ---------------------------------------------------------------- 正例 fixture

def _chain_fixture() -> dict[str, QueryResult]:
    """F plus@100-119(2错配,3'端5列内2个) / R minus anchor250 / P minus anchor170。
    构造模板: F 3' 端 anchor=119; est=250-119+20=151; P 区间[170,187] 落在扩增子内。
    注意：qseq 永远按 query 5'->3' 书写，3' 端在文本右端；反向命中的 3' 端错配
    也取文本右端（不再因 frame 而取左端）。
    """
    f_xml = _xml_doc(hits_xml=_hit_xml("NC_AAA.1", "PaBV-1 strain BJ", _hsp_xml(
        1, 20, 100, 119, 1, QF, mism=[15, 17])))        # 3' 端(右端)内 2 错配
    r_xml = _xml_doc(hits_xml=_hit_xml("NC_AAA.1", "PaBV-1 strain BJ", _hsp_xml(
        1, 20, 269, 250, -1, QR, mism=[15, 17])))        # hit-frame=-1; 3' 端错配同样在右端
    p_xml = _xml_doc(hits_xml=_hit_xml("NC_AAA.1", "PaBV-1 strain BJ", _hsp_xml(
        1, 18, 188, 171, -1, QP, mism=[])))
    return {
        "F": _parse_one(f_xml, len(QF)),
        "R": _parse_one(r_xml, len(QR)),
        "P": _parse_one(p_xml, len(QP)),
    }


def _same_dir_fixture() -> dict[str, QueryResult]:
    """R 也 frame=1(同向) -> 不成对。"""
    f_xml = _xml_doc(hits_xml=_hit_xml("NC_BBB.1", "PaBV-2 strain SH", _hsp_xml(
        1, 20, 100, 119, 1, QF, mism=[])))
    r_xml = _xml_doc(hits_xml=_hit_xml("NC_BBB.1", "PaBV-2 strain SH", _hsp_xml(
        1, 20, 250, 269, 1, QR, mism=[])))
    return {"F": _parse_one(f_xml, len(QF)), "R": _parse_one(r_xml, len(QR)), "P": None}


def _not_converging_fixture() -> dict[str, QueryResult]:
    """R minus anchor3=80 < F plus anchor3=119 -> 3' 端背向。"""
    f_xml = _xml_doc(hits_xml=_hit_xml("NC_CCC.1", "AdV strain", _hsp_xml(
        1, 20, 100, 119, 1, QF, mism=[])))
    r_xml = _xml_doc(hits_xml=_hit_xml("NC_CCC.1", "AdV strain", _hsp_xml(
        1, 20, 99, 80, -1, QR, mism=[])))
    return {"F": _parse_one(f_xml, len(QF)), "R": _parse_one(r_xml, len(QR)), "P": None}


def _too_many_3mm_fixture() -> dict[str, QueryResult]:
    """R 3' 端(文本右端 idx15..19) 3 个错配 > mm_3end_max=2 -> 不可延伸。"""
    f_xml = _xml_doc(hits_xml=_hit_xml("NC_DDD.1", "AdV strain2", _hsp_xml(
        1, 20, 100, 119, 1, QF, mism=[])))
    r_xml = _xml_doc(hits_xml=_hit_xml("NC_DDD.1", "AdV strain2", _hsp_xml(
        1, 20, 269, 250, -1, QR, mism=[15, 17, 19])))
    return {"F": _parse_one(f_xml, len(QF)), "R": _parse_one(r_xml, len(QR)), "P": None}


def _dedup_fixture() -> dict[str, QueryResult]:
    """两个 accession / 相似描述 -> 去冗余为 1 簇；P 无 -> verdict=primer_pair。"""
    def one(acc: str, label: str, f_at: int, r_at: int) -> str:
        return _xml_doc(hits_xml=_hit_xml(acc, label, _hsp_xml(1, 20, f_at, f_at + 19, 1, QF, mism=[]))
                        + _hit_xml(acc, label, _hsp_xml(1, 20, r_at + 19, r_at, -1, QR, mism=[])))
    # 注意 _xml_doc 拼接两个 hit；用单独构建：
    fx = one("NC_EEE.1", "PaBV-1 strain BJ isolate a", 100, 250)
    fx2 = one("NC_FFF.1", "PaBV-1 strain BJ isolate b", 200, 350)
    # 重新构建：上面 one() 只含单个 hit 的 F 侧；需要 F result 含两条 hit，R result 含两条 hit
    def f_res():
        doc = _xml_doc(hits_xml=(
            _hit_xml("NC_EEE.1", "PaBV-1 strain BJ", _hsp_xml(1, 20, 100, 119, 1, QF, mism=[]))
            + _hit_xml("NC_FFF.1", "PaBV-1 strain BJ", _hsp_xml(1, 20, 200, 219, 1, QF, mism=[]))
        ))
        return _parse_one(doc, len(QF))

    def r_res():
        doc = _xml_doc(hits_xml=(
            _hit_xml("NC_EEE.1", "PaBV-1 strain BJ", _hsp_xml(1, 20, 269, 250, -1, QR, mism=[]))
            + _hit_xml("NC_FFF.1", "PaBV-1 strain BJ", _hsp_xml(1, 20, 369, 350, -1, QR, mism=[]))
        ))
        return _parse_one(doc, len(QR))
    return {"F": f_res(), "R": r_res(), "P": None}


# ---------------------------------------------------------------- 用例

@case("parser: frame=1 正向全长命中")
def t_parser_f():
    qr = _chain_fixture()["F"]
    h = qr.hits[0]
    hsp = h.hsps[0]
    assert h.accession == "NC_AAA.1", h.accession
    assert hsp.dir_plus is True
    assert hsp.s_lo == 100 and hsp.s_hi == 119
    assert hsp.anchor3 == 119, hsp.anchor3
    assert hsp.covers_3end is True
    assert hsp.mm_total == 2, hsp.mm_total
    assert hsp.mm_3end == 2, hsp.mm_3end
    assert hsp.last_base_ok is True
    assert qr.db == "nt" and qr.db_len == 10000


@case("parser: frame=-1 反向命中(3' 端取文本右端)")
def t_parser_r():
    qr = _chain_fixture()["R"]
    hsp = qr.hits[0].hsps[0]
    assert hsp.dir_plus is False
    assert hsp.anchor3 == 250, hsp.anchor3
    assert hsp.covers_3end is True
    assert hsp.mm_3end == 2, hsp.mm_3end  # 右端 idx15,17
    assert hsp.last_base_ok is True


@case("judge: 成对+探针齐备 -> signal_chain")
def t_judge_chain():
    v = evaluate_group_target("PaBV-1-1", True, _chain_fixture(),
                              {"F": QF, "R": QR, "P": QP}, P,
                              layer_id="R2", target_id="t1", target_label="Orthobornavirus")
    assert v.verdict == VD_CHAIN, v.verdict
    assert len(v.candidates) == 1
    c = v.candidates[0]
    assert c.probe_ok is True and c.amp_span_est == 151, c


@case("judge: 同向命中不构成扩增子")
def t_judge_same_dir():
    v = evaluate_group_target("PaBV-1-2", True, _same_dir_fixture(),
                              {"F": QF, "R": QR}, P)
    assert v.verdict == VD_NONE, v.verdict


@case("judge: 3' 端背向不构成扩增子")
def t_judge_not_converging():
    v = evaluate_group_target("PaBV-1-3", True, _not_converging_fixture(),
                              {"F": QF, "R": QR}, P)
    assert v.verdict == VD_NONE, v.verdict


@case("parser: 首列/末列错配不被丢弃（midline 首尾空格语义）")
def t_parser_edge_mismatch():
    """midline 用空格表示错配，首列/末列错配时文本以空格开头/结尾。

    历史 bug：读取 midline 时用 .strip() 会吃掉这一位 -> 长度对不上 ->
    整个 HSP 被静默丢弃，现象是该 accession 变成"无命中"而非"末端错配"。
    """
    qr = _parse_one(_xml_doc(hits_xml=_hit_xml("NC_HHH.1", "edge", _hsp_xml(
        1, 20, 100, 119, 1, QF, mism=[0]))), len(QF))
    assert len(qr.hits) == 1, "首列错配的 HSP 被丢弃"
    h = qr.hits[0].hsps[0]
    assert h.mm_total == 1 and len(h.midline) == len(h.qseq) == 20, (h.mm_total, h.midline)
    # 末列错配：既不能丢 HSP，也必须正确判 last_base_ok=False
    qr = _parse_one(_xml_doc(hits_xml=_hit_xml("NC_III.1", "edge", _hsp_xml(
        1, 20, 100, 119, 1, QF, mism=[19]))), len(QF))
    assert len(qr.hits) == 1, "末列错配的 HSP 被丢弃"
    h = qr.hits[0].hsps[0]
    assert h.mm_total == 1 and h.mm_3end == 1 and h.last_base_ok is False, h


@case("judge: 3' 端错配超限 -> 不可延伸")
def t_judge_3mm():
    v = evaluate_group_target("PaBV-1-6", True, _too_many_3mm_fixture(),
                              {"F": QF, "R": QR}, P)
    assert v.verdict == VD_NONE, v.verdict


@case("judge: 去冗余按毒株描述聚簇 -> primer_pair")
def t_judge_dedup():
    v = evaluate_group_target("PaBV-1-7", True, _dedup_fixture(),
                              {"F": QF, "R": QR}, P)
    assert v.verdict == VD_PAIR, v.verdict
    assert len(v.candidates) == 1, [c.accession for c in v.candidates]
    assert "去冗余" in v.candidates[0].note


@case("judge: 非探针通道引物对成立即构成信号提示")
def t_judge_dye_channel():
    f_xml = _xml_doc(hits_xml=_hit_xml("NC_GGG.1", "some virus", _hsp_xml(
        1, 20, 100, 119, 1, QF, mism=[])))
    r_xml = _xml_doc(hits_xml=_hit_xml("NC_GGG.1", "some virus", _hsp_xml(
        1, 20, 269, 250, -1, QR, mism=[])))
    res = {"F": _parse_one(f_xml, len(QF)), "R": _parse_one(r_xml, len(QR)), "P": None}
    v = evaluate_group_target("bi-Z", False, res, {"F": QF, "R": QR}, P)
    assert v.verdict == VD_PAIR and v.needs_wetlab, v.verdict


@case("species_key: 学名提取与 isolate/种级归并")
def t_species_key():
    sk = make_species_key
    # 同种不同 isolate / strain -> 同键（跨 GenBank/RefSeq 条目归并）
    assert sk("Psittaciform 1 orthobornavirus isolate X, complete genome") == "psittaciform 1 orthobornavirus"
    assert sk("Psittaciform 1 orthobornavirus strain Y, complete genome") == "psittaciform 1 orthobornavirus"
    # 同属不同种（ICTV 种名序号不同）-> 键不同
    assert sk("Psittaciform 2 orthobornavirus isolate Z, complete genome") == "psittaciform 2 orthobornavirus"
    assert sk("Psittaciform 1 orthobornavirus isolate X, complete genome") != sk("Psittaciform 2 orthobornavirus isolate Z, complete genome")
    # 无 isolate 后缀的纯种名条目 -> 与带 isolate 版本同键
    assert sk("Psittaciform 1 orthobornavirus") == sk("Psittaciform 1 orthobornavirus isolate X, complete genome")
    # 括注株名 + segment 结构词剥除，只留种名
    assert sk("Influenza A virus (A/California/07/2009(H1N1)) segment 4 hemagglutinin (HA) gene") == "influenza a virus"
    # 宿主染色体条目
    assert sk("Homo sapiens chromosome 1, GRCh38 primary assembly") == "homo sapiens"
    # mock 演示虚构学名：isolate A / strain B 归并、与种 2 分开
    assert sk("Mock-Orthobornavirus 1 isolate A, complete genome") == "mock orthobornavirus 1"
    assert sk("Mock-Orthobornavirus 1 strain B, complete genome") == sk("Mock-Orthobornavirus 1 isolate A, complete genome")
    assert sk("Mock-Orthobornavirus 1 isolate A, complete genome") != sk("Mock-Orthobornavirus 2 strain C, complete genome")
    # 非学名缩写 def 无噪声词截断时保留原文（下限保护）
    assert sk("PaBV-1 strain BJ") == "pabv 1"


@case("drill: 扩增子跨距口径（与 judge 成对判定同式）")
def t_amp_span():
    """扩增长度是下钻报告的展示字段，必须与 judge 的成对几何完全一致，故单独锁定。"""
    from engine.drill import _amp_span, _amp_stats
    lens = {"F": 20, "R": 20, "P": 23}
    f = {"start": 100, "end": 119, "dir_plus": True, "anchor3": 119}
    r = {"start": 300, "end": 319, "dir_plus": False, "anchor3": 300}
    a = _amp_span(f, r, lens)
    # est = minus.anchor3 − plus.anchor3 + plus 全长；区间左端 = plus.anchor3 − 全长 + 1
    assert a and a["est"] == 300 - 119 + 20 == 201, a
    assert a["lo"] == 119 - 20 + 1 == 100 and a["hi"] == 300, a
    assert a["plus_role"] == "F" and a["minus_role"] == "R", a
    # 3' 端未相向（plus.anchor3 >= minus.anchor3）-> 不成对
    assert _amp_span(dict(f, anchor3=400), r, lens) is None
    # 两结合区重叠（plus.s_hi >= minus.s_lo）-> 不成对
    assert _amp_span(f, dict(r, start=110, anchor3=110), lens) is None
    # 同向（两条都是 plus）-> 无 minus，不成对
    assert _amp_span(f, dict(r, dir_plus=True), lens) is None
    # 缺任一侧 -> 不成对
    assert _amp_span(f, None, lens) is None
    assert _amp_span(None, r, lens) is None
    # 统计：忽略不成对项，偶数取中间两值均值
    assert _amp_stats([{"amp": {"est": 100}}, {"amp": {"est": 300}},
                       {"amp": {"est": 200}}, {"amp": None}]) == \
        {"n": 3, "min": 100, "max": 300, "median": 200}
    assert _amp_stats([{"amp": {"est": 100}}, {"amp": {"est": 200}}])["median"] == 150
    assert _amp_stats([]) is None and _amp_stats([{}, {}]) is None


def _chain_fixture_ex(f_mism=None, f_gaps=None, p_mism=None, p_gaps=None) -> dict[str, QueryResult]:
    """_chain_fixture 的可调版本：给 F / P 注入错配或 GAP 列。

    几何与 _chain_fixture 完全一致（F plus@100-119 · R minus anchor250 · P minus@171-188），
    只改比对质量，用于验证"引物阈值 / 探针阈值两套独立"与"GAP 是独立轴"。
    """
    f_xml = _xml_doc(hits_xml=_hit_xml("NC_AAA.1", "PaBV-1 strain BJ", _hsp_xml(
        1, 20, 100, 119, 1, QF, mism=f_mism or [], gaps=f_gaps or [])))
    r_xml = _xml_doc(hits_xml=_hit_xml("NC_AAA.1", "PaBV-1 strain BJ", _hsp_xml(
        1, 20, 269, 250, -1, QR, mism=[])))
    p_xml = _xml_doc(hits_xml=_hit_xml("NC_AAA.1", "PaBV-1 strain BJ", _hsp_xml(
        1, 18, 188, 171, -1, QP, mism=p_mism or [], gaps=p_gaps or [])))
    return {
        "F": _parse_one(f_xml, len(QF)),
        "R": _parse_one(r_xml, len(QR)),
        "P": _parse_one(p_xml, len(QP)),
    }


@case("judge: 引物/探针阈值互不串门（各放宽一套只影响各自角色）")
def t_judge_two_threshold_sets():
    fx = _chain_fixture_ex(f_mism=[0, 1, 2, 3], p_mism=[0, 1, 2, 3])  # F、P 各 4 错配 > 默认 3
    seqs = {"F": QF, "R": QR, "P": QP}
    assert evaluate_group_target("G", True, fx, seqs, P).verdict == VD_NONE
    # 只放宽"引物"阈值 -> 引物过了、探针仍被拦 => 引物对可扩
    v1 = evaluate_group_target("G", True, fx, seqs, RunParams(mm_total_max=4))
    assert v1.verdict == VD_PAIR, v1.verdict
    # 只放宽"探针"阈值 -> 探针过了但引物仍被拦 => 不成扩增子
    v2 = evaluate_group_target("G", True, fx, seqs, RunParams(probe_mm_total_max=4))
    assert v2.verdict == VD_NONE, v2.verdict
    # 两套都放宽 -> 齐备
    v3 = evaluate_group_target("G", True, fx, seqs,
                               RunParams(mm_total_max=4, probe_mm_total_max=4))
    assert v3.verdict == VD_CHAIN, v3.verdict


@case("judge: GAP 是独立轴（引物 gap_max 与探针 probe_gap_max 各自生效）")
def t_judge_gap_max():
    seqs = {"F": QF, "R": QR, "P": QP}
    # 引物侧 1 个 GAP 列：默认 gap_max=1 通过；收紧到 0 -> F 被拦，不成对
    fx = _chain_fixture_ex(f_gaps=[5])
    assert evaluate_group_target("G", True, fx, seqs, P).verdict == VD_CHAIN
    assert evaluate_group_target("G", True, fx, seqs, RunParams(gap_max=0)).verdict == VD_NONE
    # 探针侧 1 个 GAP 列：默认 probe_gap_max=1 通过；收紧到 0 -> 退为引物对可扩（引物不受影响）
    fp = _chain_fixture_ex(p_gaps=[5])
    assert evaluate_group_target("G", True, fp, seqs, P).verdict == VD_CHAIN
    assert evaluate_group_target("G", True, fp, seqs,
                                 RunParams(probe_gap_max=0)).verdict == VD_PAIR
    # GAP 不计入错配总数（parse 口径）：带 1 个 GAP 的探针 mm_total 仍是 0
    hsp = fp["P"].hits[0].hsps[0]
    assert (hsp.n_gap, hsp.mm_total) == (1, 0), (hsp.n_gap, hsp.mm_total)


@case("drill: 合格筛选按「引物/探针」两套阈值分档")
def t_drill_qualify_limits():
    from engine.drill import _qualify
    base = {"f": {"dir_plus": True, "anchor3": 119, "mm": 0, "gaps": 0},
            "r": {"dir_plus": False, "anchor3": 250, "mm": 0, "gaps": 0},
            "p": {"start": 171, "end": 188, "mm": 0, "gaps": 0}}
    plim = {"mm_total": 3, "gap": 1}
    qlim = {"mm_total": 3, "gap": 1}
    assert _qualify(base, plim, qlim) == (True, "")
    # 引物错配超限：报具体角色与实际阈值
    assert _qualify({**base, "f": {**base["f"], "mm": 4}}, plim, qlim) == (False, "F 错配 4 > 3")
    # 探针错配超限：用探针阈值判定
    assert _qualify({**base, "p": {**base["p"], "mm": 4}}, plim, qlim) == (False, "P 错配 4 > 3")
    # 探针 GAP 与引物 GAP 走各自的上限
    assert _qualify({**base, "p": {**base["p"], "gaps": 1}}, plim,
                    {"mm_total": 3, "gap": 0}) == (False, "P GAP 1 > 0")
    assert _qualify({**base, "f": {**base["f"], "gaps": 2}}, plim, qlim) == (False, "F GAP 2 > 1")
    # 几何/命中缺失类拒绝优先于阈值
    assert _qualify({**base, "p": None}, plim, qlim) == (False, "P 无命中")
    assert _qualify({**base, "r": {**base["r"], "dir_plus": True}}, plim, qlim) == (False, "R 非反向命中")


def run() -> dict:
    results = []
    for c in CASES:
        try:
            c["fn"]()
            results.append({"name": c["name"], "passed": True})
        except Exception as e:
            results.append({"name": c["name"], "passed": False, "error": f"{type(e).__name__}: {e}"})
    return {"ok": all(r["passed"] for r in results), "cases": results}


def main():
    res = run()
    print("=" * 60)
    for r in res["cases"]:
        mark = "PASS" if r["passed"] else "FAIL"
        print(f"  [{mark}] {r['name']}" + ("" if r["passed"] else f"  -> {r.get('error')}"))
    print("=" * 60)
    print("全部通过" if res["ok"] else "存在失败用例")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
