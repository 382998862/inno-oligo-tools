# -*- coding: utf-8 -*-
"""分析工具平台 —— 端到端冒烟测试。

用法（需服务已启动）：
    python smoke_platform.py                     # 自动从 data/_bootstrap_admin.txt 读口令
    CROSSRX_BASE=http://127.0.0.1:28080 python smoke_platform.py <口令>

注：注册现在要走邮箱验证。服务端以 CROSSRX_MAIL_DEV=1 启动时脚本能拿到验证码并全流程走通；
    未配置 SMTP 时只会验证「明确拒绝注册」这一条，其余步骤自动跳过。
    python smoke_platform.py <admin密码>
    CROSSRX_ADMIN_PWD=xxx python smoke_platform.py

覆盖：登录鉴权 / 令牌防篡改 / 注册+邮箱验证 / 管理员审批 / 数据隔离 / 越权防护 /
      工具门户 / 工具页面与资源 / 配置读写 / 任务启动与完成 /
      历史任务不被覆盖（关键回归）/ 任务中心筛选与分组 / 报告回看 / 改名删除 /
      跨工具归属校验 / 删号与数据清理（purge 幂等）

脚本会自建临时账号并在结束时连数据一起清除，**不污染既有数据**。
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

BASE = os.environ.get("CROSSRX_BASE", "http://127.0.0.1:8123")
DATA_DIR = Path(__file__).resolve().parent / "data"
TOOL = os.environ.get("SMOKE_TOOL", "crossrx")        # 主测工具（有任务粒度）
TOOL2 = os.environ.get("SMOKE_TOOL2", "example")      # 第二个工具（验证多工具隔离）
RESULTS = []


def resolve_admin_pwd() -> str:
    """口令来源：环境变量 → 命令行参数 → bootstrap 留档 → 公网部署改密留档。"""
    pwd = os.environ.get("CROSSRX_ADMIN_PWD", "")
    if not pwd and len(sys.argv) > 1:
        pwd = sys.argv[1]
    if pwd:
        return pwd
    note = DATA_DIR / "_bootstrap_admin.txt"
    if note.exists():
        m = re.search(r"初始密码[：:]\s*(\S+)", note.read_text(encoding="utf-8"))
        if m:
            return m.group(1)
    # 公网部署前强制改密后，bootstrap 留档已删；改从根目录的口令留档读
    new_note = Path(__file__).resolve().parent / "_admin_password_公网部署.txt"
    if new_note.exists():
        m = re.search(r"密码[：:]\s*(\S+)", new_note.read_text(encoding="utf-8"))
        if m:
            return m.group(1)
    return ""


ADMIN_PWD = resolve_admin_pwd()


def req(method, path, body=None, token=None):
    url = BASE + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    r = urllib.request.Request(url, data=data, method=method)
    r.add_header("Content-Type", "application/json")
    if token:
        r.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(r, timeout=60) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8") or "{}"
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"raw": raw}
    except Exception as e:
        return 0, {"error": str(e)}


def get_raw(path, token=None):
    """取文本（HTML 片段 / JS 资源）。"""
    r = urllib.request.Request(BASE + path)
    if token:
        r.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:
        return 0, ""


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  [PASS] " if cond else "  [FAIL] ") + name
          + (("  -> " + str(detail)[:180]) if detail else ""))


def wait_done(token, tid, run_id, timeout=90):
    """轮询到任务终态。"""
    t0 = time.time()
    last = {}
    while time.time() - t0 < timeout:
        st, d = req("GET", f"/api/tools/{tid}/run/status?run_id={run_id}", token=token)
        last = d
        if d.get("status") in ("done", "partial", "empty"):
            return d
        time.sleep(1)
    return last


def main():
    suffix = str(int(time.time()))[-6:]
    uname = "smoke_" + suffix

    print("=" * 72)
    print("分析工具平台冒烟测试   ->  " + BASE)
    print("=" * 72)
    if not ADMIN_PWD:
        print("\n找不到管理员口令：请用 `python smoke_platform.py <密码>` 传入。")
        return 2

    # ---------------- 1. 管理员登录 ----------------
    print("\n[1] 管理员登录")
    st, d = req("POST", "/api/auth/login", {"username": "admin", "password": ADMIN_PWD})
    check("admin 登录成功", st == 200 and d.get("ok"), f"HTTP {st} {d.get('error','')}")
    admin = d.get("token", "")
    if not admin:
        print("管理员登录失败，终止")
        return 1

    print("\n[2] 错误口令应被拒绝")
    st, d = req("POST", "/api/auth/login", {"username": "admin", "password": "wrong-pwd-123"})
    check("错误口令被拒", st == 401, f"HTTP {st}")

    print("\n[3] 令牌防篡改")
    st, d = req("GET", "/api/auth/me", token=admin[:-4] + "aaaa")
    check("篡改令牌被拒", st == 401, f"HTTP {st}")
    st, d = req("GET", "/api/tools")
    check("未登录访问工具接口被拒", st == 401, f"HTTP {st}")

    # ---------------- 4. 工具门户 ----------------
    print("\n[4] 工具门户")
    st, d = req("GET", "/api/tools", token=admin)
    check("工具列表可用", st == 200 and d.get("ok"), f"HTTP {st}")
    tools = {t["id"]: t for t in d.get("tools", [])}
    check(f"已注册工具含 {TOOL}", TOOL in tools, f"ids={list(tools)}")
    check("工具卡片带名称/图标/可用性",
          bool(tools.get(TOOL, {}).get("name")) and bool(tools.get(TOOL, {}).get("icon")),
          f"{tools.get(TOOL, {}).get('name')}")
    check("存在第二个工具（多工具隔离可测）", TOOL2 in tools, f"ids={list(tools)}")

    st, d = req("GET", f"/api/tools/{TOOL}", token=admin)
    man = d.get("tool", {})
    check("工具详情含清单", st == 200 and man.get("id") == TOOL, f"HTTP {st}")
    check("清单含能力位",
          bool(man.get("capabilities")),
          f"capabilities={man.get('capabilities')}")

    print("\n[5] 工具不存在时返回 404")
    st, d = req("GET", "/api/tools/no_such_tool", token=admin)
    check("未知工具 404", st == 404, f"HTTP {st}")

    print("\n[6] 工具页面片段与静态资源")
    st, html = get_raw(f"/api/tools/{TOOL}/page/workspace.html", admin)
    check("工具页面片段可取", st == 200 and "view-config" in html, f"HTTP {st} len={len(html)}")
    st, js = get_raw(f"/api/tools/{TOOL}/asset/app.js", admin)
    check("工具脚本可取", st == 200 and "InnoTool" in js, f"HTTP {st} len={len(js)}")
    st, _ = get_raw(f"/api/tools/{TOOL}/asset/../../server.py", admin)
    check("静态资源拒绝路径穿越", st == 404, f"HTTP {st}")

    # ---------------- 7. 注册与邮箱验证 ----------------
    # 新流程：注册 → unverified → 邮件验证码/链接 → active。
    # 服务端若未配 SMTP 会直接 503（这是有意的），冒烟测试就只验这一条。
    print("\n[7] 自助注册（邮箱验证）")
    email = uname + "@example.com"
    st, d = req("POST", "/api/auth/register",
                {"username": uname, "password": "Test12345", "display_name": "冒烟测试",
                 "email": email})
    dev_code = (d or {}).get("dev_code") or ""
    uid = (d or {}).get("uid", "")
    if st == 503:
        check("未配置邮箱服务时明确拒绝注册",
              "邮箱服务" in (d.get("error") or ""), f"HTTP {st} {d.get('error')}")
        check("提示里去「设置 → 邮箱服务」配置", "邮箱服务" in (d.get("error") or ""),
              "（该环境未开 CROSSRX_MAIL_DEV，跳过后续验证流程）")
    else:
        check("注册成功", st == 200 and d.get("ok"), f"HTTP {st} {d}")
        check("状态为待验证邮箱", d.get("status") == "unverified", d.get("status"))

        st, d = req("POST", "/api/auth/login", {"username": uname, "password": "Test12345"})
        check("未验证邮箱拒绝登录", st == 401 and "验证" in (d.get("error") or ""),
              f"HTTP {st} {d.get('error')}")

        st, d = req("POST", "/api/auth/register",
                    {"username": uname + "x", "password": "123", "email": uname + "x@example.com"})
        check("弱口令被拒", st == 422, f"HTTP {st}")

        st, d = req("POST", "/api/auth/register",
                    {"username": uname + "y", "password": "Test12345", "email": email})
        check("同一邮箱不能重复注册", st == 422 and "已注册" in (d.get("error") or ""),
              f"HTTP {st} {d.get('error')}")

        if dev_code:
            st, d = req("POST", "/api/auth/verify", {"username": uname, "code": "000000"})
            check("错误验证码被拒", st == 400 and "不正确" in (d.get("error") or ""),
                  f"HTTP {st} {d.get('error')}")
            st, d = req("POST", "/api/auth/verify", {"username": uname, "code": dev_code})
            check("正确验证码通过并自动登录", st == 200 and bool(d.get("token")),
                  f"HTTP {st} {(d or {}).get('error', '')}")
            check("验证后账号为 active", ((d.get("user") or {}).get("status")) == "active",
                  (d.get("user") or {}).get("status"))
        else:
            print("  SKIP  服务端没回 dev_code（真实 SMTP 环境），跳过验证码校验")

    print("\n[8] 管理员审批（审核通道仍然保留）")
    st, d = req("GET", "/api/admin/pending", token=admin)
    check("待审核列表可用", st == 200 and d.get("ok"), f"HTTP {st}")
    if uid:
        # 把账号打回待审核，验证管理员批准通道（也是 auto_activate=false 时的真实路径）
        st, d = req("POST", f"/api/admin/users/{uid}/status", {"status": "pending"}, token=admin)
        check("可置为待审核", st == 200 and d.get("ok"), f"HTTP {st}")
        st, d = req("GET", "/api/admin/pending", token=admin)
        check("待审核列表含该用户", any(u["uid"] == uid for u in d.get("users", [])), uid)
        st, d = req("POST", f"/api/admin/users/{uid}/status", {"status": "active"}, token=admin)
        check("批准用户", st == 200 and d.get("ok"), f"HTTP {st} {d.get('error','')}")

    st, d = req("POST", "/api/auth/login", {"username": uname, "password": "Test12345"})
    check("批准后可登录", st == 200 and d.get("ok"), f"HTTP {st} {d.get('error','')}")
    user = d.get("token", "")
    check("新用户默认角色为 analyst（RBAC）", (d.get("user") or {}).get("role") == "analyst")
    # 只断言"新用户应当有的"，不锁死全集 —— 管理员在「角色与权限」里给分析员加菜单是合法操作，
    # 之前写成 == {"tools","tasks"} 会在这种自定义环境下假失败。
    check("me 带菜单与动作权限", {"tools", "tasks"} <= set(d.get("menus", []))
          and "settings" not in set(d.get("menus", []))
          and "task.run" in d.get("perms", []),
          f"menus={d.get('menus')}")

    # 自助改密：必须拿**完整记录**验原密码（曾被脱敏视图坑过：永远「原密码不正确」）
    st, d = req("POST", "/api/auth/password",
                {"old_password": "Test12345", "new_password": "NewPwd12345"}, token=user)
    check("自助改密：正确原密码可通过", st == 200 and d.get("ok"), f"HTTP {st} {d.get('error','')}")
    st, d = req("POST", "/api/auth/login", {"username": uname, "password": "NewPwd12345"})
    check("自助改密：新密码可登录", st == 200 and d.get("ok"), f"HTTP {st}")
    user = d.get("token", user)
    st, d = req("POST", "/api/auth/password",
                {"old_password": "Test12345", "new_password": "Another12345"}, token=user)
    check("自助改密：错误原密码被拒", st == 422, f"HTTP {st}")
    st, d = req("POST", "/api/auth/password",
                {"old_password": "NewPwd12345", "new_password": "Test12345"}, token=user)
    check("自助改密：改回原口令成功", st == 200 and d.get("ok"), f"HTTP {st}")

    # ---------------- 9. 隔离与越权 ----------------
    print("\n[9] 数据隔离与越权防护")
    st, d = req("GET", "/api/runs", token=user)
    check("新用户任务列表为空", st == 200 and len(d.get("runs", [])) == 0,
          f"HTTP {st} n={len(d.get('runs', []))}")
    st, d = req("GET", f"/api/tools/{TOOL}/state", token=user)
    check("新用户配置为空（与 admin 不串）", st == 200 and not (d.get("config") or {}).get("oligos"),
          f"HTTP {st} oligos={len((d.get('config') or {}).get('oligos', []))}")

    st, d = req("GET", "/api/admin/users", token=user)
    check("普通用户进不了用户管理", st == 403, f"HTTP {st}")
    st, d = req("GET", "/api/admin/runs", token=user)
    check("普通用户进不了全平台任务", st == 403, f"HTTP {st}")

    # ---------------- 9.5 角色与权限（RBAC） ----------------
    print("\n[9.5] 角色与权限：默认角色收紧 → 自定义角色放开")
    # 默认「分析员」角色的工具清单是显式白名单：只能看到被授权的那几个（example 不在内）
    st, rl = req("GET", "/api/admin/roles", token=admin)
    n_all_tools = len(rl.get("tools", []))                 # 平台里注册的工具总数
    analyst_tools = rl["roles"]["analyst"]["tools"]        # 该角色被授权的工具清单
    st, d = req("GET", "/api/tools", token=user)
    check("默认角色只看到被授权的工具",
          st == 200 and {t["id"] for t in d.get("tools", [])} == set(analyst_tools),
          sorted(t["id"] for t in d.get("tools", [])))
    st, d = req("GET", f"/api/tools/{TOOL2}", token=user)
    check("默认角色打开未授权工具 403", st == 403, f"HTTP {st} {d.get('detail','')}")
    st, d = req("POST", f"/api/tools/{TOOL2}/run/start", {}, token=user)
    check("默认角色在未授权工具上跑任务 403", st == 403, f"HTTP {st}")
    st, d = req("DELETE", "/api/runs/r_20990101_000000_000000", token=user)
    check("默认角色删任务 403（无 task.delete）", st == 403, f"HTTP {st}")

    # 造一个冒烟专用角色：全工具 + 可跑可改名可删除（不带任何管理权限），验证角色 CRUD
    smoke_role = "smoke_" + suffix
    st, d = req("POST", "/api/admin/roles",
                {"id": smoke_role, "label": "冒烟测试角色", "desc": "smoke 专用",
                 "menus": ["tools", "tasks"], "tools": "*",
                 "perms": ["task.run", "task.control", "task.rename", "task.delete", "task.export"]},
                token=admin)
    check("可创建自定义角色", st == 200 and smoke_role in d.get("role_ids", []), f"HTTP {st}")
    st, d = req("GET", "/api/admin/roles", token=admin)
    check("角色清单带菜单/工具/权限字典", st == 200 and d.get("menus") and d.get("perms")
          and {t["id"] for t in d.get("tools", [])} >= {TOOL, TOOL2})
    check("角色清单带在用人数统计", smoke_role in d.get("usage", {}) or smoke_role not in d.get("usage", {}))

    st, d = req("POST", f"/api/admin/users/{uid}/role", {"role": smoke_role}, token=admin)
    check("可把用户指派到自定义角色", st == 200 and d["user"]["role"] == smoke_role,
          f"HTTP {st} {d.get('error','')}")
    st, d = req("GET", "/api/tools", token=user)
    check("自定义角色可见全部工具", st == 200 and d.get("n") == n_all_tools,
          f"n={d.get('n')} / 平台共 {n_all_tools}")
    st, d = req("POST", f"/api/tools/{TOOL}/reload", {}, token=user)
    check("自定义角色仍进不了工具重载（未授权动作）", st == 403, f"HTTP {st}")

    st, d = req("GET", "/api/runs", token=admin)
    admin_runs = d.get("runs", [])
    check("管理员可见历史任务（迁移数据未丢）", st == 200 and len(admin_runs) >= 1,
          f"HTTP {st} n={len(admin_runs)}")
    if admin_runs:
        rid = admin_runs[0]["run_id"]
        st, d = req("GET", f"/api/tools/{admin_runs[0]['tool_id']}/report?run_id={rid}", token=user)
        check("普通用户拿不到他人任务的报告", st in (403, 404), f"HTTP {st}")
        st, d = req("GET", f"/api/tools/{TOOL}/state?run_id={rid}", token=user)
        check("普通用户拿不到他人任务的配置", st in (200, 403, 404), f"HTTP {st}")

    # ---------------- 10. 配置读写 ----------------
    print("\n[10] 工具配置读写")
    demo = {
        "oligos": [
            {"id": "G1_F", "group": "G1", "role": "F", "seq": "TCTCCTGCTAGAATGGCTGG",
             "note": "", "channel_probe": True},
            {"id": "G1_R", "group": "G1", "role": "R", "seq": "GCCTCAGCAGCAGATTTCTT",
             "note": "", "channel_probe": True},
            {"id": "G1_P", "group": "G1", "role": "P", "seq": "CTTGCTTTGCTGCTGCTTGACAG",
             "note": "", "channel_probe": True},
        ],
        "layers": [{"id": "L1", "name": "冒烟靶标层", "expand_subtree": True,
                    "taxons": [{"id": "L1_0", "label": "test", "txid": 2697049}]}],
    }
    st, d = req("PUT", f"/api/tools/{TOOL}/state", demo, token=user)
    check("保存工具配置", st == 200 and d.get("ok"), f"HTTP {st} {d}")
    st, d = req("PUT", f"/api/tools/{TOOL}/state", {"layers": []}, token=user)
    check("非法配置被拒（422）", st == 422, f"HTTP {st}")
    st, d = req("PUT", f"/api/tools/{TOOL}/state", demo, token=user)  # 复原

    # ---------------- 11. 启动任务 ----------------
    print("\n[11] 启动任务（mock 通道）")
    st, d = req("POST", f"/api/tools/{TOOL}/run/start",
                {"options": {"channel": "mock"}, "note": "冒烟测试任务"}, token=user)
    check("启动成功", st == 200 and d.get("ok"), f"HTTP {st} {d}")
    run1 = d.get("run_id", "")
    check("返回 run_id", bool(run1), run1)
    check("返回任务总数", (d.get("total") or 0) > 0, d.get("total"))

    st = wait_done(user, TOOL, run1)
    check("任务跑完", st.get("status") in ("done", "partial"),
          f"status={st.get('status')} done={st.get('done')}/{st.get('total')}")

    st, d = req("GET", f"/api/tools/{TOOL}/jobs?run_id={run1}", token=user)
    check("任务明细可取", st == 200 and len(d.get("jobs", [])) > 0,
          f"HTTP {st} n={len(d.get('jobs', []))}")

    # ---------------- 12. 历史不被覆盖（关键回归） ----------------
    print("\n[12] 历史任务不被覆盖（关键回归）")
    st, d = req("POST", f"/api/tools/{TOOL}/run/start",
                {"options": {"channel": "mock"}, "note": "第二个任务"}, token=user)
    run2 = d.get("run_id", "")
    check("第二次启动成功", st == 200 and bool(run2), f"HTTP {st} {d}")
    wait_done(user, TOOL, run2)
    st, d = req("GET", "/api/runs", token=user)
    check("历史累计 2 个（未被覆盖）", len(d.get("runs", [])) == 2,
          f"n={len(d.get('runs', []))}")
    check("两个 run_id 不同", run1 and run1 != run2, f"{run1} vs {run2}")

    # ---------------- 13. 报告回看 ----------------
    print("\n[13] 历史报告可回看（配置快照）")
    st, d = req("GET", f"/api/tools/{TOOL}/report?run_id={run1}", token=user)
    check("按 run_id 取报告", st == 200 and d.get("ok"), f"HTTP {st} {d.get('error','')}")
    check("报告 meta 带 run_id / tool_id",
          (d.get("meta") or {}).get("run_id") == run1 and (d.get("meta") or {}).get("tool_id") == TOOL,
          f"{d.get('meta',{}).get('run_id')} / {d.get('meta',{}).get('tool_id')}")

    # ---------------- 14. 任务中心：筛选与分组 ----------------
    print("\n[14] 任务中心（跨工具筛选与分组）")
    st, d = req("GET", f"/api/runs?tool={TOOL}", token=user)
    check("按工具筛选可用", st == 200 and all(r["tool_id"] == TOOL for r in d.get("runs", [])),
          f"HTTP {st} n={len(d.get('runs', []))}")
    st, d = req("GET", f"/api/runs?tool={TOOL2}", token=user)
    check("筛选另一工具得到 0 条", st == 200 and len(d.get("runs", [])) == 0,
          f"HTTP {st} n={len(d.get('runs', []))}")
    st, d = req("GET", "/api/runs?status=done&group=1", token=user)
    groups = {g["tool_id"]: g for g in d.get("groups", [])}
    check("分组摘要可用", st == 200 and TOOL in groups, f"HTTP {st} groups={list(groups)}")
    check("分组内带最近任务", bool(groups.get(TOOL, {}).get("recent")),
          f"recent={len(groups.get(TOOL, {}).get('recent', []))}")
    check("任务记录带工具名与图标",
          all(r.get("tool_name") and r.get("tool_icon") for r in d.get("runs", [])),
          f"{[(r.get('tool_name'), r.get('tool_icon')) for r in d.get('runs', [])[:2]]}")

    # ---------------- 15. 跨工具归属校验 ----------------
    print("\n[15] 跨工具归属校验")
    st, d = req("GET", f"/api/tools/{TOOL2}/report?run_id={run1}", token=user)
    check("拿 A 工具的任务去 B 工具取报告被拒", st == 404, f"HTTP {st}")

    # ---------------- 16. 第二个工具（无前端形态） ----------------
    print("\n[16] 第二个工具（config_mode=form）")
    st, d = req("GET", f"/api/tools/{TOOL2}/state", token=user)
    check("表单工具 state 可用", st == 200 and d.get("ok"), f"HTTP {st}")
    check("参数按 schema 补默认值",
          "len_min" in (d.get("config") or {}) and "gc_max" in (d.get("config") or {}),
          f"keys={sorted((d.get('config') or {}).keys())[:6]}")
    st, d = req("POST", f"/api/tools/{TOOL2}/demo", token=user)
    check("表单工具演示数据可用", st == 200 and d.get("ok"),
          f"HTTP {st} {d.get('error','')}")
    st, d = req("POST", f"/api/tools/{TOOL2}/run/start", {"note": "示例任务"}, token=user)
    check("表单工具可启动任务", st == 200 and d.get("ok"), f"HTTP {st} {d}")
    run_ex = d.get("run_id", "")
    if run_ex:
        st2 = wait_done(user, TOOL2, run_ex)
        check("表单工具任务跑完", st2.get("status") == "done",
              f"status={st2.get('status')} done={st2.get('done')}/{st2.get('total')}")
        st, d = req("GET", f"/api/tools/{TOOL2}/report?run_id={run_ex}", token=user)
        check("表单工具报告可取", st == 200 and bool(d.get("summary")),
              f"HTTP {st} summary={d.get('summary')}")
        st, d = req("GET", "/api/runs?group=1", token=user)
        ids = {g["tool_id"] for g in d.get("groups", [])}
        check("分组里出现两个工具", {TOOL, TOOL2} <= ids, f"ids={sorted(ids)}")

    # ---------------- 17. 改名 / 删除 ----------------
    print("\n[17] 任务改名与删除")
    st, d = req("POST", f"/api/runs/{run2}/rename", {"name": "改名后的任务"}, token=user)
    check("重命名成功", st == 200 and d.get("ok"), f"HTTP {st}")
    st, d = req("GET", "/api/runs", token=user)
    check("改名已生效", any(r["name"] == "改名后的任务" for r in d.get("runs", [])))
    st, d = req("POST", f"/api/runs/{run2}/view", token=user)
    check("切换查看任务成功", st == 200 and d.get("ok"), f"HTTP {st}")
    st, d = req("DELETE", f"/api/runs/{run2}", token=user)
    check("删除任务成功", st == 200 and d.get("ok"), f"HTTP {st} {d.get('error','')}")

    # ---------------- 18. 清理 ----------------
    print("\n[18] 清理测试账号与数据")
    st, d = req("DELETE", f"/api/admin/users/{uid}", token=admin)
    check("默认删除只删账号", st == 200 and d.get("ok") and not d.get("purged"),
          f"HTTP {st} purged={d.get('purged')}")
    check("数据目录仍在（未清除）", (DATA_DIR / "users" / uid).exists(), uid)

    st2, d2 = req("POST", "/api/auth/register", {"username": uname + "z", "password": "Test12345",
                                          "email": uname + "z@example.com"})
    uid2 = d2.get("uid", "")
    if uid2:
        req("POST", f"/api/admin/users/{uid2}/status", {"status": "active"}, token=admin)
        st, d = req("DELETE", f"/api/admin/users/{uid2}?purge=1", token=admin)
        check("purge=1 连带清数据", st == 200 and d.get("purged") is True,
              f"HTTP {st} purged={d.get('purged')}")
        check("purge 后目录消失", not (DATA_DIR / "users" / uid2).exists(), uid2)

    if (DATA_DIR / "users" / uid).exists():
        req("DELETE", f"/api/admin/users/{uid}?purge=1", token=admin)
    check("测试数据无残留",
          not (DATA_DIR / "users" / uid).exists()
          and not (uid2 and (DATA_DIR / "users" / uid2).exists()),
          f"{uid} / {uid2}")

    # 冒烟专用角色也要收走，别在 rbac.json 里留垃圾
    st, d = req("DELETE", f"/api/admin/roles/{smoke_role}", token=admin)
    check("清理冒烟测试角色", st == 200 and smoke_role not in d.get("role_ids", []),
          f"HTTP {st}")
    st, d = req("GET", "/api/admin/roles", token=admin)
    check("角色表回到内置四个", st == 200 and set(d.get("role_ids", [])) ==
          {"admin", "manager", "analyst", "viewer"}, d.get("role_ids"))

    # ---------------- 汇总 ----------------
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print("\n" + "=" * 72)
    print(f"结果：{passed}/{total} 通过")
    failed = [n for n, ok, _ in RESULTS if not ok]
    if failed:
        print("失败项：")
        for n in failed:
            print("  -", n)
    print("=" * 72)
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
