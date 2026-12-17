# -*- coding: utf-8 -*-
"""限定条件单序列引物设计 · 平台适配器（内嵌式工具）。

浏览器本地计算的交互式应用（web/app.html），不产生服务端任务。
见 tools/kmer_primer/adapter.py 的说明。
"""
from __future__ import annotations

from engine.tools import RunContext, ToolBase


class ConstrainedPrimerTool(ToolBase):
    async def execute(self, ctx: RunContext) -> None:
        ctx.write_state(finished=True, total=0, done=0, error=0,
                        message="该工具为浏览器本地计算的交互式应用，"
                                "无服务端任务；请直接在工作区内操作并用应用自带的导出功能留档。")


# 注册表扫描时导入本模块，取这个模块级实例作为工具对象（契约见 engine/tools.py 顶部）
TOOL = ConstrainedPrimerTool()
