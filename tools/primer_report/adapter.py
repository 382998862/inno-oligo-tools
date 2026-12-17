# -*- coding: utf-8 -*-
"""引物设计报告生成器 · 平台适配器（内嵌式工具）。

这个工具是**浏览器本地计算**的单文件应用（web/app.html）：填表 → 实时预览 →
一键下载自包含 HTML 报告。所有逻辑在前端完成，不产生服务端任务。平台接入它只为了：
统一登录、菜单/工具权限、门户入口与工作区容器。

因此这里只给一个"占位"实现满足 ToolBase 契约：
  · execute() 不会被走到，万一被走到也只写一条说明性的 state，不留半成品任务。
"""
from __future__ import annotations

from engine.tools import RunContext, ToolBase


class PrimerReportTool(ToolBase):
    async def execute(self, ctx: RunContext) -> None:
        """交互式工具没有服务端执行体；这里只留一条说明，避免出现悬空任务。"""
        ctx.write_state(finished=True, total=0, done=0, error=0,
                        message="该工具为浏览器本地计算的交互式应用，"
                                "无服务端任务；请直接在工作区内填写并下载 HTML 报告。")


# 注册表扫描时导入本模块，取这个模块级实例作为工具对象（契约见 engine/tools.py 顶部）
TOOL = PrimerReportTool()
