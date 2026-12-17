# -*- coding: utf-8 -*-
"""
engine.drill — 单格下钻报告数据（"模板式"深度视图）。

矩阵报告给的是广度（哪些格命中），本模块给的是某个 (检测组 × 靶标) 格的深度：
  引物芯片 -> KPI -> 按宿主/谱系分组汇总 -> 逐株逐位点错配 ->
  F/R 错配单倍型聚类 -> 规则生成的结论建议。

数据来源：该格 F/R/P 三条 job 的 parsed 结果（`Hsp.qseq/hseq/midline` 逐位点对齐）
        + `engine.taxonomy` 的 accession 分类/宿主注释。

⚠️ 语义边界（与输出一并展示，勿省略）
  - 分组键 = NCBI taxonomy 的**属**（genus），退化到科/种；宿主来自 nuccore
    esummary 的 host 字段。二者都是"该 accession 的分类位置"，不是实验宿主定论。
  - 逐位点块按引物 5'->3' 各位展示；HSP 若未覆盖引物全长，起止位为近似推断。
  - 判定沿用 judge（成对几何 + 探针三要件），本模块不另立判据。
"""
from __future__ import annotations

import os

from . import judge, taxonomy
from .models import ROLE_F, ROLE_P, ROLE_R, RunParams, ST_DONE

_ROLES = (ROLE_F, ROLE_R, ROLE_P)


# ---------------------------------------------------------------- 对外入口


def build_drill(store, group: str, layer_id: str, target_id: str,
                top_n: int = 300, annotate: bool = True,
                cache_path: str = "") -> dict:
    """单格下钻报告。

    cache_path：taxid 注释缓存文件路径。多用户改造后由 server 传入**用户级**
    缓存路径（data/users/<uid>/taxonomy_cache.json），避免每个任务目录各存一份、
    重复请求 NCBI taxonomy。为空时退化为 store.root 下（兼容旧行为）。
    """
    cfg = store.load_config()
    run = store.load_run()
    jobs = store.load_jobs()
    params = RunParams.from_dict({**RunParams().as_dict(), **(cfg.get("params") or {})})
    if run.get("params"):
        params = RunParams.from_dict({**params.as_dict(), **run["params"]})

    oligos = cfg.get("oligos", [])
    layers = cfg.get("layers", [])

    # ---- 该组引物
    role_seq: dict[str, str] = {}
    role_note: dict[str, str] = {}
    channel_probe = True
    for d in oligos:
        if d.get("group") != group:
            continue
        r = d.get("role", "")
        role_seq[r] = (d.get("seq") or "").upper().replace("U", "T").strip()
        role_note[r] = d.get("note", "")
        channel_probe = bool(d.get("channel_probe", True))
    if not role_seq:
        return {"ok": False, "error": f"配置中不存在检测组「{group}」"}

    # ---- 层/靶标展示名（配置优先；配置后来改过导致对不上时，回退到任务里存的
    #      target_label，保证历史任务的下钻仍显示正确靶标名而不是裸 id）
    layer_name, target_label = layer_id, target_id
    matched = False
    for ld in layers:
        if ld.get("id") == layer_id:
            layer_name = ld.get("name") or layer_id
            for t in ld.get("taxons", []):
                if t.get("id") == target_id:
                    target_label = f"{t.get('label')} (txid {t.get('txid')})"
                    matched = True
    if not matched:
        for j in jobs:
            if j.layer_id == layer_id and j.target_id == target_id and j.target_label:
                target_label = j.target_label
                break

    # ---- 该格 F/R/P 任务与结果
    idx = {}
    for j in jobs:
        if j.group == group and j.layer_id == layer_id and j.target_id == target_id:
            idx[j.role] = j
    results = {r: (idx[r].result if (r in idx and idx[r].status == ST_DONE) else None)
               for r in _ROLES}
    if results.get("F") is None and results.get("R") is None:
        return {"ok": False, "error": "该格尚无 F/R 检索结果（未运行、未完成或失败）"}

    maps = {r: {h.accession: h for h in (results[r].hits if results[r] else [])}
            for r in _ROLES}
    accs = sorted(set(maps[ROLE_F]) | set(maps[ROLE_R]) | set(maps[ROLE_P]))

    hits_def: dict[str, str] = {}
    for r in _ROLES:
        for a, h in maps[r].items():
            hits_def.setdefault(a, h.hit_def)

    # ---- taxonomy 注释（宿主/谱系）
    tax: dict = {}
    if annotate and accs:
        tax = taxonomy.annotate_accessions(
            accs, cache_path=cache_path or os.path.join(store.root, "taxonomy_cache.json"), defs=hits_def)

    # ---- 复用 judge 的成对/探针判定（口径与矩阵一致）
    v = judge.evaluate_group_target(
        group, channel_probe, results, role_seq, params,
        layer_id=layer_id, target_id=target_id, target_label=target_label)
    pair_accs = {c.accession for c in v.candidates}
    chain_accs = {c.accession for c in v.candidates if c.probe_ok}

    # ---- 逐株
    # 各引物链长度：既供扩增子跨距（est 需 plus 侧全长），也供 _fig_row 逐位点补齐
    lens = {k: len(v) for k, v in role_seq.items() if v}
    strains = []
    for acc in accs:
        t = tax.get(acc) or {}
        f = _side(_best_hsp(maps[ROLE_F].get(acc)), role_seq.get(ROLE_F, ""))
        rr = _side(_best_hsp(maps[ROLE_R].get(acc)), role_seq.get(ROLE_R, ""))
        pp = _side(_best_hsp(maps[ROLE_P].get(acc)), role_seq.get(ROLE_P, "")) if role_seq.get(ROLE_P) else None
        rec = {
            "accession": acc,
            "hit_def": hits_def.get(acc, ""),
            "host": t.get("host", ""),
            "tax_group": t.get("group_key", "未注释"),
            "sci_name": t.get("sci_name", ""),
            "rank": t.get("rank", ""),
            "tax_source": t.get("source", ""),
            "f": f, "r": rr, "p": pp,
            "amp": _amp_span(f, rr, lens),
            "mm_f": (f or {}).get("mm", -1),
            "mm_r": (rr or {}).get("mm", -1),
            "is_pair": acc in pair_accs,
            "is_chain": acc in chain_accs,
        }
        rec["mm_sum"] = (max(rec["mm_f"], 0) + max(rec["mm_r"], 0))
        rec["verdict"] = _strain_verdict(rec)
        strains.append(rec)

    # ---- 分组汇总（宿主 + 谱系）
    groups = _group_summary(strains)

    # ---- KPI
    n = len(strains)
    n_perfect = sum(1 for s in strains if s["verdict"] == "perfect")
    n_f_mm = sum(1 for s in strains if s["mm_f"] > 0)
    n_r_mm = sum(1 for s in strains if s["mm_r"] > 0)
    n_pair = sum(1 for s in strains if s["is_pair"])
    n_chain = sum(1 for s in strains if s["is_chain"])

    # ---- 合格序列筛选（供"引物/探针位置图谱"）
    # 口径：F/R/P 三者齐备且方向正确（F 正向、R 反向）· 探针整体落在 F 3'端与 R 3'端之间 ·
    # F/R 按**引物阈值**、P 按**探针阈值**（错配与 GAP 两轴独立）——
    # 阈值全部取自「检索与判定参数」，与 judge 的成对/三要件判定同源，改参数即改输出。
    plim, qlim = params.limits(False), params.limits(True)
    qualified: list = []
    rejects: dict = {}
    for s in strains:
        ok, why = _qualify(s, plim, qlim)
        if ok:
            qualified.append(s)
        else:
            rejects[why] = rejects.get(why, 0) + 1

    # ---- 单倍型聚类
    f_hap = _haplotypes(strains, "f")
    r_hap = _haplotypes(strains, "r")
    p_hap = _haplotypes(strains, "p")

    # ---- 排序 + 截断（错配多者优先展示）
    strains.sort(key=lambda s: (-s["mm_sum"], s["tax_group"], s["accession"]))
    total = len(strains)
    shown = strains[:top_n] if top_n and total > top_n else strains

    tax_sources = sorted({s["tax_source"] for s in strains if s["tax_source"]})
    return {
        "ok": True,
        "meta": {
            "group": group,
            "layer_id": layer_id, "layer": layer_name,
            "target_id": target_id, "target": target_label,
            "channel_probe": channel_probe,
            "verdict": v.verdict,
            "verdict_summary": v.summary,
            "generated_at": _now(),
            "started_at": run.get("started_at", ""),
            "channel": run.get("channel") or "ncbi",
            "params": params.as_dict(),
            "n_strains": total, "n_shown": len(shown), "truncated": total > len(shown),
            "taxonomy_sources": tax_sources,
        },
        "primers": {
            "F": {"seq": role_seq.get(ROLE_F, ""), "note": role_note.get(ROLE_F, "")},
            "R": {"seq": role_seq.get(ROLE_R, ""), "note": role_note.get(ROLE_R, "")},
            "P": {"seq": role_seq.get(ROLE_P, ""), "note": role_note.get(ROLE_P, "")},
        },
        "kpis": {
            "n_strains": n, "n_perfect": n_perfect,
            "n_f_mm": n_f_mm, "n_r_mm": n_r_mm,
            "n_pair": n_pair, "n_chain": n_chain,
        },
        "groups": groups,
        "qualified": [_fig_row(s, lens) for s in qualified[:top_n]],
        "qualified_meta": {
            "n_total": n,
            "n_qualified": len(qualified),
            "n_drawn": min(len(qualified), top_n),
            "limits_primer": plim,
            "limits_probe": qlim,
            "amp_stats": _amp_stats(qualified),
            "criteria": _criteria(plim, qlim),
            "rejects": rejects,
        },
        "strains": [_slim(s) for s in shown],
        "f_haplotypes": f_hap,
        "p_haplotypes": p_hap,
        "r_haplotypes": r_hap,
        "conclusion": _conclusion(strains, groups, v, channel_probe),
    }


# ---------------------------------------------------------------- 内部实现


def _best_hsp(hit):
    """同一 accession 选一条"最能说明问题"的 HSP：先要覆盖 3' 端，再错配最少。"""
    if hit is None or not hit.hsps:
        return None
    return sorted(hit.hsps, key=lambda h: (not h.covers_3end, h.mm_total, h.mm_3end))[0]


def _side(hsp, primer_seq: str) -> dict | None:
    if hsp is None:
        return None
    blocks, pattern = _blocks(hsp, primer_seq)
    return {
        "start": hsp.s_lo, "end": hsp.s_hi, "dir_plus": bool(hsp.dir_plus),
        "anchor3": hsp.anchor3,
        "mm": hsp.mm_total, "mm3": hsp.mm_3end,
        "identity": round(hsp.identity, 3), "covers3": bool(hsp.covers_3end),
        "blocks": blocks, "pattern": pattern,
        "gaps": _count_gaps(hsp),
    }


def _amp_span(f: dict | None, r: dict | None, lens: dict) -> dict | None:
    """扩增子跨距 —— 与 judge.py 成对判定**完全同口径**的近似值。

    judge 的语义（勿改动，改则与矩阵判定脱节）：
      plus  = dir_plus 为真的 HSP；minus = 反向 HSP
      条件：plus.anchor3 < minus.anchor3（3' 端相向）
            且 plus.s_hi < minus.s_lo（两结合区不重叠）
      est   = minus.anchor3 - plus.anchor3 + plus_len
      区间  = [plus.anchor3 - plus_len + 1, minus.anchor3]
    其中 plus_len 为 plus 一侧引物全长；HSP 未覆盖引物全长时 est 偏小（近似）。

    本函数只做几何计算，**不施加 amp_min/amp_max 过滤**：明细表要如实展示每条
    命中序列的跨距，是否落在设计范围内属判定层（judge）的职责，不在此处重复裁剪。
    不成对（方向不相向 / 结合区重叠 / 缺一条）时返回 None，前端显示 "—"。
    """
    events = [("F", f), ("R", r)]
    pluses = [(role, sd) for role, sd in events if sd and sd.get("dir_plus")]
    minuses = [(role, sd) for role, sd in events if sd and not sd.get("dir_plus")]
    for prole, phsp in pluses:
        for mrole, mhsp in minuses:
            if phsp["anchor3"] >= mhsp["anchor3"]:
                continue                    # 3' 端未相向 -> 不成扩增子
            if phsp["end"] >= mhsp["start"]:
                continue                    # 两结合区重叠 -> 实为同一区段两个方向，不计
            plus_len = lens.get(prole) or 0
            return {
                "est": mhsp["anchor3"] - phsp["anchor3"] + plus_len,
                "lo": phsp["anchor3"] - plus_len + 1,
                "hi": mhsp["anchor3"],
                "plus_len": plus_len,
                "plus_role": prole, "minus_role": mrole,
            }
    return None


def _amp_stats(strains: list) -> dict | None:
    """合格序列的扩增长度分布（供图谱标题一眼看全貌）。"""
    vals = sorted(est for est in
                  ((s.get("amp") or {}).get("est") for s in strains)
                  if isinstance(est, int))
    n = len(vals)
    if not n:
        return None
    med = vals[n // 2] if n % 2 else round((vals[n // 2 - 1] + vals[n // 2]) / 2)
    return {"n": n, "min": vals[0], "max": vals[-1], "median": med}


def _count_gaps(hsp) -> int:
    """对齐文本里的 gap 列数（qseq / hseq 任一侧为 '-' 记一列）。

    口径与 judge 一致：统一走 `Hsp.n_gap`，避免两处各写一份计数逻辑。
    """
    return hsp.n_gap


def _blocks(hsp, primer_seq: str) -> tuple[list, str]:
    """把 HSP 对齐文本转成"引物每位"的块列表 + 模式串。

    模式串：'.' = 该位与模板一致；字母 = 模板实际碱基（错配）；' ' = 未覆盖。
    HSP 未覆盖引物全长时按 3' 覆盖标志近似推断起始位（并在报告中标注为近似）。
    """
    qseq, hseq, mid = hsp.qseq, hsp.hseq, hsp.midline
    n = len(primer_seq)
    if not (qseq and mid) or len(mid) < len(qseq):
        return [], ""
    if not n:
        n = len(qseq)

    nongap = sum(1 for c in qseq if c != "-")
    if nongap >= n:
        start_pos = 1
    elif hsp.covers_3end:
        start_pos = n - nongap + 1
    else:
        start_pos = 1

    blocks, pat = [], [" "] * n
    qpos = start_pos - 1
    for i in range(len(qseq)):
        if qseq[i] == "-":
            continue                      # 引物在该列为插入，不占位点
        qpos += 1
        is_mm = (mid[i] == " ")
        hb = hseq[i] if i < len(hseq) else "-"
        if qpos < 1 or qpos > n:
            continue
        blocks.append({"pos": qpos, "q": qseq[i], "h": hb, "mm": is_mm})
        pat[qpos - 1] = hb if is_mm else "."
    return blocks, "".join(pat)


def _strain_verdict(rec: dict) -> str:
    f, r = rec.get("mm_f", -1), rec.get("mm_r", -1)
    if f < 0 or r < 0:
        return "partial"                  # F 或 R 无命中
    if f == 0 and r == 0:
        return "perfect"
    if f > 0 and r == 0:
        return "f_only"
    if f == 0 and r > 0:
        return "r_only"
    return "both"


def _criteria(plim: dict, qlim: dict) -> str:
    """筛选口径文案 —— 由参数生成，避免阈值改了文案还写旧值。"""
    return ("F/R/P 三者齐备且方向正确（F 正向 · R 反向）· "
            "探针整体位于 F 与 R 之间 · "
            f"引物 F/R：错配 ≤ {plim['mm_total']} 且 GAP ≤ {plim['gap']} · "
            f"探针 P：错配 ≤ {qlim['mm_total']} 且 GAP ≤ {qlim['gap']}")


def _qualify(s: dict, plim: dict, qlim: dict) -> tuple[bool, str]:
    """判断一条序列是否进入"位置图谱"。返回 (是否合格, 未通过原因)。

    F/R 用引物阈值、P 用探针阈值（两套独立，来自「检索与判定参数」）；
    错配（mm）与 GAP 是两条独立轴，任一超限即不通过。
    """
    f, r, p = s.get("f"), s.get("r"), s.get("p")
    if not f:
        return False, "F 无命中"
    if not r:
        return False, "R 无命中"
    if not p:
        return False, "P 无命中"
    if not f["dir_plus"]:
        return False, "F 非正向命中"
    if r["dir_plus"]:
        return False, "R 非反向命中"
    if not (f["anchor3"] < p["start"] and p["end"] < r["anchor3"]):
        return False, "探针不在 F/R 之间"
    for role, sd in (("F", f), ("R", r), ("P", p)):
        lim = qlim if role == "P" else plim
        if sd["mm"] > lim["mm_total"]:
            return False, f"{role} 错配 {sd['mm']} > {lim['mm_total']}"
        if sd.get("gaps", 0) > lim["gap"]:
            return False, f"{role} GAP {sd.get('gaps', 0)} > {lim['gap']}"
    return True, ""


def _fig_row(s: dict, lens: dict | None = None) -> dict:
    """图谱行：区间/方向/计数 + 逐位点碱基 + 错配位列表。

    带全量碱基会让响应膨胀，因此用两个**紧凑字符串** q/h（按引物位点顺序，
    未覆盖位补 "-"）而不是对象数组；mm 为 1-based 错配位列表。
    前端据此渲染"点击展开"的 ATGC 逐位比对。
    """
    lens = lens or {}
    sides: dict = {}
    for role, key in (("F", "f"), ("R", "r"), ("P", "p")):
        sd = s.get(key)
        if not sd:
            continue
        n = lens.get(role) or 0
        qs = ["-"] * n
        hs = ["-"] * n
        mms: list = []
        for b in (sd.get("blocks") or []):
            i = b["pos"] - 1
            if 0 <= i < n:
                qs[i] = b["q"]
                hs[i] = b["h"]
                if b["mm"]:
                    mms.append(b["pos"])
        sides[role] = {
            "start": sd["start"], "end": sd["end"], "dir_plus": sd["dir_plus"],
            "anchor3": sd["anchor3"], "mm": sd["mm"], "mm3": sd["mm3"],
            "gaps": sd.get("gaps", 0),
            "q": "".join(qs), "h": "".join(hs), "mmpos": mms,
        }
    return {
        "accession": s["accession"], "hit_def": s["hit_def"],
        "host": s.get("host", ""), "tax_group": s.get("tax_group", ""),
        "amp": s.get("amp"),
        "sides": sides,
    }


def _group_summary(strains: list) -> list:
    g: dict = {}
    for s in strains:
        key = s.get("tax_group") or "未注释"
        if s.get("host"):
            key = f"{key} ({s['host']})"
        rec = g.setdefault(key, {
            "key": key, "n": 0, "perfect": 0, "f_only": 0, "r_only": 0,
            "both": 0, "partial": 0, "max_mm": 0, "host": s.get("host", ""),
        })
        rec["n"] += 1
        v = s["verdict"]
        if v in ("perfect", "f_only", "r_only", "both", "partial"):
            rec[v] += 1
        rec["max_mm"] = max(rec["max_mm"], s.get("mm_sum", 0))
    for rec in g.values():
        rec["perfect_rate"] = round(rec["perfect"] / rec["n"], 3) if rec["n"] else 0
    return sorted(g.values(), key=lambda x: -x["n"])


def _haplotypes(strains: list, side: str) -> list:
    """按错配模式串聚类（同模式的株归并）。未覆盖全长（含空格）的模式不参与。"""
    buckets: dict = {}
    for s in strains:
        sd = s.get(side)
        if not sd or not sd.get("pattern") or " " in sd["pattern"]:
            continue
        pat = sd["pattern"]
        b = buckets.setdefault(pat, {"pattern": pat, "n": 0, "strains": [], "mm_desc": []})
        b["n"] += 1
        b["strains"].append(s["accession"])
        if not b["mm_desc"]:
            b["mm_desc"] = [f"pos{x['pos']}:{x['q']}->{x['h']}"
                            for x in sd["blocks"] if x["mm"]]
    return sorted(buckets.values(), key=lambda x: -x["n"])


def _slim(s: dict) -> dict:
    """逐株记录瘦身：样株多时块列表最占体积，但那是下钻的价值所在，故保留；
    这里只去掉内部判定用的中间字段。"""
    out = dict(s)
    out.pop("mm_sum", None)
    return out


def _conclusion(strains: list, groups: list, verdict, channel_probe: bool) -> list:
    """规则生成的结论要点（只陈述统计事实 + 指向性建议，不做生物学断言）。"""
    out: list[str] = []
    n = len(strains)
    if not n:
        return ["该格无任何命中株可分析。"]

    n_perfect = sum(1 for s in strains if s["verdict"] == "perfect")
    n_pair = sum(1 for s in strains if s["is_pair"])
    n_chain = sum(1 for s in strains if s["is_chain"])
    rate = round(100.0 * n_perfect / n, 1)

    out.append(f"共命中 {n} 条序列（accession），其中 <b>双向零错配 {n_perfect} 条（{rate}%）</b>。")
    if n_pair:
        extra = f"，其中探针 F/R/P 三者齐备 {n_chain} 条" if channel_probe else ""
        out.append(f"经成对几何与阈值筛选，<b>{n_pair} 条可构成扩增子</b>{extra}。")

    # 分组要点：覆盖最好/最差
    if len(groups) >= 2:
        best = max(groups, key=lambda x: x["perfect_rate"])
        worst = min(groups, key=lambda x: x["perfect_rate"])
        out.append(
            f"覆盖最好：<b>{best['key']}</b>（零错配 {best['perfect']}/{best['n']}，"
            f"{round(best['perfect_rate']*100)}%）；最差：<b>{worst['key']}</b>"
            f"（零错配 {worst['perfect']}/{worst['n']}）。")

    # 高风险离群株（错配最多）
    risky = sorted(strains, key=lambda s: -s.get("mm_sum", 0))[:3]
    risky = [s for s in risky if s.get("mm_sum", 0) > 0]
    if risky:
        items = "；".join(
            f"<b>{s['accession']}</b>（{s['tax_group']}{('，' + s['host']) if s['host'] else ''}，"
            f"F {max(s['mm_f'],0)} 错配 / R {max(s['mm_r'],0)} 错配）" for s in risky[:3])
        out.append(f"错配最多、需优先复核：{items}。")

    if channel_probe:
        if n_chain:
            out.append("存在探针信号链齐备的株 —— <b>建议列入交叉反应湿实验矩阵最高优先级</b>。")
        else:
            out.append("无探针信号链齐备的株（探针未在扩增子内以正确方向命中）。")
    out.append(
        "本页为 in-silico 证据，分组依据为 NCBI taxonomy 谱系/宿主注释；"
        "阴性为弱证据（库中未收录近缘株会漏检），请以湿实验复核为准。")
    return out


def _now() -> str:
    import datetime as dt
    return dt.datetime.now().isoformat(timespec="seconds")
