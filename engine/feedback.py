# -*- coding: utf-8 -*-
"""用户反馈 / 建议：落盘 + 供管理员处理。

为什么要落盘而不是只发邮件
--------------------------
邮件只是「通知」，不是「记录」。SMTP 没配、被对方判成垃圾邮件、或者管理员
误删了邮件，反馈就没了。所以**先落盘、再发信**：发信失败只影响提醒，
不影响反馈本身；管理员在「设置 → 反馈建议」里始终能看到全部。

结构（`data/feedback.json`）
----------------------------
    {"version": 1, "seq": 0, "items": [<item>, ...]}

<item>：
    id          自增编号 fb_0001（给人看的，方便口头沟通"第 7 条"）
    uid/username/display_name  提交人（uid 冗余存一份，用户删号后仍可追溯）
    kind        suggest | bug | data | other
    title       一句话摘要（可空，服务端会从正文首句补）
    body        正文
    page        提交时所在页面（工具 id / 视图名），排查问题很关键
    status      new | done
    created_at / handled_at / handled_by
    mail        邮件通知结果：sent | skipped | failed（+ mail_error）

为什么不做「用户查看自己的反馈」
--------------------------------
内部平台，用户点完提交就结束了；再做一个"我的反馈"列表，反而会让人以为
要在这里对话。真需要追问，管理员会用邮件/企微找人。
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime

KINDS = {
    "suggest": "功能建议",
    "bug": "问题反馈",
    "data": "数据/结果有误",
    "other": "其他",
}
MAX_TITLE = 80
MAX_BODY = 3000
MIN_BODY = 4
MAX_ITEMS = 2000          # 上限，防止无限增长（超出后丢最旧的已处理项）


class FeedbackError(ValueError):
    """反馈内容不合法（消息可直接展示给用户）。"""


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


class FeedbackStore:
    def __init__(self, data_dir: str) -> None:
        self.path = os.path.join(data_dir, "feedback.json")
        self._lock = threading.RLock()
        self._data: dict | None = None

    # ------------------------------------------------------------ 读写
    def _default(self) -> dict:
        return {"version": 1, "seq": 0, "items": []}

    def _load(self) -> dict:
        if self._data is not None:
            return self._data
        d = self._default()
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                if isinstance(raw.get("items"), list):
                    d["items"] = [x for x in raw["items"] if isinstance(x, dict) and x.get("id")]
                if isinstance(raw.get("seq"), int):
                    d["seq"] = raw["seq"]
        except FileNotFoundError:
            pass
        except Exception:  # noqa: BLE001 - 文件坏了也不能让反馈入口报错
            pass
        self._data = d
        return d

    def _save(self, d: dict) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    # ------------------------------------------------------------ 写
    def add(self, uid: str, username: str, display_name: str, kind: str,
            title: str, body: str, page: str = "", email: str = "") -> dict:
        kind = (kind or "suggest").strip()
        if kind not in KINDS:
            raise FeedbackError("反馈类型不合法")
        body = (body or "").strip()
        if len(body) < MIN_BODY:
            raise FeedbackError("请把问题/建议写清楚一点（至少 %d 个字）" % MIN_BODY)
        if len(body) > MAX_BODY:
            raise FeedbackError("内容太长了（上限 %d 字），可以分几次提交" % MAX_BODY)
        title = (title or "").strip()
        if not title:
            # 没写标题就用正文首句，邮件主题和列表里都能一眼看明白
            first = re.split(r"[。！？!?\n]", body)[0].strip()
            title = (first[:28] + "…") if len(first) > 28 else (first or "无标题")
        title = title[:MAX_TITLE]

        with self._lock:
            d = self._load()
            d["seq"] = int(d.get("seq") or 0) + 1
            item = {
                "id": "fb_%04d" % d["seq"],
                "uid": uid, "username": username, "display_name": display_name or username,
                "email": email or "",
                "kind": kind, "kind_label": KINDS[kind],
                "title": title, "body": body, "page": (page or "")[:120],
                "status": "new", "created_at": now_iso(),
                "handled_at": "", "handled_by": "",
                "mail": "pending", "mail_error": "",
            }
            d["items"].append(item)
            # 超上限先丢最旧的已处理项，宁可少留历史也不让文件无限涨
            if len(d["items"]) > MAX_ITEMS:
                done = [x for x in d["items"] if x.get("status") == "done"]
                drop = {x["id"] for x in done[:len(d["items"]) - MAX_ITEMS]}
                d["items"] = [x for x in d["items"] if x["id"] not in drop]
            self._save(d)
            return dict(item)

    def set_mail(self, fid: str, result: str, error: str = "") -> None:
        """记录邮件通知结果（sent / skipped / failed）。失败不影响反馈本身。"""
        with self._lock:
            d = self._load()
            for x in d["items"]:
                if x["id"] == fid:
                    x["mail"] = result
                    x["mail_error"] = (error or "")[:200]
                    self._save(d)
                    return

    def set_status(self, fid: str, status: str, actor: str = "") -> dict:
        if status not in ("new", "done"):
            raise FeedbackError("状态只能是 new / done")
        with self._lock:
            d = self._load()
            for x in d["items"]:
                if x["id"] == fid:
                    x["status"] = status
                    if status == "done":
                        x["handled_at"] = now_iso()
                        x["handled_by"] = actor
                    else:
                        x["handled_at"] = ""
                        x["handled_by"] = ""
                    self._save(d)
                    return dict(x)
        raise FeedbackError("反馈不存在（可能已被删除）")

    def delete(self, fid: str) -> bool:
        with self._lock:
            d = self._load()
            before = len(d["items"])
            d["items"] = [x for x in d["items"] if x["id"] != fid]
            if len(d["items"]) == before:
                return False
            self._save(d)
            return True

    # ------------------------------------------------------------ 读
    def list(self, status: str = "", limit: int = 200) -> list[dict]:
        with self._lock:
            items = list(self._load()["items"])
        if status in ("new", "done"):
            items = [x for x in items if x.get("status") == status]
        items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        return items[:max(1, min(int(limit or 200), 500))]

    def new_count(self) -> int:
        with self._lock:
            return len([x for x in self._load()["items"] if x.get("status") == "new"])

    def count_today(self, uid: str) -> int:
        """某个用户今天提交了几条（用于限流，避免刷屏）。"""
        today = datetime.now().strftime("%Y-%m-%d")
        with self._lock:
            return len([x for x in self._load()["items"]
                        if x.get("uid") == uid and (x.get("created_at") or "").startswith(today)])
