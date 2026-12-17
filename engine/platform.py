# -*- coding: utf-8 -*-
"""
engine.platform — 平台级单例与用户上下文（外壳与各工具适配器共用）。

为什么单独一个模块：`server.py`（外壳）与 `tools/<id>/adapter.py`（各工具）都要用
认证、用户上下文、任务索引这些**平台服务**。若把这些放在 server.py 里，工具适配器
导入 server 就会与 server 导入工具注册表形成循环导入。故抽到本模块，
让依赖方向变成单向： tools/* → engine.platform ← server.py

目录布局（平台）：
  data/
    users.json  .auth_secret        账号与令牌签名密钥
    users/<uid>/                    按用户隔离
      userscope.json                视图状态（当前查看/正在跑的 run）
      runs/index.json               统一任务索引（每条带 tool_id）
      runs/<run_id>/                某次任务（跨工具统一归档）
      tools/<tid>/                  各工具自己的用户级工作区
        config.json                 该工具的「当前配置」
        <工具的缓存/上传目录>
  tools/<tid>/                      工具代码
    tool.json  adapter.py  web/
"""
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

from fastapi import Depends, HTTPException, Request

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

DATA_DIR = BASE_DIR / "data"
USERS_DIR = DATA_DIR / "users"
TOOLS_DIR = BASE_DIR / "tools"
WEB_DIR = BASE_DIR / "web"
LEGACY_MARKER = DATA_DIR / ".platform_v2_migrated"

for _d in (DATA_DIR, USERS_DIR, TOOLS_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def _seed_data_if_missing() -> None:
    """云端部署专用：首次启动把初始账号落到 data/，之后 data/ 归运行环境所有。

    为什么要这一步：部署包里只带 `data.seed/`（初始账号 + 角色），**不带 `data/`**。
    首次启动把种子拷进 data/；此后用户在云端改的密码、建的账号、跑的任务都写在 data/ 里，
    **重新发布只替换代码、绝不动 data/** —— 否则每次更新都会把用户设置的账密重置
    （实测踩过：每次发布都用本地 users.json 覆盖云端，用户改的密码全部丢失）。

    本地开发不受影响：本地 data/users.json 已存在，这里直接跳过。
    """
    import shutil

    seed = BASE_DIR / "data.seed"
    if not (seed / "users.json").exists():
        return                                   # 本地开发 / 老部署：没有种子，什么都不做
    if (DATA_DIR / "users.json").exists():
        return                                   # 云端已有账号数据：绝不能覆盖
    for name in ("users.json", "rbac.json"):
        src, dst = seed / name, DATA_DIR / name
        if src.exists() and not dst.exists():
            shutil.copy2(src, dst)


_seed_data_if_missing()

# ---------------------------------------------------------------- 平台单例
# 注意：auth / registry 在模块导入期即创建（与之前的 server.py 行为一致）。

from engine import rbac  # noqa: E402
from engine.auth import (  # noqa: E402
    ROLE_ADMIN, ROLE_USER, ST_ACTIVE, ST_DISABLED, ST_PENDING,
    ST_REJECTED, STATUS_LABEL, AuthStore, client_ip, verify_password,
)
from engine.store import Store  # noqa: E402
from engine.runs import (  # noqa: E402
    LEGACY_TOOL_ID, RS_DONE, RS_EMPTY, RS_PARTIAL, RS_RUNNING,
    RUN_STATUS_LABEL, RunsStore, run_tool_id, valid_run_id,
)
from engine.tools import (  # noqa: E402
    CAP_CSV, CAP_DRILL, CAP_PAUSE, CAP_REPORT, CAP_RETRY, CAP_RESUME, CAP_STOP,
    RunContext, ToolBase, ToolError, ToolNotFound, ToolRegistry,
)

auth = AuthStore(str(DATA_DIR))
# 角色权限：与 auth 同级，落盘 data/rbac.json（内置角色首次启动自动落盘）
rbac.configure(str(DATA_DIR))
rbac.store.ensure_file()
# 回收区与 data/ 同盘，保证「搬进回收区」是原子重命名
from engine import safedel  # noqa: E402

safedel.configure(str(DATA_DIR / ".trash"))
# 注册表**不在导入期扫描**：扫描会导入各工具的 adapter.py，而 adapter 又要 import
# engine.platform。若在导入期扫描，adapter 拿到的将是「只执行了一半」的 platform 模块。
# 因此由 server.py 在自身导入完成后显式调用 init_registry()（见下）。
registry = ToolRegistry(str(TOOLS_DIR))
_registry_ready = False


def init_registry() -> ToolRegistry:
    """扫描工具目录（幂等）。必须在 engine.platform 完全导入之后调用。"""
    global _registry_ready
    registry.scan()
    _registry_ready = True
    return registry


def reload_registry() -> ToolRegistry:
    """热重载工具目录（开发期用）。"""
    registry.reload()
    return registry


def registry_ready() -> bool:
    return _registry_ready

_LOCK = threading.RLock()


# ================================================================ 用户上下文


class UserCtx:
    """单个用户的运行时上下文。

    平台化后一个用户会有**多个工具**，因此：
      · 任务归档 runs / 任务目录 run_dir 是**跨工具共享**的（统一任务索引）；
      · 「当前配置」与工具级缓存按**工具**分目录（data/users/<uid>/tools/<tid>/）；
      · 工具的运行态（如 CrossRx 的编排器）按工具各存一份，互不干扰。
    """

    def __init__(self, uid: str):
        self.uid = uid
        self.root = Path(str(USERS_DIR)) / uid
        self.root.mkdir(parents=True, exist_ok=True)
        self.runs = RunsStore(str(self.root))
        self._stores: dict[str, Store] = {}
        self._runtimes: dict[str, object] = {}
        self._active: dict[str, str] = {}      # tid -> 正在跑/最近跑的 run_id
        self._tasks: dict[str, object] = {}    # tid -> asyncio.Task（跑完即清）

    # ---------------- 工具级工作区 ----------------
    def tool_root(self, tid: str) -> Path:
        if not tid:
            raise ValueError("tool_id 不能为空")
        p = self.root / "tools" / tid
        p.mkdir(parents=True, exist_ok=True)
        return p

    def tool_store(self, tid: str) -> Store:
        """该工具的「当前配置」仓库（config.json），按工具各自一份。"""
        with _LOCK:
            s = self._stores.get(tid)
            if s is None:
                s = Store(str(self.tool_root(tid)))
                self._stores[tid] = s
            return s

    # ---------------- 任务目录 ----------------
    def run_dir(self, run_id: str) -> str:
        return self.runs.run_dir(run_id)

    def run_store(self, run_id: str) -> Store:
        return Store(self.runs.run_dir(run_id))

    # ---------------- 工具运行时（单例） ----------------
    def runtime(self, tid: str, factory=None):
        """取该工具在此用户下的运行时对象（如 CrossRx 的 Orchestrator）。

        factory 仅在该工具首次取用时调用一次；之后复用。
        """
        with _LOCK:
            rt = self._runtimes.get(tid)
            if rt is None and factory is not None:
                rt = factory()
                self._runtimes[tid] = rt
            return rt

    def drop_runtime(self, tid: str) -> None:
        with _LOCK:
            self._runtimes.pop(tid, None)
            self._stores.pop(tid, None)
            self._active.pop(tid, None)

    # ---------------- 当前任务（按工具） ----------------
    def set_active_run(self, tid: str, run_id: str) -> None:
        with _LOCK:
            self._active[tid] = run_id

    def current_run_id(self, tid: str = "") -> str:
        """当前工具/平台「正在跑或最近跑」的任务 ID。

        优先级：本会话绑定过的 → 索引里仍在 running 的 → 该工具最近的一个任务。
        最后一档是为了「打开工作区时能直接看到上次的结果」，而不是一片空白。
        """
        if tid:
            rid = self._active.get(tid, "")
            if rid and self.runs.exists(rid):
                return rid
            rid = self.runs.running_run_id(tool=tid)
            if rid:
                self._active[tid] = rid
                return rid
            recent = self.runs.list_runs(tool=tid, limit=1)
            return recent[0]["run_id"] if recent else ""
        rid = self.runs.running_run_id()
        if rid:
            return rid
        runs = self.runs.list_runs(limit=1)
        return runs[0]["run_id"] if runs else ""

    def set_task(self, tid: str, task) -> None:
        with _LOCK:
            self._tasks[tid] = task

    def pop_task(self, tid: str):
        with _LOCK:
            return self._tasks.pop(tid, None)

    def task(self, tid: str):
        with _LOCK:
            return self._tasks.get(tid)

    # ---------------- 视图状态 ----------------
    def view_run_id(self, tid: str = "") -> str:
        """报告页当前查看的任务；给了 tid 就校验它确实属于该工具。"""
        rid = self.runs.view_run_id()
        if not rid or not self.runs.exists(rid):
            return ""
        if tid and run_tool_id(self.runs.get(rid) or {}) != tid:
            return ""
        return rid

    def tool_caches(self, tid: str) -> dict:
        """工具的缓存路径（taxonomy / 序列片段等，用户级、跨任务复用）。"""
        tr = self.tool_root(tid)
        return {"taxonomy_cache": str(tr / "taxonomy_cache.json"),
                "seq_cache": str(tr / "seq")}


_CTX: dict[str, UserCtx] = {}
_CTX_LOCK = threading.RLock()


def ctx_of(uid: str) -> UserCtx:
    with _CTX_LOCK:
        c = _CTX.get(uid)
        if c is None:
            c = UserCtx(uid)
            _CTX[uid] = c
        return c


def drop_ctx(uid: str) -> None:
    with _CTX_LOCK:
        _CTX.pop(uid, None)


def all_ctx() -> list[UserCtx]:
    return [ctx_of(u["uid"]) for u in auth.raw_users()]


# ================================================================ 鉴权依赖


def _extract_token(request) -> str:
    """按优先级取本平台签发的令牌（`v1.` 前缀）。

    反向代理 / 网关会往请求里塞自己的凭证（注入 Authorization、或在 URL 上追加
    token 参数），**不能无脑取** —— 否则网关的凭证会被当成我们的令牌去验签，
    结果是"所有人都登录已过期"，一进页面就被踢回登录页（公网部署实测踩过）。

    规则：
      1. `X-Auth-Token` 头（我们的专有通道，网关不会碰）；
      2. `Authorization: Bearer <tok>`，且 `<tok>` 必须以 `v1.` 开头；
      3. query 的 `xauth` / `token`，同样必须以 `v1.` 开头（iframe/<script>/下载用）。
    不符合格式的直接忽略，绝不去验签。
    """
    def ours(cand: str | None) -> str:
        c = (cand or "").strip()
        return c if c.startswith("v1.") else ""

    tok = ours(request.headers.get("x-auth-token"))
    if tok:
        return tok
    h = request.headers.get("authorization", "") or ""
    if h.lower().startswith("bearer "):
        tok = ours(h[7:])
        if tok:
            return tok
    for key in ("xauth", "token"):
        tok = ours(request.query_params.get(key))
        if tok:
            return tok
    return ""


async def current_user(request: Request) -> dict:
    """FastAPI 依赖：解析令牌并回查用户状态。

    令牌自包含，但**必须回查用户状态** —— 用户被停用/删除后，旧令牌要立刻失效。
    这里用 peek_token（只看签名与过期）而不是 verify_token，为的是能区分
    「登录已过期」与「账号被停用/删除」两种情形，给出对用户有用的话术。
    """
    tok = _extract_token(request)
    if not tok:
        raise HTTPException(status_code=401, detail="未登录")
    uid = auth.peek_token(tok)
    if not uid:
        raise HTTPException(status_code=401, detail="登录已过期，请重新登录")
    u = auth.get(uid)
    if not u:
        raise HTTPException(status_code=401, detail="账号不存在或已被删除")
    if u.get("status") != ST_ACTIVE:
        raise HTTPException(
            status_code=403,
            detail=f"账号{STATUS_LABEL.get(u.get('status'), '状态异常')}，请联系管理员")
    return auth.public_view(u)


async def admin_only(user: dict = Depends(current_user)) -> dict:
    """FastAPI 依赖：仅管理员可用。"""
    if user.get("role") != ROLE_ADMIN:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


def is_admin(user: dict | None) -> bool:
    return bool(user) and user.get("role") == ROLE_ADMIN


def _perm_error(user: dict, perms: tuple[str, ...]) -> HTTPException:
    role = (user or {}).get("role") or ""
    need = "、".join(rbac.PERM_LABEL.get(p, p) for p in perms)
    return HTTPException(
        status_code=403,
        detail=f"当前角色「{rbac.role_label(role)}」没有该权限：{need}")


def require_perm(*perms: str):
    """FastAPI 依赖工厂：要求当前角色具备指定权限（默认满足任一即可）。

    用法： `user: dict = Depends(require_perm("task.delete"))`

    注意：权限判定一律在**服务端**做。前端隐藏按钮只是为了不让用户困惑，
    不是防线 —— 直接调接口一样要被挡。
    """
    async def dep(user: dict = Depends(current_user)) -> dict:
        role = user.get("role") or ""
        if not any(rbac.allowed(role, p) for p in perms):
            raise _perm_error(user, perms)
        return user
    return dep


def ensure_tool_allowed(user: dict, tid: str) -> None:
    """APP（工具）权限：当前角色是否有权使用该工具。越权返回 403。"""
    role = (user or {}).get("role") or ""
    if not rbac.tool_allowed(role, tid):
        raise HTTPException(
            status_code=403,
            detail=f"当前角色「{rbac.role_label(role)}」没有使用该工具的权限")


def me_payload(user: dict) -> dict:
    """`/api/auth/me` 的附加信息：前端据此渲染菜单与按钮。

    前端拿到的 perms / menus 只用于「显示什么」，真正的拦截在接口层。
    """
    role = (user or {}).get("role") or ""
    return {
        "role": role,
        "role_label": rbac.role_label(role),
        "menus": rbac.menus_of(role),
        "perms": rbac.perms_of(role),
        "tools": rbac.tools_of(role),
    }


# ================================================================ 任务寻址


def can_audit(user: dict | None) -> bool:
    """能否查看他人任务：管理员恒可；其余角色看是否被授予 `audit.view`。"""
    if not user:
        return False
    if is_admin(user):
        return True
    return rbac.allowed(user.get("role") or "", "audit.view")


def resolve_run(user: dict, tool_id: str = "", run_id: str = "",
                uid: str = "") -> tuple[UserCtx, str, str]:
    """统一解析「报告/下钻要看哪个任务」。

    返回 (用户上下文, run_id, 错误信息)。规则：
      · 默认看自己的当前任务；
      · 指定 uid 需要管理员或 `audit.view` 权限（越权一律 403/404，不是前端藏起来）；
      · 指定 run_id 时校验归属，别人的任务拿不到；
      · 给了 tool_id 时再校验该任务确实属于这个工具。
    """
    if uid and uid != user["uid"]:
        if not can_audit(user):
            return None, "", "无权查看他人任务"
        target_uid = uid
    else:
        target_uid = user["uid"]
    uc = ctx_of(target_uid)

    rid = run_id or ""
    if rid:
        if not valid_run_id(rid) or not uc.runs.exists(rid):
            return uc, "", "任务不存在"
        meta = uc.runs.get(rid) or {}
        if target_uid != user["uid"] and not can_audit(user):
            return uc, "", "任务不存在"
        if tool_id and run_tool_id(meta) != tool_id:
            return uc, "", "任务不属于该工具"
        return uc, rid, ""

    rid = uc.view_run_id(tool_id) or uc.current_run_id(tool_id)
    if tool_id and rid:
        meta = uc.runs.get(rid) or {}
        if run_tool_id(meta) != tool_id:
            rid = ""
    return uc, rid or "", ""


# ================================================================ 工具运行编排


def build_run_ctx(uc: UserCtx, tid: str, run_id: str, cfg: dict) -> RunContext:
    tool = registry.get(tid)
    return RunContext(
        tool, uc.uid, run_id, uc.run_dir(run_id), cfg, uc.runs,
        tool_root=str(uc.tool_root(tid)), user_ctx=uc,
    )


def sync_run_meta(uc: UserCtx, tid: str, run_id: str) -> dict:
    """把某任务的进度回写统一索引（工具可覆盖口径）。"""
    tool = registry.get(tid)
    cfg = _safe_load_json(os.path.join(uc.run_dir(run_id), "config.json"))
    rctx = build_run_ctx(uc, tid, run_id, cfg)
    try:
        return tool.sync_index(rctx, uc.runs)
    except Exception:
        return {}


def load_run_cfg(uc: UserCtx, run_id: str) -> dict:
    return _safe_load_json(os.path.join(uc.run_dir(run_id), "config.json"))


def _safe_load_json(path: str) -> dict:
    import json
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def decorate_run(r: dict, uc: UserCtx, tid: str = "") -> dict:
    """给任务索引记录补上前端展示需要的派生字段。"""
    rid = r.get("run_id", "")
    return {
        **r,
        "tool_id": run_tool_id(r),
        "status_label": RUN_STATUS_LABEL.get(r.get("status", ""), r.get("status", "")),
        "is_active": bool(tid and rid == uc.current_run_id(tid)),
    }


def tool_names() -> dict:
    """{tool_id: 展示名}，用于任务中心显示任务来自哪个工具。"""
    out = {}
    for tid in registry.ids():
        m = registry.manifest(tid)
        out[tid] = m.short_name or m.name or tid
    return out
