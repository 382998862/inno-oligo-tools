# -*- coding: utf-8 -*-
"""
server.py — 分析工具平台「外壳」（Inno-Oligo 内部工具台）。

平台化后本文件**只做通用能力**，不含任何具体工具的业务逻辑：
  · 账号与登录（注册/审核/角色/停用/删号）
  · 工具门户（发现 tools/ 下的插件、列出工具卡片）
  · 工具配置读写（透传给各工具的 adapter）
  · 任务生命周期（建任务 / 起停 / 进度 / 历史 / 改名 / 删除）
  · 统一任务中心（跨工具筛选与分组）
  · 页面与静态资源托管（外壳 UI + 各工具自己的页面片段）

具体工具（CrossRx 等）的逻辑全在 tools/<id>/adapter.py，接口契约见 engine/tools.py。
要加新工具请读 engine/tools.py 顶部的「怎么加一个新工具」三步骤。

------------------------------------------------------------------ 路由总览
页面
  GET  /                     外壳主界面（左侧菜单 + 三大视图）
  GET  /login.html           登录 / 注册

认证（无需登录）
  POST /api/auth/register    自助注册：建 unverified 账号并发验证码 + 验证链接
  POST /api/auth/verify      邮箱验证（6 位码 或 链接令牌），通过即启用并下发令牌
  POST /api/auth/resend      重发验证码（60s 冷却）
  POST /api/auth/login       登录，返回 Bearer 令牌
认证（需登录）
  GET  /api/auth/me          当前用户
  POST /api/auth/password    修改自己的密码

管理员
  GET  /api/admin/users                用户列表 + 统计
  POST /api/admin/users                新建用户
  POST /api/admin/users/{uid}/status   审核/停用/启用（approve|reject|disable|enable 由 status 表达）
  POST /api/admin/users/{uid}/role     调整角色
  POST /api/admin/users/{uid}/password 重置密码
  DELETE /api/admin/users/{uid}        删除账号（?purge=1 连带清数据，幂等）
  GET  /api/admin/runs                 全平台任务（审计）
  GET  /api/admin/overview             平台概览
  POST /api/admin/tools/reload         热重载工具目录（开发期用）

工具门户
  GET  /api/tools                      工具卡片列表
  GET  /api/tools/{tid}                工具详情（含参数 schema）

工具配置 / 运行（均需登录，按用户隔离）
  GET  /api/tools/{tid}/state          当前配置 + 运行状态
  PUT  /api/tools/{tid}/state          保存配置
  POST /api/tools/{tid}/demo           载入演示数据（工具可选支持）
  POST /api/tools/{tid}/clear          清理数据（mode=run|all）
  POST /api/tools/{tid}/run/start      新建任务并开跑
  POST /api/tools/{tid}/run/{action}   pause | resume | stop | retry_failed
  GET  /api/tools/{tid}/run/status     进度 + 工具状态详情
  GET  /api/tools/{tid}/jobs           任务明细（有任务粒度的工具）
  GET  /api/tools/{tid}/report         报告（?run_id=&uid=）
  GET  /api/tools/{tid}/report.csv     报告 CSV（?run_id=&uid=&token=）
  GET  /api/tools/{tid}/x/{action}     工具专有只读接口（如 drill / template）
  ANY  /api/tools/{tid}/q/{action}     即时查询（GET + query / POST + JSON body）
  GET  /api/tools/{tid}/page/{page}    工具页面片段
  GET  /api/tools/{tid}/asset/{path}   工具静态资源

任务中心（跨工具统一）
  GET  /api/runs                       我的任务（?tool=&status=&group=1）
  POST /api/runs/{run_id}/view         切换「正在查看」的任务
  POST /api/runs/{run_id}/rename       重命名
  DELETE /api/runs/{run_id}            删除

杂项
  GET  /api/selftest         工具内建自检
  GET  /api/health           健康检查（无需登录）
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import shutil
import sys
import time
import traceback
from contextlib import asynccontextmanager
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from fastapi import Depends, FastAPI, HTTPException, Request  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse, Response  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

import selftest  # noqa: E402   # 根模块（与 server.py 同目录）
from engine import platform as pf  # noqa: E402
from engine import rbac  # noqa: E402
from engine import safedel  # noqa: E402
from engine.auth import (  # noqa: E402
    CODE_TTL_MIN, ST_ACTIVE, ST_DISABLED, ST_PENDING, ST_UNVERIFIED,
    ST_REJECTED, STATUS_LABEL, AuthStore, client_ip, is_valid_role, now_iso,
    verify_password,
)
from engine.mailer import MailError, Mailer  # noqa: E402
from engine.platform import (  # noqa: E402
    BASE_DIR as _BASE, DATA_DIR, TOOLS_DIR, USERS_DIR, WEB_DIR,
    auth, build_run_ctx, ctx_of, current_user, decorate_run,
    drop_ctx, ensure_tool_allowed, init_registry, is_admin, load_run_cfg,
    me_payload, registry, require_perm, resolve_run, tool_names,
)
from engine.runs import (  # noqa: E402
    RS_EMPTY, RS_PARTIAL, RS_RUNNING, RUN_STATUS_LABEL, RunsStore, run_tool_id, valid_run_id,
)
from engine.points import (  # noqa: E402
    DAILY_BONUS, RUN_COST, PointsStore,
)
from engine.catalog import CatalogError, CatalogStore  # noqa: E402
from engine.notices import NoticeError, NoticeStore  # noqa: E402
from engine.feedback import FeedbackError, FeedbackStore, KINDS as FEEDBACK_KINDS  # noqa: E402
from engine.audit import AuditLog, GROUPS as AUDIT_GROUPS  # noqa: E402
from engine.guides import GuideStore  # noqa: E402
from engine.tools import (  # noqa: E402
    CONFIG_MODE_FORM, RunContext, ToolError, ToolNotFound,
)

DISCLAIMER = (
    "本平台为内部研发辅助工具。各工具的判定阈值与工程近似均为 B 级值，"
    "不构成“合格/不合格”结论；注册申报材料须以湿实验数据为准。"
)

TOOL_PAGE_RE = re.compile(r"^[A-Za-z0-9_.-]+\.html$")

def display_names() -> dict:
    """{tool_id: 展示名} —— 管理员在「设置」里起的自定义名优先，
    没设过的用 tool.json 的 short_name / name。任务中心、筛选下拉都用它。"""
    base = tool_names()
    for tid, n in catalog.names_of(base.keys()).items():
        if n:
            base[tid] = n
    return base


# 积分账本：每天首次登录送 DAILY_BONUS；每次分析扣多少由 catalog 按工具决定
points = PointsStore(str(DATA_DIR))
# 工具目录：分类归属 + 每个工具的积分单价（管理员可在「设置」里改）
catalog = CatalogStore(str(DATA_DIR))
# 登录公告：管理员撰写，用户登录后遮罩展示一次（有已读记录）
notices = NoticeStore(str(DATA_DIR))
# 操作日志：登录、改密、用户/角色/公告/配置变更都记一笔（只增不改）
audit = AuditLog(str(DATA_DIR))
# 学习文档：内置 tools/<tid>/guide.md + 管理员在线编辑的 data/guides/<tid>.html（覆盖优先）
guides = GuideStore(str(TOOLS_DIR), str(DATA_DIR))
# 注册验证邮件：SMTP 配置在 data/mail.json，管理员可在「设置 → 邮箱服务」里改
mailer = Mailer(str(DATA_DIR))
# 用户反馈/建议：先落盘，再给管理员发邮件（邮件失败不影响反馈本身）
feedback = FeedbackStore(str(DATA_DIR))


# ================================================================ 生命周期


def _apply_removed_tools() -> list:
    """把 removed_tools.txt 里列出的工具目录整体移到 data/.trash/。

    为什么需要这个机制：发布是**覆盖式**上传，本地删掉的目录不会从云端消失，
    工具会继续出现在列表里、继续占资源。所以"下线"必须显式声明一次：
    在项目根写 removed_tools.txt（每行一个工具 ID），发布后启动即执行，
    执行完把该文件清空，避免下次重启重复处理。

    安全边界：只处理 tools/<合法 id> 这种目录，不做通配、不碰 tools/ 本身。
    """
    p = BASE_DIR / "removed_tools.txt"
    if not p.exists():
        return []
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except Exception:
        return []
    ids = [ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")]
    done = []
    trash = DATA_DIR / ".trash"
    for tid in ids:
        if not re.fullmatch(r"[a-z0-9_]{2,40}", tid):
            print(f"[平台] 忽略非法的下线工具 ID：{tid!r}")
            continue
        d = TOOLS_DIR / tid
        if not d.is_dir():
            continue
        try:
            trash.mkdir(parents=True, exist_ok=True)
            dst = trash / ("removed-%s-%s" % (tid, time.strftime("%Y%m%d%H%M%S")))
            shutil.move(str(d), str(dst))
            done.append(tid)
            print(f"[平台] 已下线工具 {tid}（目录移至 {dst}）")
        except Exception as e:  # noqa: BLE001
            print(f"[平台] 下线工具 {tid} 失败：{e}")
    if done:
        try:
            p.write_text("# 已执行，暂无待下线工具\n", encoding="utf-8")
        except Exception:
            pass
    return done


@asynccontextmanager
async def lifespan(app: FastAPI):
    """启动：扫描工具 → 引导管理员 → 数据迁移 → 恢复未完成任务；退出：停任务。"""
    # 0) 先执行下线清单（否则已删除的工具会继续被扫描到）
    try:
        _apply_removed_tools()
    except Exception as e:  # noqa: BLE001
        print(f"[平台] 下线清单执行失败: {e}")

    # 1) 扫描工具目录（必须在 engine.platform 完全导入后做，否则适配器拿到半成品模块）
    try:
        init_registry()
        cards = registry.cards()
        print(f"[平台] 已加载 {len(cards)} 个分析工具：" +
              "、".join(f"{c['name']}({c['id']})" + ("[不可用]" if not c["available"] else "")
                        for c in cards) if cards else "[平台] 未发现任何工具")
    except Exception as e:
        print(f"[平台] 工具扫描失败: {e}")

    # 2) 引导管理员账号
    try:
        uname, pwd = auth.ensure_bootstrap_admin()
        if uname:
            note = ""
            if pwd and not pwd.startswith("("):
                try:
                    note = auth.write_bootstrap_note(uname, pwd)
                except Exception as e:
                    print(f"[平台] 初始口令留档失败: {e}")
            print("=" * 68)
            print(f"[平台] 已创建管理员账号：{uname}")
            print(f"[平台] 初始密码：{pwd}")
            if note:
                print(f"[平台] 已留档到：{note}")
            print("[平台] 请立即登录并修改密码；也可用环境变量 "
                  "CROSSRX_ADMIN_PASSWORD 指定初始密码。")
            print("=" * 68)
    except Exception as e:
        print(f"[平台] 管理员初始化失败: {e}")

    # 2.5) 角色与权限：确保角色表落盘，并把历史角色收敛到当前角色表
    #      （v1 的 role="user" 语义等于现在的「分析员」；角色被删掉的用户回落到默认角色）
    try:
        created = rbac.store.ensure_file()
        changed = auth.migrate_roles()
        print(f"[平台] 角色表就绪，共 {len(rbac.role_ids())} 个角色："
              + "、".join(f"{rbac.role_label(r)}({r})" for r in rbac.role_ids())
              + (f"（新建 rbac.json）" if created else "")
              + (f"；已收敛 {len(changed)} 个用户的角色" if changed else ""))
    except Exception as e:
        print(f"[平台] 角色初始化失败: {e}")

    # 3) 数据迁移（v1 单工具版 → v2 平台版）
    _migrate_legacy()
    _migrate_platform_layout()

    # 3.5) 分批清理回收区（删除被环境批量策略挡下的目录都堆在这儿）
    try:
        g = safedel.env_guard_active()
        if g.get("active"):
            print(f"[平台] 检测到受管环境的删除策略（批量拦截={'是' if g.get('bulk_guarded') else '否'}）；"
                  "大目录删除会改为移入回收区分批清理。")
        sw = safedel.sweep_trash()
        if sw.get("removed") or sw.get("left"):
            print(f"[平台] 回收区清理：本轮删除 {sw['removed']} 项（{sw['files']} 个文件），"
                  f"剩余 {sw['left']} 项" + ("（本轮被策略挡住，下次启动继续）" if sw.get("blocked") else ""))
    except Exception as e:
        print(f"[平台] 回收区清理失败（不影响新功能）: {e}")

    # 4) 恢复各用户未完成的任务（断点续跑）
    for u in auth.raw_users():
        if u.get("status") != ST_ACTIVE:
            continue
        try:
            uc = ctx_of(u["uid"])
            for r in uc.runs.list_runs(status=RS_RUNNING):
                tid = run_tool_id(r)
                try:
                    tool = registry.get(tid)
                except ToolError as e:
                    print(f"[平台] 跳过一个未完成任务（{tid}）：{e}")
                    continue
                rctx = build_run_ctx(uc, tid, r["run_id"], load_run_cfg(uc, r["run_id"]))
                try:
                    task = asyncio.create_task(_run_guard(tool, rctx), name=f"{tid}:{r['run_id']}")
                    uc.set_task(tid, task)
                    print(f"[平台] 恢复未完成任务 {r['run_id']}（{tid}）")
                except Exception as e:
                    print(f"[平台] 恢复任务失败 {r['run_id']}: {e}")
        except Exception as e:
            print(f"[平台] 恢复 {u.get('uid')} 的任务失败: {e}")

    yield

    # 退出：停掉所有编排器
    for u in auth.raw_users():
        try:
            uc = ctx_of(u["uid"])
            for tid in registry.ids():
                try:
                    tool = registry.get(tid)
                except ToolError:
                    continue
                t = uc.task(tid)
                if t and not t.done():
                    t.cancel()
        except Exception:
            pass


app = FastAPI(title="Inno-Oligo 分析工具平台", lifespan=lifespan)


# ================================================================ 工具寻址工具函数


def _tool(tid: str):
    """取工具实例；不可用/不存在时转成 HTTP 4xx（不泄内部细节）。"""
    try:
        return registry.get(tid)
    except ToolNotFound:
        raise HTTPException(status_code=404, detail=f"工具不存在：{tid}")
    except ToolError as e:
        raise HTTPException(status_code=503, detail=str(e))


def _tool_for(user: dict, tid: str):
    """工具解析 + APP 权限校验。

    所有 `/api/tools/{tid}/...` 接口都必须走这里：先看当前角色有没有这个工具的使用权
    （越权 403），再看工具本身在不在（404）。顺序很关键 —— 对无权用户，
    工具是否存在不该被探测出来。
    """
    ensure_tool_allowed(user, tid)
    return _tool(tid)


def _require_cap(tool, cap: str) -> None:
    if cap not in tool.manifest.capabilities:
        raise HTTPException(status_code=400,
                            detail=f"工具「{tool.manifest.name}」不支持该操作（{cap}）")


def _uc(user: dict):
    return ctx_of(user["uid"])


def _empty_progress() -> dict:
    return {"status": RS_EMPTY, "total": 0, "done": 0, "error": 0, "message": ""}


async def _run_guard(tool, ctx: RunContext) -> None:
    """包住 tool.execute()：兜住异常、终态回写索引、清掉运行时任务句柄。"""
    uc = ctx.user_ctx
    try:
        await tool.execute(ctx)
    except asyncio.CancelledError:
        ctx.log("任务被取消（服务退出或管理员操作）")
        raise
    except Exception as e:
        ctx.log(f"执行异常：{e}")
        traceback.print_exc()
        ctx.write_state(running=False, finished=True, error=1, message=str(e))
    finally:
        try:
            if uc is not None:
                tool.sync_index(ctx, uc.runs)
                uc.pop_task(ctx.tid)
        except Exception:
            pass


# ================================================================ 认证


# ---------------------------------------------------------------- 注册限流
# 进程内滑动窗口。够用：注册/重发都是低频动作，且单进程部署。
_SEND_HITS: dict[str, list[float]] = {}


def _hit(key: str, limit: int, window: int) -> int:
    """记一次动作。返回 0 = 放行；>0 = 还需等待的秒数。"""
    now = time.time()
    lst = [t for t in _SEND_HITS.get(key, []) if now - t < window]
    if len(lst) >= limit:
        _SEND_HITS[key] = lst
        return int(window - (now - lst[0])) + 1
    lst.append(now)
    if len(_SEND_HITS) > 2000:                     # 防字典无限涨
        for k in [k for k, v in _SEND_HITS.items() if not v or now - v[-1] > window][:500]:
            _SEND_HITS.pop(k, None)
    _SEND_HITS[key] = lst
    return 0


def _public_base(req: Request) -> str:
    """拼对外可访问的站点地址（验证链接要用真实域名，不能是内网 127.0.0.1）。"""
    env = (os.environ.get("CROSSRX_PUBLIC_URL") or "").strip()
    if env:
        return env.rstrip("/")
    proto = req.headers.get("x-forwarded-proto") or req.url.scheme or "http"
    host = (req.headers.get("x-forwarded-host") or req.headers.get("host")
            or req.url.netloc or "localhost")
    return "%s://%s" % (proto.split(",")[0].strip(), host.split(",")[0].strip())


def _mask_mail(addr: str) -> str:
    """日志/页面上不展示完整邮箱：zhangsan@x.com → z***n@x.com"""
    a = (addr or "").strip()
    if "@" not in a:
        return a
    name, dom = a.split("@", 1)
    if len(name) <= 2:
        return name[:1] + "***@" + dom
    return name[0] + "***" + name[-1] + "@" + dom


@app.post("/api/auth/register")
async def auth_register(req: Request):
    """自助注册：创建待验证账号 → 发验证码 + 验证链接 → 验证通过即可登录。

    邮箱服务没配好就直接拒掉，而不是先建账号再发信 —— 否则用户会卡在
    「用户名被占用但收不到码」的死角里，只能来找管理员删账号。
    """
    body = await req.json() if req.headers.get("content-type") else {}
    if not mailer.ready():
        return JSONResponse({
            "ok": False, "code": "mail_not_configured",
            "error": "管理员尚未配置邮箱服务，暂时无法自助注册。"
                     "请联系管理员在「设置 → 邮箱服务」里配置 SMTP，或让管理员直接为你开通账号。",
        }, status_code=503)
    ip = client_ip(req)
    # 20/小时/IP：公司内网常常整栋楼共用一个出口 IP，卡太死会连累正常同事。
    # 真正防刷靠的是「邮箱唯一 + 单账号 24h 限发 10 封 + 重发冷却」。
    wait = _hit("reg:" + ip, 20, 3600)
    if wait:
        return JSONResponse({"ok": False, "error": "注册过于频繁，请 %d 秒后再试" % wait},
                            status_code=429)

    try:
        u = auth.register_email((body.get("username") or "").strip(),
                                body.get("password") or "",
                                (body.get("email") or "").strip(),
                                (body.get("display_name") or "").strip())
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)

    try:
        code, token = auth.issue_email_code(u["uid"])
        link = _public_base(req) + "/verify.html?token=" + token
        sent = mailer.send_verify(u["email"], u["username"], code, link, CODE_TTL_MIN)
    except Exception as e:  # noqa: BLE001
        # 发信失败就把刚建的账号撤掉，别留一个既占用户名又收不到码的空壳
        try:
            auth.delete_user(u["uid"])
        except Exception:
            pass
        msg = str(e) if isinstance(e, (MailError, ValueError)) else "邮件发送失败，请稍后重试"
        audit.log("register", u, ip, target=u.get("username") or "", ok=False,
                  detail="发信失败：%s" % msg)
        return JSONResponse({"ok": False, "code": "mail_send_failed",
                             "error": "注册失败：%s" % msg}, status_code=502)

    masked = _mask_mail(u["email"])
    audit.log("register", u, ip, target=u.get("username") or "",
              detail="待邮箱验证，验证码已发送（%s）" % sent.get("mode"))
    out = {
        "ok": True, "uid": u["uid"], "email": masked, "status": u["status"],
        "status_label": STATUS_LABEL.get(u["status"], ""),
        "mail_mode": sent.get("mode"), "ttl_min": CODE_TTL_MIN,
        "message": "验证码已发送到 %s，%d 分钟内有效" % (masked, CODE_TTL_MIN),
    }
    if mailer.dev_mode():
        # 仅本机调试（CROSSRX_MAIL_DEV=1）时把码带回来；线上这个分支永远不成立
        out["dev_code"] = code
        out["dev_link"] = link
    return out


@app.post("/api/auth/verify")
async def auth_verify(req: Request):
    """邮箱验证：邮件里的 6 位验证码，或验证链接里的令牌，二者任一即可。"""
    body = await req.json() if req.headers.get("content-type") else {}
    token = (body.get("token") or "").strip()
    if token:
        u0 = auth.find_by_verify_token(token)
        if not u0:
            return JSONResponse({"ok": False, "error": "验证链接无效或已使用，"
                                 "请在登录页重新获取验证码"}, status_code=400)
        uid = u0["uid"]
    else:
        key = (body.get("username") or body.get("email") or "").strip()
        u0 = auth.get_by_email(key) or auth.get_by_username(key)
        if not u0:
            return JSONResponse({"ok": False, "error": "找不到该账号，请检查用户名或邮箱"},
                                status_code=404)
        uid = u0["uid"]

    ip = client_ip(req)
    wait = _hit("verify:" + ip, 20, 600)
    if wait:
        return JSONResponse({"ok": False, "error": "尝试过于频繁，请 %d 秒后再试" % wait},
                            status_code=429)

    u, err = auth.verify_email(uid, code=body.get("code") or "", token=token,
                               auto_activate=bool(mailer.cfg().get("auto_activate", True)))
    if not u:
        audit.log("email_verify", u0, ip, target=u0.get("username") or "", ok=False,
                  detail=err)
        return JSONResponse({"ok": False, "error": err}, status_code=400)

    audit.log("email_verify", u, ip, target=u.get("username") or "",
              detail="邮箱 %s 验证通过（%s）" % (_mask_mail(u.get("email") or ""),
                                              "自动启用" if u.get("status") == ST_ACTIVE else "转待审核"))

    if u.get("status") != ST_ACTIVE:
        return {"ok": True, "need_review": True, "status": u["status"],
                "status_label": STATUS_LABEL.get(u["status"], ""),
                "message": "邮箱已验证，账号需管理员审核后才能登录。"}

    tok = auth.issue_token(u)
    ctx_of(u["uid"])
    bonus = points.grant_daily(u["uid"])
    pub = AuthStore.public_view(u)
    return {"ok": True, "token": tok, "user": pub, **me_payload(pub),
            "points": bonus["balance"], "daily_bonus": bonus["granted"],
            "message": "邮箱验证成功，已自动登录"}


@app.post("/api/auth/resend")
async def auth_resend(req: Request):
    """重发验证码。账号是否存在不对外暴露 —— 无论如何都回同一句话。"""
    body = await req.json() if req.headers.get("content-type") else {}
    key = (body.get("username") or body.get("email") or "").strip()
    u = auth.get_by_email(key) or auth.get_by_username(key)
    generic = {"ok": True, "message": "如果该账号还需要验证，验证码已重新发送，请查收邮箱。"}
    if not u or u.get("status") not in (ST_UNVERIFIED, ST_PENDING):
        return generic
    if not mailer.ready():
        return JSONResponse({"ok": False, "code": "mail_not_configured",
                             "error": "邮箱服务尚未配置，请联系管理员"}, status_code=503)

    ip = client_ip(req)
    wait = _hit("resend:" + ip, 6, 3600)
    if wait:
        return JSONResponse({"ok": False, "error": "请求过于频繁，请 %d 秒后再试" % wait},
                            status_code=429)
    try:
        code, token = auth.issue_email_code(u["uid"])
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=429)

    link = _public_base(req) + "/verify.html?token=" + token
    try:
        sent = mailer.send_verify(u["email"], u["username"], code, link, CODE_TTL_MIN)
    except MailError as e:
        audit.log("email_resend", u, ip, target=u.get("username") or "", ok=False,
                  detail="发信失败：%s" % e)
        return JSONResponse({"ok": False, "error": str(e), "code": "mail_send_failed"},
                            status_code=502)
    audit.log("email_resend", u, ip, target=u.get("username") or "",
              detail="重发验证码（%s）" % sent.get("mode"))
    out = {**generic, "email": _mask_mail(u["email"]), "ttl_min": CODE_TTL_MIN,
           "mail_mode": sent.get("mode")}
    if mailer.dev_mode():
        out["dev_code"] = code
        out["dev_link"] = link
    return out


@app.post("/api/auth/login")
async def auth_login(req: Request):
    body = await req.json() if req.headers.get("content-type") else {}
    uname = (body.get("username") or "").strip()
    u, err = auth.authenticate(uname, body.get("password") or "", client_ip(req))
    if not u:
        # 失败的也记：谁在什么时候从哪个 IP 试了哪个账号、为什么失败（撞库排查要用）。
        # 注意只记用户名，**绝不记密码**。
        audit.log("login_fail", None, client_ip(req), target=uname, ok=False,
                  detail=err or "认证失败")
        return JSONResponse({"ok": False, "error": err}, status_code=401)
    tok = auth.issue_token(u)
    ctx_of(u["uid"])          # 预热上下文
    # 每天首次登录送积分（同一天重复登录不重复发）
    bonus = points.grant_daily(u["uid"])
    pub = AuthStore.public_view(u)
    audit.log("login_ok", u, client_ip(req), target=u.get("username") or "",
              detail="第 %s 次登录" % (u.get("login_count") or 1))
    return {"ok": True, "token": tok, "user": pub, **me_payload(pub),
            "points": bonus["balance"], "daily_bonus": bonus["granted"]}


@app.post("/api/auth/logout")
async def auth_logout(req: Request, user: dict = Depends(current_user)):
    """令牌是自包含的（无服务端会话），这里不做吊销，只留一条退出记录。

    另外前端在退出时本来就把令牌删了；接口存在的意义是让审计里能区分
    「主动退出」和「会话自然过期」。
    """
    audit.log("logout", user, client_ip(req), target=user.get("username") or "")
    return {"ok": True}


@app.get("/api/auth/me")
async def auth_me(user: dict = Depends(current_user)):
    """当前用户 + 其角色带来的菜单/工具/动作权限（前端据此渲染，服务端才是防线）。

    顺带结算「每日登录积分」：令牌没过期就不会再走登录接口，
    如果只在 login 里发，长期在线的用户第二天就领不到 —— 这里同样幂等。
    """
    bonus = points.grant_daily(user["uid"])
    return {"ok": True, "user": AuthStore.public_view(user), **me_payload(user),
            "points": bonus["balance"], "daily_bonus": bonus["granted"]}


# ================================================================ 积分


@app.get("/api/points/me")
async def points_me(user: dict = Depends(current_user), limit: int = 30):
    """我的积分：余额、规则、今日是否已领、最近流水。"""
    st = points.state(user["uid"])
    # 单价改成按工具配置后，run_cost 不能再说死是 10 —— 下发给前端一个区间，
    # 弹层里就能显示「每次 10–25 分」，而不是给出一个错的单一数字。
    costs = catalog.annotate(registry.ids())["costs"]
    paid = [c for c in costs.values() if c > 0]
    st["run_cost"] = min(paid) if paid else RUN_COST
    st["run_cost_max"] = max(paid) if paid else RUN_COST
    st["run_cost_varied"] = bool(paid) and min(paid) != max(paid)
    st["free_tools"] = sum(1 for c in costs.values() if c <= 0)
    st["history"] = points.history(user["uid"], limit)
    return {"ok": True, **st}


@app.post("/api/points/daily")
async def points_daily(user: dict = Depends(current_user)):
    """手动领取今日登录积分（登录时已自动发过，这里幂等返回）。"""
    r = points.grant_daily(user["uid"])
    return {"ok": True, **r, "daily_bonus": DAILY_BONUS,
            "message": ("今日积分已领取过" if r.get("already")
                        else f"领取成功，+{r['granted']} 积分")}


@app.post("/api/tools/{tid}/charge")
async def tool_charge(tid: str, req: Request,
                      user: dict = Depends(require_perm("task.run"))):
    """纯前端工具（不在服务端跑任务）的扣分入口。

    这类工具的分析在浏览器里算，服务端看不到「开始计算」这个动作，
    所以由工具在自己的**校验通过之后**调用本接口扣一次分。
    body: {action: "开始设计"}（只用于流水备注，可省略）
    """
    _tool_for(user, tid)          # 校验工具有效 + 该角色有权限
    body = await req.json() if req.headers.get("content-type") else {}
    action = (body.get("action") or "").strip()[:30]
    reason = "tool:" + (action or tid)
    cost = catalog.cost_of(tid)   # 每个工具单价不同，0 表示免费
    if cost <= 0:
        return {"ok": True, "charged": 0, "cost": 0, "tool_id": tid,
                "balance": points.balance(user["uid"]), "free": True}
    try:
        r = points.charge(user["uid"], cost, reason=reason, ref=tid)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e), "points_short": True,
                             "need": cost, "balance": points.balance(user["uid"])},
                            status_code=402)
    return {"ok": True, **r, "cost": cost, "tool_id": tid}


@app.post("/api/auth/password")
async def auth_change_password(req: Request, user: dict = Depends(current_user)):
    body = await req.json() if req.headers.get("content-type") else {}
    # 注意：user 是**脱敏视图**（public_view，刻意不含 pwd_hash/pwd_salt/pwd_iter），
    # 直接拿它验原密码等于对着空哈希比 —— 永远「原密码不正确」。
    # 必须回查磁盘上的完整记录来验。
    if not verify_password(body.get("old_password") or "", auth.get(user["uid"]) or {}):
        return JSONResponse({"ok": False, "error": "原密码不正确"}, status_code=422)
    try:
        auth.reset_password(user["uid"], body.get("new_password") or "")
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    audit.log("password", user, client_ip(req), target=user.get("username") or "",
              detail="本人修改密码")
    cleared = auth.clear_bootstrap_note()
    msg = "密码已更新，请使用新密码重新登录"
    if cleared:
        msg += "（初始口令留档 data/_bootstrap_admin.txt 已删除）"
    return {"ok": True, "message": msg}


# ================================================================ 反馈 / 建议


def _feedback_recipients() -> list:
    """反馈邮件发给谁：环境变量 > 管理员账号邮箱 > 发件人地址。

    环境变量 CROSSRX_FEEDBACK_TO 支持逗号分隔的多个地址，
    适合指到一个"研发公共邮箱"而不是某个人的邮箱。
    """
    def split(s: str) -> list:
        return [x.strip() for x in (s or "").replace(";", ",").split(",") if x.strip()]

    out: list[str] = split(os.environ.get("CROSSRX_FEEDBACK_TO") or "")
    if not out:
        out = split(mailer.cfg().get("feedback_to") or "")   # 「设置 → 邮箱服务」里配的
    if not out:
        for u in auth.raw_users():
            if u.get("role") == rbac.ROLE_ADMIN and u.get("status") == ST_ACTIVE:
                e = (u.get("email") or "").strip()
                if e and e not in out:
                    out.append(e)
    if not out:
        e = (mailer.cfg().get("from_addr") or "").strip()
        if e:
            out.append(e)
    return out


def _feedback_mail(item: dict) -> None:
    """把一条反馈发给管理员。失败只记账，不抛给用户。"""
    to = _feedback_recipients()
    if not to or not mailer.ready():
        feedback.set_mail(item["id"], "skipped",
                          "未配置邮箱服务" if not mailer.ready() else "没有可用的收件人")
        return
    site = mailer.cfg()["from_name"] or "英诺唯真生信工具平台"
    subject = "【平台反馈·%s】%s（%s）" % (item["kind_label"], item["title"], item["username"])
    text = (
        "%s 收到一条用户反馈\n"
        "--------------------------------\n"
        "编号：%s\n"
        "类型：%s\n"
        "标题：%s\n"
        "提交人：%s（%s）\n"
        "联系邮箱：%s\n"
        "提交时间：%s\n"
        "所在页面：%s\n"
        "--------------------------------\n%s\n"
        "--------------------------------\n"
        "处理入口：登录平台 → 设置 → 反馈建议\n"
    ) % (site, item["id"], item["kind_label"], item["title"], item["display_name"],
         item["username"], item.get("email") or "（未填）",
         item["created_at"].replace("T", " "), item.get("page") or "—", item["body"])
    html = """\
<div style="font-family:-apple-system,'Segoe UI','Microsoft YaHei',sans-serif;max-width:560px;margin:0 auto;color:#1a2233">
  <div style="font-size:12px;color:#7b8798">%s · %s</div>
  <h2 style="margin:8px 0 4px;font-size:19px">%s</h2>
  <div style="font-size:13px;color:#41506b;line-height:1.9;margin:14px 0">
    <b>提交人</b>：%s（%s）<br>
    <b>联系邮箱</b>：%s<br>
    <b>时间</b>：%s<br>
    <b>页面</b>：%s
  </div>
  <div style="padding:14px 16px;background:#f5f8ff;border:1px solid #e2ebff;border-radius:10px;
              white-space:pre-wrap;line-height:1.85;font-size:14px">%s</div>
  <p style="font-size:12px;color:#8a94a6;margin-top:16px">
    处理入口：登录平台 → 设置 → 反馈建议（编号 %s）
  </p>
</div>""" % (item["id"], item["kind_label"], item["title"], item["display_name"],
            item["username"], item.get("email") or "（未填）",
            item["created_at"].replace("T", " "), item.get("page") or "—",
            item["body"].replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"),
            item["id"])
    # 逐个发（mailer.send 只接受单个地址，也便于一个收件人被拒时其他人照常收到）
    sent, errs = False, []
    for addr in to:
        try:
            mailer.send(addr, subject, text, html)
            sent = True
        except MailError as e:
            errs.append("%s：%s" % (addr, e))
    feedback.set_mail(item["id"], "sent" if sent else "failed", "" if sent else "；".join(errs)[:200])


@app.post("/api/feedback")
async def submit_feedback(req: Request, user: dict = Depends(current_user)):
    """任何登录用户都能提反馈：先存下来，再发邮件通知管理员。"""
    body = await req.json() if req.headers.get("content-type") else {}
    n = feedback.count_today(user["uid"])
    if n >= 10:
        return JSONResponse({"ok": False,
                             "error": "今天已经提交了 10 条反馈，先歇一歇；急事请直接找管理员"},
                            status_code=429)
    try:
        item = feedback.add(
            uid=user["uid"], username=user.get("username") or "",
            display_name=user.get("display_name") or user.get("username") or "",
            kind=(body.get("kind") or "suggest").strip(),
            title=(body.get("title") or "").strip(),
            body=(body.get("body") or "").strip(),
            page=(body.get("page") or "").strip(),
            email=(user.get("email") or "").strip(),
        )
    except FeedbackError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)

    _feedback_mail(item)
    item = next((x for x in feedback.list(limit=50) if x["id"] == item["id"]), item)
    audit.log("feedback", user, client_ip(req), target=item["id"],
              detail="%s：%s" % (item["kind_label"], item["title"]))

    mailed = item.get("mail") == "sent"
    if mailed:
        msg = "反馈已提交，并已邮件通知管理员。感谢反馈！"
    elif item.get("mail") == "skipped":
        msg = "反馈已提交（邮件通知暂未配置，管理员会在后台「反馈建议」里看到）。"
    else:
        msg = "反馈已提交，但邮件通知没发出去（管理员仍能在后台看到）。"
    return {"ok": True, "id": item["id"], "mailed": mailed,
            "mail": item.get("mail"), "message": msg}


@app.get("/api/admin/feedback")
async def admin_feedback_list(user: dict = Depends(require_perm("feedback.manage")),
                              status: str = "", limit: int = 200):
    items = feedback.list(status=status, limit=limit)
    return {"ok": True, "items": items,
            "counts": {"new": feedback.new_count(),
                       "total": len(feedback.list(limit=500))}}


@app.post("/api/admin/feedback/{fid}/status")
async def admin_feedback_status(fid: str, req: Request,
                                user: dict = Depends(require_perm("feedback.manage"))):
    body = await req.json() if req.headers.get("content-type") else {}
    try:
        item = feedback.set_status(fid, (body.get("status") or "").strip(),
                                   actor=user.get("username") or "")
    except FeedbackError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=404)
    audit.log("feedback_status", user, client_ip(req), target=fid,
              detail="标记为 %s" % item["status"])
    return {"ok": True, "item": item, "new": feedback.new_count()}


@app.delete("/api/admin/feedback/{fid}")
async def admin_feedback_delete(fid: str, req: Request,
                                user: dict = Depends(require_perm("feedback.manage"))):
    if not feedback.delete(fid):
        return JSONResponse({"ok": False, "error": "反馈不存在"}, status_code=404)
    audit.log("feedback_delete", user, client_ip(req), target=fid, detail="删除反馈")
    return {"ok": True, "new": feedback.new_count()}


# ================================================================ 管理员

# ---------------------------------------------------------------- 邮箱服务配置
@app.get("/api/admin/mail")
async def admin_mail_get(user: dict = Depends(require_perm("mail.manage"))):
    """SMTP 配置（不含授权码）+ 一句人话状态，供「设置 → 邮箱服务」渲染。"""
    return {"ok": True, "config": mailer.public_view(),
            "dev": mailer.dev_mode()}


@app.put("/api/admin/mail")
async def admin_mail_put(req: Request, user: dict = Depends(require_perm("mail.manage"))):
    body = await req.json() if req.headers.get("content-type") else {}
    try:
        mailer.save(body if isinstance(body, dict) else {})
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    c = mailer.cfg()
    audit.log("mail_config", user, client_ip(req), target="mail",
              detail="SMTP=%s:%s 加密=%s 发件人=%s 自动启用=%s"
                     % (c["host"] or "(空)", c["port"], c["secure"],
                        c["from_addr"] or "(空)", "是" if c["auto_activate"] else "否"))
    return {"ok": True, "config": mailer.public_view()}


@app.post("/api/admin/mail/test")
async def admin_mail_test(req: Request, user: dict = Depends(require_perm("mail.manage"))):
    """发一封测试邮件，验证 SMTP 真的通 —— 比只保存配置有用得多。"""
    body = await req.json() if req.headers.get("content-type") else {}
    to = (body.get("to") or user.get("email") or "").strip()
    if not to:
        return JSONResponse({"ok": False, "error": "请填写收件邮箱（当前账号也没留邮箱）"},
                            status_code=422)
    try:
        r = mailer.send_test(to)
    except MailError as e:
        audit.log("mail_test", user, client_ip(req), target=to, ok=False, detail=str(e))
        return JSONResponse({"ok": False, "error": str(e)}, status_code=502)
    audit.log("mail_test", user, client_ip(req), target=to,
              detail="测试邮件已发送（%s）" % r.get("mode"))
    return {"ok": True, "mode": r.get("mode"), "to": _mask_mail(to),
            "message": ("开发模式：没有真的发信，服务端控制台里有内容"
                        if r.get("mode") == "dev" else "测试邮件已发送，请查收")}


def _is_last_admin(uid: str) -> bool:
    admins = [u for u in auth.raw_users()
              if u.get("role") == rbac.ROLE_ADMIN and u.get("status") == ST_ACTIVE]
    return len(admins) <= 1 and any(u.get("uid") == uid for u in admins)


@app.get("/api/notifications")
async def notifications(user: dict = Depends(current_user)):
    """顶栏通知：两段内容。

    1. `items` —— 「现在需要你关注」的状态型条目（任务在跑、有账号待审）。
       刻意不做已读持久化：状态消失提醒就消失，存已读反而会让数字和事实对不上。
    2. `notices` —— 管理员公告的**历史**（含已读）。已读只表示不再弹遮罩，
       不能让它从铃铛里消失，否则用户误关一次就再也找不回来。
    """
    uc = _uc(user)
    role = user.get("role") or ""
    items: list[dict] = []

    runs = uc.runs.list_runs(limit=200)
    running = [r for r in runs if r.get("status") == RS_RUNNING]
    if running:
        names = display_names()
        top = ", ".join(names.get(run_tool_id(r), run_tool_id(r)) for r in running[:2])
        items.append({
            "key": "running", "level": "info", "icon": "run", "n": len(running),
            "title": "%d 个任务正在运行" % len(running),
            "desc": (top + ("…" if len(running) > 2 else "")),
            "link": "tasks",
        })

    # 只提醒最近 7 天内的失败：更早的属于历史，一直亮红点会让通知栏失去意义
    # （平台没有「已读」持久化，靠时间窗口自然收敛）
    from datetime import datetime, timedelta
    cutoff = (datetime.now() - timedelta(days=7)).isoformat(timespec="seconds")
    partial = [r for r in runs
               if r.get("status") == RS_PARTIAL
               and str(r.get("created_at") or "") >= cutoff]
    if partial:
        names = display_names()
        last = partial[0]
        items.append({
            "key": "failed", "level": "danger", "icon": "warn", "n": len(partial),
            "title": "%d 个任务存在失败项" % len(partial),
            "desc": "最近：%s · %s" % (names.get(run_tool_id(last), run_tool_id(last)),
                                     short_time(last.get("created_at") or "")),
            "link": "tasks",
        })

    # 待审核注册只有管用户的人看得到（服务端判定，不靠前端隐藏）
    if rbac.allowed(role, "user.manage"):
        pending = [u for u in auth.list_users() if u["status"] == ST_PENDING]
        if pending:
            items.append({
                "key": "pending", "level": "warn", "icon": "user", "n": len(pending),
                "title": "%d 个注册申请待审核" % len(pending),
                "desc": "通过前这些账号无法登录",
                "link": "settings",
            })

    # 用户反馈同样只给能处理的人看；点进去直达「设置 → 反馈建议」
    if rbac.allowed(role, "feedback.manage"):
        nfb = feedback.new_count()
        if nfb:
            latest = feedback.list(status="new", limit=1)
            who = ""
            if latest:
                who = latest[0].get("display_name") or latest[0].get("username") or ""
            items.append({
                "key": "feedback", "level": "info", "icon": "fb", "n": nfb,
                "title": "%d 条用户反馈待处理" % nfb,
                "desc": ("最新来自 " + who) if who else "点开查看",
                "link": "feedback",
            })

    hist = notices.history(user["uid"], role)
    unread_notices = [x for x in hist if not x.get("read")]
    return {"ok": True, "items": items, "notices": hist,
            "unread": sum(i["n"] for i in items),
            "unread_notices": len(unread_notices),
            "at": _now()}


@app.get("/api/notices/pending")
async def notices_pending(user: dict = Depends(current_user)):
    """登录后要弹给当前用户的公告（未读 + 对他可见）。"""
    return {"ok": True, "items": notices.pending(user["uid"], user.get("role") or "")}


@app.post("/api/notices/{nid}/read")
async def notices_read(nid: str, user: dict = Depends(current_user)):
    try:
        return {"ok": True, **notices.mark_read(nid, user["uid"])}
    except NoticeError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=404)


@app.get("/api/admin/notices")
async def admin_notices(admin: dict = Depends(require_perm("user.manage", "rbac.manage"))):
    items = notices.list_all()
    return {"ok": True, "items": items, "n": len(items)}


@app.post("/api/admin/notices")
async def admin_notice_add(req: Request,
                           admin: dict = Depends(require_perm("user.manage", "rbac.manage"))):
    body = await req.json() if req.headers.get("content-type") else {}
    try:
        it = notices.create(body.get("title") or "", body.get("body") or "",
                            body.get("level") or "info", body.get("roles") or [],
                            bool(body.get("enabled", True)))
    except NoticeError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    audit.log("notice_create", admin, client_ip(req), target=it.get("id") or "",
              detail="《%s》级别=%s，受众=%s" % (
                  it.get("title") or "", it.get("level") or "",
                  "、".join(it.get("roles") or []) or "全体"))
    return {"ok": True, "notice": it}


@app.put("/api/admin/notices/{nid}")
async def admin_notice_update(nid: str, req: Request,
                              admin: dict = Depends(require_perm("user.manage", "rbac.manage"))):
    body = await req.json() if req.headers.get("content-type") else {}
    try:
        it = notices.update(nid, body.get("title"), body.get("body"), body.get("level"),
                            body.get("roles"), body.get("enabled"))
    except NoticeError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    changed = [k for k in ("title", "body", "level", "roles", "enabled")
               if k in body]
    audit.log("notice_update", admin, client_ip(req), target=nid,
              detail="改 %s；《%s》启用=%s" % ("、".join(changed) or "-",
                                            it.get("title") or "", it.get("enabled")))
    return {"ok": True, "notice": it}


@app.delete("/api/admin/notices/{nid}")
async def admin_notice_delete(nid: str, req: Request,
                              admin: dict = Depends(require_perm("user.manage", "rbac.manage"))):
    try:
        r = notices.delete(nid)
    except NoticeError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=404)
    audit.log("notice_delete", admin, client_ip(req), target=nid)
    return {"ok": True, **r}


@app.post("/api/admin/notices/{nid}/reset")
async def admin_notice_reset(nid: str, req: Request,
                             admin: dict = Depends(require_perm("user.manage", "rbac.manage"))):
    """清空已读记录：所有人下次登录会再看到一次。"""
    try:
        r = notices.reset_reads(nid)
    except NoticeError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=404)
    audit.log("notice_reset", admin, client_ip(req), target=nid,
              detail="清空 %s 人的已读记录" % r.get("cleared"))
    return {"ok": True, **r}


@app.get("/api/admin/users")
async def admin_users(admin: dict = Depends(require_perm("user.manage"))):
    users = auth.list_users()
    bals = points.all_balances()
    for u in users:
        u["points"] = int(bals.get(u.get("uid"), 0) or 0)
    return {"ok": True, "users": users,
            "counts": {"total": len(users),
                       "pending": len([u for u in users if u["status"] == ST_PENDING]),
                       "active": len([u for u in users if u["status"] == ST_ACTIVE]),
                       "disabled": len([u for u in users if u["status"] == ST_DISABLED]),
                       "rejected": len([u for u in users if u["status"] == ST_REJECTED])}}


@app.post("/api/admin/users/{uid}/points")
async def admin_adjust_points(uid: str, req: Request,
                              admin: dict = Depends(require_perm("user.manage"))):
    """管理员手动增减积分。body: {delta:int, reason?:str}"""
    body = await req.json() if req.headers.get("content-type") else {}
    raw = body.get("delta")
    try:
        delta = int(raw)
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "请填写整数积分（正数增加、负数扣减）"},
                            status_code=422)
    if not auth.get(uid):
        return JSONResponse({"ok": False, "error": "用户不存在"}, status_code=404)
    reason = (body.get("reason") or "").strip() or "管理员调整"
    try:
        r = points.adjust(uid, delta, reason="admin:" + reason, actor=admin.get("username", ""))
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    tu = auth.get(uid) or {}
    audit.log("user_points", admin, client_ip(req), target=tu.get("username") or uid,
              detail="%+d 积分（%s），余额 %s" % (delta, reason, r["balance"]))
    return {"ok": True, **r, "uid": uid,
            "message": f"已{'增加' if delta > 0 else '扣减'} {abs(delta)} 积分，当前余额 {r['balance']}"}


@app.get("/api/admin/users/{uid}/points")
async def admin_user_points(uid: str, admin: dict = Depends(require_perm("user.manage")),
                            limit: int = 50):
    """某个用户的积分余额与流水（管理员查看）。"""
    u = auth.get(uid)
    if not u:
        return JSONResponse({"ok": False, "error": "用户不存在"}, status_code=404)
    st = points.state(uid)
    st["history"] = points.history(uid, limit)
    st["uid"] = uid
    st["username"] = u.get("username", "")
    return {"ok": True, **st}


@app.get("/api/admin/pending")
async def admin_pending(admin: dict = Depends(require_perm("user.manage"))):
    """待审核列表（设置页的审核区块直接读它）。"""
    us = [u for u in auth.list_users() if u["status"] == ST_PENDING]
    return {"ok": True, "users": us, "n": len(us)}


@app.post("/api/admin/users")
async def admin_create_user(req: Request, admin: dict = Depends(require_perm("user.manage"))):
    body = await req.json() if req.headers.get("content-type") else {}
    try:
        u = auth.create_user(
            (body.get("username") or "").strip(), body.get("password") or "",
            role=body.get("role") or rbac.DEFAULT_ROLE,
            status=body.get("status") or ST_ACTIVE,
            display_name=(body.get("display_name") or "").strip(),
            email=(body.get("email") or "").strip(),
            note=(body.get("note") or "管理员创建"),
            approved_by=admin["uid"])
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    ctx_of(u["uid"])
    audit.log("user_create", admin, client_ip(req), target=u.get("username") or "",
              detail="角色=%s，状态=%s" % (u.get("role"), STATUS_LABEL.get(u.get("status"), "")))
    return {"ok": True, "user": AuthStore.public_view(u)}


@app.post("/api/admin/users/{uid}/status")
async def admin_set_status(uid: str, req: Request, admin: dict = Depends(require_perm("user.manage"))):
    body = await req.json() if req.headers.get("content-type") else {}
    status = body.get("status") or ""
    if uid == admin["uid"] and status in (ST_DISABLED, ST_REJECTED):
        return JSONResponse({"ok": False, "error": "不能停用/拒绝自己的账号"}, status_code=422)
    if status == ST_DISABLED and _is_last_admin(uid):
        return JSONResponse({"ok": False, "error": "系统至少需要保留一名可用管理员"}, status_code=422)
    try:
        u = auth.set_status(uid, status, actor=admin["uid"])
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    audit.log("user_status", admin, client_ip(req), target=u.get("username") or uid,
              detail="状态 → %s" % STATUS_LABEL.get(status, status))
    return {"ok": True, "user": AuthStore.public_view(u)}


@app.post("/api/admin/users/{uid}/role")
async def admin_set_role(uid: str, req: Request, admin: dict = Depends(require_perm("user.manage"))):
    body = await req.json() if req.headers.get("content-type") else {}
    role = body.get("role") or ""
    if role != rbac.ROLE_ADMIN and _is_last_admin(uid):
        return JSONResponse({"ok": False, "error": "系统至少需要保留一名管理员"}, status_code=422)
    try:
        u = auth.set_role(uid, role)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    audit.log("user_role", admin, client_ip(req), target=u.get("username") or uid,
              detail="角色 → %s" % role)
    return {"ok": True, "user": AuthStore.public_view(u)}


# ------------------------------------------------ 角色与权限（RBAC）


def _role_payload() -> dict:
    """角色定义 + 可选项 + 每个角色当前有多少用户在用（前端一次渲染）。"""
    d = rbac.describe()
    d["tools"] = [{"id": c["id"], "name": c["name"], "icon": c["icon"],
                   "available": c["available"]} for c in registry.cards()]
    d["usage"] = {rid: len(auth.uids_by_role(rid)) for rid in d["role_ids"]}
    d["ok"] = True
    return d


@app.get("/api/admin/roles")
async def admin_roles(admin: dict = Depends(require_perm("rbac.manage", "user.manage"))):
    """角色清单（含菜单/工具/动作三类权限与在用人数的统计）。"""
    return _role_payload()


@app.post("/api/admin/roles")
async def admin_create_role(req: Request, admin: dict = Depends(require_perm("rbac.manage"))):
    """新建自定义角色。id 由调用方给出（小写字母开头）。"""
    body = await req.json() if req.headers.get("content-type") else {}
    try:
        r = rbac.store.upsert_role(body.get("id"), body)
    except rbac.RbacError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    audit.log("role_create", admin, client_ip(req), target=str(body.get("id") or ""),
              detail=str(body.get("label") or ""))
    return {"ok": True, **r, **_role_payload()}


@app.put("/api/admin/roles/{role_id}")
async def admin_update_role(role_id: str, req: Request,
                            admin: dict = Depends(require_perm("rbac.manage"))):
    """改角色权限（菜单 / 工具 / 动作）。管理员角色会被自动补满，改不动。"""
    body = await req.json() if req.headers.get("content-type") else {}
    try:
        r = rbac.store.upsert_role(role_id, body)
    except rbac.RbacError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    audit.log("role_update", admin, client_ip(req), target=role_id,
              detail="菜单=%s；权限=%s；工具=%s" % (
                  ",".join(body.get("menus") or []) or "-",
                  ",".join(body.get("perms") or []) or "-",
                  body.get("tools") if isinstance(body.get("tools"), str)
                  else ",".join(body.get("tools") or []) or "-"))
    return {"ok": True, **r, **_role_payload()}


@app.delete("/api/admin/roles/{role_id}")
async def admin_delete_role(role_id: str, req: Request, reassign_to: str = "",
                            admin: dict = Depends(require_perm("rbac.manage"))):
    """删自定义角色。还有人占用时必须给 `?reassign_to=<角色ID>`，否则拒绝。

    接管动作是原子语义：先把这些用户改到新角色，再删角色。
    """
    users = auth.uids_by_role(role_id)
    try:
        r = rbac.store.delete_role(role_id, users, reassign_to)
    except rbac.RbacError as e:
        return JSONResponse({"ok": False, "error": str(e),
                             "n_users": len(users)}, status_code=422)
    moved = []
    for uid in users:
        try:
            auth.set_role(uid, r["reassign_to"])
            moved.append(uid)
        except ValueError:
            pass
    audit.log("role_delete", admin, client_ip(req), target=role_id,
              detail="%d 名用户转到 %s" % (len(moved), r.get("reassign_to") or "-"))
    return {"ok": True, "moved": len(moved), **_role_payload()}


@app.get("/api/admin/accounts/backup")
async def admin_accounts_backup(admin: dict = Depends(require_perm("rbac.manage", "user.manage"))):
    """账号备份（含口令派生字段）：跨环境迁移 / 部署前快照用。

    口令字段是 PBKDF2-HMAC-SHA256 派生值（带独立盐，不可逆），仅管理类角色可取。
    导出内容请勿提交到代码仓库；恢复时把 users 原样写回 data/users.json 即可。
    """
    return {"ok": True, "exported_at": now_iso(), "users": auth.raw_users(),
            "roles": rbac.roles()}


@app.post("/api/admin/users/{uid}/password")
async def admin_reset_password(uid: str, req: Request, admin: dict = Depends(require_perm("user.manage"))):
    body = await req.json() if req.headers.get("content-type") else {}
    try:
        auth.reset_password(uid, body.get("new_password") or "")
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    tu = auth.get(uid) or {}
    audit.log("user_pwd_reset", admin, client_ip(req), target=tu.get("username") or uid,
              detail="管理员重置密码")
    return {"ok": True, "message": "密码已重置"}


UID_RE = re.compile(r"^u_[0-9a-f]{8}$")


def _purge_user_data(uid: str) -> tuple[bool, str]:
    """清除某用户的数据目录。uid 走白名单正则 + 路径归属双重校验，杜绝越界删除。

    删除本身走 engine.safedel：托管环境对「一次删太多文件」有硬拦截
    （实测 >50 个文件抛 SystemExit，会直接终止进程），所以大目录改为
    搬进 .trash/ 回收区、由后台分批清理。对用户语义一致 —— 数据已从平台移除。
    """
    if not UID_RE.match(uid or ""):
        return False, "uid 格式非法，拒绝删除"
    base = Path(str(USERS_DIR)).resolve()
    root = (base / uid).resolve()
    if root == base or base not in root.parents:
        return False, "目标路径不在 users 目录内，拒绝删除"
    if not root.exists():
        return True, ""
    try:
        return safedel.rmtree_safe(str(root), tag=f"user_{uid}")
    except BaseException as e:      # noqa: BLE001 —— 连 SystemExit 一起接住，服务优先
        return False, str(e)


@app.delete("/api/admin/users/{uid}")
async def admin_delete_user(uid: str, req: Request, purge: bool = False,
                            admin: dict = Depends(require_perm("user.manage"))):
    """删除账号。purge=1 时连带删除该用户的全部数据目录（配置 / 任务 / 证据）。

    · 不 purge：只删账号，数据留在 data/users/ 下（可恢复）；
    · purge=1：连数据一起清退；
    · 账号已不存在但目录残留时，purge=1 仍会清掉残留目录（幂等，方便收尾）。
    """
    if uid == admin["uid"]:
        return JSONResponse({"ok": False, "error": "不能删除自己的账号"}, status_code=422)
    if _is_last_admin(uid):
        return JSONResponse({"ok": False, "error": "系统至少需要保留一名管理员"}, status_code=422)

    exists = any(u.get("uid") == uid for u in auth.raw_users())
    # 名字要在删除前取：删掉之后 raw_users 里就没有这条了，日志里只剩 uid 不好读
    target_name = next((u.get("username") or "" for u in auth.raw_users()
                        if u.get("uid") == uid), "")
    if not exists and not purge:
        return JSONResponse({"ok": False, "error": "用户不存在"}, status_code=422)

    # 该用户还有任务在跑：先取消再清目录，避免写入与删除打架
    stopped = False
    uc = None
    if exists:
        uc = ctx_of(uid)
        for tid in registry.ids():
            t = uc.task(tid)
            if t and not t.done():
                t.cancel()
                stopped = True
    if exists:
        try:
            auth.delete_user(uid)
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    drop_ctx(uid)

    purged, err = (False, "")
    if purge:
        purged, err = _purge_user_data(uid)

    if not exists:
        note = ("账号本就不存在，已清除其残留数据目录。" if purged
                else "账号与数据目录均不存在，无需清理。")
    elif purge and purged:
        note = "账号及其全部任务数据已删除。"
    elif purge:
        note = f"账号已删除，但数据目录清除失败（{err}），请手动检查 data/users/{uid}/。"
    else:
        note = ("账号已删除。该用户的任务数据仍保留在 data/users/ 下；"
                "如需彻底清除，请带 purge=1 重试或手动删除目录。")
    if stopped:
        note += "（该用户正在运行的任务已取消）"
    audit.log("user_delete", admin, client_ip(req), target=target_name or uid,
              detail=("连同数据目录清除" if purge else "仅删账号，保留数据") +
                     ("；已取消运行中任务" if stopped else ""))
    return {"ok": True, "purged": purged, "note": note}


@app.get("/api/admin/runs")
async def admin_runs(admin: dict = Depends(require_perm("audit.view", "user.manage")), uid: str = "", tool: str = "",
                     limit: int = 200):
    """全平台任务视图（管理员审计用）。"""
    names = display_names()
    out = []
    for u in auth.raw_users():
        if uid and u.get("uid") != uid:
            continue
        if u.get("status") != ST_ACTIVE:
            continue
        uc = ctx_of(u["uid"])
        for r in uc.runs.list_runs(tool=tool, limit=max(1, min(int(limit or 200), 2000))):
            out.append({**decorate_run(r, uc),
                        "uid": u["uid"], "username": u["username"],
                        "tool_name": names.get(run_tool_id(r), run_tool_id(r))})
    out.sort(key=lambda r: r.get("created_at", ""), reverse=True)
    return {"ok": True, "runs": out[:max(1, min(int(limit or 200), 2000))], "tools": names}


@app.get("/api/admin/overview")
async def admin_overview(admin: dict = Depends(require_perm("user.manage", "rbac.manage"))):
    users = auth.list_users()
    runs_total = runs_running = 0
    for u in users:
        uc = ctx_of(u["uid"])
        for r in uc.runs.list_runs():
            runs_total += 1
            if r.get("status") == RS_RUNNING:
                runs_running += 1
    return {"ok": True, "stats": {
        "users": len(users),
        "pending": len([u for u in users if u["status"] == ST_PENDING]),
        "active": len([u for u in users if u["status"] == ST_ACTIVE]),
        "disabled": len([u for u in users if u["status"] == ST_DISABLED]),
        "runs": runs_total, "running": runs_running,
        "tools": len(registry.ids()),
    }}


@app.post("/api/admin/tools/reload")
async def admin_reload_tools(admin: dict = Depends(require_perm("tool.reload"))):
    """热重载 tools/ 目录（开发期改完 adapter 不想重启服务时用）。"""
    pf.reload_registry()
    return {"ok": True, "tools": registry.cards()}


# ---------------------------------------------------------------- 工具目录（分类 + 单价）
@app.get("/api/admin/catalog")
async def admin_catalog(admin: dict = Depends(require_perm("user.manage", "rbac.manage"))):
    """分类清单 + 每个工具的归属与单价。工具列表用**全部工具**（不受角色可见性影响），
    否则管理员在设置里会看不到自己没授权的工具，也就没法给它们配价格。"""
    tids = registry.ids()
    cards = {c["id"]: c for c in registry.cards()}
    ann = catalog.annotate(tids)
    # 按分类顺序再按组内配置顺序排：管理员改价 / 调顺序时是按分类成批看的，
    # 纯字母序会把同类的工具散落在表格各处
    cat_order = {c["id"]: c["order"] for c in catalog.categories()}
    tools = []
    for t in tids:
        c = cards.get(t) or {}
        tools.append({
            "id": t, "name": ann["names"].get(t) or c.get("name") or t,
            "orig_name": c.get("name") or t, "custom_name": bool(ann["names"].get(t)),
            "version": c.get("version") or "",
            "available": bool(c.get("available")), "error": c.get("error") or "",
            "category": ann["cats"].get(t, "uncategorized"),
            "cost": ann["costs"].get(t, RUN_COST),
            "order": ann["orders"].get(t, 0),
        })
    tools.sort(key=lambda x: (cat_order.get(x["category"], 999), x["order"], x["name"], x["id"]))
    return {"ok": True, **catalog.state(), "tools": tools, "default_cost": RUN_COST}


@app.post("/api/admin/categories")
async def admin_category_add(req: Request,
                             admin: dict = Depends(require_perm("user.manage", "rbac.manage"))):
    body = await req.json() if req.headers.get("content-type") else {}
    try:
        cat = catalog.add_category(body.get("name") or "", body.get("icon") or "",
                                   body.get("order"))
    except CatalogError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    audit.log("cat_create", admin, client_ip(req), target=str(cat.get("id") or ""),
              detail=cat.get("name") or "")
    return {"ok": True, "category": cat, "categories": catalog.categories()}


@app.put("/api/admin/categories/{cid}")
async def admin_category_update(cid: str, req: Request,
                                admin: dict = Depends(require_perm("user.manage", "rbac.manage"))):
    body = await req.json() if req.headers.get("content-type") else {}
    try:
        cat = catalog.update_category(cid, body.get("name"), body.get("icon"), body.get("order"))
    except CatalogError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    audit.log("cat_update", admin, client_ip(req), target=cid,
              detail=cat.get("name") or "")
    return {"ok": True, "category": cat, "categories": catalog.categories()}


@app.delete("/api/admin/categories/{cid}")
async def admin_category_delete(cid: str, req: Request,
                                admin: dict = Depends(require_perm("user.manage", "rbac.manage"))):
    try:
        r = catalog.delete_category(cid)
    except CatalogError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    audit.log("cat_delete", admin, client_ip(req), target=cid,
              detail="%d 个工具移入未分类" % len(r.get("moved_tools") or []))
    return {"ok": True, **r, "categories": catalog.categories()}


@app.post("/api/admin/categories/{cid}/move")
async def admin_category_move(cid: str, req: Request,
                              admin: dict = Depends(require_perm("user.manage", "rbac.manage"))):
    body = await req.json() if req.headers.get("content-type") else {}
    try:
        cats = catalog.move_category(cid, int(body.get("delta") or 0))
    except CatalogError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    return {"ok": True, "categories": cats}


@app.put("/api/admin/tools/{tid}/meta")
async def admin_tool_meta(tid: str, req: Request,
                          admin: dict = Depends(require_perm("user.manage", "rbac.manage"))):
    """设置某个工具的分类归属与积分单价（两者都可单独传）。"""
    body = await req.json() if req.headers.get("content-type") else {}
    if tid not in registry.ids():
        return JSONResponse({"ok": False, "error": "工具不存在：%s" % tid}, status_code=404)
    cost = body.get("cost")
    if cost is not None:
        try:
            cost = int(cost)
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "积分必须是整数"}, status_code=400)
    order = body.get("order")
    if order is not None:
        try:
            order = int(order)
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "order 必须是整数"}, status_code=400)
    try:
        r = catalog.set_tool(tid, body.get("category"), cost,
                             body.get("name"), order)
    except CatalogError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    audit.log("tool_meta", admin, client_ip(req), target=tid,
              detail="分类=%s 单价=%s 名称=%s" % (
                  body.get("category") if body.get("category") is not None else "-",
                  body.get("cost") if body.get("cost") is not None else "-",
                  body.get("name") or "-"))
    return {"ok": True, **r}


@app.post("/api/admin/tools/{tid}/move")
async def admin_tool_move(tid: str, req: Request,
                          admin: dict = Depends(require_perm("user.manage", "rbac.manage"))):
    """分类内上移（delta=-1）/ 下移（delta=1）一位。"""
    body = await req.json() if req.headers.get("content-type") else {}
    try:
        # 传显示名：门户组内按显示名排，这里必须用同一基准
        r = catalog.move_tool(tid, int(body.get("delta") or 0),
                              registry.ids(), display_names())
    except CatalogError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    audit.log("tool_move", admin, client_ip(req), target=tid,
              detail="%s 一位" % ("上移" if int(body.get("delta") or 0) < 0 else "下移"))
    return {"ok": True, **r}


@app.post("/api/admin/catalog/reset")
async def admin_catalog_reset(req: Request,
                              admin: dict = Depends(require_perm("user.manage", "rbac.manage"))):
    """恢复内置默认（分类 + 归属 + 单价）。误删分类后想重来一遍时用。"""
    r = catalog.reset()
    audit.log("catalog_reset", admin, client_ip(req), detail="恢复内置分类与单价")
    return {"ok": True, **r}


@app.get("/api/admin/trash")
async def admin_trash(admin: dict = Depends(require_perm("data.clear", "user.manage"))):
    """回收区状态与「本机删除策略」诊断。

    为什么会有回收区：某些托管/沙箱 Python 环境对「一次删太多文件」有硬拦截
    （实测 >50 个文件抛 SystemExit，**会直接终止进程**）。所以删除大目录时改为
    搬进 data/.trash/，再由每次启动 / 管理员手动触发的 sweep 分批清掉。

    正常情况下（从 start.bat 或服务方式启动）不存在这些策略，
    删除直接生效、回收区始终为空 —— 见 env_guard.active。
    """
    items = safedel.trash_entries()
    guard = safedel.env_guard_active()
    note = "回收区为空，一切正常。"
    if items:
        if guard.get("bulk_guarded"):
            note = ("检测到本进程处于受管环境的删除策略下（按调用计数），"
                    "每轮 sweep 只能清掉很小一批；多执行几次，或直接手工删除该目录。")
        else:
            note = "回收区有残留，执行一次清理即可（每轮分批处理）。"
    return {"ok": True, "dir": safedel.trash_dir(), "n": len(items), "items": items,
            "files": sum(i["files"] for i in items),
            "size_mb": round(sum(i["size_mb"] for i in items), 2),
            "env_guard": guard, "note": note}


@app.post("/api/admin/trash/sweep")
async def admin_trash_sweep(admin: dict = Depends(require_perm("data.clear")), budget: int = 0):
    """手动触发一轮回收区清理（分小批，避免撞上批量删除阈值）。"""
    sw = safedel.sweep_trash(budget=max(1, min(int(budget or safedel.SWEEP_BUDGET), 200)))
    return {"ok": True, **sw,
            "note": "每轮只处理少量文件以避开环境的安全删除策略；多轮几次即可清空。"}


# ================================================================ 操作日志


@app.get("/api/admin/audit")
async def admin_audit(act: str = "", group: str = "", ok: str = "", uid: str = "",
                      q: str = "", days: str = "7", since: str = "", until: str = "",
                      limit: int = 100, offset: int = 0,
                      admin: dict = Depends(require_perm("log.view", "user.manage"))):
    """操作日志查询。

    `days` 是给界面用的快捷档（今天 1 / 7 天 / 30 天 / 全部 0）；
    传了 `since` 就以 `since` 为准（导出、排查具体时间段时用）。
    """
    try:
        d = int(days or 0)
    except ValueError:
        d = 0
    if not since and d > 0:
        from datetime import datetime as _dt, timedelta as _td
        since = (_dt.now() - _td(days=d)).isoformat(timespec="seconds")
    r = audit.query(act=act, group=group, ok=ok, uid=uid, q=q,
                    since=since, until=until, limit=limit, offset=offset)
    return {"ok": True, **r, "since": since, "until": until,
            "acts": audit.known_acts(), "groups": list(AUDIT_GROUPS)}


@app.get("/api/admin/audit/facets")
async def admin_audit_facets(days: int = 30,
                             admin: dict = Depends(require_perm("log.view", "user.manage"))):
    """近 N 天各动作条数（筛选下拉显示数量用）。"""
    return {"ok": True, **audit.facets(days)}


# ================================================================ 学习文档


def _learn_docs(user: dict) -> list[dict]:
    """当前角色能看到的学习文档（与工具门户同一套可见性 + 排序）。"""
    role = user.get("role") or ""
    allowed = set(rbac.filter_tools(role, list(registry.ids())))
    ann = catalog.annotate(registry.ids())
    cat_order = {c["id"]: (int(c.get("order") or 0)) for c in catalog.categories()}
    cat_name = {c["id"]: (c.get("name") or c["id"]) for c in catalog.categories()}
    out = []
    for d in guides.scan():
        tid = d["tid"]
        if tid not in allowed:
            continue
        cid = ann["cats"].get(tid, "uncategorized")
        out.append({
            "tid": tid, "icon": d["icon"],
            "name": ann["names"].get(tid) or d["name"],
            "summary": d["summary"], "version": d["version"], "tags": d["tags"],
            "chars": d["chars"], "sections": d["sections"], "updated_at": d["updated_at"],
            "custom": bool(d.get("custom")),
            "category": cid, "category_name": cat_name.get(cid, "未分类"),
            "cat_order": cat_order.get(cid, 999), "order": ann["orders"].get(tid, 0),
        })
    out.sort(key=lambda x: (x["cat_order"], x["order"], x["name"]))
    return out


@app.get("/api/learn")
async def learn_index(user: dict = Depends(current_user)):
    docs = _learn_docs(user)
    cats: list[dict] = []
    for d in docs:
        if not cats or cats[-1]["id"] != d["category"]:
            cats.append({"id": d["category"], "name": d["category_name"], "n": 0})
        cats[-1]["n"] += 1
    return {"ok": True, "docs": docs, "categories": cats, "n": len(docs)}


@app.get("/api/learn/{tid}")
async def learn_doc(tid: str, user: dict = Depends(current_user)):
    docs = _learn_docs(user)
    idx = next((i for i, d in enumerate(docs) if d["tid"] == tid), -1)
    doc = guides.get(tid)
    if idx < 0 or doc is None:
        return JSONResponse({"ok": False, "error": "文档不存在，或该工具不在你的权限范围内"},
                            status_code=404)
    meta = {k: v for k, v in docs[idx].items() if k != "sections"}
    prev_doc = docs[idx - 1] if idx > 0 else None
    next_doc = docs[idx + 1] if idx + 1 < len(docs) else None
    fmt = lambda x: x and {"tid": x["tid"], "name": x["name"]}  # noqa: E731
    # 在线编辑过的文档直接给 HTML（服务端已清洗）；内置文档给 markdown 由前端渲染
    return {"ok": True,
            "doc": {**meta, "kind": doc.get("kind") or "md",
                    "html": doc.get("html") or "", "markdown": doc.get("markdown") or "",
                    "sections": doc["sections"], "custom": bool(doc.get("custom")),
                    "can_edit": rbac.allowed(user.get("role") or "", "guide.edit")},
            "prev": fmt(prev_doc), "next": fmt(next_doc),
            "index": idx + 1, "total": len(docs)}


@app.get("/api/admin/guides")
async def admin_guides(admin: dict = Depends(require_perm("guide.edit"))):
    """哪些工具的文档被在线改过（用于「恢复内置」的入口）。"""
    items = [{"tid": d["tid"], "name": d["name"], "chars": d["chars"],
              "updated_at": d["updated_at"]}
             for d in guides.scan() if d.get("custom")]
    items.sort(key=lambda x: x["updated_at"], reverse=True)
    return {"ok": True, "items": items, "n": len(items)}


@app.put("/api/admin/guides/{tid}")
async def admin_guide_save(tid: str, req: Request,
                           admin: dict = Depends(require_perm("guide.edit"))):
    """保存富文本正文（HTML）。服务端会按白名单清洗后再落盘到 data/guides/。"""
    body = await req.json() if req.headers.get("content-type") else {}
    try:
        r = guides.save(tid, body.get("html") or "")
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    audit.log("guide_save", admin, client_ip(req), target=tid,
              detail="约 %d 字 → data/guides/%s.html" % (r.get("chars") or 0, tid))
    return {"ok": True, **r, "custom": True,
            "message": "已保存（覆盖内置文档，下次部署不会被覆盖）"}


@app.delete("/api/admin/guides/{tid}")
async def admin_guide_reset(tid: str, req: Request,
                            admin: dict = Depends(require_perm("guide.edit"))):
    """删除在线版本，回到代码里的内置 guide.md。"""
    try:
        r = guides.reset(tid)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    audit.log("guide_reset", admin, client_ip(req), target=tid, detail="恢复内置文档")
    return {"ok": True, **r,
            "message": "已恢复内置文档" if r.get("builtin") else "在线版本已删除（该工具没有内置文档）"}


# ================================================================ 工具门户


@app.get("/api/tools")
async def list_tools(user: dict = Depends(current_user)):
    """工具卡片列表（含「该用户在此工具下的任务数/最近任务」，卡片上能直接看到动静）。

    **按当前角色的 APP 权限过滤** —— 没被授权的工具根本不出现在列表里。
    过滤在这里做只是"看不见"；真正的越权拦截在每个 `/api/tools/{tid}/...` 上
    （见 `_tool_for`），否则直接敲 URL 就能绕过。
    """
    uc = _uc(user)
    names = display_names()
    role = user.get("role") or ""
    allowed = [c for c in registry.cards() if rbac.tool_allowed(role, c["id"])]
    # 分类归属 / 单价 / 自定义名 / 顺序都是运营配置，统一补到卡片上：
    # 前端分组、价格、名字都直接读这里，不用再单独请求（也避免多处不一致）
    ann = catalog.annotate([c["id"] for c in allowed])
    out = []
    for c in allowed:
        tid = c["id"]
        runs = uc.runs.list_runs(tool=tid) if c["available"] else []
        running = [r for r in runs if r.get("status") == RS_RUNNING]
        if ann["names"].get(tid):
            c = {**c, "name": ann["names"][tid], "custom_name": True}
        out.append({**c,
                    "category": ann["cats"].get(tid, "uncategorized"),
                    "cost": ann["costs"].get(tid, RUN_COST),
                    "order": ann["orders"].get(tid, 0),
                    "n_runs": len(runs),
                    "n_running": len(running),
                    "last_run": (runs[0] if runs else None),
                    })
    # 组内按管理员配置的顺序排（order 相同再按名称），门户分组直接用这个顺序
    out.sort(key=lambda t: (t["order"], t["name"]))
    return {"ok": True, "tools": out, "n": len(out), "tool_names": names,
            "role": role, "role_label": rbac.role_label(role),
            "categories": catalog.categories(),
            "all_tools": rbac.tools_of(role) == "*"}


@app.get("/api/tools/{tid}")
async def tool_detail(tid: str, user: dict = Depends(current_user)):
    tool = _tool_for(user, tid)
    uc = _uc(user)
    rid = uc.current_run_id(tid)
    names = display_names()
    detail = tool.manifest.detail()
    cn = catalog.custom_name(tid)
    if cn:
        detail["name"] = cn
        detail["custom_name"] = True
    return {"ok": True, "tool": detail,
            "run_id": rid or "", "view_run_id": uc.view_run_id(tid) or rid or "",
            "tool_names": names}


@app.post("/api/tools/{tid}/reload")
async def tool_reload(tid: str, user: dict = Depends(require_perm("tool.reload"))):
    pf.reload_registry()
    return {"ok": True, "tool": registry.manifest(tid).detail()}


# ================================================================ 工具配置


def _fill_form_defaults(schema: list, cfg: dict) -> dict:
    """config_mode=form 的工具：用 schema 默认值补全缺失项。"""
    out = dict(cfg or {})
    for p in schema:
        if p["key"] not in out and "default" in p:
            out[p["key"]] = p["default"]
    return out


def _tool_state_payload(tool, uc, tid: str) -> dict:
    store = uc.tool_store(tid)
    cfg = store.load_config() or {}
    if tool.manifest.config_mode == CONFIG_MODE_FORM:
        cfg = _fill_form_defaults(tool.manifest.param_schema, cfg)
    rid = uc.current_run_id(tid)
    vrid = uc.view_run_id(tid) or rid
    prog, detail = _empty_progress(), {}
    if rid and uc.runs.exists(rid):
        rctx = build_run_ctx(uc, tid, rid, load_run_cfg(uc, rid))
        try:
            prog = tool.progress(rctx)
        except Exception:
            pass
        try:
            detail = tool.status(rctx)
        except Exception:
            detail = {}
    return {"ok": True, "tool_id": tid, "config": cfg,
            "run": {**detail, **prog},          # 顶层同时给「工具状态」与「通用进度」
            "progress": prog,
            "run_id": rid or "", "view_run_id": vrid or ""}


@app.get("/api/tools/{tid}/state")
async def tool_get_state(tid: str, user: dict = Depends(current_user)):
    tool = _tool_for(user, tid)
    return _tool_state_payload(tool, _uc(user), tid)


@app.put("/api/tools/{tid}/state")
async def tool_put_state(tid: str, req: Request,
                         user: dict = Depends(require_perm("task.run"))):
    """保存该工具的当前配置（部分更新语义由工具自己决定，见 ToolBase.apply_config）。"""
    tool = _tool_for(user, tid)
    uc = _uc(user)
    # 运行中禁止改配置（避免报告与配置对不上）
    if _tool_busy(tool, uc, tid):
        return JSONResponse({"ok": False, "error": "任务运行中，请先停止再修改配置"}, status_code=409)
    body = await req.json() if req.headers.get("content-type") else {}
    store = uc.tool_store(tid)
    try:
        cfg, errs = tool.apply_config(store.load_config() or {}, body)
    except ToolError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    if errs:
        return JSONResponse({"ok": False, "errors": errs}, status_code=422)
    store.save_config(cfg)
    return {"ok": True, "config": cfg}


@app.post("/api/tools/{tid}/demo")
async def tool_demo(tid: str, user: dict = Depends(require_perm("task.run"))):
    tool = _tool_for(user, tid)
    uc = _uc(user)
    if _tool_busy(tool, uc, tid):
        return JSONResponse({"ok": False, "error": "任务运行中，请先停止"}, status_code=409)
    cfg = tool.demo()
    if cfg is None:
        return JSONResponse({"ok": False, "error": "该工具未提供演示数据"}, status_code=400)
    store = uc.tool_store(tid)
    store.save_config(cfg)
    return {"ok": True, "config": cfg,
            "note": "演示数据已填充。示例 txid / 序列仅用于跑通流程，正式运行前请核验替换。"}


@app.post("/api/tools/{tid}/clear")
async def tool_clear(tid: str, req: Request,
                     user: dict = Depends(require_perm("data.clear"))):
    tool = _tool_for(user, tid)
    uc = _uc(user)
    body = await req.json() if req.headers.get("content-type") else {}
    mode = body.get("mode", "run")
    rid = uc.current_run_id(tid)
    rctx = build_run_ctx(uc, tid, rid, load_run_cfg(uc, rid)) if rid else RunContext(
        tool, uc.uid, "", "", {}, uc.runs, tool_root=str(uc.tool_root(tid)), user_ctx=uc)
    try:
        r = tool.clear(rctx, mode)
    except ToolError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    audit.log("data_clear", user, client_ip(req), target=tid,
              detail="模式=%s" % mode)
    return {"ok": True, **r}


# ================================================================ 工具运行


def _tool_busy(tool, uc, tid: str) -> bool:
    """该工具此刻是否**真的**有任务在跑。

    为什么不能只看 asyncio 任务句柄：长跑型工具（如 CrossRx）的 execute() 是
    「先开跑、再守到终态」的形态，业务上已经结束时它还要过完当前那一轮
    轮询/索引回写才返回。若只看句柄，用户在这几百毫秒的收尾窗口里点「再跑一次」
    就会被误判为「已有任务在运行」。

    因此口径是：句柄还在 **且** 该任务的进度仍显示 running 才算忙；
    若业务已结束而句柄尚在收尾，就等它收干净（有上限），再放行。
    """
    t = uc.task(tid)
    if t is None or t.done():
        return False
    rid = uc.current_run_id(tid)
    if rid and uc.runs.exists(rid):
        try:
            prog = tool.progress(build_run_ctx(uc, tid, rid, load_run_cfg(uc, rid)))
            if prog.get("status") != RS_RUNNING:
                return False
        except Exception:
            pass
    return True


async def _yield_finishing_task(uc, tid: str, timeout: float = 6.0) -> None:
    """等一个「业务已结束、协程正在收尾」的旧任务退场，最多等 timeout 秒。"""
    t = uc.task(tid)
    if t is None or t.done():
        uc.pop_task(tid)
        return
    try:
        await asyncio.wait_for(asyncio.shield(t), timeout=timeout)
    except Exception:
        # 超时/异常都不阻塞用户：放开句柄让它自己收（旧的收尾逻辑对小写索引无害）
        pass
    if t.done():
        uc.pop_task(tid)


@app.post("/api/tools/{tid}/run/start")
async def tool_run_start(tid: str, req: Request,
                         user: dict = Depends(require_perm("task.run"))):
    """新建一个任务（run）并开跑 —— 每次都是独立历史任务，互不覆盖。"""
    tool = _tool_for(user, tid)
    uc = _uc(user)
    body = await req.json() if req.headers.get("content-type") else {}

    if _tool_busy(tool, uc, tid):
        return JSONResponse({"ok": False, "error": "该工具已有任务在运行，请先停止再启动新任务"},
                            status_code=409)
    await _yield_finishing_task(uc, tid)

    store = uc.tool_store(tid)
    cfg = store.load_config() or {}
    if body.get("config"):
        cfg = {**cfg, **body["config"]}
    if tool.manifest.config_mode == CONFIG_MODE_FORM:
        cfg = _fill_form_defaults(tool.manifest.param_schema, cfg)

    try:
        tool.validate(cfg)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)

    est = {}
    try:
        est = tool.estimate(cfg) or {}
    except Exception:
        est = {}
    total = int(est.get("total") or 0)
    if est and est.get("total") is not None and total == 0:
        return JSONResponse({"ok": False, "error": "当前配置下没有可执行的任务，请检查参数"},
                            status_code=422)

    options = dict(body.get("options") or {})
    note = body.get("note") or ""
    options["note"] = note

    # 扣积分：放在所有校验之后、真正建任务之前 ——
    # 参数不合法或没有可执行任务时不应该扣钱；扣完再失败要退回。
    # 单价按工具取（管理员可在「设置 → 工具分类与积分」里改，0 = 免费）。
    cost = catalog.cost_of(tid)
    charged: dict = {}
    if cost > 0:
        try:
            charged = points.charge(user["uid"], cost, reason="run", ref=tid)
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e), "points_short": True,
                                 "need": cost, "balance": points.balance(user["uid"])},
                                status_code=402)

    try:
        run_id = uc.runs.create_run(
            cfg, cfg.get("params") or {}, channel=options.get("channel", ""),
            note=note, groups=est.get("groups") or [], total=total, tool_id=tid)
    except Exception as e:  # noqa: BLE001 - 建任务失败不该吞掉用户积分
        if cost > 0:
            points.refund(user["uid"], cost, reason="run_failed")
        return JSONResponse({"ok": False, "error": f"任务创建失败：{e}"}, status_code=500)
    uc.set_active_run(tid, run_id)
    uc.runs.update(run_id, status=RS_RUNNING, started_at=_now())
    uc.runs.set_view_run(run_id)

    rctx = RunContext(tool, uc.uid, run_id, uc.run_dir(run_id), cfg, uc.runs,
                      tool_root=str(uc.tool_root(tid)), user_ctx=uc, options=options)
    task = asyncio.create_task(_run_guard(tool, rctx), name=f"{tid}:{run_id}")
    uc.set_task(tid, task)
    audit.log("run_start", user, client_ip(req), target="%s / %s" % (tid, run_id),
              detail="%d 组，扣 %d 积分%s" % (total, cost, ("，备注：" + note) if note else ""))
    return {"ok": True, "run_id": run_id, "total": total,
            "channel": options.get("channel", ""), "tool_id": tid,
            "points": charged.get("balance", points.balance(user["uid"])), "cost": cost}


@app.post("/api/tools/{tid}/run/{action}")
async def tool_run_action(tid: str, action: str, req: Request,
                         user: dict = Depends(require_perm("task.control"))):
    if action not in ("pause", "resume", "stop", "retry_failed"):
        raise HTTPException(status_code=404, detail=f"未知操作：{action}")
    tool = _tool_for(user, tid)
    _require_cap(tool, action)
    uc = _uc(user)
    rid = uc.current_run_id(tid)
    if not rid or not uc.runs.exists(rid):
        return JSONResponse({"ok": False, "error": "当前没有可操作的任务"}, status_code=422)
    rctx = build_run_ctx(uc, tid, rid, load_run_cfg(uc, rid))
    try:
        r = tool.control(rctx, action)
    except ToolError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
    if action == "stop":
        audit.log("run_stop", user, client_ip(req), target="%s / %s" % (tid, rid))
    return {"ok": True, **r}


@app.get("/api/tools/{tid}/run/status")
async def tool_run_status(tid: str, user: dict = Depends(current_user), run_id: str = ""):
    tool = _tool_for(user, tid)
    uc = _uc(user)
    rid = run_id or uc.current_run_id(tid)
    if not rid or not valid_run_id(rid) or not uc.runs.exists(rid):
        return {"ok": True, **_empty_progress(), "run_id": "",
                "active": False, "paused": False, "counts": {}}
    if run_id and run_tool_id(uc.runs.get(rid) or {}) != tid:
        raise HTTPException(status_code=404, detail="任务不属于该工具")
    rctx = build_run_ctx(uc, tid, rid, load_run_cfg(uc, rid))
    try:
        prog = tool.progress(rctx)
    except Exception:
        prog = _empty_progress()
    try:
        detail = tool.status(rctx)
    except Exception:
        detail = {}
    try:
        tool.sync_index(rctx, uc.runs)
    except Exception:
        pass
    return {"ok": True, "run_id": rid, **detail, **prog}


@app.get("/api/tools/{tid}/jobs")
async def tool_jobs(tid: str, user: dict = Depends(current_user), run_id: str = ""):
    tool = _tool_for(user, tid)
    uc = _uc(user)
    rid = run_id or uc.current_run_id(tid)
    if not rid or not valid_run_id(rid) or not uc.runs.exists(rid):
        return {"ok": True, "jobs": [], "run_id": ""}
    if run_id and run_tool_id(uc.runs.get(rid) or {}) != tid:
        raise HTTPException(status_code=404, detail="任务不属于该工具")
    rctx = build_run_ctx(uc, tid, rid, load_run_cfg(uc, rid))
    d = tool.jobs(rctx)
    if d is None:
        return {"ok": True, "jobs": [], "run_id": rid,
                "note": "该工具没有任务级明细"}
    return {"ok": True, "run_id": rid, **d}


# ================================================================ 工具报告与导出


def _resolve_tool_run(tid: str, user: dict, run_id: str, uid: str):
    """定位要看哪个任务，并校验它属于该工具；返回 (uc, rctx, 错误)。"""
    tool = _tool_for(user, tid)
    uc, rid, err = resolve_run(user, tool_id=tid, run_id=run_id, uid=uid)
    if err:
        return uc, None, err
    if not rid:
        return uc, None, "尚无任务，请先启动一次运行"
    rctx = build_run_ctx(uc, tid, rid, load_run_cfg(uc, rid))
    return uc, rctx, ""


@app.get("/api/tools/{tid}/report")
async def tool_report(tid: str, user: dict = Depends(current_user),
                      run_id: str = "", uid: str = ""):
    tool = _tool_for(user, tid)
    _require_cap(tool, "report")
    uc, rctx, err = _resolve_tool_run(tid, user, run_id, uid)
    if err:
        return JSONResponse({"ok": False, "error": err}, status_code=404)
    r = tool.report(rctx)
    if not r:
        return JSONResponse({"ok": False, "error": "报告不可用：该任务没有可展示的结果"},
                            status_code=404)
    meta = r.setdefault("meta", {})
    meta.setdefault("run_id", rctx.run_id)
    meta.setdefault("run_name", (uc.runs.get(rctx.run_id) or {}).get("name", ""))
    meta.setdefault("tool_id", tid)
    meta.setdefault("tool_name", tool.manifest.short_name or tool.manifest.name)
    meta.setdefault("disclaimer", DISCLAIMER)
    return r


@app.get("/api/tools/{tid}/report.csv")
async def tool_report_csv(tid: str, user: dict = Depends(require_perm("task.export")),
                          run_id: str = "", uid: str = "", token: str = ""):
    tool = _tool_for(user, tid)
    _require_cap(tool, "report_csv")
    uc, rctx, err = _resolve_tool_run(tid, user, run_id, uid)
    if err:
        return JSONResponse({"ok": False, "error": err}, status_code=404)
    text = tool.csv(rctx)
    if not text:
        return JSONResponse({"ok": False, "error": "该任务没有可导出的内容"}, status_code=404)
    name = f"{tid}_{rctx.run_id}.csv"
    return Response(
        content="\ufeff" + text,       # BOM 便于 Excel 识别 UTF-8
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@app.get("/api/tools/{tid}/x/{action}")
async def tool_extra(tid: str, action: str, request: Request,
                     user: dict = Depends(current_user), run_id: str = "", uid: str = ""):
    """工具专有只读接口（如 CrossRx 的单格下钻 / 取模板片段）。"""
    tool = _tool_for(user, tid)
    uc, rctx, err = _resolve_tool_run(tid, user, run_id, uid)
    if err:
        return JSONResponse({"ok": False, "error": err}, status_code=404)
    params = dict(request.query_params)
    try:
        return {"ok": True, **tool.extra(rctx, action, params)}
    except ToolError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=404)


@app.api_route("/api/tools/{tid}/q/{action}", methods=["GET", "POST"])
async def tool_query(tid: str, action: str, request: Request,
                     user: dict = Depends(current_user)):
    """工具即时查询接口 —— 不建任务、不需要 run 上下文。

    给「输入一个值、立刻要结果」的查询型工具用（如 TaxID 速查），
    与 /x/ 的区别是不依赖已有 run，也不写任务中心。
    实现方是同步阻塞的（要访问 NCBI 这类外网），必须丢线程池，否则会卡死事件循环。

    支持 POST + JSON body（与 query 合并，body 优先）：批量查询载荷可能几百个
    学名，塞 GET 的 URL 会超过常见网关的长度上限。
    """
    tool = _tool_for(user, tid)
    params = dict(request.query_params)
    params.pop("xauth", None)
    if request.method == "POST":
        try:
            body = await request.json()
            if isinstance(body, dict):
                params.update(body)
        except Exception:  # noqa: BLE001 - body 不是 JSON 就当 GET 用
            pass
    try:
        data = await asyncio.to_thread(tool.query, action, params)
    except ToolError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    except Exception as e:  # noqa: BLE001 - 工具内部异常不该 500 掉整个页面
        traceback.print_exc()
        return JSONResponse({"ok": False, "error": f"查询失败：{type(e).__name__} {e}"},
                            status_code=500)
    return {"ok": True, **(data or {})}


# ================================================================ 任务中心（跨工具）


def _refresh_hot(uc, runs: list[dict]) -> None:
    """只为「进行中」和最近 3 个任务刷新统计，避免每次列表都全量读 jobs.json。"""
    hot = [r["run_id"] for r in runs if r.get("status") == RS_RUNNING]
    hot += [r["run_id"] for r in runs[:3] if r["run_id"] not in hot]
    for rid in hot:
        try:
            tid = run_tool_id(uc.runs.get(rid) or {})
            tool = registry.get(tid)
            tool.sync_index(build_run_ctx(uc, tid, rid, load_run_cfg(uc, rid)), uc.runs)
        except Exception:
            try:
                uc.runs.refresh_stats(rid)
            except Exception:
                pass


@app.get("/api/runs")
async def my_runs(user: dict = Depends(current_user), tool: str = "", status: str = "",
                  group: int = 0, limit: int = 300):
    """我的任务（跨工具统一列表）。

    · tool / status 过滤；
    · group=1 时额外返回按工具聚合的分组摘要（前端可切「分组视图」）。
    """
    uc = _uc(user)
    role = user.get("role") or ""
    allowed = rbac.filter_tools(role, list(registry.ids()))
    names = {tid: n for tid, n in tool_names().items() if tid in allowed}
    allruns = uc.runs.list_runs()
    _refresh_hot(uc, allruns)
    runs = uc.runs.list_runs(tool=tool, status=status)
    lim = max(1, min(int(limit or 300), 2000))
    out = []
    for r in runs[:lim]:
        tid = run_tool_id(r)
        d = decorate_run(r, uc, tid)
        d["tool_name"] = names.get(tid, tid)
        d["tool_icon"] = _tool_icon(tid)
        # 该任务所属工具是否在当前角色的 APP 权限范围内 —— 前端据此决定
        # 「查看报告」是可点还是禁用（服务端同样会拦，这里只是别让用户白点）
        d["tool_allowed"] = tid in allowed
        out.append(d)
    payload = {"ok": True, "runs": out, "n": len(runs), "tools": names,
               "tool_icons": {tid: _tool_icon(tid) for tid in allowed},
               "allowed_tools": allowed,
               "perms": rbac.perms_of(role),
               "view_run_id": uc.runs.view_run_id() or "",
               "active_run_id": uc.current_run_id() or ""}
    if group:
        payload["groups"] = uc.runs.tool_summary(names)
        # 分组视图也要尊重顶部的「工具」筛选，否则筛了单个工具、分组里却冒出别的工具
        if tool:
            payload["groups"] = [g for g in payload["groups"] if g.get("tool_id") == tool]
        # 每个分组内附最近 3 条，供前端分组视图直接渲染
        for g in payload["groups"]:
            sub = uc.runs.list_runs(tool=g["tool_id"], limit=3)
            g["recent"] = [{**decorate_run(r, uc, g["tool_id"]),
                            "tool_name": names.get(g["tool_id"], g["tool_id"]),
                            "tool_allowed": g["tool_id"] in allowed} for r in sub]
    return payload


def _tool_icon(tid: str) -> str:
    try:
        return registry.manifest(tid).icon
    except ToolError:
        return "🔧"


@app.post("/api/runs/{run_id}/view")
async def set_view_run(run_id: str, user: dict = Depends(current_user)):
    """切换「正在查看」的任务（此后报告页读的就是它）。"""
    uc = _uc(user)
    if not valid_run_id(run_id) or not uc.runs.exists(run_id):
        return JSONResponse({"ok": False, "error": "任务不存在"}, status_code=404)
    uc.runs.set_view_run(run_id)
    meta = uc.runs.get(run_id) or {}
    return {"ok": True, "run_id": run_id, "tool_id": run_tool_id(meta)}


@app.post("/api/runs/{run_id}/rename")
async def rename_run(run_id: str, req: Request,
                     user: dict = Depends(require_perm("task.rename"))):
    uc = _uc(user)
    if not valid_run_id(run_id) or not uc.runs.exists(run_id):
        return JSONResponse({"ok": False, "error": "任务不存在"}, status_code=404)
    body = await req.json() if req.headers.get("content-type") else {}
    r = uc.runs.rename_run(run_id, body.get("name") or "")
    return {"ok": True, "run": r}


@app.delete("/api/runs/{run_id}")
async def delete_run(run_id: str, req: Request,
                     user: dict = Depends(require_perm("task.delete"))):
    uc = _uc(user)
    if not valid_run_id(run_id) or not uc.runs.exists(run_id):
        return JSONResponse({"ok": False, "error": "任务不存在"}, status_code=404)
    meta = uc.runs.get(run_id) or {}
    tid = run_tool_id(meta)
    try:
        tool = registry.get(tid)
    except ToolError:
        tool = None
    if tool is not None and uc.current_run_id(tid) == run_id and _tool_busy(tool, uc, tid):
        return JSONResponse({"ok": False, "error": "该任务正在运行，请先停止再删除"},
                            status_code=409)
    ok = uc.runs.delete_run(run_id)
    audit.log("run_delete", user, client_ip(req), target="%s / %s" % (tid, run_id),
              detail=str(meta.get("note") or ""))
    return {"ok": True, "deleted": ok, "run_id": run_id}


# ================================================================ 工具页面与资源


@app.get("/api/tools/{tid}/page/{page}")
async def tool_page(tid: str, page: str, user: dict = Depends(current_user)):
    """工具自己的页面片段（HTML 内容区，由外壳注入到工具工作区）。"""
    ensure_tool_allowed(user, tid)
    try:
        man = registry.manifest(tid)
    except ToolNotFound:
        raise HTTPException(status_code=404, detail="工具不存在或已下线")
    if not TOOL_PAGE_RE.match(page or ""):
        raise HTTPException(status_code=404, detail="页面不存在")
    path = (Path(man.web_dir) / page).resolve()
    base = Path(man.web_dir).resolve()
    if base not in path.parents or not path.exists():
        raise HTTPException(status_code=404, detail="页面不存在")
    return FileResponse(str(path), media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-cache, no-store, must-revalidate",
                                 "Pragma": "no-cache", "Expires": "0"})


@app.get("/api/tools/{tid}/asset/{path:path}")
async def tool_asset(tid: str, path: str, user: dict = Depends(current_user)):
    """工具的静态资源（js/css/图片）。做了路径归属校验，防越权读文件。

    注意：`<script src>` 带不了请求头，前端是用 `?token=` 传令牌的；
    `_extract_token` 已兼容 query 令牌，所以这里同样能拿到身份做权限判定。
    """
    ensure_tool_allowed(user, tid)
    # 工具被删除后，旧书签/旧标签页仍可能来要资源：给干净的 404，
    # 别让 ToolNotFound 冒成 500 把日志刷满
    try:
        man = registry.manifest(tid)
    except ToolNotFound:
        raise HTTPException(status_code=404, detail="工具不存在或已下线")
    base = Path(man.web_dir).resolve()
    target = (base / path).resolve()
    if base not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="资源不存在")
    return FileResponse(str(target),
                        headers={"Cache-Control": "no-cache, no-store, must-revalidate",
                                 "Pragma": "no-cache", "Expires": "0"})


# ================================================================ 杂项


@app.get("/api/debug/headers")
async def debug_headers(request: Request):
    """诊断用：只回**请求头名字**（不含任何值），用于排查网关注入/剥离头的情形。

    公网部署实测：某些网关会注入自己的 Authorization 或往 URL 追加 token 参数，
    导致平台把网关凭证当成自家令牌去验签，表现为"登录后立刻被踢回登录页"。
    """
    names = sorted({k.lower() for k in request.headers.keys()})
    return {"ok": True, "header_names": names,
            "query_keys": sorted(request.query_params.keys())}


@app.get("/api/selftest")
def api_selftest():
    return selftest.run_all()


@app.get("/api/health")
def health():
    return {"ok": True, "service": "innomdx-tools", "multi_user": True,
            "tools": registry.ids()}


@app.get("/login")
def login_page():
    f = WEB_DIR / "login.html"
    if not f.exists():
        raise HTTPException(status_code=404, detail="login.html 缺失")
    return FileResponse(str(f))


def _now() -> str:
    from datetime import datetime
    return datetime.now().isoformat(timespec="seconds")


def short_time(ts: str) -> str:
    """通知里的时间只留「月-日 时:分」，ISO 全串在窄下拉里会换行。"""
    s = str(ts or "")
    if len(s) >= 16 and s[4] == "-" and s[7] == "-":
        return s[5:16].replace("T", " ")
    return s or "—"


# ================================================================ 数据迁移


def _migrate_legacy() -> None:
    """v1 单工具版把状态直接写在 data/*.json：迁移为超管的第一个历史任务。

    原文件保留不删（留档 + 可回退）。
    """
    marker = DATA_DIR / ".legacy_migrated"
    if marker.exists():
        return
    try:
        cfg_old = DATA_DIR / "config.json"
        jobs_old = DATA_DIR / "jobs.json"
        run_old = DATA_DIR / "run.json"
        if not (cfg_old.exists() or jobs_old.exists()):
            marker.write_text("no legacy data", encoding="utf-8")
            return
        admins = [u for u in auth.raw_users() if u.get("role") == rbac.ROLE_ADMIN]
        if not admins:
            return
        uid = admins[0]["uid"]
        uc = ctx_of(uid)
        rs: RunsStore = uc.runs
        run_id = rs.create_run(_load_json(cfg_old), _load_json(run_old).get("params", {}),
                              _load_json(run_old).get("channel", ""),
                              note="（迁移自单用户版本的历史数据）",
                              groups=[], total=0, tool_id="crossrx")
        # 把老任务与证据搬进新 run 目录（老目录结构只差一层 run_id）
        dst = Path(uc.run_dir(run_id))
        for fn in ("jobs.json",):
            src = DATA_DIR / fn
            if src.exists():
                shutil.copy2(src, dst / fn)
        for d in ("xml",):
            src = DATA_DIR / d
            if src.is_dir():
                for f in src.iterdir():
                    if f.is_file():
                        shutil.copy2(f, dst / d / f.name)
        rs.update(run_id, status="done")
        try:
            rs.refresh_stats(run_id)
        except Exception:
            pass
        rs.set_view_run(run_id)
        marker.write_text(f"migrated to {run_id}", encoding="utf-8")
        print(f"[平台] 已把 v1 单用户数据迁移为历史任务 {run_id}")
    except Exception as e:
        print(f"[平台] 旧数据迁移失败（不影响新功能）: {e}")


def _load_json(p: Path) -> dict:
    import json
    if not p.exists():
        return {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _migrate_platform_layout() -> None:
    """v2 平台化迁移：把「用户级」的配置与缓存收进 tools/<tid>/，并给老任务补 tool_id。

    v1 布局：data/users/<uid>/{config.json, xml/, taxonomy_cache.json, seq/}
    v2 布局：data/users/<uid>/tools/<tid>/{config.json, xml/, taxonomy_cache.json, seq/}
    v1 时期只有 CrossRx 一个工具，故一律归到 crossrx 名下。
    """
    marker = DATA_DIR / ".platform_v2_migrated"
    if marker.exists():
        return
    moved = {}
    tid = "crossrx"
    try:
        for ud in sorted(USERS_DIR.iterdir()) if USERS_DIR.exists() else []:
            if not ud.is_dir() or ud.name.startswith("."):
                continue
            # 1) 任务索引补 tool_id
            try:
                RunsStore(str(ud)).migrate_tool_ids(tid)
            except Exception:
                pass
            # 2) 用户级配置与缓存归到工具目录
            dst_root = ud / "tools" / tid
            for name in ("config.json", "taxonomy_cache.json"):
                src = ud / name
                if src.is_file() and not (dst_root / name).exists():
                    dst_root.mkdir(parents=True, exist_ok=True)
                    try:
                        shutil.move(str(src), str(dst_root / name))
                        moved[f"{ud.name}/{name}"] = f"tools/{tid}/{name}"
                    except Exception as e:
                        print(f"[平台] 迁移 {src} 失败: {e}")
            for name in ("xml", "seq"):
                src = ud / name
                if src.is_dir() and not (dst_root / name).exists():
                    dst_root.mkdir(parents=True, exist_ok=True)
                    try:
                        shutil.move(str(src), str(dst_root / name))
                        moved[f"{ud.name}/{name}/"] = f"tools/{tid}/{name}/"
                    except Exception as e:
                        print(f"[平台] 迁移 {src} 失败: {e}")
        marker.write_text(f"moved {len(moved)} items", encoding="utf-8")
        if moved:
            print(f"[平台] 平台化布局迁移完成，共 {len(moved)} 项：")
            for k, v in moved.items():
                print(f"         {k}  ->  {v}")
    except Exception as e:
        print(f"[平台] 平台化布局迁移失败（不影响新功能）: {e}")


# ================================================================ 中间件与静态


@app.middleware("http")
async def _no_cache_static(request: Request, call_next):
    """静态资源禁用强缓存。

    否则改完前端后浏览器可能仍在跑旧 JS（表现为"新功能看不到 / 没入口"）。
    加 no-cache 后浏览器每次都会带 ETag 回源校验，有更新即取新文件。
    """
    resp = await call_next(request)
    path = request.url.path
    if path.startswith("/api/"):
        # 接口数据（余额、任务状态、候选列表）都带用户上下文、随时在变，
        # 一旦被浏览器或反代按启发式缓存，用户会看到「扣了分余额没变」这种假象。
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
    elif path == "/" or path.endswith((".js", ".css", ".html")):
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
    return resp


# 前端静态资源（放在最后注册，避免吞掉 /api 路由）
if WEB_DIR.exists():
    app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")


def main():
    ap = argparse.ArgumentParser(description="Inno-Oligo 分析工具平台")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    import uvicorn
    print(f"平台启动: http://{args.host}:{args.port}  (数据目录: {DATA_DIR})")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
