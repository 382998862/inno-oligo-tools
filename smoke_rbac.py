# -*- coding: utf-8 -*-
"""RBAC 快速自检：角色 → 菜单/工具/动作 三层是否真的生效（含越权 403）。"""
import json
import os
import sys
import urllib.request
import urllib.error

BASE = "http://127.0.0.1:8123"
OK, BAD = [], []


def req(m, p, b=None, tok=None):
    r = urllib.request.Request(BASE + p, data=json.dumps(b).encode() if b else None, method=m)
    r.add_header("Content-Type", "application/json")
    if tok:
        r.add_header("Authorization", "Bearer " + tok)
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {}
    except Exception as e:
        return 0, {"error": str(e)}


def check(name, cond, detail=""):
    (OK if cond else BAD).append(name)
    print(("  [PASS] " if cond else "  [FAIL] ") + name + (f"  -> {detail}" if detail else ""))


def login(u, p):
    st, d = req("POST", "/api/auth/login", {"username": u, "password": p})
    return d.get("token", ""), d


# 口令来源（按优先级）：命令行参数 → 环境变量 → 项目根的口令留档文件。
# 部署前强制改密后，bootstrap 留档已删，默认口令不复存在，因此不能写死。
ADMIN_PWD = (sys.argv[1] if len(sys.argv) > 1 else "") or os.environ.get("SMOKE_ADMIN_PWD", "")
if not ADMIN_PWD:
    _note = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_admin_password_公网部署.txt")
    if os.path.exists(_note):
        for _line in open(_note, encoding="utf-8"):
            if _line.startswith("密码："):
                ADMIN_PWD = _line.split("：", 1)[1].strip()
                break
if not ADMIN_PWD:
    raise SystemExit("找不到管理员口令：请用 `python smoke_rbac.py <密码>` 传入。")
st, d = req("POST", "/api/auth/login", {"username": "admin", "password": ADMIN_PWD})
admin = d["token"]
_, _roles0 = req("GET", "/api/admin/roles", tok=admin)
N_ALL_TOOLS = len(_roles0.get("tools", []))   # 平台注册的工具总数（随接入数量变化）

print("== 1. 管理员视角 ==")
st, me = req("GET", "/api/auth/me", tok=admin)
check("me 返回角色与三类权限", st == 200 and me.get("role") == "admin"
      and set(me.get("menus", [])) == {"tools", "tasks", "settings"}
      and len(me.get("perms", [])) == 10, f"menus={me.get('menus')}")
st, tools = req("GET", "/api/tools", tok=admin)
check("管理员看到全部工具", st == 200 and tools.get("n") == N_ALL_TOOLS, f"n={tools.get('n')}")

print("\n== 2. 角色清单 ==")
st, roles = req("GET", "/api/admin/roles", tok=admin)
rids = roles.get("role_ids", [])
check("内置 4 角色就位", st == 200 and set(rids) >= {"admin", "manager", "analyst", "viewer"}, rids)
check("返回菜单/工具/权限字典", bool(roles.get("menus")) and bool(roles.get("perms"))
      and len(roles.get("tools", [])) == N_ALL_TOOLS, f"tools={[t['id'] for t in roles.get('tools', [])]}")
check("管理员角色被强制为全权限",
      roles["roles"]["admin"]["tools"] == "*" and len(roles["roles"]["admin"]["perms"]) == 10)

print("\n== 3. 造 3 个不同角色的账号 ==")
made = {}
for uname, role in (("t_manager", "manager"), ("t_analyst", "analyst"), ("t_viewer", "viewer")):
    st, r = req("POST", "/api/admin/users",
                {"username": uname, "password": "Rbac-12345", "display_name": uname,
                 "role": role, "status": "active"}, tok=admin)
    made[uname] = (r.get("user") or {}).get("uid", "")
    check(f"创建 {uname}({role})", st == 200 and made[uname], f"uid={made[uname]}")

toks = {}
for uname in made:
    t, d = login(uname, "Rbac-12345")
    toks[uname] = t
    check(f"{uname} 可登录", bool(t), d.get("error", ""))

print("\n== 4. 菜单权限按角色收敛 ==")
for uname, want in (("t_manager", {"tools", "tasks"}),
                    ("t_analyst", {"tools", "tasks"}),
                    ("t_viewer", {"tools", "tasks"})):
    st, me = req("GET", "/api/auth/me", tok=toks[uname])
    got = set(me.get("menus", []))
    check(f"{uname} 菜单 = {sorted(want)}", got == want, sorted(got))
    check(f"{uname} 看不到设置菜单", "settings" not in got, sorted(got))

print("\n== 5. APP（工具）权限 ==")
for uname in ("t_manager", "t_analyst", "t_viewer"):
    want = roles["roles"][uname[2:]]["tools"]           # 期望清单来自角色定义本身
    want_n = N_ALL_TOOLS if want == "*" else len(want)
    st, t = req("GET", "/api/tools", tok=toks[uname])
    ids = [x["id"] for x in t.get("tools", [])]
    check(f"{uname} 可见工具数 = {want_n}", st == 200 and t.get("n") == want_n, ids)

check("analyst 看不到 example", "example" not in [x["id"] for x in
      req("GET", "/api/tools", tok=toks["t_analyst"])[1].get("tools", [])])

print("\n== 6. 越权直接打接口必须 403（不是靠前端藏） ==")
cases = [
    ("analyst 打开未授权工具的详情", "GET", "/api/tools/example", "t_analyst", 403),
    ("analyst 取未授权工具的页面片段", "GET", "/api/tools/example/page/workspace.html", "t_analyst", 403),
    ("analyst 取未授权工具的静态资源", "GET", "/api/tools/example/asset/app.js", "t_analyst", 403),
    ("viewer 启动任务（无 task.run）", "POST", "/api/tools/crossrx/run/start", "t_viewer", 403),
    ("viewer 保存配置（同 task.run 档）", "PUT", "/api/tools/crossrx/state", "t_viewer", 403),
    ("viewer 控制任务（无 task.control）", "POST", "/api/tools/crossrx/run/stop", "t_viewer", 403),
    ("viewer 清空数据（无 data.clear）", "POST", "/api/tools/crossrx/clear", "t_viewer", 403),
    ("analyst 进用户管理（无 user.manage）", "GET", "/api/admin/users", "t_analyst", 403),
    ("analyst 进角色管理（无 rbac.manage）", "GET", "/api/admin/roles", "t_analyst", 403),
    ("manager 改用户（无 user.manage）", "GET", "/api/admin/users", "t_manager", 403),
    ("manager 改角色配置（无 rbac.manage）", "POST", "/api/admin/roles", "t_manager", 403),
    ("analyst 重载工具（无 tool.reload）", "POST", "/api/tools/crossrx/reload", "t_analyst", 403),
]
for name, m, p, who, want in cases:
    st, d = req(m, p, {} if m in ("POST", "PUT") else None, tok=toks[who])
    check(name + f" -> {want}", st == want, f"HTTP {st} {str(d.get('detail') or d.get('error') or '')[:60]}")

print("\n== 7. 有权限的必须放行 / 无权限的不得越权看他人任务 ==")
st, d = req("GET", "/api/admin/runs", tok=toks["t_manager"])
check("manager 可审计全平台任务（audit.view）", st == 200, f"HTTP {st}")
st, d = req("GET", "/api/tools/crossrx/state", tok=toks["t_viewer"])
check("viewer 可读工具状态/配置", st == 200, f"HTTP {st}")

# 用管理员自己那条历史任务当靶子，验证"审计他人任务"这条权限边界
st, mine = req("GET", "/api/runs", tok=admin)
admin_uid = me["user"]["uid"] if False else None
st, u = req("GET", "/api/admin/users", tok=admin)
admin_uid = [x["uid"] for x in u.get("users", []) if x["username"] == "admin"][0]
runs = [r for r in mine.get("runs", []) if r.get("tool_id") == "crossrx"]
if runs:
    rid = runs[0]["run_id"]
    st, d = req("GET", f"/api/tools/crossrx/report?uid={admin_uid}&run_id={rid}", tok=toks["t_manager"])
    check("manager 可读他人报告（audit.view）", st == 200, f"HTTP {st} {str(d.get('error', ''))[:40]}")
    st, d = req("GET", f"/api/tools/crossrx/report?uid={admin_uid}&run_id={rid}", tok=toks["t_analyst"])
    check("analyst 读他人报告被拒（无 audit.view）", st == 404, f"HTTP {st} {str(d.get('error', ''))[:40]}")
    st, d = req("GET", f"/api/tools/crossrx/report?uid={admin_uid}&run_id={rid}", tok=toks["t_viewer"])
    check("viewer 读他人报告被拒（无 audit.view）", st == 404, f"HTTP {st}")
    st, d = req("POST", f"/api/runs/{rid}/view", tok=toks["t_analyst"])
    check("analyst 切换查看他人任务被拒（任务不在他的索引里）", st == 404, f"HTTP {st}")
else:
    print("  （管理员名下没有历史任务，跳过审计边界用例）")

st, d = req("GET", "/api/tools/crossrx/report", tok=toks["t_viewer"])
check("viewer 自己没有任务时报告 404（不泄漏他人数据）", st == 404, f"HTTP {st}")

print("\n== 8. 自定义角色增删改 ==")
st, r = req("POST", "/api/admin/roles",
            {"id": "qa", "label": "质量审核", "desc": "只读审计",
             "menus": ["tasks", "settings"], "tools": ["crossrx"],
             "perms": ["task.export", "audit.view", "user.manage"]}, tok=admin)
check("新建自定义角色 qa", st == 200 and "qa" in r.get("role_ids", []), f"HTTP {st}")
qa = (r.get("roles") or {}).get("qa", {})
check("qa 权限按提交生效", qa.get("tools") == ["crossrx"] and
      set(qa.get("perms", [])) >= {"audit.view", "user.manage"}, qa.get("perms"))
check("qa 有 user.manage 所以保留 settings 菜单", "settings" in qa.get("menus", []), qa.get("menus"))

st, r = req("PUT", "/api/admin/roles/qa", {"tools": "*", "menus": ["tasks"], "perms": []}, tok=admin)
qa = (r.get("roles") or {}).get("qa", {})
check("改权限：tools 支持 '*'", qa.get("tools") == "*", qa.get("tools"))
check("去掉管理类权限后 settings 菜单被自动摘掉", "settings" not in qa.get("menus", []), qa.get("menus"))

st, r = req("PUT", "/api/admin/roles/admin", {"tools": [], "perms": [], "menus": []}, tok=admin)
adm = (r.get("roles") or {}).get("admin", {})
check("裁剪管理员无效（防自锁）", adm.get("tools") == "*" and len(adm.get("perms", [])) == 10)

st, r = req("PUT", "/api/admin/roles/qa", {"label": "质量审核"}, tok=admin)
check("改角色名称生效", (r.get("roles") or {}).get("qa", {}).get("label") == "质量审核")

# 把 viewer 用户挪到 qa，再删 qa，验证接管逻辑
st, r = req("POST", f"/api/admin/users/{made['t_viewer']}/role", {"role": "qa"}, tok=admin)
check("把用户改到自定义角色", st == 200 and r["user"]["role"] == "qa", r.get("user", {}).get("role"))
st, r = req("DELETE", "/api/admin/roles/qa", tok=admin)
check("角色在用且未指定接管 -> 拒绝", st == 422, f"HTTP {st} {r.get('error', '')[:40]}")
st, r = req("DELETE", "/api/admin/roles/qa?reassign_to=analyst", tok=admin)
check("指定接管后可删且用户被改走", st == 200 and r.get("moved") == 1 and "qa" not in r.get("role_ids", []),
      f"HTTP {st} moved={r.get('moved')}")
st, r = req("GET", "/api/admin/users", tok=admin)
moved = [u for u in r.get("users", []) if u["uid"] == made["t_viewer"]]
check("该用户角色已落到 analyst", moved and moved[0]["role"] == "analyst",
      moved[0]["role"] if moved else "?")
st, r = req("DELETE", "/api/admin/roles/admin", tok=admin)
check("内置角色不可删除", st == 422, f"HTTP {st}")

print("\n== 9. 清理 ==")
for uname, uid in made.items():
    st, r = req("DELETE", f"/api/admin/users/{uid}?purge=1", tok=admin)
    check(f"删除 {uname}", st == 200 and r.get("purged"), f"HTTP {st}")
st, r = req("GET", "/api/admin/users", tok=admin)
left = [u["username"] for u in r.get("users", []) if u["username"] != "admin"]
check("无残留测试账号", not left, left)

print("\n" + "=" * 60)
print(f"结果：{len(OK)} 通过 / {len(BAD)} 失败")
if BAD:
    print("失败项：")
    for b in BAD:
        print("  -", b)
print("=" * 60)
