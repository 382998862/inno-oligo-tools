# -*- coding: utf-8 -*-
"""
tools.example.adapter — 「序列批量筛选」示例工具（接入平台的参考实现）。

============================================================================
这个文件就是「加一个新工具」的最小完整样板，照着改即可
============================================================================
形态：config_mode = "form" —— **不写任何前端**，参数表单由外壳按 tool.json
      里的 param_schema 自动生成；外壳还会自动处理「保存参数 → 启动 → 轮询进度
      → 展示报告」。你只要实现下面的 execute()。

要实现的钩子（都给了默认实现，只有 execute 是必须的）：
    validate(cfg)            参数校验，不合法抛 ValueError
    estimate(cfg)            估算工作量（外壳据此显示总数、判断是否空任务）
    async execute(ctx)       干活；用 ctx.set_progress / ctx.log 汇报
    report(ctx)              可选：报告数据（默认读 state.json 里的 result）
    control(ctx, action)     可选：暂停/停止（默认只支持 stop）

其他可覆盖的：jobs / status / csv / extra / apply_config / demo / clear
完整契约见 engine/tools.py（ToolBase 与 RunContext 的注释）。
"""
from __future__ import annotations

import asyncio

from engine.tools import ToolBase, ToolError


def _parse_list(text: str) -> list[tuple[str, str]]:
    """把「每行一条」的输入解析成 [(名字, 序列)]。

    支持两种写法：
        ACGTACGT...             → 名字自动生成为 #1、#2 …
        F1,ACGTACGT...          → 名字取逗号前那段
    """
    out = []
    for i, raw in enumerate((text or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "," in line or "，" in line:
            name, _, seq = line.replace("，", ",").partition(",")
            name, seq = name.strip(), seq.strip()
        else:
            name, seq = f"#{i}", line
        out.append((name or f"#{i}", seq.upper().replace(" ", "")))
    return out


def _gc(seq: str) -> float:
    if not seq:
        return 0.0
    gc = sum(1 for c in seq if c in "GC")
    return 100.0 * gc / len(seq)


class SeqFilterTool(ToolBase):
    """按长度与 GC 区间筛选序列。"""

    # ---------------- 1) 校验 ----------------
    def validate(self, cfg: dict) -> None:
        items = _parse_list(cfg.get("sequences") or "")
        if not items:
            raise ValueError("请至少输入一条序列（每行一条）")
        bad = [n for n, s in items if not s]
        if bad:
            raise ValueError("这些行没解析出序列：" + "、".join(bad[:5]))

        lo, hi = cfg.get("len_min"), cfg.get("len_max")
        if lo is not None and hi is not None and float(lo) > float(hi):
            raise ValueError("长度下限不能大于上限")
        glo, ghi = cfg.get("gc_min"), cfg.get("gc_max")
        if glo is not None and ghi is not None and float(glo) > float(ghi):
            raise ValueError("GC% 下限不能大于上限")
        for k in ("len_min", "len_max", "gc_min", "gc_max"):
            v = cfg.get(k)
            if v in (None, ""):
                continue
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                raise ValueError(f"参数「{k}」必须是数字")

    # ---------------- 2) 估算 ----------------
    def estimate(self, cfg: dict) -> dict:
        return {"total": len(_parse_list(cfg.get("sequences") or "")), "groups": []}

    # ---------------- 3) 执行 ----------------
    async def execute(self, ctx) -> None:
        cfg = ctx.cfg
        items = _parse_list(cfg.get("sequences") or "")
        if cfg.get("dedup", True):
            seen, uniq = set(), []
            for n, s in items:
                if s in seen:
                    continue
                seen.add(s)
                uniq.append((n, s))
            dropped = len(items) - len(uniq)
            items = uniq
            if dropped:
                ctx.log(f"去重：合并了 {dropped} 条重复序列")

        total = len(items)
        ctx.write_state(total=total, done=0, running=True, message="开始筛选")
        ctx.log(f"共 {total} 条待处理")

        delay = float(cfg.get("per_item_delay") or 0)
        rows, passed = [], []
        err = 0
        for i, (name, seq) in enumerate(items, 1):
            # 协作式中断：外壳点了「停止」就尽快退出（长任务必须周期性检查）
            if ctx.is_cancelled():
                ctx.log(f"收到停止请求，在第 {i}/{total} 条中止")
                ctx.write_state(running=False, finished=True,
                                message=f"已停止（处理到 {i - 1}/{total}）")
                return

            g = _gc(seq)
            ok_len = float(cfg.get("len_min", 0)) <= len(seq) <= float(cfg.get("len_max", 10 ** 9))
            ok_gc = float(cfg.get("gc_min", 0)) <= g <= float(cfg.get("gc_max", 100))
            ok = ok_len and ok_gc
            reason = "" if ok else ("长度超范围" if not ok_len else "GC 超范围")
            row = {"name": name, "seq": seq, "length": len(seq),
                   "gc": round(g, 1), "pass": ok, "reason": reason}
            rows.append(row)
            if ok:
                passed.append(row)

            ctx.set_progress(done=i, total=total, message=f"处理 {name}")
            if i % 20 == 0 or i == total:
                ctx.log(f"进度 {i}/{total}")
            if delay:
                await asyncio.sleep(delay)

        result = {
            "summary": {
                "total": total, "passed": len(passed), "failed": total - len(passed),
                "avg_len": round(sum(r["length"] for r in rows) / total, 1) if total else 0,
                "avg_gc": round(sum(r["gc"] for r in rows) / total, 1) if total else 0,
            },
            "passed": passed,
            "all": rows,
        }
        # 结果落 run 目录的 state.json，Report 接口就是读它
        ctx.write_state(result=result, running=False, finished=True, error=err,
                        done=total, total=total,
                        message=f"完成：{len(passed)}/{total} 条通过筛选")
        ctx.log(f"完成：{len(passed)}/{total} 通过")

    # ---------------- 4) 进度 ----------------
    def progress(self, ctx) -> dict:
        st = ctx.read_state()
        total = int(st.get("total") or 0)
        done = int(st.get("done") or 0)
        if st.get("finished"):
            status = "done"
        elif st.get("running"):
            status = "running"
        elif total == 0:
            status = "empty"
        else:
            status = "done" if done >= total else "running"
        return {"status": status, "total": total, "done": done,
                "error": int(st.get("error") or 0), "message": st.get("message", "")}

    # ---------------- 5) 报告 / 导出 ----------------
    def report(self, ctx) -> dict | None:
        r = ctx.read_state().get("result")
        if not isinstance(r, dict):
            return None
        return {"rows": r.get("all", []), "filtered": r.get("passed", []),
                "summary": r.get("summary", {})}

    def csv(self, ctx) -> str | None:
        r = ctx.read_state().get("result")
        if not isinstance(r, dict):
            return None
        import csv
        import io
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["名字", "序列", "长度", "GC%", "是否通过", "未通过原因"])
        for row in r.get("all", []):
            w.writerow([row["name"], row["seq"], row["length"], row["gc"],
                        "是" if row["pass"] else "否", row["reason"]])
        return buf.getvalue()

    # ---------------- 6) 运行控制 ----------------
    def control(self, ctx, action: str) -> dict:
        if action == "stop":
            ctx.mark_cancelled()
            return {"ok": True, "message": "已请求停止，会在下一条序列处退出"}
        raise ToolError(f"该工具不支持操作：{action}")

    # ---------------- 7) 演示数据 ----------------
    def demo(self) -> dict:
        import random
        rnd = random.Random(42)
        lines = []
        for i in range(1, 13):
            n = rnd.randint(16, 34)
            seq = "".join(rnd.choice("ACGT") for _ in range(n))
            lines.append(f"demo_{i},{seq}")
        return {"sequences": "\n".join(lines), "len_min": 18, "len_max": 30,
                "gc_min": 40, "gc_max": 60, "dedup": True, "per_item_delay": 0.05}


TOOL = SeqFilterTool()
