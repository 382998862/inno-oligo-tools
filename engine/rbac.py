# -*- coding: utf-8 -*-
"""
engine.rbac — 基于角色的访问控制（菜单权限 + APP/工具权限 + 动作权限）。

设计目标（对应实际需求）
--------------------------------------------------------------------
1. **菜单权限**：不同角色登录后左侧菜单不一样（分析工具 / 我的任务 / 设置）。
2. **APP（工具）权限**：不同角色能看到、能打开的分析工具不一样。
   角色侧配置 `tools`：`"*"` = 全部工具；数组 = 白名单（工具 ID）。
3. **动作权限**：至少要能区分"能跑任务"和"只能看报告"。见 PERMS 表。

模型
--------------------------------------------------------------------
角色是**一等公民**：`data/rbac.json` 里存角色定义，管理员可在「设置 → 角色与权限」
里增删改。用户只持有 `role`（角色 ID）一个字段，改权限 = 改角色，不用逐个用户改。

落盘：
  data/rbac.json
    {"version": 1, "roles": {"<role_id>": <role>, ...}}

<role>：
  label     展示名（中文）
  desc      一句话说明
  builtin   内置角色（可编辑权限，但不可删除）
  menus     可见的左侧菜单：["tools", "tasks", "settings"]
  tools     "*"（全部）或工具 ID 数组
  perms     动作权限 key 数组

安全约束（写死在代码里，改配置也绕不过）
--------------------------------------------------------------------
* `admin` 角色恒为**全菜单 + 全工具 + 全权限**，`sanitize` 会把任何裁剪它的配置
  重新补满 —— 否则一次误操作就能把自己锁在门外。
* 内置角色不可删除；自定义角色在用（有用户占用）时不可删除，除非显式指定接管角色。
* `settings` 菜单需要至少一条"管理类"权限（user.manage / rbac.manage / tool.reload /
  data.clear）支撑，否则自动从该角色的菜单里去掉 —— 防止配出"能进设置页但什么都做不了"
  这种自相矛盾的角色。
"""
from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path

# ---------------------------------------------------------------- 常量

# 角色 ID：小写字母开头，允许数字与下划线
ROLE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,23}$")

ROLE_ADMIN = "admin"
DEFAULT_ROLE = "analyst"          # 新用户 / 未知角色的兜底角色

# 左侧菜单（key 与前端 index.html 的 data-v 一一对应）
MENUS: list[tuple[str, str, str]] = [
    ("tools", "分析工具", "工具门户：选工具、填参数、跑任务"),
    ("tasks", "我的任务", "自己跑过的全部任务与报告"),
    ("learn", "学习文档", "每个工具的使用说明与操作指引（只读）"),
    ("settings", "设置", "用户管理、角色与权限（需要管理类权限）"),
]
MENU_KEYS = tuple(k for k, _, _ in MENUS)
MENU_LABEL = {k: lbl for k, lbl, _ in MENUS}

# 动作权限
PERMS: list[tuple[str, str, str]] = [
    ("task.run", "启动任务", "运行分析任务"),
    ("task.control", "控制任务", "暂停 / 继续 / 停止 / 重试失败任务"),
    ("task.rename", "重命名任务", "给历史任务改名"),
    ("task.delete", "删除任务", "删除历史任务及其原始证据（不可恢复）"),
    ("task.export", "导出结果", "导出 CSV / 下钻报告"),
    ("audit.view", "审计他人任务", "查看其他用户的任务与报告（只读）"),
    ("user.manage", "用户管理", "新建 / 审核 / 停用 / 改角色 / 重置密码 / 删除用户"),
    ("rbac.manage", "角色与权限", "新增删除角色、编辑角色的菜单与工具权限"),
    ("tool.reload", "重载工具", "热重载 tools/ 下的工具代码"),
    ("data.clear", "清空数据", "清空运行历史或全部数据"),
    ("log.view", "查看操作日志", "查看登录、改密、用户与配置变更的审计日志（只增不改）"),
    ("guide.edit", "编辑学习文档", "在线编辑工具使用文档（富文本，覆盖内置版本）"),
    ("mail.manage", "邮箱服务", "配置注册验证用的 SMTP 服务器与发件人"),
    ("feedback.manage", "处理用户反馈", "查看 / 标记处理 / 删除用户提交的反馈与建议"),
]
PERM_KEYS = tuple(k for k, _, _ in PERMS)
PERM_LABEL = {k: lbl for k, lbl, _ in PERMS}

# 管理类权限：拥有任意一条才有资格看到「设置」菜单
ADMIN_PERMS = ("user.manage", "rbac.manage", "tool.reload", "data.clear",
               "log.view", "mail.manage", "feedback.manage")
ALL_PERMS = list(PERM_KEYS)

# 内置角色
#
# 两类权限是**正交**的，配置时别混：
#   · tools  —— APP 可见范围：能看到、能打开哪些分析工具；
#   · perms  —— 进去之后能做什么：跑任务 / 控制 / 改名 / 删除 / 导出 / 审计他人。
#
# 「新增工具不自动授权」是有意为之：tools 非 "*" 的角色，管理员加了新工具后要到
# 「设置 → 角色与权限」里勾选授权，避免新工具未经确认就暴露给所有人。
_BUILTIN: dict[str, dict] = {
    ROLE_ADMIN: {
        "label": "超级管理员", "builtin": True,
        "desc": "全部菜单、全部工具、全部权限；不受权限配置裁剪（防自锁）。",
        "menus": list(MENU_KEYS), "tools": "*", "perms": list(ALL_PERMS),
    },
    "manager": {
        "label": "主管", "builtin": True,
        "desc": "能用全部工具、能审计所有人的任务；不能改用户与角色权限。",
        "menus": ["tools", "tasks"], "tools": "*",
        "perms": ["task.run", "task.control", "task.rename", "task.delete",
                  "task.export", "audit.view"],
    },
    "analyst": {
        "label": "分析员", "builtin": True,
        "desc": "默认角色。能用被授权的工具（默认只给 CrossRx）、跑自己的任务、看自己的报告；不能删任务。",
        "menus": ["tools", "tasks"], "tools": ["crossrx"],
        "perms": ["task.run", "task.control", "task.rename", "task.export"],
    },
    "viewer": {
        "label": "只读", "builtin": True,
        "desc": "能打开被授权的工具查看报告、导出结果；不能跑任务、不能控制、不能删除。",
        "menus": ["tools", "tasks"], "tools": ["crossrx"],
        "perms": ["task.export"],
    },
}

_LOCK = threading.RLock()


def _default_root() -> str:
    return str(Path(__file__).resolve().parent.parent / "data")


class RbacError(Exception):
    """角色配置层面的可预期错误，外壳统一转 422。"""


class RbacStore:
    def __init__(self, root: str = ""):
        self.root = root or _default_root()
        self.path = os.path.join(self.root, "rbac.json")
        os.makedirs(self.root, exist_ok=True)

    # ---------------- 底层读写 ----------------
    def _read(self) -> dict:
        with _LOCK:
            if not os.path.exists(self.path):
                return {"version": 1, "roles": {}}
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    d = json.load(f)
                d.setdefault("roles", {})
                return d
            except Exception:
                # 配置损坏时不要让整个平台起不来：回落到内置默认值
                return {"version": 1, "roles": {}}

    def _write(self, d: dict) -> None:
        with _LOCK:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)

    # ---------------- 规整 ----------------
    @staticmethod
    def sanitize(role_id: str, raw: dict, fallback: dict | None = None) -> dict:
        """把外部输入规整成合法的角色定义；非法字段一律丢弃而不是报错。"""
        src = dict(fallback or {})
        src.update(raw or {})
        builtin = bool(_BUILTIN.get(role_id, {}).get("builtin")) or bool(src.get("builtin"))
        out = {
            "label": str(src.get("label") or role_id).strip()[:24] or role_id,
            "desc": str(src.get("desc") or "").strip()[:200],
            "builtin": builtin,
        }
        # tools："*" 或工具 ID 白名单
        t = src.get("tools", "*")
        if isinstance(t, str):
            out["tools"] = "*" if t.strip() in ("*", "all") else [
                x for x in re.split(r"[,\s]+", t) if x]
        elif isinstance(t, (list, tuple)):
            out["tools"] = [str(x).strip() for x in t if str(x).strip()]
        else:
            out["tools"] = []
        # menus / perms：只保留合法的 key，且去重保序
        out["menus"] = [k for k in MENU_KEYS if k in set(src.get("menus") or [])]
        # 「学习文档」是只读知识，跟着「分析工具」走：能用工具的人就应该能看文档。
        # 老角色文件里没有这个 key，不补的话上线后所有人都会「丢了」这个菜单。
        if "tools" in out["menus"] and "learn" not in out["menus"]:
            out["menus"].insert(out["menus"].index("tools") + 1, "learn")
        out["perms"] = [k for k in PERM_KEYS if k in set(src.get("perms") or [])]
        # 「设置」菜单必须有管理类权限支撑
        if "settings" in out["menus"] and not any(p in out["perms"] for p in ADMIN_PERMS):
            out["menus"] = [m for m in out["menus"] if m != "settings"]
        # 管理员恒为全权限，任何裁剪都补回来（防自锁）
        if role_id == ROLE_ADMIN:
            out.update({"label": _BUILTIN[ROLE_ADMIN]["label"], "builtin": True,
                        "menus": list(MENU_KEYS), "tools": "*", "perms": list(ALL_PERMS)})
        return out

    # ---------------- 查询 ----------------
    def _roles(self) -> dict[str, dict]:
        """内置角色永远存在（文件里缺了就补默认值），自定义角色以文件为准。"""
        d = self._read()
        stored = d.get("roles") or {}
        out: dict[str, dict] = {}
        for rid, base in _BUILTIN.items():
            out[rid] = self.sanitize(rid, stored.get(rid) or {}, base)
        for rid, raw in stored.items():
            if rid in out or not ROLE_ID_RE.match(str(rid)):
                continue
            out[rid] = self.sanitize(rid, raw or {}, {})
            out[rid]["builtin"] = False
        return out

    def roles(self) -> dict[str, dict]:
        return self._roles()

    def role(self, role_id: str) -> dict:
        return self._roles().get(role_id or "") or self._roles()[DEFAULT_ROLE]

    def role_ids(self) -> list[str]:
        return list(self._roles().keys())

    def valid_role(self, role_id: str) -> bool:
        return bool(role_id) and role_id in self._roles()

    def resolve(self, role_id: str) -> str:
        """把未知角色收敛到默认角色（旧数据/被删角色的兜底）。"""
        return role_id if self.valid_role(role_id) else DEFAULT_ROLE

    # ---------------- 权限判定 ----------------
    def menus_of(self, role_id: str) -> list[str]:
        return list(self.role(role_id).get("menus") or [])

    def perms_of(self, role_id: str) -> list[str]:
        return list(self.role(role_id).get("perms") or [])

    def allowed(self, role_id: str, perm: str) -> bool:
        return perm in self.perms_of(role_id)

    def tools_of(self, role_id: str) -> str | list[str]:
        return self.role(role_id).get("tools", [])

    def tool_allowed(self, role_id: str, tool_id: str) -> bool:
        t = self.tools_of(role_id)
        return True if t == "*" else (tool_id in (t or []))

    def filter_tools(self, role_id: str, tool_ids: list[str]) -> list[str]:
        return [t for t in tool_ids if self.tool_allowed(role_id, t)]

    # ---------------- 写操作 ----------------
    def upsert_role(self, role_id: str, patch: dict) -> dict:
        rid = str(role_id or "").strip()
        if not ROLE_ID_RE.match(rid):
            raise RbacError("角色 ID 非法（小写字母开头，允许数字与下划线，2–24 位）")
        if rid in _BUILTIN and "label" in (patch or {}) and rid == ROLE_ADMIN:
            raise RbacError("管理员角色不可改名")
        with _LOCK:
            d = self._read()
            stored = d.setdefault("roles", {})
            is_new = rid not in stored and rid not in _BUILTIN
            fallback = _BUILTIN.get(rid) or {}
            base = self.sanitize(rid, stored.get(rid) or {}, fallback)
            merged = self.sanitize(rid, patch or {}, base)
            merged["builtin"] = bool(_BUILTIN.get(rid, {}).get("builtin"))
            stored[rid] = merged
            self._write(d)
            return {"role": rid, "def": merged, "created": is_new}

    def delete_role(self, role_id: str, users_using: list[str] | None = None,
                    reassign_to: str = "") -> dict:
        rid = str(role_id or "").strip()
        if rid in _BUILTIN:
            raise RbacError("内置角色不可删除（可以改权限，但保留角色本身）")
        if not self.valid_role(rid):
            raise RbacError("角色不存在")
        in_use = list(users_using or [])
        if in_use:
            if not reassign_to:
                raise RbacError(
                    f"还有 {len(in_use)} 个用户在使用该角色，请先指定接管角色")
            if reassign_to == rid or not self.valid_role(reassign_to):
                raise RbacError("接管角色非法")
        with _LOCK:
            d = self._read()
            (d.get("roles") or {}).pop(rid, None)
            self._write(d)
        return {"role": rid, "deleted": True, "reassign_to": reassign_to}

    # ---------------- 启动自愈 ----------------
    def ensure_file(self) -> bool:
        """首次启动把内置角色落盘（让管理员在界面上看到并微调）。返回是否新建。"""
        with _LOCK:
            if os.path.exists(self.path):
                return False
            d = {"version": 1, "roles": {
                rid: self.sanitize(rid, base, base) for rid, base in _BUILTIN.items()}}
            self._write(d)
            return True

    # ---------------- 供前端渲染 ----------------
    def describe(self) -> dict:
        """角色 + 可选项字典（前端"角色与权限"页一次拉全）。"""
        return {
            "roles": self._roles(),
            "role_ids": self.role_ids(),
            "default_role": DEFAULT_ROLE,
            "menus": [{"key": k, "label": l, "desc": d} for k, l, d in MENUS],
            "perms": [{"key": k, "label": l, "desc": d} for k, l, d in PERMS],
            "admin_perms": list(ADMIN_PERMS),
        }


# 模块级单例（与 engine.auth 的 auth 单例同级；路径与 platform.DATA_DIR 一致）
store = RbacStore()


def configure(root: str) -> RbacStore:
    global store
    store = RbacStore(root)
    return store


# ---------------- 便捷函数（转发到单例） ----------------


def roles() -> dict[str, dict]:
    return store.roles()


def role(role_id: str) -> dict:
    return store.role(role_id)


def role_ids() -> list[str]:
    return store.role_ids()


def valid_role(role_id: str) -> bool:
    return store.valid_role(role_id)


def resolve(role_id: str) -> str:
    return store.resolve(role_id)


def menus_of(role_id: str) -> list[str]:
    return store.menus_of(role_id)


def perms_of(role_id: str) -> list[str]:
    return store.perms_of(role_id)


def allowed(role_id: str, perm: str) -> bool:
    return store.allowed(role_id, perm)


def tools_of(role_id: str):
    return store.tools_of(role_id)


def tool_allowed(role_id: str, tool_id: str) -> bool:
    return store.tool_allowed(role_id, tool_id)


def filter_tools(role_id: str, tool_ids: list[str]) -> list[str]:
    return store.filter_tools(role_id, tool_ids)


def role_label(role_id: str) -> str:
    return store.role(role_id).get("label") or role_id


def describe() -> dict:
    return store.describe()
