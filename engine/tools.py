# -*- coding: utf-8 -*-
"""
engine.tools — 工具插件契约与注册表（平台外壳的扩展点）。

============================================================================
怎么加一个新工具（3 步）
============================================================================
1) 建目录 `tools/<工具ID>/`，ID 必须是小写字母/数字/下划线（正则 ^[a-z][a-z0-9_]{1,31}$）；
2) 写 `tools/<工具ID>/tool.json`（清单，见下）；
3) 写 `tools/<工具ID>/adapter.py`，里面给出一个模块级变量 `TOOL`，是 ToolBase 子类的实例：

       from engine.tools import ToolBase

       class MyTool(ToolBase):
           def validate(self, cfg): ...          # 可选：参数不合法抛 ValueError
           def estimate(self, cfg): ...          # 可选：返回 {"total": n, "groups": [...]}
           async def execute(self, ctx):         # 【必填】真正的执行逻辑
               ctx.set_progress(total=10, done=0, message="开始")
               for i in range(10):
                   ...                            # 干活
                   ctx.set_progress(done=i + 1)
                   ctx.log(f"第 {i+1} 步完成")
               ctx.write_state(result={...})      # 结果落 run 目录，报告页会用到

       TOOL = MyTool()

前端（可选）：把页面放在 `tools/<工具ID>/web/` 下，由清单的 `entry` 指定首页片段；
片段里不要写 <html>/<head>，只要内容区，外壳会注入到工具工作区。
片段对应的 JS 需要注册一个全局对象：

       window.InnoTool = {
         id: "my_tool",
         mount(hostEl, api) { ... },    // 外壳切入本工具时调用
         unmount() { ... },             // 切走时调用（清定时器/解绑事件）
       };

============================================================================
tool.json 字段
============================================================================
{
  "id": "crossrx",                       # 必填，与目录名一致
  "name": "物种交叉扩增评估",              # 必填，卡片标题
  "short_name": "CrossRx",               # 可选，面包屑/窄栏用
  "version": "2.0.0",
  "icon": "🧬",                          # 卡片图标（emoji 或单个字符）
  "description": "一句话说明",
  "tags": ["核酸", "引物设计"],
  "config_mode": "custom" | "form",      # custom=工具自带配置页；form=外壳按 param_schema 自动画表单
  "entry": "workspace.html",             # config_mode=custom 时的首页片段文件名
  "nav": [                               # config_mode=custom 时的二级菜单；省略则只显示一页
    {"key": "config", "label": "序列与靶标配置"},
    {"key": "monitor", "label": "运行监控"},
    {"key": "report", "label": "评估报告"}
  ],
  "home": "config",                      # 默认二级页 key
  "capabilities": ["pause", "resume", "stop", "retry_failed", "report", "report_csv", "drill"],
  "param_schema": [                      # config_mode=form 时用
    {"key": "seq", "label": "序列", "type": "textarea", "required": true,
     "hint": "5'→3'", "section": "基本参数"},
    {"key": "k", "label": "k-mer 长度", "type": "number", "default": 20,
     "min": 15, "max": 30, "step": 1}
  ]
}
type 支持：text / textarea / number / bool / select（select 需给 options: [{value,label}]）。

============================================================================
落盘布局（平台按用户 + 工具 + 任务三级隔离）
============================================================================
data/users/<uid>/
  runs/index.json                统一任务索引（每条记录带 tool_id）
  runs/<run_id>/                 某次任务（跨工具统一归档）
    config.json                  该次运行所用参数的**快照**
    run.json                     运行元信息（含 tool_id / channel / 起止时间）
    state.json                   工具自己写的进度与结果（ctx.write_state）
    run.log                      工具自己写的日志（ctx.log）
    <工具自己的产物>
  tools/<tid>/                   该工具的用户级工作区
    config.json                  「当前配置」（编辑中，跨任务复用）
    <工具自己的缓存/上传目录>
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import os
import re
import threading
import traceback
from dataclasses import dataclass, field
from datetime import datetime

TOOL_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
MANIFEST_FILE = "tool.json"
ADAPTER_FILE = "adapter.py"

# 能力位（工具在 tool.json 的 capabilities 里声明，外壳据此决定显示哪些按钮）
CAP_PAUSE = "pause"
CAP_RESUME = "resume"
CAP_STOP = "stop"
CAP_RETRY = "retry_failed"
CAP_REPORT = "report"
CAP_CSV = "report_csv"
CAP_DRILL = "drill"
CAP_UPLOAD = "upload"

CONFIG_MODE_CUSTOM = "custom"     # 工具自带配置页
CONFIG_MODE_FORM = "form"         # 外壳按 param_schema 自动画表单

VALID_PARAM_TYPES = ("text", "textarea", "number", "bool", "select")

_LOCK = threading.RLock()


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


class ToolError(Exception):
    """工具层面的可预期错误（参数不合法、状态不允许等），外壳统一转 4xx。"""


class ToolNotFound(ToolError):
    pass


# ================================================================ 清单


@dataclass
class ToolManifest:
    id: str
    name: str
    short_name: str = ""
    version: str = "1.0.0"
    icon: str = "🔧"
    description: str = ""
    tags: list = field(default_factory=list)
    config_mode: str = CONFIG_MODE_CUSTOM
    entry: str = ""
    script: str = ""
    nav: list = field(default_factory=list)
    home: str = ""
    capabilities: list = field(default_factory=list)
    param_schema: list = field(default_factory=list)
    # 运行时填充
    dir: str = ""
    web_dir: str = ""
    error: str = ""          # 加载失败时的原因（卡片上仍然列出，标为不可用）

    @classmethod
    def from_dict(cls, d: dict, tool_dir: str) -> "ToolManifest":
        tid = str(d.get("id") or "").strip()
        if not TOOL_ID_RE.match(tid):
            raise ToolError(f"工具 id 非法：{tid!r}（要求 ^[a-z][a-z0-9_]{{1,31}}$）")
        if tid != os.path.basename(tool_dir):
            raise ToolError(f"工具 id 与目录名不一致：id={tid} dir={os.path.basename(tool_dir)}")
        mode = d.get("config_mode") or CONFIG_MODE_CUSTOM
        if mode not in (CONFIG_MODE_CUSTOM, CONFIG_MODE_FORM):
            raise ToolError(f"config_mode 只支持 custom / form，收到 {mode!r}")
        nav = []
        for i, n in enumerate(d.get("nav") or []):
            if not isinstance(n, dict):
                continue
            key = str(n.get("key") or "").strip() or f"page{i}"
            nav.append({"key": key, "label": str(n.get("label") or key),
                        "page": str(n.get("page") or "")})
        home = str(d.get("home") or (nav[0]["key"] if nav else ""))
        schema = []
        for p in d.get("param_schema") or []:
            if not isinstance(p, dict) or not p.get("key"):
                continue
            p = dict(p)
            p["type"] = p.get("type") or "text"
            if p["type"] not in VALID_PARAM_TYPES:
                raise ToolError(f"参数 {p['key']} 的 type 非法：{p['type']}（支持 {'/'.join(VALID_PARAM_TYPES)}）")
            schema.append(p)
        if mode == CONFIG_MODE_FORM and not schema:
            raise ToolError("config_mode=form 必须提供非空的 param_schema")
        # 前端脚本：custom 模式默认 app.js；form 模式默认没有（外壳自动生成表单）
        script = d.get("script")
        if script is None:
            script = "app.js" if mode == CONFIG_MODE_CUSTOM else ""
        return cls(
            id=tid, name=str(d.get("name") or tid),
            short_name=str(d.get("short_name") or ""),
            version=str(d.get("version") or "1.0.0"),
            icon=str(d.get("icon") or "🔧"),
            description=str(d.get("description") or ""),
            tags=[str(t) for t in (d.get("tags") or [])],
            config_mode=mode,
            entry=str(d.get("entry") or ("workspace.html" if mode == CONFIG_MODE_CUSTOM else "")),
            script=str(script or ""),
            nav=nav, home=home,
            capabilities=[str(c) for c in (d.get("capabilities") or [])],
            param_schema=schema,
            dir=tool_dir, web_dir=os.path.join(tool_dir, "web"),
        )

    def card(self) -> dict:
        """给前端「分析工具」门户用的摘要。"""
        return {
            "id": self.id, "name": self.name, "short_name": self.short_name,
            "version": self.version, "icon": self.icon,
            "description": self.description, "tags": self.tags,
            "config_mode": self.config_mode, "home": self.home,
            "nav": [{"key": n["key"], "label": n["label"]} for n in self.nav],
            "capabilities": self.capabilities,
            "available": not self.error,
            "error": self.error,
        }

    def detail(self) -> dict:
        d = self.card()
        d["param_schema"] = self.param_schema
        d["entry"] = self.entry
        d["script"] = self.script
        return d


# ================================================================ 运行上下文


class RunContext:
    """交给工具 execute() 的上下文。

    工具的职责边界：**只管干活**。run 目录已建好、参数快照已落好、
    任务索引已登记，工具不用（也不该）去碰索引。
    """

    def __init__(self, tool: "ToolBase", uid: str, run_id: str, run_dir: str,
                 cfg: dict, runs_store=None, tool_root: str = "", user_ctx=None,
                 options: dict | None = None):
        self.tool = tool
        self.tid = tool.manifest.id
        self.uid = uid
        self.run_id = run_id
        self.run_dir = run_dir
        self.cfg = cfg or {}
        self.runs_store = runs_store
        self.tool_root = tool_root or os.path.dirname(run_dir)
        self.user_ctx = user_ctx          # 外壳的每用户上下文（工具可用来取自己的单例）
        # 本次启动的附加选项（由前端 run/start 的 options 传入：如 CrossRx 的
        # channel / groups / layers 过滤）。跟工具强相关的都放这里，保持通用接口干净。
        self.options = options or {}
        self._locked_cancel = False

    # ---------------- 路径 ----------------
    def path(self, *parts: str) -> str:
        return os.path.join(self.run_dir, *parts)

    def work_dir(self, *parts: str) -> str:
        """本工具的用户级工作目录（缓存、上传文件等，跨任务复用），不存在则建。"""
        p = os.path.join(self.tool_root, *parts)
        os.makedirs(p, exist_ok=True)
        return p

    def work_file(self, *parts: str) -> str:
        """本工具的用户级文件路径（自动建好父目录），返回路径本身。"""
        p = os.path.join(self.tool_root, *parts)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        return p

    @property
    def state_path(self) -> str:
        return self.path("state.json")

    @property
    def log_path(self) -> str:
        return self.path("run.log")

    # ---------------- 进度 / 结果 ----------------
    def read_state(self) -> dict:
        p = self.state_path
        if not os.path.exists(p):
            return {}
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def write_state(self, **kw) -> dict:
        """原子写 state.json（进度 + 结果都放这儿，供外壳的进度/报告接口读）。"""
        with _LOCK:
            d = self.read_state()
            d.update(kw)
            d["updated_at"] = now_iso()
            os.makedirs(self.run_dir, exist_ok=True)
            tmp = self.state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.state_path)
            return d

    def log(self, text: str) -> None:
        """追加一行日志（run.log）。带时间戳，出错不抛出以免影响主流程。"""
        try:
            with _LOCK:
                os.makedirs(self.run_dir, exist_ok=True)
                with open(self.log_path, "a", encoding="utf-8") as f:
                    f.write(f"[{now_iso()}] {text}\n")
        except Exception:
            pass

    def set_progress(self, done=None, total=None, message: str = "", **extra) -> None:
        kw = {}
        if done is not None:
            kw["done"] = int(done)
        if total is not None:
            kw["total"] = int(total)
        if message:
            kw["message"] = str(message)
        kw.update(extra)
        if kw:
            self.write_state(**kw)

    # ---------------- 协作式中断 ----------------
    def is_cancelled(self) -> bool:
        """外壳调 stop 时会把 state.cancel 置真；长循环请周期性检查它。"""
        return self._locked_cancel or bool(self.read_state().get("cancel"))

    def mark_cancelled(self) -> None:
        self._locked_cancel = True
        self.write_state(cancel=True)


# ================================================================ 工具基类


class ToolBase:
    """工具插件基类。最小实现只需 `async def execute(self, ctx)`。"""

    def __init__(self, manifest: ToolManifest | None = None):
        self.manifest = manifest or ToolManifest(id="", name="")

    # ---- 元信息兜底（清单优先；清单缺字段时可用类属性补齐）----
    def bind(self, manifest: ToolManifest) -> "ToolBase":
        self.manifest = manifest
        return self

    # ---------------- 1) 参数校验 ----------------
    def validate(self, cfg: dict) -> None:
        """参数不合法请抛 ValueError，消息会原样回给前端（HTTP 422）。"""
        return None

    # ---------------- 2) 工作量估算 ----------------
    def estimate(self, cfg: dict) -> dict:
        """返回 {"total": 任务数, "groups": [分组名...]}，外壳据此写任务索引。"""
        return {"total": 0, "groups": []}

    # ---------------- 3) 执行（必填） ----------------
    async def execute(self, ctx: RunContext) -> None:
        raise NotImplementedError(
            f"工具 {self.manifest.id} 未实现 execute(ctx)；"
            f"请在 tools/{self.manifest.id}/adapter.py 中实现。"
        )

    # ---------------- 4) 进度 ----------------
    def progress(self, ctx: RunContext) -> dict:
        """默认读 state.json。复杂工具（有自己的任务表）可覆盖。"""
        st = ctx.read_state()
        total = int(st.get("total") or 0)
        done = int(st.get("done") or 0)
        err = int(st.get("error") or 0)
        if st.get("finished"):
            status = "done" if err == 0 else "partial"
        elif st.get("running") or (total and done < total):
            status = "running"
        elif total == 0:
            status = "empty"
        else:
            status = "done" if err == 0 else "partial"
        return {
            "status": status, "total": total, "done": done, "error": err,
            "message": st.get("message", ""),
        }

    def sync_index(self, ctx: RunContext, runs_store) -> dict:
        """把当前进度回写到统一任务索引（「我的任务」页读的就是它）。

        默认用 progress() 的结果；有独立任务表的工具（如 CrossRx 读 jobs.json）
        可以覆盖成自己的更精确口径。
        """
        p = self.progress(ctx)
        fields = {k: p[k] for k in ("total", "done", "error", "status") if p.get(k) is not None}
        if fields:
            runs_store.update(ctx.run_id, **fields)
        return {**p, **fields}

    def status(self, ctx: RunContext) -> dict:
        """工具自己的状态详情（前端「运行监控」用）。默认空，工具可覆盖。"""
        return {}

    def jobs(self, ctx: RunContext) -> dict | None:
        """任务明细（有任务粒度的工具才需要）。返回 None 表示该工具没有任务明细。"""
        return None

    # ---------------- 5) 报告 / 导出（可选） ----------------
    def report(self, ctx: RunContext) -> dict | None:
        st = ctx.read_state()
        r = st.get("result")
        return r if isinstance(r, dict) else None

    def csv(self, ctx: RunContext) -> str | None:
        return None

    def extra(self, ctx: RunContext, action: str, params: dict) -> dict:
        """工具专有只读接口的兜底通道（外壳路由 /api/tools/<tid>/x/<action>）。

        给「不适合塞进通用接口」的只读能力用，例如 CrossRx 的单格下钻 / 取模板片段。
        未知 action 请抛 ToolError。
        """
        raise ToolError(f"工具 {self.manifest.id} 未提供接口：{action}")

    def query(self, action: str, params: dict) -> dict:
        """即时查询通道（外壳路由 /api/tools/<tid>/q/<action>）——**不建任务**。

        与 extra() 的区别：extra 必须挂在一个已存在的 run 上（要 run_id 才能定位上下文），
        而这里给「输入一个值、立刻返回结果」的查询型工具用（如 TaxID 速查），
        不需要也不应该生成任务记录。实现方自己控制耗时，路由会丢到线程池里跑。
        """
        raise ToolError(f"工具 {self.manifest.id} 不支持即时查询：{action}")

    # ---------------- 6) 配置读写（可选覆盖） ----------------
    def apply_config(self, base: dict, patch: dict) -> tuple[dict, list[str]]:
        """把前端提交的 patch 合并进 base 并校验，返回 (新配置, 错误列表)。

        默认整份覆盖；需要「分步保存」语义的工具（只提交部分字段、其余保持原值）
        可以覆盖本方法 —— CrossRx 就是这么做的（序列 / 靶标层 / 参数各自独立保存）。
        """
        cfg = {**(base or {}), **(patch or {})}
        try:
            self.validate(cfg)
        except ValueError as e:
            return cfg, [str(e)]
        return cfg, []

    def demo(self) -> dict | None:
        """演示数据（可选）。返回可直接保存的配置 dict。"""
        return None

    def clear(self, ctx: RunContext, mode: str) -> dict:
        """清理工具级数据（可选覆盖）。mode 由前端传入（如 run / all）。"""
        raise ToolError(f"工具 {self.manifest.id} 不支持数据清理")

    # ---------------- 7) 运行控制（可选） ----------------
    def control(self, ctx: RunContext, action: str) -> dict:
        if action == "stop":
            ctx.mark_cancelled()
            return {"ok": True, "message": "已请求停止"}
        raise ToolError(f"工具 {self.manifest.id} 不支持操作：{action}")


# ================================================================ 注册表


class ToolRegistry:
    """扫描 tools/ 目录，加载清单与适配器。

    - 扫描结果缓存；`reload()` 供开发期热重载。
    - **单个工具加载失败不影响其它工具**：仍然列进注册表并标记 error，
      前端卡片上会显示不可用原因（比整站起不来友好得多）。
    """

    def __init__(self, tools_dir: str):
        self.tools_dir = tools_dir
        self._tools: dict[str, ToolBase] = {}
        self._manifests: dict[str, ToolManifest] = {}
        self._lock = threading.RLock()

    # ---------------- 扫描 ----------------
    def scan(self) -> "ToolRegistry":
        with self._lock:
            self._tools, self._manifests = {}, {}
            if not os.path.isdir(self.tools_dir):
                return self
            for name in sorted(os.listdir(self.tools_dir)):
                d = os.path.join(self.tools_dir, name)
                if not os.path.isdir(d) or name.startswith((".", "_")):
                    continue
                if not os.path.exists(os.path.join(d, MANIFEST_FILE)):
                    continue
                self._load_one(name, d)
            return self

    def _load_one(self, tid: str, tool_dir: str) -> None:
        # 1) 清单
        try:
            with open(os.path.join(tool_dir, MANIFEST_FILE), "r", encoding="utf-8") as f:
                raw = json.load(f)
            man = ToolManifest.from_dict(raw, tool_dir)
        except Exception as e:
            self._manifests[tid] = ToolManifest(
                id=tid if TOOL_ID_RE.match(tid) else "invalid", name=tid,
                dir=tool_dir, error=f"清单读取失败：{e}")
            return

        # 2) 配置页片段存在性（custom 模式）
        if man.config_mode == CONFIG_MODE_CUSTOM:
            missing = [n["label"] for n in man.nav
                       if n.get("page") and not os.path.exists(os.path.join(man.web_dir, n["page"]))]
            if not man.entry:
                man.error = "config_mode=custom 必须提供 entry（首页片段）"
            elif not os.path.exists(os.path.join(man.web_dir, man.entry)):
                man.error = f"缺少入口片段 web/{man.entry}"
            elif missing:
                man.error = "缺少页面片段：" + "、".join(missing)

        # 3) 适配器
        tool = None
        if not man.error:
            try:
                tool = self._import_tool(man)
            except Exception as e:
                man.error = f"适配器加载失败：{e}"
                traceback.print_exc()
        if tool is None and not man.error:
            man.error = "adapter.py 未导出 TOOL 实例"

        self._manifests[man.id] = man
        if tool is not None:
            tool.bind(man)
            self._tools[man.id] = tool

    @staticmethod
    def _import_tool(man: ToolManifest) -> ToolBase:
        """动态导入 tools/<tid>/adapter.py 的模块级 TOOL。"""
        mod_name = f"tools.{man.id}.adapter"
        try:
            mod = importlib.import_module(mod_name)
        except ImportError:
            # 允许 tools/<tid> 不是包（缺 __init__.py）时按文件路径加载
            path = os.path.join(man.dir, ADAPTER_FILE)
            if not os.path.exists(path):
                raise ToolError(f"缺少 {ADAPTER_FILE}")
            spec = importlib.util.spec_from_file_location(mod_name, path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        else:
            importlib.reload(mod)
        tool = getattr(mod, "TOOL", None)
        if tool is None:
            raise ToolError("adapter.py 里没有 TOOL = <ToolBase 子类实例>")
        if not isinstance(tool, ToolBase):
            raise ToolError(f"TOOL 必须是 ToolBase 子类实例，收到 {type(tool).__name__}")
        return tool

    def reload(self) -> "ToolRegistry":
        return self.scan()

    # ---------------- 查询 ----------------
    def get(self, tid: str) -> ToolBase:
        with self._lock:
            t = self._tools.get(tid)
        if t is None:
            man = self._manifests.get(tid)
            if man is not None and man.error:
                raise ToolError(f"工具 {tid} 当前不可用：{man.error}")
            raise ToolNotFound(f"工具不存在：{tid}")
        return t

    def manifest(self, tid: str) -> ToolManifest:
        with self._lock:
            m = self._manifests.get(tid)
        if m is None:
            raise ToolNotFound(f"工具不存在：{tid}")
        return m

    def ids(self) -> list[str]:
        with self._lock:
            return sorted(self._manifests.keys())

    def cards(self) -> list[dict]:
        """工具门户列表：可用在前，不可用垫底。"""
        with self._lock:
            ms = list(self._manifests.values())
        ms.sort(key=lambda m: (bool(m.error), m.name))
        return [m.card() for m in ms]
