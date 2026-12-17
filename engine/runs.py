# -*- coding: utf-8 -*-
"""
engine.runs — 任务归档：让「每次运行」成为可追溯、可回看的历史任务。

背景：改造前所有运行都写同一份 data/jobs.json，第二次「启动评估」会直接
冲掉第一次的任务与报告。本模块把每次运行隔离成独立 run 目录并维护索引。

平台化后，任务索引是**跨工具统一**的：每条记录带 `tool_id`，
「我的任务」页据此做按工具筛选与分组。旧记录（v1 单工具版）没有 tool_id，
一律按 LEGACY_TOOL_ID（crossrx）对待，历史任务不会因升级而丢失。

单个用户的数据布局（data/users/<uid>/）：
  userscope.json         视图状态：当前查看/正在跑的 run_id
  tools/<tid>/config.json  各工具自己的「当前配置」（编辑中，跨任务复用）
  runs/
    index.json           统一任务索引（历史任务列表直接读它）
    <run_id>/
      run.json           该次运行元信息（tool_id/通道/备注/起止时间）
      config.json        该次运行所用配置的**快照**（报告可复现的关键）
      state.json         工具自己写的进度与结果
      jobs.json          该次运行的全部任务与命中结果（有任务粒度的工具才有）
      xml/<job_id>.xml   原始证据

run_id 形如 r_20260914_142530_a1b2c3，**严格校验字符集**，防止路径穿越。

设计取舍：
  - 配置快照随 run 落地，而非报告时回读用户当前配置 —— 否则用户改了序列后
    回看历史报告，判定结果会与当初看到的对不上（证据链断裂）。
  - 索引单独存 index.json：历史任务列表是高频操作，避免每次遍历子目录。
  - tool_id 存**索引里**而非只存 run.json：列表/筛选/分组都是高频操作，
    不该为了知道一条任务属于哪个工具去开每个 run 目录。
"""
from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import datetime

from . import safedel

_LOCK = threading.RLock()

RUN_ID_RE = re.compile(r"^r_\d{8}_\d{6}_[0-9a-f]{6}$")

# v1（单工具版）的历史任务没有 tool_id 字段，统一视作它 —— 保证升级不丢历史
LEGACY_TOOL_ID = "crossrx"

# 任务状态
RS_RUNNING = "running"     # 有任务在跑
RS_DONE = "done"           # 全部完成
RS_PARTIAL = "partial"     # 全部结束但有失败
RS_EMPTY = "empty"         # 无任务

RUN_STATUS_LABEL = {
    RS_RUNNING: "进行中",
    RS_DONE: "已完成",
    RS_PARTIAL: "部分失败",
    RS_EMPTY: "空任务",
}


def run_tool_id(run: dict) -> str:
    """取某条任务记录所属的工具 ID（兼容 v1 无 tool_id 的老记录）。"""
    return str((run or {}).get("tool_id") or LEGACY_TOOL_ID)


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def new_run_id() -> str:
    return datetime.now().strftime("r_%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:6]


def valid_run_id(run_id: str) -> bool:
    """严格校验，杜绝 ../ 之类的路径穿越。"""
    return bool(run_id) and bool(RUN_ID_RE.match(run_id))


class RunsStore:
    """某个用户的任务归档仓库。root = data/users/<uid>/"""

    def __init__(self, root: str):
        self.root = root
        self.runs_dir = os.path.join(root, "runs")
        self.index_path = os.path.join(self.runs_dir, "index.json")
        self.scope_path = os.path.join(root, "userscope.json")
        os.makedirs(self.runs_dir, exist_ok=True)

    # ---------------- 底层读写 ----------------
    def _read(self, path: str, default):
        with _LOCK:
            if not os.path.exists(path):
                return default
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return default

    def _write(self, path: str, obj) -> None:
        with _LOCK:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)

    # ---------------- 索引 ----------------
    def list_runs(self, tool: str = "", status: str = "",
                  limit: int = 0) -> list[dict]:
        """按创建时间倒序返回任务列表（最新在前）。

        tool    —— 只看某个工具的任务；空 = 全部（「我的任务」统一列表）
        status  —— 只看某状态（running/done/partial/empty）
        limit   —— 截断条数（0 = 不限）
        """
        idx = self._read(self.index_path, {"version": 1, "runs": []})
        runs = idx.get("runs", []) if isinstance(idx, dict) else []
        runs = [r for r in runs if isinstance(r, dict)]
        if tool:
            runs = [r for r in runs if run_tool_id(r) == tool]
        if status:
            runs = [r for r in runs if r.get("status") == status]
        runs.sort(key=lambda r: r.get("created_at", ""), reverse=True)
        return runs[:limit] if limit and limit > 0 else runs

    def tool_summary(self, tool_names: dict | None = None) -> list[dict]:
        """按工具聚合任务数（「我的任务」页的分组视图用）。

        tool_names: {tool_id: 展示名}，未提供的工具回落显示其 id。
        """
        names = tool_names or {}
        agg: dict[str, dict] = {}
        for r in self.list_runs():
            tid = run_tool_id(r)
            a = agg.setdefault(tid, {
                "tool_id": tid, "name": names.get(tid, tid),
                "total": 0, "running": 0, "done": 0, "partial": 0, "empty": 0,
                "last_at": "",
            })
            a["total"] += 1
            st = r.get("status") or RS_EMPTY
            if st in a:
                a[st] += 1
            a["last_at"] = max(a["last_at"], r.get("created_at", ""))
        return sorted(agg.values(), key=lambda a: a["last_at"], reverse=True)

    def get(self, run_id: str) -> dict | None:
        for r in self.list_runs():
            if r.get("run_id") == run_id:
                return r
        return None

    def _save_index(self, runs: list[dict]) -> None:
        self._write(self.index_path, {"version": 1, "runs": runs})

    def update(self, run_id: str, **fields) -> dict | None:
        with _LOCK:
            idx = self._read(self.index_path, {"version": 1, "runs": []})
            runs = idx.get("runs", [])
            hit = None
            for r in runs:
                if r.get("run_id") == run_id:
                    r.update(fields)
                    hit = r
                    break
            if hit is not None:
                self._save_index(runs)
            return hit

    # ---------------- 目录 ----------------
    def run_dir(self, run_id: str) -> str:
        if not valid_run_id(run_id):
            raise ValueError("非法 run_id")
        return os.path.join(self.runs_dir, run_id)

    def exists(self, run_id: str) -> bool:
        try:
            return os.path.isdir(self.run_dir(run_id))
        except ValueError:
            return False

    # ---------------- 创建 ----------------
    def create_run(self, config: dict, params: dict, channel: str, note: str = "",
                   groups: list | None = None, total: int = 0,
                   tool_id: str = LEGACY_TOOL_ID) -> str:
        """新建任务目录并写入配置快照，返回 run_id。"""
        run_id = new_run_id()
        d = self.run_dir(run_id)
        os.makedirs(os.path.join(d, "xml"), exist_ok=True)
        # 配置快照 —— 报告可复现的关键
        self._write(os.path.join(d, "config.json"), config or {})
        self._write(os.path.join(d, "jobs.json"), [])
        self._write(os.path.join(d, "run.json"), {
            "active": False, "paused": False, "channel": channel,
            "started_at": "", "note": note or "", "params": params or {},
            "tool_id": tool_id,
        })
        entry = {
            "run_id": run_id,
            "tool_id": tool_id,
            "name": note or datetime.now().strftime("任务 %Y-%m-%d %H:%M:%S"),
            "note": note or "",
            "channel": channel,
            "created_at": now_iso(),
            "started_at": "",
            "finished_at": "",
            "status": RS_EMPTY,
            "total": int(total or 0), "done": 0, "error": 0,
            "groups": list(groups or []),
            "n_layers": 0,
        }
        with _LOCK:
            idx = self._read(self.index_path, {"version": 1, "runs": []})
            idx.setdefault("runs", []).append(entry)
            self._save_index(idx["runs"])
        return run_id

    # ---------------- 统计刷新 ----------------
    def refresh_stats(self, run_id: str) -> dict | None:
        """从该 run 的 jobs.json 重算完成/失败数并回写索引。

        由 server 在读取状态时调用（幂等、廉价），避免 worker 里到处埋统计逻辑。
        """
        if not self.exists(run_id):
            return None
        jobs = self._read(os.path.join(self.run_dir(run_id), "jobs.json"), [])
        if not isinstance(jobs, list):
            jobs = []
        total = len(jobs)
        done = sum(1 for j in jobs if j.get("status") == "done")
        err = sum(1 for j in jobs if j.get("status") == "error")
        running = sum(1 for j in jobs if j.get("status") in
                      ("queued", "submitting", "submitted", "polling"))
        run = self._read(os.path.join(self.run_dir(run_id), "run.json"), {})
        active = bool(run.get("active")) or running > 0

        if total == 0:
            status = RS_EMPTY
        elif active:
            status = RS_RUNNING
        elif err > 0:
            status = RS_PARTIAL
        else:
            status = RS_DONE

        fields = {"total": total, "done": done, "error": err, "status": status}
        if run.get("started_at"):
            fields["started_at"] = run["started_at"]
        if not active and total > 0:
            fields["finished_at"] = run.get("finished_at") or now_iso()
        cur = self.get(run_id) or {}
        if any(cur.get(k) != v for k, v in fields.items()):
            self.update(run_id, **fields)
        return {**cur, **fields}

    # ---------------- 视图状态 ----------------
    def scope(self) -> dict:
        d = self._read(self.scope_path, {})
        return d if isinstance(d, dict) else {}

    def set_scope(self, **kw) -> None:
        d = self.scope()
        d.update(kw)
        self._write(self.scope_path, d)

    def view_run_id(self) -> str:
        return self.scope().get("view_run_id", "")

    def set_view_run(self, run_id: str) -> None:
        self.set_scope(view_run_id=run_id if valid_run_id(run_id) else "")

    def running_run_id(self, tool: str = "") -> str:
        """当前处于 active 的 run（用于断点续跑与状态展示）。

        tool 非空时只在该工具范围内找 —— 一个用户可以同时在不同工具下各跑一个任务，
        不能把别人的活跃任务误判成本工具的。
        """
        for r in self.list_runs(tool=tool):
            if r.get("status") == RS_RUNNING:
                return r["run_id"]
        return ""

    # ---------------- 迁移 ----------------
    def migrate_tool_ids(self, default_tool: str = LEGACY_TOOL_ID) -> int:
        """给 v1 老任务索引补 tool_id（幂等）。返回补了多少条。"""
        with _LOCK:
            idx = self._read(self.index_path, {"version": 1, "runs": []})
            runs = idx.get("runs", [])
            n = 0
            for r in runs:
                if not r.get("tool_id"):
                    r["tool_id"] = default_tool
                    n += 1
            if n:
                self._save_index(runs)
            return n

    # ---------------- 删除 ----------------
    def delete_run(self, run_id: str) -> bool:
        """删除某次任务（目录 + 索引）。走 safedel —— 任务常带几十个 XML 证据，
        裸 rmtree 会被环境的批量删除策略拦截并可能终止进程。"""
        d = self.run_dir(run_id)   # 内含 run_id 合法性校验
        if not os.path.isdir(d):
            return False
        ok, msg = safedel.rmtree_safe(d, tag=f"run_{run_id}")
        if not ok:
            raise OSError(msg or "删除任务目录失败")
        with _LOCK:
            idx = self._read(self.index_path, {"version": 1, "runs": []})
            idx["runs"] = [r for r in idx.get("runs", []) if r.get("run_id") != run_id]
            self._save_index(idx["runs"])
        if self.view_run_id() == run_id:
            self.set_view_run("")
        return True

    def rename_run(self, run_id: str, name: str) -> dict | None:
        name = (name or "").strip()[:80]
        return self.update(run_id, name=name or "未命名任务")
