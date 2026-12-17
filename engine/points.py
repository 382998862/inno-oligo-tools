# -*- coding: utf-8 -*-
"""engine.points —— 积分账本。

规则
----
* 启动一次分析扣 `RUN_COST`（10）积分；
* 每天首次登录赠送 `DAILY_BONUS`（100）积分（按北京时间算「哪一天」）；
* 管理员可手动增减积分（有权限校验在接口层，这里只记账）。

为什么单独一个文件而不是塞进 users.json
--------------------------------------
余额会被频繁改写（每次启动任务都变），而 users.json 是整表读写的口令库；
分开放既能避免频繁重写口令文件，也能把流水留成可追溯的账本。

文件结构（data/points.json）
---------------------------
{
  "version": 1,
  "balances": {"<uid>": 120},
  "bonus":    {"<uid>": "2026-10-29"},     # 最近一次领日常积分是哪天
  "ledger":   [{"uid","ts","delta","reason","ref","by","balance"}]
}

所有写操作用「临时文件 + os.replace」原子替换，进程内用 RLock 串行化。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone

RUN_COST = 10          # 启动一次分析要扣的积分
DAILY_BONUS = 100      # 每天首次登录赠送
LEDGER_MAX = 5000      # 账本最多保留多少条（超出丢弃最旧的）

# 平台面向国内用户，「今天」按北京时间算，不能用服务器本地时区
TZ_CN = timezone(timedelta(hours=8))

_LOCK = threading.RLock()


def today_cn() -> str:
    return datetime.now(TZ_CN).strftime("%Y-%m-%d")


def now_cn() -> str:
    return datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M:%S")


class PointsStore:
    def __init__(self, root: str):
        self.path = os.path.join(root, "points.json")

    # ---------------- 底层 ----------------
    def _read(self) -> dict:
        with _LOCK:
            if not os.path.exists(self.path):
                return {"version": 1, "balances": {}, "bonus": {}, "ledger": []}
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if not isinstance(d, dict):
                    raise ValueError("bad points.json")
                d.setdefault("version", 1)
                d.setdefault("balances", {})
                d.setdefault("bonus", {})
                d.setdefault("ledger", [])
                return d
            except Exception:
                return {"version": 1, "balances": {}, "bonus": {}, "ledger": []}

    def _write(self, d: dict) -> None:
        with _LOCK:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)

    @staticmethod
    def _add_ledger(d: dict, uid: str, delta: int, balance: int,
                    reason: str, ref: str = "", by: str = "") -> None:
        d["ledger"].append({
            "uid": uid, "ts": now_cn(), "delta": int(delta),
            "balance": int(balance), "reason": reason, "ref": ref or "", "by": by or "",
        })
        if len(d["ledger"]) > LEDGER_MAX:
            d["ledger"] = d["ledger"][-LEDGER_MAX:]

    # ---------------- 查询 ----------------
    def balance(self, uid: str) -> int:
        d = self._read()
        try:
            return int(d["balances"].get(uid, 0))
        except Exception:
            return 0

    def state(self, uid: str) -> dict:
        """给前端的积分状态。"""
        d = self._read()
        bal = int(d["balances"].get(uid, 0) or 0)
        today = today_cn()
        claimed = (d["bonus"].get(uid) or "") == today
        return {
            "balance": bal,
            "run_cost": RUN_COST,
            "daily_bonus": DAILY_BONUS,
            "bonus_claimed_today": claimed,
            "today": today,
        }

    def history(self, uid: str, limit: int = 50) -> list:
        d = self._read()
        rows = [x for x in d["ledger"] if x.get("uid") == uid]
        return list(reversed(rows[-int(limit or 50):]))

    def all_balances(self) -> dict:
        return dict(self._read().get("balances") or {})

    # ---------------- 写 ----------------
    def grant_daily(self, uid: str) -> dict:
        """每天首次登录赠送积分；同一天重复调用不重复发。"""
        with _LOCK:
            d = self._read()
            today = today_cn()
            if (d["bonus"].get(uid) or "") == today:
                return {"granted": 0, "balance": int(d["balances"].get(uid, 0) or 0),
                        "already": True}
            bal = int(d["balances"].get(uid, 0) or 0) + DAILY_BONUS
            d["balances"][uid] = bal
            d["bonus"][uid] = today
            self._add_ledger(d, uid, DAILY_BONUS, bal, "daily_login")
            self._write(d)
            return {"granted": DAILY_BONUS, "balance": bal, "already": False}

    def charge(self, uid: str, amount: int, reason: str = "run", ref: str = "") -> dict:
        """扣积分。余额不足抛 ValueError（调用方转成 402 提示）。"""
        amount = int(amount)
        if amount <= 0:
            raise ValueError("扣减积分必须为正数")
        with _LOCK:
            d = self._read()
            bal = int(d["balances"].get(uid, 0) or 0)
            if bal < amount:
                raise ValueError(
                    f"积分不足：本次分析需要 {amount} 积分，当前余额 {bal}。"
                    f"每天首次登录可领 {DAILY_BONUS} 积分，也可联系管理员充值。")
            bal -= amount
            d["balances"][uid] = bal
            self._add_ledger(d, uid, -amount, bal, reason, ref=ref)
            self._write(d)
            return {"balance": bal, "charged": amount}

    def refund(self, uid: str, amount: int, reason: str = "refund", ref: str = "") -> dict:
        """启动失败时退回（例如扣完积分后创建任务异常）。"""
        amount = int(amount)
        if amount <= 0:
            return {"balance": self.balance(uid), "refunded": 0}
        with _LOCK:
            d = self._read()
            bal = int(d["balances"].get(uid, 0) or 0) + amount
            d["balances"][uid] = bal
            self._add_ledger(d, uid, amount, bal, reason, ref=ref)
            self._write(d)
            return {"balance": bal, "refunded": amount}

    def adjust(self, uid: str, delta: int, reason: str = "admin_adjust",
               actor: str = "") -> dict:
        """管理员手动增减。不允许把余额扣成负数。"""
        delta = int(delta)
        if delta == 0:
            raise ValueError("调整数量不能为 0")
        with _LOCK:
            d = self._read()
            bal = int(d["balances"].get(uid, 0) or 0) + delta
            if bal < 0:
                raise ValueError(
                    f"调整后余额会变成 {bal}，不能扣成负数（当前 {bal - delta}）")
            d["balances"][uid] = bal
            self._add_ledger(d, uid, delta, bal, reason, by=actor)
            self._write(d)
            return {"balance": bal, "delta": delta}
