# -*- coding: utf-8 -*-
"""登录通知：管理员撰写公告，用户登录后以遮罩方式展示一次。

与 `notifications`（顶栏铃铛）的区别
----------------------------------
* **铃铛的「待处理」区**是「状态型提醒」：任务在跑、有账号待审，状态消失提醒就消失，
  没有已读概念。
* **本模块**是「公告」：管理员主动发布，需要用户确认看过，因此有**已读记录**。
  但已读只表示「不再弹遮罩」，公告本身仍留在铃铛的「公告」历史区可回看
  （见 `history`）—— 误关一次不该让通知永久消失。

设计取舍
--------
* 已读粒度是「用户 × 单条公告」。读完打勾，之后不再弹。
* 想再让全体看一遍，管理员点「重新提醒」（清空该条的全部已读记录），
  而不是新建一条 —— 避免列表里堆一串内容相同的公告。
* 受众按**角色**圈定，空数组 = 所有人。不做按人推送：内部平台规模用不上，
  而且一旦有人换岗，按人的名单就会失效。
"""
from __future__ import annotations

import json
import os
import threading
import time

LEVELS = ("info", "warn", "danger", "success")
MAX_TITLE = 60
MAX_BODY = 4000
MAX_HISTORY = 60   # 铃铛里最多回看 60 条，避免面板被历史撑爆


class NoticeError(ValueError):
    """公告参数不合法（前端可直接展示 message）。"""


class NoticeStore:
    def __init__(self, data_dir: str) -> None:
        self.path = os.path.join(data_dir, "notices.json")
        self._lock = threading.RLock()
        self._data: dict | None = None

    # ------------------------------------------------------------ 读写
    def _default(self) -> dict:
        return {"version": 1, "seq": 0, "items": [], "reads": {}}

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
                if isinstance(raw.get("reads"), dict):
                    d["reads"] = {str(k): [str(i) for i in v if isinstance(i, str)]
                                  for k, v in raw["reads"].items() if isinstance(v, list)}
                if isinstance(raw.get("seq"), int):
                    d["seq"] = raw["seq"]
        except FileNotFoundError:
            pass
        except Exception:  # noqa: BLE001 - 配置损坏时退回空列表，别把平台拖垮
            pass
        self._data = d
        return d

    def _save(self, d: dict) -> None:
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except Exception:  # noqa: BLE001 - 落盘失败不影响本次进程内的数据
            pass

    # ------------------------------------------------------------ 读
    def _read_count(self, d: dict, nid: str) -> int:
        return sum(1 for ids in d["reads"].values() if nid in ids)

    def list_all(self) -> list[dict]:
        """管理员视图：含已读人数。"""
        with self._lock:
            d = self._load()
            out = []
            for it in d["items"]:
                out.append({**it, "read_count": self._read_count(d, it["id"])})
            out.sort(key=lambda x: x.get("created_at") or "", reverse=True)
            return out

    def history(self, uid: str, role: str, limit: int = MAX_HISTORY) -> list[dict]:
        """该用户可见的公告**历史**（含已读），按发布时间倒序。

        与 `pending` 的区别：这里**不按已读过滤**。用户点了「我知道了」之后，
        公告不能就此消失 —— 顶栏铃铛要能回看，否则误关一次就再也找不到了。
        只按可见性（启用 + 角色）过滤，并用 `read` 标记区分未读/已读。
        """
        with self._lock:
            d = self._load()
            seen = set(d["reads"].get(uid) or [])
            out = []
            for it in d["items"]:
                if not it.get("enabled", True):
                    continue
                roles = it.get("roles") or []
                if roles and role not in roles:
                    continue
                row = {k: it[k] for k in ("id", "title", "body", "level", "created_at")
                       if k in it}
                row["read"] = it["id"] in seen
                out.append(row)
            out.sort(key=lambda x: x.get("created_at") or "", reverse=True)
            return out[:limit]

    def pending(self, uid: str, role: str) -> list[dict]:
        """该用户还没确认过的、且对他可见的公告。按发布时间正序（先发的先看）。"""
        with self._lock:
            d = self._load()
            seen = set(d["reads"].get(uid) or [])
            out = []
            for it in d["items"]:
                if not it.get("enabled", True):
                    continue
                if it["id"] in seen:
                    continue
                roles = it.get("roles") or []
                if roles and role not in roles:
                    continue
                out.append({k: it[k] for k in ("id", "title", "body", "level", "created_at")
                            if k in it})
            out.sort(key=lambda x: x.get("created_at") or "")
            return out

    # ------------------------------------------------------------ 写
    def create(self, title: str, body: str, level: str = "info",
               roles: list | None = None, enabled: bool = True) -> dict:
        title, body, level = self._check(title, body, level)
        with self._lock:
            d = self._load()
            d["seq"] = int(d.get("seq") or 0) + 1
            nid = "n%d" % d["seq"]
            now = time.strftime("%Y-%m-%dT%H:%M:%S")
            it = {"id": nid, "title": title, "body": body, "level": level,
                  "roles": [str(r) for r in (roles or []) if str(r).strip()],
                  "enabled": bool(enabled), "created_at": now, "updated_at": now}
            d["items"].append(it)
            self._save(d)
            return {**it, "read_count": 0}

    def update(self, nid: str, title: str | None = None, body: str | None = None,
               level: str | None = None, roles: list | None = None,
               enabled: bool | None = None) -> dict:
        with self._lock:
            d = self._load()
            it = next((x for x in d["items"] if x["id"] == nid), None)
            if it is None:
                raise NoticeError("通知不存在：%s" % nid)
            if title is not None or body is not None or level is not None:
                it["title"], it["body"], it["level"] = self._check(
                    title if title is not None else it["title"],
                    body if body is not None else it["body"],
                    level if level is not None else it.get("level", "info"))
            if roles is not None:
                it["roles"] = [str(r) for r in roles if str(r).strip()]
            if enabled is not None:
                it["enabled"] = bool(enabled)
            it["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            self._save(d)
            return {**it, "read_count": self._read_count(d, nid)}

    def delete(self, nid: str) -> dict:
        with self._lock:
            d = self._load()
            if not any(x["id"] == nid for x in d["items"]):
                raise NoticeError("通知不存在：%s" % nid)
            d["items"] = [x for x in d["items"] if x["id"] != nid]
            for uid in list(d["reads"].keys()):
                d["reads"][uid] = [i for i in d["reads"][uid] if i != nid]
                if not d["reads"][uid]:
                    d["reads"].pop(uid, None)
            self._save(d)
            return {"id": nid}

    def mark_read(self, nid: str, uid: str) -> dict:
        with self._lock:
            d = self._load()
            if not any(x["id"] == nid for x in d["items"]):
                raise NoticeError("通知不存在：%s" % nid)
            lst = d["reads"].setdefault(uid, [])
            if nid not in lst:
                lst.append(nid)
                self._save(d)
            return {"id": nid, "read": True}

    def reset_reads(self, nid: str) -> dict:
        """清空某条公告的已读记录 —— 让所有人下次登录再看到一次。"""
        with self._lock:
            d = self._load()
            if not any(x["id"] == nid for x in d["items"]):
                raise NoticeError("通知不存在：%s" % nid)
            n = 0
            for uid in list(d["reads"].keys()):
                if nid in d["reads"][uid]:
                    d["reads"][uid] = [i for i in d["reads"][uid] if i != nid]
                    n += 1
                    if not d["reads"][uid]:
                        d["reads"].pop(uid, None)
            self._save(d)
            return {"id": nid, "cleared": n}

    def _check(self, title: str, body: str, level: str) -> tuple:
        title = (title or "").strip()
        body = (body or "").strip()
        level = (level or "info").strip()
        if not title:
            raise NoticeError("通知标题不能为空")
        if len(title) > MAX_TITLE:
            raise NoticeError("标题最多 %d 个字" % MAX_TITLE)
        if not body:
            raise NoticeError("通知内容不能为空")
        if len(body) > MAX_BODY:
            raise NoticeError("内容最多 %d 个字" % MAX_BODY)
        if level not in LEVELS:
            level = "info"
        return title, body, level
