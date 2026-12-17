# Inno-Oligo 分析工具平台

内部研发辅助工具台。**一个外壳 + 若干可插拔的分析工具**：外壳统一负责登录、权限、
工具门户、任务归档与历史报告，每个工具只管自己的业务逻辑和分析界面。

现已内置：

| 工具 | ID | 形态 | 说明 |
|---|---|---|---|
| 🧬 物种交叉扩增评估 | `crossrx` | 自带前端 | 引物/探针 × 近缘病毒种 + 宿主核酸的 in-silico off-target 评估（领域文档见 `tools/crossrx/README.md`） |
| 🧪 序列批量筛选 | `example` | 无前端（外壳自动生成表单） | **接入示例**：按长度/GC 区间筛选序列，是加新工具最省事的样板 |

---

## 1. 快速开始

```bash
cd crossrx_tool
# 1) 建虚拟环境并装依赖（Windows 用 Scripts\python.exe）
python -m venv .venv
./.venv/Scripts/pip install -r requirements.txt      # Linux/macOS: .venv/bin/pip
# 2) 启动（默认 127.0.0.1:8000；本机常用 8123）
./.venv/Scripts/python -m uvicorn server:app --host 127.0.0.1 --port 8123
```

Windows 上更省事的三种方式：

| 方式 | 行为 | 适用 |
| --- | --- | --- |
| 双击 `启动平台（后台常驻）.vbs` | 无窗口后台运行，关掉任何窗口都不停；启动后会弹框告知结果 | **日常推荐** |
| 双击 `start.bat` | 弹一个控制台窗口跑服务，窗口关掉服务就停 | 想看实时日志 |
| 双击 `stop_platform.bat` | 结束占用 8123 端口的进程 | 停止服务 |

> **服务没起来时的典型症状**：页面能打开但「工具装载失败」、任务列表/报告空白。
> 这不是页面坏了，而是本机服务停了 —— 重新双击启动器即可。

打开 <http://127.0.0.1:8123> → 自动跳登录页。

**首次启动会自动创建管理员** `admin`，随机口令打印在控制台**并留档到
`data/_bootstrap_admin.txt`**（控制台一滚就没了，留档是忘密码时唯一的兜底）。
登录后请在左侧栏「修改密码」改掉 —— 改密成功后该留档文件会**自动删除**。
也可以用环境变量指定初始口令：`CROSSRX_ADMIN_PASSWORD=你的密码`。

> 注意：本项目目录名叫 `crossrx_tool` 是历史遗留（它最初只是 CrossRx 这一个工具）。
> 现在它是一个平台，改名不影响功能，但要同步改 `start.bat` 与你的快捷方式。

---

## 2. 界面结构

左侧菜单三项：

| 菜单 | 内容 |
|---|---|
| **分析工具** | 工具卡片门户。每张卡片显示图标、名称、版本、说明、标签、任务数/最近任务；点「打开工作区」进入该工具的二级工作区 |
| **我的任务** | 跨工具的统一任务中心：顶部按**工具 / 状态**筛选，可切「统一列表」或「按工具分组」；「进行中」区块每 3 秒自动刷新进度 |
| **设置** | 仅管理员可见。用户列表 + 待审核列表 + 新建用户 + 全平台任务审计 |

**工具工作区**是二级页面：顶部面包屑（`分析工具 / 工具名 / 最近任务` + 返回），
下面是工具自己的界面与它自己的二级导航（如 CrossRx 的「序列与靶标配置 / 运行监控 / 评估报告」）。
工具之间互不干扰，切走再切回会重新装载。

---

## 3. 怎么加一个新工具（三步）

### 第 1 步：建目录

```
tools/<工具ID>/            # 工具ID 必须匹配 ^[a-z][a-z0-9_]{1,31}$，且与目录名一致
```

### 第 2 步：写清单 `tool.json`

```json
{
  "id": "my_tool",
  "name": "我的分析工具",
  "short_name": "MyTool",
  "version": "1.0.0",
  "icon": "🔬",
  "description": "一句话说明它干什么（会显示在工具卡片上）",
  "tags": ["核酸", "质控"],
  "config_mode": "form",
  "param_schema": [
    { "key": "sequences", "label": "序列（每行一条）", "type": "textarea",
      "required": true, "section": "输入" },
    { "key": "min_len", "label": "长度下限", "type": "number",
      "default": 18, "min": 1, "max": 500, "section": "筛选条件" },
    { "key": "strict", "label": "严格模式", "type": "bool", "default": false,
      "section": "筛选条件" }
  ],
  "capabilities": ["stop", "report"]
}
```

字段说明：

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` | ✔ | 必须与目录名一致，正则 `^[a-z][a-z0-9_]{1,31}$` |
| `name` / `icon` / `description` / `tags` | ✔ | 卡片展示 |
| `config_mode` | ✔ | `form` = 外壳按 `param_schema` **自动生成参数表单**（推荐，零前端）；`custom` = 工具自带页面 |
| `param_schema` | form 必填 | `type` 支持 `text / textarea / number / bool / select`（select 需给 `options`），可配 `default / min / max / step / hint / section / required` |
| `entry` | custom 必填 | 首页 HTML 片段文件名（放 `tools/<id>/web/`，**不要写 `<html>`/`<head>`**，只要内容区） |
| `script` | 可选 | 工具的 JS 文件名（默认 custom 模式为 `app.js`；form 模式没有） |
| `nav` | 可选 | 二级导航的展示用标签（`[{"key","label"}]`）。**实际导航由工具自己的页面负责渲染** |
| `capabilities` | ✔ | 声明支持哪些操作，决定外壳显示/放行哪些按钮：`pause` `resume` `stop` `retry_failed` `report` `report_csv` `drill` `upload` |

### 第 3 步：写 `adapter.py`

模块级给出一个 `TOOL = <ToolBase 子类实例>`。**只有 `execute()` 是必须的**：

```python
# -*- coding: utf-8 -*-
import asyncio
from engine.tools import ToolBase, ToolError

class MyTool(ToolBase):

    # ① 参数校验：不合法抛 ValueError，消息原样回给前端（HTTP 422）
    def validate(self, cfg):
        if not (cfg.get("sequences") or "").strip():
            raise ValueError("请至少输入一条序列")

    # ② 估算工作量：外壳据此显示总数、并在为 0 时拒绝启动
    def estimate(self, cfg):
        return {"total": len(cfg["sequences"].strip().splitlines()), "groups": []}

    # ③ 【必须】干活。长任务请周期性检查 ctx.is_cancelled() 以支持「停止」
    async def execute(self, ctx):
        items = [l.strip() for l in ctx.cfg["sequences"].splitlines() if l.strip()]
        ctx.write_state(total=len(items), done=0, running=True, message="开始")
        out = []
        for i, s in enumerate(items, 1):
            if ctx.is_cancelled():
                ctx.write_state(running=False, finished=True, message=f"已停止（{i-1}/{len(items)}）")
                return
            out.append({"seq": s, "len": len(s)})
            ctx.set_progress(done=i, total=len(items), message=s[:20])
            ctx.log(f"{i}/{len(items)}")
            await asyncio.sleep(0.02)

        # 结果落 state.json —— report 接口默认就读它
        ctx.write_state(result={"rows": out, "summary": {"n": len(out)}},
                        running=False, finished=True, done=len(items), total=len(items),
                        message="完成")

    # ④ 可选：报告数据（默认读 state.json 的 result）
    def report(self, ctx):
        return ctx.read_state().get("result")

    # ⑤ 可选：CSV 导出
    def csv(self, ctx):
        r = ctx.read_state().get("result") or {}
        return "seq,len\n" + "\n".join(f"{x['seq']},{x['len']}" for x in r.get("rows", []))

    # ⑥ 可选：运行控制（默认只支持 stop）
    def control(self, ctx, action):
        if action == "stop":
            ctx.mark_cancelled()
            return {"ok": True, "message": "已请求停止"}
        raise ToolError(f"不支持 {action}")

TOOL = MyTool()
```

放好后重启服务（或管理员调 `POST /api/admin/tools/reload` 热重载），
**工具卡片就会出现在「分析工具」页**，任务也会自动进入「我的任务」统一列表。

> 完整样板见 `tools/example/adapter.py`（有逐行注释）；
> 契约定义与全部可覆盖钩子见 `engine/tools.py` 顶部注释。

### 带自己界面的工具（`config_mode: "custom"`）

CrossRx 就是这么做的，参考 `tools/crossrx/`：

1. `web/workspace.html`：内容区 HTML 片段（库/表格/表单都行）。
2. `web/app.js`：**必须整体包在 IIFE 里**，末尾注册装载契约：

```js
"use strict";
/* 整个工具包在 IIFE 里，避免污染全局作用域 ——
   外壳和其它工具都会定义 $(...) / $$(...) 之类的辅助函数，
   顶层 const 甩进全局词法环境会互相冲突、整脚本 SyntaxError。 */
(function () {
  const $ = (s, el = document) => el.querySelector(s);

  async function mount(host, shell) {
    // host = 注入点；shell = { api, withToken, esc, fmtTime, user, toolId, tool }
    const st = await shell.api("/api/tools/my_tool/state");
    // ...绑定事件、渲染...
  }
  function unmount() { /* 清定时器 / 解绑，避免切走后再触发 */ }

  window.InnoTool = { id: "my_tool", mount, unmount };
})();
```

约束与提示：

- **IIFE 是硬要求**（否则与外壳的 `$` 冲突，脚本整体报错）。
- `mount()` 要幂等；`unmount()` 要清掉自己起的定时器。
- 工具自己的接口一律走 `/api/tools/<你的ID>/...`；`shell.api()` 已自动带登录令牌、401 自动跳登录。
- `custom` 模式的参数读写由你自己控制：覆盖 `apply_config(base, patch)` 可实现「分步保存」
  （CrossRx 就是序列/靶标层/参数各自独立保存）。
- 需要「通用接口装不下」的只读能力（如单格下钻），放到 `extra(ctx, action, params)`，
  前端走 `/api/tools/<id>/x/<action>`。CrossRx 用它承载 `drill` 与 `template`。

---

### 3.1 已接入的工具一览

| 工具 ID | 名称 | 形态 | 说明 |
|---|---|---|---|
| `crossrx` | 物种交叉扩增评估 | custom（自有页面+任务） | 引物/探针 × 靶标的 BLAST 交叉反应评估，跑真实任务、出报告 |
| `kmer_primer` | k-mer 引物分析 | **内嵌式**（iframe） | k-mer 滑窗批量 Tm/GC/ΔG，内嵌 primer3 WASM，离线可用 |
| `msa_rt_primer` | MSA 实时引物分析 | **内嵌式**（iframe） | 比对视图拖选区段，实时出 Tm/GC/ΔG 指标 |
| `msa_primer_probe` | MSA 引物探针设计 | **内嵌式**（iframe） | 自动扫描保守区设计引物/探针，CSV 导出 |
| `msa_box_design` | MSA 框选引物探针设计 | **内嵌式**（iframe） | 人在比对上框选设计区，导出 Excel/CSV |
| `ppi_interference` | 引物探针干扰分析 | **内嵌式**（iframe） | 引物/探针两两 3' 端二聚体 badness 风险分级（PPI · 3'EndBadness），导出 .xls |
| `single_primer` | 单序列引物设计 | **内嵌式**（iframe） | 单条序列 qPCR 引物/探针自动设计，评分与互作检查；已知引物校验支持无模板模式；导出 CSV/FASTA |
| `seq_taxid` | 序列物种基因识别 | **任务型**（自有页面 + 服务端任务） | EBI ncbiblast + NCBI 注释（物种/TaxID/基因定位）；慢任务，进「我的任务」后随时查报告；报告展示（KPI / 命中表 / 行内下钻比对细节）与线下单机版同口径 |
| `example` | 序列批量筛选 | form（零前端） | 接入样板：外壳按 param_schema 自动画表单 |

> **内嵌式**：原单文件 HTML 应用逐字节放进 `tools/<id>/web/app.html`，工作区用 iframe 装载
> （`app.js` 负责带令牌的 src）。**升级 = 覆盖 app.html + tool.json 版本号加一**。
> 内嵌式工具在浏览器本地计算，**不产生服务端任务**；留档用应用自带的导出功能。

> **任务型**：配置页提交后由服务端 adapter 执行（可长跑、可停止），进度与结果都写进
> 「我的任务」，跑完点「查看报告」看结果、导 CSV。慢任务（如 BLAST）应当用这种形态，
> 而不是浏览器直连 —— 后者一关页面结果就没了。

---

## 4. 账号、权限与审核

| 方式 | 入口 | 结果 |
|---|---|---|
| 管理员建号 | 设置 → 新建用户 | 默认 `active`，可直接登录 |
| 自助注册 | 登录页「注册」Tab | 落 `unverified`，**验证邮箱后自动启用**（可在「设置 → 邮箱服务」改成仍需审核） |

状态机 `unverified → active / rejected`、`pending → active / rejected`、`active ↔ disabled`。

**邮箱验证**：注册时向填写的邮箱发一封含 **6 位验证码** 和 **一键验证链接** 的邮件；
两个方式都能完成验证（验证码 30 分钟、链接 24 小时有效，链接一次性）。
验证码只存哈希、连错 5 次作废；单账号 24 小时最多发 10 封，重发冷却 60 秒；同一邮箱只能注册一个账号。
邮箱服务没配置时注册会被直接拒绝（避免"用户名被占着却收不到码"）；管理员可在
**设置 → 邮箱服务** 填 SMTP（授权码只存服务端），并当场发测试邮件验证连通性。
管理员对 `unverified` 账号还有「直接开通」兜底（邮件服务故障时用）。
管理员可批准 / 拒绝 / 停用 / 启用 / 调整角色 / 重置密码 / 删除账号。
**不能停用或删除自己**，也不能把最后一个管理员降级或停用。

**删号与数据**：默认只删账号、**保留数据**（误删可恢复）；带 `?purge=1` 才连带清除配置、
任务、报告与原始证据，且**幂等**（账号已删、目录还在时再调一次仍能清掉）。若该用户还有任务在跑，
会先取消再清。

**隔离**：每个用户只能看到自己的配置、任务与报告；管理员在设置页可只读查看全平台任务，
点「查看报告」会以**只读审计**身份进入对应工具的报告页。
越权是**服务端**拦的 —— 普通用户拿别人的 `run_id` 请求直接 403/404，不是前端藏按钮。

**反馈 / 建议**：顶栏铃铛左边有反馈入口，任何登录用户都能提交（类型可选建议 / 问题 / 数据有误 / 其他）。
提交后**先落盘 `data/feedback.json`，再给管理员发邮件** —— 邮件只是提醒，发不出去也不丢内容；
管理员在「设置 → 反馈建议」里能看到全部、标记已处理、删除，铃铛里也会出现「N 条反馈待处理」。
邮件收件人优先级：`CROSSRX_FEEDBACK_TO` 环境变量 → 「设置 → 邮箱服务」里的**反馈接收邮箱**
→ 管理员账号上填的邮箱 → 发件人地址。单用户每天最多 10 条，防刷。

**令牌**：HMAC-SHA256 签名的 Bearer，`v1.{body}.{sig}`，**12 小时过期**；
口令 PBKDF2-HMAC-SHA256（26 万次迭代 + 16B 随机盐）；同 IP 连续 5 次登录失败锁 5 分钟。
`data/.auth_secret` 是签名密钥，**勿泄露、勿提交**，备份时要连同 `data/users/` 一起。

### 4.1 角色与权限（RBAC）

用户身上只有一个 `role`（角色 ID），**权限全在角色上**。角色定义在 `data/rbac.json`，
管理员在「设置 → 角色与权限」里可视化增删改，保存**立即生效**（无需重新登录）。
内置四个角色（`engine/rbac.py` 里定义，可编辑权限、不可删除）：

| 角色 | ID | 菜单 | 可用工具（APP） | 能做什么（动作） |
|---|---|---|---|---|
| 超级管理员 | `admin` | 全部 | 全部 | 全部权限，**配置改不动它**（防自锁） |
| 主管 | `manager` | 分析工具 / 我的任务 | 全部 | 跑 / 控制 / 改名 / 删除 / 导出 / **审计他人任务** |
| 分析员 | `analyst`（**新用户默认**） | 分析工具 / 我的任务 | 只给 `crossrx` | 跑 / 控制 / 改名 / 导出，**不能删** |
| 只读 | `viewer` | 分析工具 / 我的任务 | 只给 `crossrx` | 只能看报告、导出；**不能跑、不能控制、不能删** |

三类权限**互相独立**，别混：

* **菜单权限** —— 左侧能看到哪几个入口（`tools` / `tasks` / `settings`）；
* **APP 权限** —— 能看到、能打开哪些分析工具（`"*"` = 全部工具；数组 = 白名单）；
* **动作权限** —— `task.run` 跑任务、`task.control` 暂停/停止/续跑、`task.rename` 改名、
  `task.delete` 删除、`task.export` 导出 CSV/下钻报告、`audit.view` 审计他人任务、
  `user.manage` 用户管理、`rbac.manage` 角色与权限、`tool.reload` 重载工具、`data.clear` 清空数据。

约定与保护（都写死在 `engine/rbac.py`，改配置绕不过）：

* **「设置」菜单需要管理类权限**（`user.manage` / `rbac.manage` / `tool.reload` / `data.clear`
  至少其一）支撑，否则自动从该角色的菜单里去掉；
* `admin` 角色**恒为全权限**，任何裁剪都会被 `sanitize()` 补回来 —— 一次误操作锁不死自己；
* 内置角色不可删除；自定义角色**还有人占用时不可删除**，除非 `?reassign_to=<角色ID>` 指定接管角色；
* `tools` 选了**具体清单**的角色，**新加的工具不会自动可见**，需要管理员回来勾选授权（有意为之）；
* **拦截一律在服务端**：工具类接口走 `_tool_for()`（APP 权限，越权 403，且先于 404 判定，
  不让无权者探测工具是否存在）、动作类接口走 `require_perm(...)`。前端隐藏按钮/置灰
  只是别让用户白点。

历史数据迁移：启动时会自动把 `role` 不在角色表里的用户收敛到默认角色（v1 的 `"user"`
等价于现在的 `analyst`），幂等，见 `AuthStore.migrate_roles()`。

角色/权限的专项自检：`./.venv/Scripts/python.exe smoke_rbac.py`
（56 项：各角色菜单与工具收敛、12 条越权 403、审计边界、角色增删改与接管、防自锁）。

---

## 5. 任务中心与历史任务

每次点「运行」都会生成一个**不可变的任务 ID**（`r_YYYYMMDD_HHMMSS_xxxxxx`）
并落一份**参数快照**，所以：反复跑不会丢历史；回看历史报告时用的是**当时**的参数，
不会随后续改配置而变化。

- 任务跨工具统一归档在 `data/users/<uid>/runs/`，索引里带 `tool_id`；
- 「我的任务」支持按工具/状态筛选，以及「按工具分组」视图（分组内给最近 3 条）；
- 可对任务**重命名**、**删除**（运行中的任务需先停止）；
- 旧版本（单工具时期）的历史任务没有 `tool_id`，升级时自动按 `crossrx` 补齐，**不会丢**。

---

## 6. API 一览

> 除 `GET /api/health` 与 `/api/auth/register|login` 外，都要带 `Authorization: Bearer <token>`；
> 浏览器直接下载/`<script src>` 这类发不了请求头的地方，可用 `?token=<令牌>`。

### 6.1 认证

| 方法/路径 | 说明 |
|---|---|
| `POST /api/auth/register` | 自助注册：建 unverified 账号并发验证邮件（`{username,password,email}`） |
| `POST /api/auth/verify` | 邮箱验证：`{username,code}` 或 `{token}`，成功直接返回登录令牌 |
| `POST /api/auth/resend` | 重发验证码（60 秒冷却，不暴露账号是否存在） |
| `POST /api/feedback` | 提交反馈/建议（任何登录用户），落盘并发邮件给管理员 |
| `GET /api/admin/feedback` | 反馈列表（`?status=new|done`，需 `feedback.manage`） |
| `POST /api/admin/feedback/{id}/status` | 标记已处理 / 恢复未处理 |
| `DELETE /api/admin/feedback/{id}` | 删除反馈 |
| `POST /api/auth/login` | 登录，返回令牌与用户信息 |
| `GET /api/auth/me` | 当前用户 |
| `POST /api/auth/password` | 修改自己的密码 |

### 6.2 管理员

| 方法/路径 | 说明 |
|---|---|
| `GET /api/admin/users` | 用户列表 + 统计 |
| `GET /api/admin/pending` | 待审核列表 |
| `POST /api/admin/users` | 新建用户 |
| `POST /api/admin/users/{uid}/status` | 审核 / 停用 / 启用（`{status}`） |
| `POST /api/admin/users/{uid}/role` | 调整角色 |
| `POST /api/admin/users/{uid}/password` | 重置密码 |
| `GET/PUT /api/admin/mail` | 读取 / 保存 SMTP 配置（`mail.manage`，返回体不含授权码） |
| `POST /api/admin/mail/test` | 发一封测试邮件（`{to}`） |
| `DELETE /api/admin/users/{uid}` | 删除账号（`?purge=1` 连带清数据，幂等） |
| `GET /api/admin/runs` | 全平台任务（`?tool=`、`?uid=`） |
| `GET /api/admin/overview` | 平台概览 |
| `GET /api/admin/trash` | 回收区状态 + 本机删除策略诊断 |
| `POST /api/admin/trash/sweep` | 手动触发一轮回收区清理 |
| `POST /api/admin/tools/reload` | 热重载工具目录 |

### 6.3 工具门户

| 方法/路径 | 说明 |
|---|---|
| `GET /api/tools` | 工具卡片列表（含该用户在各工具下的任务数） |
| `GET /api/tools/{tid}` | 工具详情（清单 + 参数 schema） |
| `GET /api/tools/{tid}/page/{page}` | 工具页面片段（HTML 内容区） |
| `GET /api/tools/{tid}/asset/{path}` | 工具静态资源（js/css，做了路径归属校验） |

### 6.4 工具配置与运行

| 方法/路径 | 说明 |
|---|---|
| `GET /api/tools/{tid}/state` | 当前配置 + 运行状态（含 `run_id` / `view_run_id`） |
| `PUT /api/tools/{tid}/state` | 保存配置（运行中返回 409） |
| `POST /api/tools/{tid}/demo` | 载入演示数据（工具实现了 `demo()` 才有） |
| `POST /api/tools/{tid}/clear` | 清理数据（`{"mode":"run"|"all"}`） |
| `POST /api/tools/{tid}/run/start` | 新建任务并开跑（`{"note","options","config"}`） |
| `POST /api/tools/{tid}/run/{action}` | `pause` / `resume` / `stop` / `retry_failed` |
| `GET /api/tools/{tid}/run/status` | 进度 + 工具状态详情 |
| `GET /api/tools/{tid}/jobs` | 任务明细（工具有任务粒度时） |
| `GET /api/tools/{tid}/report` | 报告（`?run_id=` `?uid=` 管理员可看他人） |
| `GET /api/tools/{tid}/report.csv` | 报告 CSV |
| `GET /api/tools/{tid}/x/{action}` | 工具专有只读接口（如 `crossrx` 的 `drill` / `template`） |

### 6.5 任务中心

| 方法/路径 | 说明 |
|---|---|
| `GET /api/runs` | 我的任务（`?tool=` `?status=` `?group=1` 返回分组摘要） |
| `POST /api/runs/{run_id}/view` | 切换「正在查看」的任务 |
| `POST /api/runs/{run_id}/rename` | 重命名 |
| `DELETE /api/runs/{run_id}` | 删除 |

### 6.6 杂项

| 方法/路径 | 说明 |
|---|---|
| `GET /api/selftest` | 内建自检 |
| `GET /api/health` | 健康检查（免登录） |

---

## 7. 数据布局

```
data/
├─ users.json                        账号表（口令只存 PBKDF2 哈希）
├─ .auth_secret                      令牌签名密钥（勿泄露 / 勿提交）
├─ _bootstrap_admin.txt              初始管理员口令留档（改密后自动删除）
├─ .trash/                           回收区（见 §9「受管环境删除策略」）
└─ users/<uid>/                      按用户隔离
   ├─ userscope.json                 视图状态（当前查看/正在跑的任务）
   ├─ runs/
   │  ├─ index.json                  统一任务索引（每条带 tool_id）
   │  └─ <run_id>/                   一次任务（跨工具统一归档）
   │     ├─ config.json              该次运行所用参数的**快照**
   │     ├─ run.json                 tool_id / 通道 / 起止时间 / 备注
   │     ├─ state.json               工具写的进度与结果
   │     ├─ run.log                  工具写的日志
   │     ├─ jobs.json                任务粒度明细（有任务粒度的工具才有）
   │     └─ xml/                     原始证据（如 blastn XML）
   └─ tools/<tid>/                   该工具的用户级工作区
      ├─ config.json                「当前配置」（编辑中，跨任务复用）
      └─ …                          该工具自己的缓存 / 上传目录
```

升级迁移（自动、幂等、原文件保留）：

- **v1 单工具版**的 `data/*.json` → 超管的第一个历史任务；
- **v2 平台化**：老的 `users/<uid>/config.json`、`xml/`、`taxonomy_cache.json`、`seq/`
  收进 `users/<uid>/tools/crossrx/`；老任务索引补 `tool_id=crossrx`。

---

## 8. 联调与走查

### 8.1 接口冒烟（改完账号 / 工具 / 任务相关代码必跑）

```bash
# 服务已在跑的前提下；口令自动从 data/_bootstrap_admin.txt 读（改密后需显式传参）
python smoke_platform.py
python smoke_platform.py <admin密码>
```

64 项断言，覆盖：登录鉴权 / 令牌防篡改 / 注册待审核 / 弱口令拦截 / 管理员审批 /
数据隔离 / 越权防护 / 工具门户 / 工具页面与资源（含**静态资源路径穿越**）/
配置读写 / 任务启动与跑完 / **历史任务不被覆盖（关键回归）** / 任务中心筛选与分组 /
跨工具归属校验 / 第二个工具（表单形态）端到端 / 改名删除 / 删号与 purge 幂等。

脚本会自建临时账号并在结束时连数据一起清掉，**不污染既有数据**。

### 8.2 界面验收（headless Chrome + CDP，零额外依赖）

```bash
# 脚本自己会起 headless Chrome（端口 9333），跑完自行关闭
node verify_platform_ui.js <admin密码> ./_ui_shots_v2
```

覆盖：登录页 / 左侧菜单三大项 / 工具卡片门户 / 进入工具工作区（面包屑 + 页面片段注入）/
重进同一工具 / 内嵌式工具的 iframe 装载 / 查看报告可见性 / 我的任务统一列表 / 分组视图 /
设置页（用户列表 + 审核列表 + 管理员操作按钮）/ 角色与权限区块 / 换只读角色登录后的
菜单与工具收敛 / 表单型工具的自动参数表单 / 运行期 JS 异常检查，并逐步截图。

### 8.3 工具自检

```bash
python selftest.py           # CrossRx 判定引擎离线自检
```

---

## 9. 已知环境注意事项

### 9.1 受管环境的安全删除策略（重要）

某些托管 / 沙箱 Python 环境会注入 safe-delete 拦截（本机的 WorkBuddy `sitecustomize.py`
就是如此）。实测行为：删除目录时先被改成「移入回收站」；当**一次操作要删的文件数超过阈值
（实测 50 个）**时，拦截器打印 `[safe-delete][SAFE_DELETE_BULK_CONFIRM_REQUIRED]` 后
`raise SystemExit(1)`。

**它抛的是 SystemExit 而不是普通异常 —— 会直接终止整个进程。** 对常驻服务意味着：
管理员点一次「删除用户并清数据」，或者删一个自带 50+ 个 XML 证据的历史任务，服务就下线了。

因此本项目规定：

1. 业务代码**绝不**裸调 `shutil.rmtree` / `os.remove`，一律走 `engine/safedel.py`；
2. 删除大目录时**不硬删**，改为原子重命名进 `data/.trash/`，再由**每次启动**和
   `POST /api/admin/trash/sweep`（管理员手动）**分批**清理；
3. 任何删除失败都不向上抛异常 —— 服务可用性优先于「删除必须成功」。

对上层语义：`purge` 的结果是「数据已从平台移除」，而不是「磁盘字节已归零」；
差别只是回收区还占着盘，会由后台分批清掉。

用 `GET /api/admin/trash` 可以看到回收区条目数、占用空间，以及 `env_guard` 诊断
（本进程是否处在受管策略下）。**正常情况下（从 `start.bat` 或服务方式启动）这些环境变量
不存在，删除直接生效、回收区始终为空**；只有在被沙箱化启动时才会看到「每轮只能清一小批」。
真被挡住了也可以直接在资源管理器里删掉 `data/.trash/`。

### 9.2 静态资源缓存

前端资源带 `no-cache` 但不禁用缓存 —— 改完 JS/CSS 刷新即可生效；如果还是看到旧界面，
强制刷新一次（Ctrl+F5）。

---

## 10. 目录结构

```
crossrx_tool/
├─ server.py            平台外壳（认证 / 管理员 / 工具门户 / 任务中心 / 静态托管）
├─ engine/              平台内核（纯 stdlib）
│  ├─ platform.py       平台单例与用户上下文：auth / 工具注册表 / UserCtx / 鉴权依赖 / 任务寻址
│  ├─ tools.py          ★ 工具插件契约（ToolBase / RunContext / ToolRegistry）——加工具先读它
│  ├─ safedel.py        受管环境下的安全删除（见 §9.1）
│  ├─ auth.py           账号：PBKDF2 口令 + HMAC 签名令牌 + 登录限流 + 审核状态机
│  ├─ runs.py           任务归档：run_id 生成/校验、配置快照、索引、按工具筛选与分组
│  ├─ models.py         数据契约（CrossRx 用）
│  ├─ judge.py / parse.py / blast.py / net.py / taxonomy.py / seqfetch.py / drill.py
│  │                    CrossRx 的判定与检索实现
│  ├─ store.py          原子写持久化
│  └─ worker.py         CrossRx 的编排器（批量提交/限速/轮询/断点续跑）
├─ tools/               ★ 各分析工具（插件目录）
│  ├─ example/          接入示例：无前端形态，照抄它最快
│  └─ crossrx/          CrossRx：自带前端形态
│     ├─ tool.json  adapter.py  README.md   （领域文档）
│     └─ web/  workspace.html  app.js
├─ web/                 外壳前端
│  ├─ index.html        左侧菜单 + 三大视图 + 工具工作区宿主
│  ├─ shell.js          外壳逻辑（路由 / 门户 / 任务中心 / 设置 / 工具装载）
│  ├─ shell.css         外壳样式
│  ├─ style.css         共享设计系统（卡片/KPI/徽章/按钮/表格，工具页复用）
│  └─ login.html        登录与注册
├─ smoke_platform.py    平台端到端冒烟（接口层，77 项）
├─ smoke_rbac.py        角色权限专项自检（56 项）
├─ verify_platform_ui.js 平台界面验收（CDP，零依赖）
├─ selftest.py          CrossRx 判定引擎离线自检
├─ requirements.txt
└─ start.bat / start.sh / 启动平台（后台常驻）.vbs / stop_platform.bat
```

---

> 免责：本平台为内部研发辅助工具。各工具的判定阈值与工程近似均为 B 级值，
> 不构成「合格/不合格」结论；注册申报材料须以湿实验数据为准。
