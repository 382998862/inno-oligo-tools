# -*- coding: utf-8 -*-
"""
engine.worker — 任务编排器（asyncio 单循环）。

职责：
  - 由 config(oligos × layers/taxons) 生成 job 矩阵
  - 逐 job：提交(拿 RID) -> 限速轮询 -> 取 XML -> 解析落盘(证据)
  - 断点续跑：启动时扫描 run.json / jobs.json，未完成任务自动续跑
  - mock 通道：跳过 RID/轮询，直接生成确定性结果（演示秒出）

并发模型：所有状态变更发生在单一 asyncio 事件循环内（_step），
HTTP handler 通过 Store 读取文件快照，互不共享可变内存。
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import time

from . import parse
from .blast import make_client
from .models import (
    CH_MOCK, CH_NCBI,
    ST_DONE, ST_ERROR, ST_POLLING, ST_QUEUED, ST_SUBMITTED, ST_SUBMITTING,
    Job, Oligo, RunParams, TaxonTarget, TargetLayer, now_iso,
)
from .store import Store


_MAX_NET_RETRIES = 3     # 网络类错误的任务级自动重试上限（提交 / 轮询各自计数）


def now_epoch() -> float:
    return time.time()


class Orchestrator:
    def __init__(self, store: Store):
        self.store = store
        self._task: asyncio.Task | None = None
        self.active = False
        self.paused = False
        self.channel = CH_MOCK
        self.run_note = ""
        self.params = RunParams()
        self.oligos: list[Oligo] = []
        self.layers: list[TargetLayer] = []

    def set_store(self, store: Store) -> None:
        """把编排器重新绑定到另一个 Store（多用户 / 多任务隔离的关键）。

        多用户改造后：每个用户一个编排器实例；每次「启动评估」再把编排器指向
        该任务的独立 run 目录，于是 run.json / jobs.json / xml/ 互不覆盖，
        历史任务得以完整保留。
        注意：切换前必须确保旧任务已 stop（由 server 层保证）。
        """
        self.store = store

    # ================================================================ 启动/恢复
    def ensure_loop(self):
        """启动编排循环（若尚未运行）。幂等。"""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run_loop())

    def snapshot_from_config(self) -> tuple[list[Oligo], list[TargetLayer], RunParams]:
        cfg = self.store.load_config()
        oligos = []
        for d in cfg.get("oligos", []):
            oligos.append(Oligo(
                id=d.get("id", ""), group=d.get("group", ""), role=d.get("role", ""),
                seq=(d.get("seq") or "").upper().replace("U", "T").strip(),
                note=d.get("note", ""),
                channel_probe=bool(d.get("channel_probe", True)),
            ))
        layers = []
        for ld in cfg.get("layers", []):
            taxons = [TaxonTarget(id=t.get("id", ""), label=t.get("label", ""),
                                  txid=int(t["txid"])) for t in ld.get("taxons", [])]
            layers.append(TargetLayer(id=ld.get("id", ""), name=ld.get("name", ""),
                                      taxons=taxons,
                                      expand_subtree=bool(ld.get("expand_subtree", True))))
        return oligos, layers, RunParams.from_dict(cfg.get("params", {}))

    def build_jobs(self, oligos, layers) -> list[Job]:
        jobs = []
        for o in oligos:
            for layer in layers:
                for tx in layer.taxons:
                    jobs.append(Job.new(o, layer, tx))
        return jobs

    # ---------------- 对外命令 ----------------
    def start_run(self, channel: str, groups: list[str] | None = None,
                  layers_filter: list[str] | None = None,
                  note: str = "") -> int:
        """用当前 config 重建任务矩阵并开跑。返回 job 总数。"""
        self.oligos, self.layers, self.params = self.snapshot_from_config()
        if not self.oligos or not self.layers:
            raise ValueError("无可用配置：请先录入 oligo 序列与靶标层")
        jobs = self.build_jobs(self.oligos, self.layers)
        if groups:
            gs = set(groups)
            jobs = [j for j in jobs if j.group in gs]
        if layers_filter:
            ls = set(layers_filter)
            jobs = [j for j in jobs if j.layer_id in ls]
        if not jobs:
            raise ValueError("筛选后任务为空")

        self.channel = channel if channel in (CH_NCBI, CH_MOCK) else CH_MOCK
        self.run_note = note
        self.paused = False
        self.active = True
        for j in jobs:
            j.status = ST_QUEUED
        self.store.save_jobs(jobs)
        run = {"active": True, "paused": False, "channel": self.channel,
               "started_at": now_iso(), "note": note,
               "params": self.params.as_dict()}
        self.store.save_run(run)
        self.ensure_loop()
        return len(jobs)

    def resume(self) -> bool:
        """续跑上次未完成任务（断点续跑入口）。"""
        run = self.store.load_run()
        if not run.get("active"):
            return False
        jobs = self.store.load_jobs()
        if not jobs:
            return False
        self.oligos, self.layers, self.params = self.snapshot_from_config()
        # 用 run 快照参数（证据一致性：续跑沿用当时参数）
        if run.get("params"):
            self.params = RunParams.from_dict(run["params"])
        self.channel = run.get("channel", CH_MOCK)
        self.paused = bool(run.get("paused", False))
        self.active = True
        self.store.save_run({**run, "paused": self.paused})
        self.ensure_loop()
        return True

    def pause(self):
        self.paused = True
        run = self.store.load_run()
        self.store.save_run({**run, "paused": True})

    def unpause(self):
        self.paused = False
        run = self.store.load_run()
        self.store.save_run({**run, "paused": False})

    def stop(self):
        self.active = False
        run = self.store.load_run()
        self.store.save_run({**run, "active": False, "paused": False})

    # ================================================================ 主循环
    async def _run_loop(self):
        while True:
            try:
                if not self.active:
                    # 无活动 run：检查是否有残留任务待续跑？不自动开跑，等待命令
                    run = self.store.load_run()
                    if run.get("active"):
                        self.active = True
                        self.paused = bool(run.get("paused"))
                        self.channel = run.get("channel", CH_MOCK)
                        if run.get("params"):
                            self.params = RunParams.from_dict(run["params"])
                    else:
                        await asyncio.sleep(1)
                        continue
                await self._step()
                if self._all_terminal():
                    self.active = False
                    run = self.store.load_run()
                    self.store.save_run({**run, "active": False, "paused": False})
            except asyncio.CancelledError:
                raise
            except Exception as e:  # 编排异常不杀循环，记录后继续
                run = self.store.load_run()
                run["last_error"] = f"{_dt.datetime.now():%H:%M:%S} {e}"
                self.store.save_run(run)
                await asyncio.sleep(5)
            await asyncio.sleep(1)

    def _all_terminal(self) -> bool:
        jobs = self.store.load_jobs()
        return all(j.status in (ST_DONE, ST_ERROR) for j in jobs)

    async def _step(self):
        if self.paused:
            return
        jobs = self.store.load_jobs()
        if not jobs:
            return
        changed = False
        now = now_epoch()
        client = make_client(self.channel, self.params)

        # 1) 提交队列头部任务（每轮最多 1 个，天然满足 submit_gap）
        for j in jobs:
            if j.status == ST_QUEUED:
                # 网络抖动后的退避重试：等 10/20/30s（封顶 60s）再重新提交
                if j.retries:
                    last = _ts(j.last_poll_at) or 0
                    if now - last < min(60, 10 * j.retries):
                        continue
                if self.channel == CH_MOCK:
                    j.status = ST_DONE
                    j.result = client.make_result(
                        j.oligo_id, len(j.seq),
                        self._layer_of(j.layer_id), self._taxon_of(j.layer_id, j.target_id),
                        j.group, j.role,
                    )
                    j.finished_at = now_iso()
                    changed = True
                    continue
                j.status = ST_SUBMITTING
                changed = True
                self.store.save_jobs(jobs)  # 先落盘状态
                try:
                    rid, rtoe = await asyncio.to_thread(
                        client.submit, j.seq, self.params.database,
                        self._entrez(j), self.params.expect,
                        self.params.word_size, self.params.hitlist_size,
                        self.params.megablast,
                    )
                    j.rid, j.rtoe = rid, int(rtoe)
                    j.status = ST_SUBMITTED
                    j.submitted_at = now_iso()
                    j.last_poll_at = ""
                except Exception as e:
                    retryable = getattr(e, "retryable", True)
                    j.retries = (j.retries or 0) + 1
                    if retryable and j.retries <= _MAX_NET_RETRIES:
                        j.status = ST_QUEUED          # 回队列，退避后自动重试
                        j.last_poll_at = now_iso()    # 借作退避基准时间
                        j.error = f"提交失败（第 {j.retries} 次，将自动重试）: {e}"
                    else:
                        j.status = ST_ERROR
                        j.error = f"提交失败: {e}"
                        j.finished_at = now_iso()
                changed = True
                break  # 每轮只推进一个提交，节奏受 loop sleep(1s) + 状态自然约束

        # 2) 轮询到点的 submitted/polling 任务
        for j in jobs:
            if j.status not in (ST_SUBMITTED, ST_POLLING):
                continue
            last = _ts(j.last_poll_at) or _ts(j.submitted_at) or 0
            if now - last < self.params.poll_interval:
                continue
            if self.channel == CH_MOCK:
                j.status = ST_DONE
                j.finished_at = now_iso()
                changed = True
                continue
            j.status = ST_POLLING
            j.last_poll_at = now_iso()
            try:
                state = await asyncio.to_thread(client.poll, j.rid)
                if state == "READY":
                    xml = await asyncio.to_thread(client.fetch_xml, j.rid)
                    if xml:
                        self.store.save_xml(j.job_id, xml)
                    qr = parse.parse_blast_xml(xml, len(j.seq)) if xml else None
                    if qr is None:
                        j.status = ST_ERROR
                        j.error = "结果 XML 解析失败（结构非标准）"
                    else:
                        qr.oligo_id, qr.layer_id, qr.target_id = j.oligo_id, j.layer_id, j.target_id
                        j.result = qr
                        j.status = ST_DONE
                    j.finished_at = now_iso()
                elif state in ("WAITING", "QUEUED"):
                    pass  # last_poll_at 已更新，到点再轮
                else:  # UNKNOWN / ERROR 等
                    j.status = ST_ERROR
                    j.error = f"NCBI 状态异常: {state}（RID 可能过期，请重建任务）"
                    j.finished_at = now_iso()
            except Exception as e:
                retryable = getattr(e, "retryable", True)
                j.retries = (j.retries or 0) + 1
                if retryable and j.retries <= _MAX_NET_RETRIES:
                    j.status = ST_POLLING      # 保持轮询，按 poll_interval 后再试
                    j.error = f"轮询失败（第 {j.retries} 次，将自动重试）: {e}"
                else:
                    j.status = ST_ERROR
                    j.error = f"轮询/取数失败: {e}"
                    j.finished_at = now_iso()
            changed = True

        if changed:
            self.store.save_jobs(jobs)

    # ---------------- 辅助 ----------------
    def _entrez(self, j: Job) -> str:
        for layer in self.layers:
            if layer.id == j.layer_id:
                for t in layer.taxons:
                    if t.id == j.target_id:
                        op = "ORGN:exp" if layer.expand_subtree else "ORGN"
                        return f"txid{t.txid}[{op}]"
        return ""

    def _layer_of(self, layer_id: str) -> TargetLayer | None:
        for layer in self.layers:
            if layer.id == layer_id:
                return layer
        return None

    def _taxon_of(self, layer_id: str, taxon_id: str) -> TaxonTarget | None:
        layer = self._layer_of(layer_id)
        if not layer:
            return None
        for t in layer.taxons:
            if t.id == taxon_id:
                return t
        return None


def _ts(iso: str) -> float | None:
    if not iso:
        return None
    try:
        return _dt.datetime.fromisoformat(iso).timestamp()
    except Exception:
        return None
