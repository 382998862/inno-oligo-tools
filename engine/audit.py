# -*- coding: utf-8 -*-
"""操作日志（审计）。

为什么单独一个模块
----------------
平台的「任务」已经由 runs 记录，「积分」由 points 记录，但**谁在什么时候登录过、
谁改了别人的角色、谁调了工具单价**这类「人的动作」原先只存在于运行日志里，
翻不了。本模块就是这张台账。

存储选型：按月追加的 JSONL
------------------------
* 追加写（`a` 模式）天然并发安全，不需要每次读全量再写回；
* JSONL 单行损坏只丢一行，不像 JSON 数组坏一个字节整份报废；
* 按 `audit-YYYY-MM.jsonl` 分文件，查「最近 7 天」只读最近 1–2 个文件。

刻意不做的事
------------
* **不记密码、不记令牌**。`detail` 里只放人能读的说明（如"角色 analyst → manager"）。
* **不做删除 / 修改接口**。审计日志一旦可编辑就失去意义，只提供查询。
* 写失败绝不影响主流程：所有落盘都 try/except 吞掉，业务该成功还成功。
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta

# 动作字典：key -> (中文名, 分组)
# 分组只用于前端把筛选下拉分组，别在业务里当逻辑用。
ACTS: dict[str, tuple[str, str]] = {
    # —— 账号与登录 ——
    "login_ok":        ("登录成功", "登录"),
    "login_fail":      ("登录失败", "登录"),
    "logout":          ("退出登录", "登录"),
    "password":        ("修改密码", "登录"),
    "register":        ("提交注册", "登录"),
    # —— 用户管理 ——
    "user_create":     ("新建用户", "用户"),
    "user_status":     ("审核 / 启停账号", "用户"),
    "user_role":       ("变更角色", "用户"),
    "user_pwd_reset":  ("重置密码", "用户"),
    "user_points":     ("调整积分", "用户"),
    "user_delete":     ("删除用户", "用户"),
    # —— 角色权限 ——
    "role_create":     ("新建角色", "权限"),
    "role_update":     ("修改角色", "权限"),
    "role_delete":     ("删除角色", "权限"),
    # —— 公告 ——
    "notice_create":   ("发布公告", "公告"),
    "notice_update":   ("修改公告", "公告"),
    "notice_delete":   ("删除公告", "公告"),
    "notice_reset":    ("重新提醒公告", "公告"),
    # —— 工具与分类 ——
    "cat_create":      ("新增分类", "工具"),
    "cat_update":      ("修改分类", "工具"),
    "cat_delete":      ("删除分类", "工具"),
    "cat_move":        ("调整分类顺序", "工具"),
    "tool_meta":       ("改工具归属 / 单价", "工具"),
    "tool_move":       ("调整工具顺序", "工具"),
    "catalog_reset":   ("重置工具配置", "工具"),
    "tool_reload":     ("重载工具代码", "工具"),
    # —— 学习文档 ——
    "guide_save":      ("编辑学习文档", "文档"),
    "guide_reset":     ("恢复内置文档", "文档"),
    # —— 任务与数据 ——
    "run_start":       ("启动任务", "任务"),
    "run_stop":        ("停止任务", "任务"),
    "run_delete":      ("删除任务", "任务"),
    "data_clear":      ("清空数据", "任务"),
}

GROUPS = ("登录", "用户", "权限", "公告", "工具", "文档", "任务")
MAX_LINES = 200_000          # 单次查询最多扫这么多行，防止日志涨到几百万后拖死接口
MAX_LIMIT = 5000             # 明细页单页上限（导出也走这个接口）


def act_label(act: str) -> str:
    return (ACTS.get(act) or (act, ""))[0]


def act_group(act: str) -> str:
    return (ACTS.get(act) or ("", ""))[1]


class AuditLog:
    def __init__(self, data_dir: str) -> None:
        self.dir = os.path.join(data_dir, "audit")
        self._lock = threading.RLock()

    # ------------------------------------------------------------ 写
    def log(self, act: str, user: dict | None = None, ip: str = "",
            target: str = "", detail: str = "", ok: bool = True,
            uid: str = "", name: str = "") -> None:
        """记一条。`user` 可传原始用户记录或 None（如匿名登录失败）。

        任何异常都吞掉：审计不能反过来把业务搞挂。
        """
        try:
            u = user or {}
            rec = {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "act": act,
                "label": act_label(act),
                "group": act_group(act),
                "ok": bool(ok),
                "uid": str(uid or u.get("uid") or ""),
                "user": str(name or u.get("username") or ""),
                "role": str(u.get("role") or ""),
                "ip": str(ip or ""),
                "target": str(target or "")[:120],
                "detail": str(detail or "")[:500],
            }
            line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
            os.makedirs(self.dir, exist_ok=True)
            path = os.path.join(self.dir, "audit-%s.jsonl" % time.strftime("%Y-%m"))
            with self._lock:
                with open(path, "a", encoding="utf-8", newline="\n") as f:
                    f.write(line + "\n")
        except Exception:  # noqa: BLE001 - 审计失败不能影响业务
            pass

    # ------------------------------------------------------------ 读
    def _files(self, since: str = "", until: str = "") -> list[str]:
        """按月文件倒序。since/until 是 ISO 时间串，用前 7 位（YYYY-MM）粗筛。"""
        try:
            names = [n for n in os.listdir(self.dir)
                     if n.startswith("audit-") and n.endswith(".jsonl")]
        except FileNotFoundError:
            return []
        lo = (since or "")[:7]
        hi = (until or "")[:7]
        out = []
        for n in names:
            ym = n[6:-6]
            if lo and ym < lo:
                continue
            if hi and ym > hi:
                continue
            out.append(os.path.join(self.dir, n))
        out.sort(reverse=True)
        return out

    def query(self, act: str = "", group: str = "", ok: str = "", uid: str = "",
              q: str = "", since: str = "", until: str = "",
              limit: int = 100, offset: int = 0) -> dict:
        """按条件查明细。返回 {items, total, scanned, limit, offset}。

        `total` 是**过滤后的总数**（分页要用），`scanned` 是实际扫过的行数，
        触顶 MAX_LINES 时前端可以提示「只统计了最近 N 条」。
        """
        limit = max(1, min(int(limit or 100), MAX_LIMIT))
        offset = max(0, int(offset or 0))
        kw = (q or "").strip().lower()
        okf = "" if ok in ("", None) else ("1" if str(ok) in ("1", "true", "ok") else "0")
        hits: list[dict] = []
        scanned = 0
        for path in self._files(since, until):
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        scanned += 1
                        if scanned > MAX_LINES:
                            break
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            r = json.loads(line)
                        except Exception:  # noqa: BLE001 - 单行坏了跳过
                            continue
                        ts = str(r.get("ts") or "")
                        if since and ts < since:
                            continue
                        if until and ts > until:
                            continue
                        if act and r.get("act") != act:
                            continue
                        if group and r.get("group") != group:
                            continue
                        if okf and ("1" if r.get("ok") else "0") != okf:
                            continue
                        if uid and r.get("uid") != uid:
                            continue
                        if kw and kw not in (
                                str(r.get("user") or "") + " " + str(r.get("ip") or "") + " "
                                + str(r.get("target") or "") + " " + str(r.get("detail") or "")
                                + " " + str(r.get("label") or "")).lower():
                            continue
                        hits.append(r)
                if scanned > MAX_LINES:
                    break
            except FileNotFoundError:
                continue
            except Exception:  # noqa: BLE001
                continue
        # 文件是倒序读的，但同月内是正序 —— 统一按时间倒序排
        hits.sort(key=lambda x: str(x.get("ts") or ""), reverse=True)
        return {"items": hits[offset:offset + limit], "total": len(hits),
                "scanned": scanned, "limit": limit, "offset": offset,
                "truncated": scanned >= MAX_LINES}

    def facets(self, days: int = 30) -> dict:
        """近 N 天各动作的条数，用于筛选下拉显示数量。"""
        since = (datetime.now() - timedelta(days=max(1, int(days or 30)))).isoformat(
            timespec="seconds")
        counts: dict[str, int] = {}
        fails = 0
        for path in self._files(since, ""):
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            x = json.loads(line)
                        except Exception:  # noqa: BLE001
                            continue
                        if str(x.get("ts") or "") < since:
                            continue
                        a = str(x.get("act") or "")
                        counts[a] = counts.get(a, 0) + 1
                        if not x.get("ok"):
                            fails += 1
            except Exception:  # noqa: BLE001
                continue
        return {"days": days, "since": since, "counts": counts, "fails": fails,
                "total": sum(counts.values()), "groups": list(GROUPS)}

    def known_acts(self) -> list[dict]:
        return [{"key": k, "label": v[0], "group": v[1]} for k, v in ACTS.items()]
