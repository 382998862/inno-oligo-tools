# -*- coding: utf-8 -*-
"""
tools.crossrx.adapter — CrossRx（物种交叉扩增评估）在平台外壳上的适配器。

本文件是 v1「单工具版」`server.py` 里 CrossRx 专有逻辑的**唯一新家**：
参数校验、演示数据、任务矩阵估算、执行编排、进度/任务明细、风险矩阵报告、
CSV 导出、单格下钻、模板片段获取，全部收在这里；外壳（server.py）只剩通用能力。

对外契约（由 engine.tools.ToolBase 定义，外壳按顺序调用）：
    validate(cfg) -> estimate(cfg) -> execute(ctx) -> progress/sync_index
    -> status/jobs -> report/csv/extra -> control
"""
from __future__ import annotations

import asyncio
import csv
import io
import os

from engine import drill, judge, seqfetch
from engine import platform as _pf
from engine.models import (
    CH_MOCK, CH_NCBI, ST_DONE, ST_ERROR, ST_QUEUED,
    Oligo, QueryResult, RunParams, TargetLayer, TaxonTarget,
    VERDICT_META, VD_CHAIN, VD_NONE, VD_PAIR,
)
from engine.runs import RS_RUNNING, RS_DONE, RS_PARTIAL, RS_EMPTY
from engine.store import Store
from engine.tools import RunContext, ToolBase, ToolError
from engine.worker import Orchestrator

DISCLAIMER = (
    "本报告由 CrossRx 工具自动生成。判定阈值为 B 级工程值（mm_total/mm_3end/"
    "last_base/扩增子跨距均为近似），不构成“合格/不合格”结论；in-silico 阳性为强证据、"
    "阴性为弱证据（宿主基因组组装不全/近缘株未入库均会漏检）。请以本报告筛选出的"
    "候选物种/毒株设计湿实验交叉反应矩阵复核。去冗余为按 hit 描述文本的工程近似，"
    "精确冗余判定需 taxonomy 信息。"
)


def _now() -> str:
    from datetime import datetime
    return datetime.now().isoformat(timespec="seconds")


# ================================================================ 参数校验


def validate_oligos(oligos: list) -> list[str]:
    errs = []
    seen_id = set()
    if not isinstance(oligos, list) or not oligos:
        errs.append("至少需要 1 条寡核苷酸")
        return errs
    for i, d in enumerate(oligos):
        o = Oligo(id=d.get("id", f"o{i}"), group=d.get("group", ""), role=d.get("role", ""),
                  seq=d.get("seq", ""), note=d.get("note", ""),
                  channel_probe=bool(d.get("channel_probe", True)))
        if o.id in seen_id:
            errs.append(f"oligo id 重复: {o.id}")
        seen_id.add(o.id)
        for e in o.validate():
            errs.append(f"[行{i + 1}] {e}")
    # 同组通道属性一致性
    group_probe: dict[str, bool] = {}
    for d in oligos:
        g, v = d.get("group", ""), bool(d.get("channel_probe", True))
        if g in group_probe and group_probe[g] != v:
            errs.append(f"组「{g}」的通道类型设置不一致（请保证同组行一致）")
        group_probe[g] = v
    return errs


def validate_params(params: dict) -> list[str]:
    """判定阈值必须是 >= 0 的整数；错配/GAP 阈值写负数或字母会让筛选静默失效。"""
    errs = []
    keys = ("mm_total_max", "mm_3end_max", "gap_max",
            "probe_mm_total_max", "probe_mm_3end_max", "probe_gap_max")
    for k in keys:
        if k not in (params or {}):
            continue
        v = params[k]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != int(v) or v < 0:
            errs.append(f"参数「{k}」必须是不小于 0 的整数（当前 {v!r}）")
    if isinstance(params.get("amp_min"), (int, float)) and isinstance(params.get("amp_max"), (int, float)):
        if params["amp_min"] > params["amp_max"]:
            errs.append("扩增子最小跨距不能大于最大跨距")
    return errs


def validate_layers(layers: list) -> list[str]:
    errs = []
    if not isinstance(layers, list) or not layers:
        errs.append("至少配置 1 个靶标层（如 R2 近缘病毒）")
        return errs
    for ld in layers:
        if not ld.get("id") or not ld.get("name"):
            errs.append("靶标层缺少 id/name")
            continue
        for t in ld.get("taxons", []):
            try:
                tx = int(t.get("txid", 0))
            except (TypeError, ValueError):
                tx = 0
            if tx <= 0:
                errs.append(f"层「{ld.get('name')}」存在非法 txid: {t.get('txid')!r}")
    return errs


def validate_config(cfg: dict) -> list[str]:
    errs = validate_oligos(cfg.get("oligos", []))
    if not errs:
        errs = validate_layers(cfg.get("layers", []))
    return errs


# ================================================================ 报告构建


def _hsp_mm(hsp) -> dict | None:
    if hsp is None:
        return None
    return {"mm_total": hsp.mm_total, "mm_3end": hsp.mm_3end,
            "last_base_ok": hsp.last_base_ok, "dir_plus": hsp.dir_plus,
            "anchor3": hsp.anchor3, "identity": round(hsp.identity, 3)}


def _fmt_mm(m: dict | None) -> str:
    if not m:
        return "-"
    return (f"tot={m['mm_total']} 3'={m['mm_3end']} 末配对={m['last_base_ok']} "
            f"dir={'+' if m['dir_plus'] else '-'} anchor={m['anchor3']} idt={m['identity']}")


def _has_active_job(job_index: dict, g: str, ld: dict, t: dict) -> bool:
    for role in ("F", "R"):
        j = job_index.get((g, ld.get("id"), t.get("id"), role))
        if j is not None and j.status not in (ST_DONE, ST_ERROR):
            return True
    return False


def build_report(store: Store) -> dict:
    cfg = store.load_config()
    run = store.load_run()
    jobs = store.load_jobs()
    params = RunParams.from_dict({**RunParams().as_dict(), **(cfg.get("params") or {})})
    if run.get("params"):
        params = RunParams.from_dict({**params.as_dict(), **run["params"]})

    oligos = cfg.get("oligos", [])
    layers = cfg.get("layers", [])
    if not oligos or not layers:
        return {"ok": False, "error": "尚无配置", "meta": {}, "rows": [], "detail": [], "species": []}

    groups: list[str] = []
    group_probe: dict[str, bool] = {}
    for d in oligos:
        g = d.get("group", "")
        if g not in groups:
            groups.append(g)
            group_probe[g] = bool(d.get("channel_probe", True))
    role_seq: dict[str, dict[str, str]] = {g: {} for g in groups}
    for d in oligos:
        g = d.get("group", "")
        role_seq[g][d.get("role", "")] = d.get("seq", "")

    target_cells = []   # (layer, taxon) 展示顺序
    for ld in layers:
        for t in ld.get("taxons", []):
            target_cells.append((ld, t))

    job_index = {}
    for j in jobs:
        job_index[(j.group, j.layer_id, j.target_id, j.role)] = j

    rows, detail, species = [], [], []
    for g in groups:
        cells = []
        for ld, t in target_cells:
            results: dict[str, QueryResult | None] = {}
            for role in ("F", "R", "P"):
                j = job_index.get((g, ld.get("id"), t.get("id"), role))
                if j is None:
                    results[role] = None
                elif j.status == ST_DONE and j.result is not None:
                    results[role] = j.result
                else:
                    results[role] = None  # 未完成 / 失败 -> 判定跳过
            if not (results.get("F") is not None and results.get("R") is not None):
                active_job = _has_active_job(job_index, g, ld, t)
                verdict = "pending" if active_job else VD_NONE
                cells.append({"layer_id": ld.get("id"), "layer": ld.get("name"),
                              "target_id": t.get("id"), "target": f"{t.get('label')} (txid {t.get('txid')})",
                              "verdict": verdict, "candidates": 0,
                              "note": "任务进行中，判定待完成" if active_job else "无 F/R 结果（未运行或已失败）"})
                continue
            v = judge.evaluate_group_target(
                g, group_probe.get(g, True), results, role_seq.get(g, {}), params,
                layer_id=ld.get("id"), target_id=t.get("id"),
                target_label=f"{t.get('label')} (txid {t.get('txid')})",
            )
            cells.append({
                "layer_id": ld.get("id"), "layer": ld.get("name"),
                "target_id": t.get("id"), "target": v.target_label,
                "verdict": v.verdict, "candidates": len(v.candidates),
                "needs_wetlab": v.needs_wetlab, "note": v.summary,
            })
            # 命中物种聚簇（甲+ 属级命中拆格）：同一 (组,靶标) 格内的候选
            # 按 make_species_key 归并成“物种行”，供矩阵下方汇总表展示。
            # judge 的去冗余(簇级)不替代本步骤：同物种不同 isolate / RefSeq
            # 的 hit_def 前 40 字符不同不会被并掉，但 species_key 可归并。
            sp_map: dict[str, dict] = {}
            for c in v.candidates:
                detail.append({
                    "group": g, "layer": ld.get("name"), "target": v.target_label,
                    "verdict": v.verdict, "accession": c.accession, "hit_def": c.hit_def,
                    "amp_span_est": c.amp_span_est, "probe_ok": c.probe_ok,
                    "note": c.note,
                    "mm_f": _hsp_mm(c.plus_hsp), "mm_r": _hsp_mm(c.minus_hsp),
                    "mm_p": _hsp_mm(c.probe_hsp),
                })
                key = judge.make_species_key(c.hit_def)
                rec = sp_map.get(key)
                if rec is None:
                    rec = {
                        "group": g, "channel_probe": group_probe.get(g, True),
                        "layer": ld.get("name"), "layer_id": ld.get("id"),
                        "target": v.target_label, "target_id": t.get("id"),
                        "key": key, "display": c.hit_def,
                        "verdict": VD_PAIR, "probe_ok": False, "needs_wetlab": True,
                        "n_candidates": 0, "accessions": [], "roles": [],
                        "est_min": c.amp_span_est, "est_max": c.amp_span_est,
                    }
                    sp_map[key] = rec
                rec["n_candidates"] += 1
                rec["accessions"].append(c.accession)
                rec["est_min"] = min(rec["est_min"], c.amp_span_est)
                rec["est_max"] = max(rec["est_max"], c.amp_span_est)
                for r_ in (c.plus_oligo.split("@")[0], c.minus_oligo):
                    if r_ and r_ not in rec["roles"]:
                        rec["roles"].append(r_)
                if c.probe_ok:
                    rec["probe_ok"] = True
                    rec["verdict"] = VD_CHAIN
                    if "P" not in rec["roles"]:
                        rec["roles"].append("P")
            species.extend(sp_map.values())
        rows.append({"group": g, "channel_probe": group_probe.get(g, True), "cells": cells})

    # 证据量：一眼判断「是否真的请求过 NCBI」，而不是走了演示/失败静默
    n_rid = sum(1 for j in jobs if (getattr(j, "rid", "") or "").strip())
    try:
        n_xml = len([f for f in os.listdir(store.xml_dir) if f.endswith(".xml")])
    except OSError:
        n_xml = 0
    dbs = sorted({getattr(j.result, "db", "")
                  for j in jobs if getattr(j, "result", None) and getattr(j.result, "db", "")})

    return {
        "ok": True,
        "meta": {
            "generated_at": _now(),
            "channel": run.get("channel"),
            "started_at": run.get("started_at", ""),
            "note": run.get("note", ""),
            "params": params.as_dict(),
            "groups": groups,
            "disclaimer": DISCLAIMER,
            "evidence": {"n_jobs": len(jobs), "n_rid": n_rid, "n_xml": n_xml, "dbs": dbs},
        },
        "rows": rows,
        "detail": detail,
        "species": species,
    }


def build_report_csv(r: dict) -> str:
    buf = io.StringIO()
    if not (r.get("ok") and r.get("rows")):
        return ""
    w = csv.writer(buf)
    w.writerow(["组", "通道", "层", "靶标", "判定", "候选簇数", "需湿实验复核", "说明"])
    for row in r["rows"]:
        ch = "探针法" if row["channel_probe"] else "染料/熔解"
        for c in row["cells"]:
            w.writerow([row["group"], ch, c.get("layer", ""), c.get("target", ""),
                        VERDICT_META.get(c.get("verdict", VD_NONE), {}).get("label", c.get("verdict")),
                        c.get("candidates", 0), "是" if c.get("needs_wetlab") else "",
                        c.get("note", "")])
    w.writerow([])
    w.writerow(["-- 命中明细 --"])
    w.writerow(["组", "层", "靶标", "判定", "accession", "hit_def", "扩增子跨距(近似)",
                "探针齐备", "F命中(mm/3'端mm/末端配对/方向)", "R命中", "P命中", "备注"])
    for d in r["detail"]:
        w.writerow([d["group"], d["layer"], d["target"], d["verdict"], d["accession"],
                    d["hit_def"], d["amp_span_est"], d["probe_ok"],
                    _fmt_mm(d["mm_f"]), _fmt_mm(d["mm_r"]), _fmt_mm(d["mm_p"]), d["note"]])
    w.writerow([])
    w.writerow(["-- 命中物种汇总（甲+ 同属命中拆格；按 hit 描述学名文本启发式，非 taxonomy 精确判定）--"])
    w.writerow(["组", "通道", "层", "靶标", "物种键", "档位", "涉及引物",
                "accession 数", "est 跨距(近似)", "探针齐备", "需湿实验复核", "代表 hit 描述"])
    for s in r.get("species", []):
        w.writerow([s["group"], "探针法" if s.get("channel_probe") else "染料/熔解",
                    s["layer"], s["target"], s["key"],
                    VERDICT_META.get(s.get("verdict"), {}).get("label", s.get("verdict")),
                    "/".join(s.get("roles", [])), len(s.get("accessions", [])),
                    f"{s.get('est_min')}-{s.get('est_max')}",
                    "是" if s.get("probe_ok") else "",
                    "是" if s.get("needs_wetlab") else "", s.get("display", "")])
    w.writerow([])
    w.writerow([f"免责声明: {r['meta']['disclaimer']}"])
    w.writerow([f"任务: {r['meta'].get('run_id', '')}  生成时间: {r['meta']['generated_at']}  "
                f"通道: {r['meta']['channel']}  参数: {r['meta']['params']}"])
    return buf.getvalue()


# ================================================================ 工具实现


class CrossRxTool(ToolBase):
    """CrossRx 插件。执行引擎复用 engine.worker.Orchestrator（每用户一个实例）。"""

    # ---------------- 运行时（每用户一个编排器） ----------------
    def _orch(self, uc) -> Orchestrator:
        tstore = uc.tool_store(self.manifest.id)

        def factory():
            return Orchestrator(tstore)

        return uc.runtime(self.manifest.id, factory)

    def _run_ctx_for(self, uc, run_id: str) -> RunContext:
        return _pf.build_run_ctx(uc, self.manifest.id, run_id,
                                 _pf.load_run_cfg(uc, run_id))

    def _bound_run(self, uc) -> str:
        """把编排器绑到正确的 run 目录：
        优先「正在跑的」，其次当前 run；并保证 orchestrator.store 指向它。
        """
        rid = uc.current_run_id(self.manifest.id)
        if rid and uc.runs.exists(rid):
            self._orch(uc).set_store(uc.run_store(rid))
        return rid

    # ---------------- 1) 校验 ----------------
    def validate(self, cfg: dict) -> None:
        errs = validate_oligos(cfg.get("oligos") or []) + validate_layers(cfg.get("layers") or [])
        errs += validate_params(cfg.get("params") or {})
        if errs:
            raise ValueError("；".join(errs[:6]))

    # ---------------- 2) 估算 ----------------
    def estimate(self, cfg: dict) -> dict:
        oligos = cfg.get("oligos") or []
        layers = cfg.get("layers") or []
        groups, seen = [], set()
        for d in oligos:
            g = d.get("group", "")
            if g not in seen:
                seen.add(g)
                groups.append(g)
        total = len(oligos) * sum(len(l.get("taxons") or []) for l in layers)
        return {"total": total, "groups": groups}

    # ---------------- 3) 执行 ----------------
    async def execute(self, ctx: RunContext) -> None:
        """把编排器绑到本任务的 run 目录并开跑，然后守到终态。"""
        uc = ctx.user_ctx
        orch = self._orch(uc)
        channel = ctx.options.get("channel") or CH_NCBI
        groups = ctx.options.get("groups")
        layers_filter = ctx.options.get("layers")
        note = ctx.options.get("note") or ""

        uc.set_active_run(self.manifest.id, ctx.run_id)
        orch.set_store(uc.run_store(ctx.run_id))
        try:
            n = orch.start_run(channel, groups=groups, layers_filter=layers_filter, note=note)
        except ValueError as e:
            ctx.log(f"启动失败：{e}")
            ctx.write_state(total=0, done=0, error=0, finished=True, running=False,
                            message=str(e), failed=True)
            uc.runs.update(ctx.run_id, status=RS_EMPTY, note=str(e))
            raise
        ctx.write_state(total=n, done=0, error=0, running=True, message="已提交任务矩阵")
        ctx.log(f"开始运行：{n} 个子任务，通道 {channel}")
        uc.runs.update(ctx.run_id, total=n, status=RS_RUNNING)

        # 守到终态：编排器自己的 asyncio 循环在跑，这里只做观察与回写索引
        while True:
            await asyncio.sleep(1.5)
            if ctx.is_cancelled():
                ctx.log("收到停止请求，观察循环退出")
                break
            st = self.progress(ctx)
            ctx.write_state(done=st["done"], total=st["total"], error=st["error"])
            self.sync_index(ctx, uc.runs)
            if st["status"] in (RS_DONE, RS_PARTIAL, RS_EMPTY) and not orch.active:
                break
        ctx.write_state(running=False, finished=True)
        self.sync_index(ctx, uc.runs)
        ctx.log("运行结束")

    # ---------------- 4) 进度 / 状态 / 明细 ----------------
    def progress(self, ctx: RunContext) -> dict:
        """口径直接来自 jobs.json（任务级粒度），比通用 state 计数更准。"""
        store = Store(ctx.run_dir)
        jobs = store.load_jobs()
        run = store.load_run()
        total = len(jobs)
        done = sum(1 for j in jobs if j.status == ST_DONE)
        err = sum(1 for j in jobs if j.status == ST_ERROR)
        running = sum(1 for j in jobs if j.status in
                      ("queued", "submitting", "submitted", "polling"))
        orch_active = False
        try:
            orch_active = bool(ctx.user_ctx and getattr(self._orch(ctx.user_ctx), "active", False))
        except Exception:
            pass
        active = bool(run.get("active")) or running > 0 or orch_active
        if total == 0:
            status = RS_EMPTY
        elif active:
            status = RS_RUNNING
        elif err > 0:
            status = RS_PARTIAL
        else:
            status = RS_DONE
        return {"status": status, "total": total, "done": done, "error": err,
                "running": running, "message": run.get("last_error", "")}

    def sync_index(self, ctx: RunContext, runs_store) -> dict:
        """CrossRx 的统计口径在 RunsStore.refresh_stats（读 jobs.json 并写回索引）。"""
        try:
            runs_store.refresh_stats(ctx.run_id)
        except Exception:
            pass
        return self.progress(ctx)

    def status(self, ctx: RunContext) -> dict:
        store = Store(ctx.run_dir)
        run = store.load_run()
        jobs = store.load_jobs()
        counts = {"queued": 0, "submitted": 0, "polling": 0, "done": 0, "error": 0}
        for j in jobs:
            if j.status in counts:
                counts[j.status] += 1
            elif j.status == "submitting":
                counts["submitted"] += 1
        orch = self._orch(ctx.user_ctx) if ctx.user_ctx else None
        return {
            "active": bool(getattr(orch, "active", False)) or bool(run.get("active")),
            "paused": bool(getattr(orch, "paused", False)) or bool(run.get("paused")),
            "channel": getattr(orch, "channel", "") or run.get("channel"),
            "started_at": run.get("started_at", ""),
            "note": run.get("note", ""),
            "params": run.get("params", {}),
            "total": len(jobs),
            "counts": counts,
            "last_error": run.get("last_error", ""),
            "run_id": ctx.run_id,
        }

    def jobs(self, ctx: RunContext) -> dict:
        jobs = Store(ctx.run_dir).load_jobs()
        out = []
        for j in jobs:
            r = j.result
            out.append({
                "job_id": j.job_id, "oligo_id": j.oligo_id, "group": j.group, "role": j.role,
                "layer_id": j.layer_id, "target_id": j.target_id,
                "target_label": j.target_label, "status": j.status,
                "rid": j.rid, "error": j.error, "created_at": j.created_at,
                "submitted_at": j.submitted_at, "finished_at": j.finished_at,
                "n_hits": 0 if r is None else len(r.hits),
                "db": "" if r is None else r.db,
                "fetched_at": "" if r is None else r.fetched_at,
            })
        return {"jobs": out, "run_id": ctx.run_id}

    # ---------------- 5) 报告 / 导出 ----------------
    def report(self, ctx: RunContext) -> dict | None:
        r = build_report(Store(ctx.run_dir))
        if not r.get("ok"):
            return None
        r["meta"]["run_id"] = ctx.run_id
        if ctx.runs_store is not None:
            r["meta"]["run_name"] = (ctx.runs_store.get(ctx.run_id) or {}).get("name", "")
        return r

    def csv(self, ctx: RunContext) -> str | None:
        text = build_report_csv(build_report(Store(ctx.run_dir)))
        return text or None

    # ---------------- 6) 专有只读接口 ----------------
    def extra(self, ctx: RunContext, action: str, params: dict) -> dict:
        if action == "drill":
            cache = (ctx.user_ctx.tool_caches(self.manifest.id).get("taxonomy_cache", "")
                     if ctx.user_ctx else "")
            r = drill.build_drill(
                Store(ctx.run_dir),
                params.get("group", ""), params.get("layer_id", ""), params.get("target_id", ""),
                top_n=int(params.get("top_n") or 300),
                annotate=bool(int(params.get("annotate", 1) or 0)),
                cache_path=cache,
            )
            if not r.get("ok"):
                raise ToolError(r.get("error") or "下钻失败")
            return r
        if action == "template":
            cache = (ctx.user_ctx.tool_caches(self.manifest.id).get("seq_cache", "")
                     if ctx.user_ctx else "")
            seq = seqfetch.fetch_segment(
                params.get("accession", ""), int(params.get("start") or 0),
                int(params.get("end") or 0), int(params.get("strand") or 1),
                cache_dir=cache)
            if not seq:
                raise ToolError("模板序列获取失败（NCBI 未返回结果或坐标超出记录范围）")
            return {"ok": True, "accession": params.get("accession", ""), "seq": seq}
        raise ToolError(f"CrossRx 未提供接口：{action}")

    # ---------------- 7) 配置读写 ----------------
    def apply_config(self, base: dict, patch: dict) -> tuple[dict, list[str]]:
        """**分步保存**语义：body 里给了哪些字段就只更新并校验哪些字段。

        前端分步保存场景：
          · 只传 {oligos}：仅更新/校验序列，不动 layers/params。
          · 只传 {layers, params}：仅更新/校验靶标层和参数，不动 oligos。
          · 启动评估前传完整 {oligos, layers, params}：做全局校验。
        """
        cur = dict(base or {})
        cur.setdefault("oligos", [])
        cur.setdefault("layers", [])
        cur.setdefault("params", RunParams().as_dict())

        patch = patch or {}
        errs: list[str] = []
        if "oligos" in patch:
            errs += validate_oligos(patch["oligos"])
            cur["oligos"] = patch["oligos"]
        if "layers" in patch:
            errs += validate_layers(patch["layers"])
            cur["layers"] = patch["layers"]
        if "params" in patch:
            errs += validate_params(patch["params"])
            cur["params"] = {**RunParams().as_dict(), **(patch["params"] or {})}
        return cur, errs

    def demo(self) -> dict | None:
        """演示数据（mock 运行：覆盖 chain/pair/none 三档 + 宿主层空白）。"""
        demo_oligos = []
        groups = ["PaBV-1-1", "PaBV-1-2", "PaBV-1-3", "PaBV-1-6", "PaBV-1-7", "PsAdV2-6", "bi-Z"]
        seqs = {"F": "ACGTTGCAACGTTAACGTTG", "R": "TTGCAACGTTGCAACGTTGC", "P": "CGTTGCAACGTTAACGTT"}
        for g in groups:
            for role in ("F", "R", "P"):
                demo_oligos.append({
                    "id": f"{g}_{role}", "group": g, "role": role, "seq": seqs[role],
                    "note": "演示占位序列，请替换为真实引物/探针", "channel_probe": True,
                })
        return {
            "oligos": demo_oligos,
            "layers": [
                {"id": "R2", "name": "R2-近缘病毒种", "expand_subtree": True,
                 "taxons": [{"id": "t1", "label": "Orthobornavirus 属 (PaBV 所在属)", "txid": 186458},
                            {"id": "t2", "label": "Siadenovirus 属 (PsAdV2 所在属)", "txid": 129876}]},
                {"id": "R3", "name": "R3-宿主核酸", "expand_subtree": True,
                 "taxons": [{"id": "h1", "label": "Psittaciformes 鹦鹉目(示例)", "txid": 9223}]},
            ],
            "params": RunParams().as_dict(),
        }

    def clear(self, ctx: RunContext, mode: str) -> dict:
        """清空该用户 CrossRx 的数据。

        mode=run : 删 CrossRx 的历史任务（保留正在跑的与配置）
        mode=all : 连配置与工具级缓存一起清
        """
        uc = ctx.user_ctx
        orch = self._orch(uc)
        if mode not in ("run", "all"):
            raise ToolError("mode 须为 run 或 all")
        running = ctx.run_id if orch.active else ""
        removed, kept = [], []
        for r in uc.runs.list_runs(tool=self.manifest.id):
            if r.get("run_id") == running:
                kept.append(r["run_id"])
                continue
            try:
                uc.runs.delete_run(r["run_id"])
                removed.append(r["run_id"])
            except Exception:
                kept.append(r["run_id"])
        cleared = [f"{len(removed)} 个 CrossRx 历史任务"]
        if mode == "all":
            orch.stop()
            uc.set_active_run(self.manifest.id, "")
            tstore = uc.tool_store(self.manifest.id)
            orch.set_store(tstore)
            tstore.clear_config()
            uc.runs.set_view_run("")
            cleared.append("CrossRx 当前配置")
        elif not running:
            uc.set_active_run(self.manifest.id, "")
            orch.set_store(uc.tool_store(self.manifest.id))
            uc.runs.set_view_run("")
        return {"ok": True, "mode": mode, "cleared": cleared, "kept_running": bool(running)}

    # ---------------- 8) 运行控制 ----------------
    def control(self, ctx: RunContext, action: str) -> dict:
        uc = ctx.user_ctx
        orch = self._orch(uc)
        rid = ctx.run_id or uc.current_run_id(self.manifest.id)
        if rid and uc.runs.exists(rid):
            orch.set_store(uc.run_store(rid))

        if action == "pause":
            orch.pause()
        elif action == "resume":
            if not orch.active:
                if rid and uc.runs.exists(rid):
                    uc.set_active_run(self.manifest.id, rid)
                    orch.set_store(uc.run_store(rid))
                orch.resume()
            else:
                orch.unpause()
        elif action == "stop":
            orch.stop()
            ctx.mark_cancelled()
        elif action == "retry_failed":
            n = self._retry_failed(uc, orch, rid)
            if not n:
                return {"ok": True, "requeued": 0, "run_id": rid}
            # 续跑要跑在事件循环里：本方法是 async 链上的，安全
            orch.resume()
            self.sync_index(ctx, uc.runs)
            return {"ok": True, "requeued": n, "run_id": rid}
        else:
            raise ToolError(f"CrossRx 不支持操作：{action}")
        if rid:
            self.sync_index(ctx, uc.runs)
        return {"ok": True, "run_id": rid}

    @staticmethod
    def _retry_failed(uc, orch: Orchestrator, rid: str) -> int:
        """把 error 态任务重置回队列 —— 网络抖动/NCBI 临时故障后的一键补救。

        只动 error 态任务，已完成/进行中的不受影响（保留其 RID 与结果）。
        """
        if not rid or not uc.runs.exists(rid):
            return 0
        rst = uc.run_store(rid)
        jobs = rst.load_jobs()
        n = 0
        for j in jobs:
            if j.status == ST_ERROR:
                j.status = ST_QUEUED
                j.error = ""
                j.retries = 0
                j.rid = ""
                j.rtoe = 0
                j.finished_at = ""
                n += 1
        if n:
            rst.save_jobs(jobs)
            run = rst.load_run()
            run["active"] = True
            run["paused"] = False
            rst.save_run(run)
            orch.set_store(rst)
        return n


TOOL = CrossRxTool()
