# -*- coding: utf-8 -*-
"""引物探针通用性检查 · 平台适配器（内嵌式工具）。

这个工具是**浏览器本地计算**的单文件应用（web/app.html），逐条参考 × 每个引物的
比对与覆盖率统计都在前端跑完，不产生服务端任务。平台接入它只为了：
统一登录、菜单/工具权限、门户入口与工作区容器。

因此这里只给一个"占位"实现满足 ToolBase 契约：
  · estimate() 返回 total=0 —— 外壳会直接拒绝 run/start（前端也不提供运行按钮）；
  · execute() 不会被走到，万一被走到也只写一条说明性的 state，不留半成品任务。
"""
from __future__ import annotations

from engine import accfetch
from engine.tools import RunContext, ToolBase, ToolError


class PrimerCoverageTool(ToolBase):
    async def execute(self, ctx: RunContext) -> None:
        """交互式工具没有服务端执行体；这里只留一条说明，避免出现悬空任务。"""
        ctx.write_state(finished=True, total=0, done=0, error=0,
                        message="该工具为浏览器本地计算的交互式应用，"
                                "无服务端任务；请直接在工作区内操作并用应用自带的导出功能留档。")

    def query(self, action: str, params: dict) -> dict:
        """即时查询通道：/api/tools/primer_coverage/q/<action>

        ncbi —— 按 accession 取参考序列（批量、带缓存、逐条状态）。
                前端拿到 fasta 后填进「参考序列」框，比对仍在浏览器里做。
        """
        if action in ("ncbi", "acc"):
            raw = params.get("ids")
            if raw is None:
                raw = params.get("accessions")
            try:
                return accfetch.fetch(raw)
            except accfetch.AccFetchError as e:
                raise ToolError(str(e)) from e
        raise ToolError(f"未知查询动作：{action}")


# 注册表扫描时导入本模块，取这个模块级实例作为工具对象（契约见 engine/tools.py 顶部）
TOOL = PrimerCoverageTool()
