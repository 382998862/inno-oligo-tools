# -*- coding: utf-8 -*-
"""平台启动入口（部署用）。

沙箱 / 反代环境通过环境变量 PORT 注入端口，服务必须绑定 0.0.0.0；
本地直接 `python run_server.py` 时默认 8123（与 start.bat 一致）。
"""
from __future__ import annotations

import os

import uvicorn

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8123"))
    uvicorn.run("server:app", host="0.0.0.0", port=port)
