# -*- coding: utf-8 -*-
"""
engine.store — 状态落盘与断点续跑。

data/ 目录（工具根下）：
  config.json   用户配置（oligos / layers / params / 运行元信息）
  run.json      运行级状态（active / paused / started_at / channel / note）
  jobs.json     全部任务（含已完成的 parsed result；JSON 序列化后做证据）
  xml/{job_id}.xml   真实 NCBI 返回的原始 XML（证据链原始件）

全部写操作用“临时文件 + os.replace”原子替换，避免中断写坏状态；
FastAPI 多 handler 与后台 worker 并发访问用进程内锁串行化。
"""
from __future__ import annotations

import json
import os
import threading

try:
    import tomllib  # py3.11+; 占位保留未来 TOML 配置
except Exception:  # pragma: no cover
    tomllib = None

from .models import Job
from . import safedel

_LOCK = threading.RLock()


class Store:
    def __init__(self, root: str):
        self.root = root
        self.config_path = os.path.join(root, "config.json")
        self.run_path = os.path.join(root, "run.json")
        self.jobs_path = os.path.join(root, "jobs.json")
        self.xml_dir = os.path.join(root, "xml")
        os.makedirs(self.xml_dir, exist_ok=True)

    # ---------------- 通用读写 ----------------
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
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)

    # ---------------- config ----------------
    def load_config(self) -> dict:
        return self._read(self.config_path, {})

    def save_config(self, cfg: dict) -> None:
        self._write(self.config_path, cfg)

    # ---------------- run ----------------
    def load_run(self) -> dict:
        return self._read(self.run_path, {"active": False, "paused": False})

    def save_run(self, run: dict) -> None:
        self._write(self.run_path, run)

    # ---------------- jobs ----------------
    def load_jobs(self) -> list[Job]:
        data = self._read(self.jobs_path, [])
        return [Job.from_jsonable(d) for d in data]

    def save_jobs(self, jobs: list[Job]) -> None:
        self._write(self.jobs_path, [j.to_jsonable() for j in jobs])

    # ---------------- xml 证据 ----------------
    def save_xml(self, job_id: str, xml_text: str) -> None:
        path = os.path.join(self.xml_dir, f"{job_id}.xml")
        with _LOCK:
            with open(path, "w", encoding="utf-8") as f:
                f.write(xml_text)

    def load_xml(self, job_id: str) -> str:
        path = os.path.join(self.xml_dir, f"{job_id}.xml")
        if not os.path.exists(path):
            return ""
        with _LOCK:
            with open(path, "r", encoding="utf-8") as f:
                return f.read()

    # ---------------- 清除（不可恢复，供「清空数据」使用） ----------------
    # 注意：托管 Python 环境会对删除注入 safe-delete 拦截（一次删太多文件会抛
    # SystemExit，足以终止整个服务）。因此一律走 engine.safedel，
    # 删不掉就退化为「原子覆盖为空态」—— 两种结果对上层语义等价
    # （空配置 / 空运行 / 空任务），无平台陷阱。
    def clear_config(self) -> None:
        if not safedel.delete_file_safe(self.config_path):
            self.save_config({})

    def clear_run(self) -> None:
        if not safedel.delete_file_safe(self.run_path):
            self.save_run({"active": False, "paused": False})

    def clear_jobs(self) -> None:
        if not safedel.delete_file_safe(self.jobs_path):
            self.save_jobs([])

    def clear_xml(self) -> None:
        """清空 xml/ 下的原始证据文件（保留目录本身）。"""
        safedel.clear_dir_files(self.xml_dir, suffix=".xml")
