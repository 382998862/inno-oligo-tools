# -*- coding: utf-8 -*-
"""工具目录：分类（可增删改）+ 每个工具的积分单价。

为什么单独一层
--------------
工具自带的 `tool.json` 只描述「这个工具是什么」（名称、图标、参数、能力）。
而「它归到哪个分类」「跑一次收多少分」是**运营决策**，会随业务变化，
不应该写进工具目录（改了要重新打包、还会被部署覆盖）。

所以这两样存在 `data/catalog.json`：
* 部署时 `data/` 不会被覆盖 —— 管理员配过的东西不会因为发版丢失；
* 文件不存在时自动走内置默认值（见 `DEFAULT_CATEGORIES` / `DEFAULT_TOOL_CAT`），
  所以全新环境开箱就有合理的分组，不需要先配一遍。

几个约定
--------
* 分类以 **id** 为键，改名不会丢失工具归属。
* `UNCATEGORIZED` 是系统保留分类：不可删除、不可改名，用于兜底。
  新加的工具没配归属时也落在这里，而不是从界面上消失。
* 单价缺失时用 `DEFAULT_COST`；`0` 表示免费（部分工具如反向互补本来就不该收费）。
"""
from __future__ import annotations

import json
import os
import threading
import time

DEFAULT_COST = 10
UNCATEGORIZED = "uncategorized"
MAX_COST = 100000
BIG_ORDER = 1_000_000_000   # 没配顺序的工具排最后

# 开箱默认分类（管理员可以随时改名 / 删除 / 新增）
DEFAULT_CATEGORIES: list[dict] = [
    {"id": "primer_design", "name": "引物探针设计", "icon": "🧬", "order": 10},
    {"id": "primer_assess", "name": "引物探针评估", "icon": "🔬", "order": 20},
    {"id": "seq_tools", "name": "序列处理与分析", "icon": "🧾", "order": 30},
    {"id": "taxonomy", "name": "物种与数据库", "icon": "🌿", "order": 40},
    {"id": "report", "name": "报告与文档", "icon": "📄", "order": 50},
    {"id": UNCATEGORIZED, "name": "未分类", "icon": "📦", "order": 999, "system": True},
]

# 默认归属：只为已知的工具预设，新增工具不认识就落「未分类」
DEFAULT_TOOL_CAT: dict[str, str] = {
    "cons_primer": "primer_design",
    "single_primer": "primer_design",
    "msa_box_design": "primer_design",
    "msa_primer_probe": "primer_design",
    "ppi_interference": "primer_assess",
    "primer_coverage": "primer_assess",
    "primer_panel": "primer_assess",
    "crossrx": "primer_assess",
    "local_locate": "primer_assess",
    "primer_probe_locate": "primer_assess",
    "seq_align": "seq_tools",
    "seq_extract": "seq_tools",
    "seq_revcomp": "seq_tools",
    "kmer_primer": "seq_tools",
    "msa_rt_primer": "seq_tools",
    "taxon_info": "taxonomy",
    "name2taxid": "taxonomy",
    "genome_download": "taxonomy",
    "seq_taxid": "taxonomy",
    "primer_report": "report",
}

# 默认免费的工具：纯编辑器性质，没有「分析」这个动作（反向互补输入即出结果）
DEFAULT_FREE = {"seq_revcomp", "msa_rt_primer"}

_CID_RE = r"^[a-z0-9_]{2,32}$"


class CatalogError(ValueError):
    """配置不合法（前端可直接展示 message）。"""


class CatalogStore:
    def __init__(self, data_dir: str) -> None:
        self.path = os.path.join(data_dir, "catalog.json")
        self._lock = threading.RLock()
        self._data: dict | None = None

    # ------------------------------------------------------------ 读写
    def _default(self) -> dict:
        return {
            "version": 1,
            "updated_at": "",
            "seq": 0,
            "categories": [dict(c) for c in DEFAULT_CATEGORIES],
            "tool_cat": dict(DEFAULT_TOOL_CAT),
            "tool_cost": {k: 0 for k in DEFAULT_FREE},
            "tool_name": {},   # tid -> 自定义显示名（覆盖 tool.json，只改显示不改代码）
            "tool_order": {},  # tid -> 分类内顺序（小在前；没配的按名称排后面）
        }

    def _load(self) -> dict:
        if self._data is not None:
            return self._data
        d = self._default()
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                cats = raw.get("categories")
                # 只接受结构正确的条目，损坏的配置不能让整个目录起不来
                if isinstance(cats, list):
                    d["categories"] = [c for c in cats
                                       if isinstance(c, dict) and c.get("id") and c.get("name")]
                if isinstance(raw.get("tool_cat"), dict):
                    d["tool_cat"] = {str(k): str(v) for k, v in raw["tool_cat"].items()}
                if isinstance(raw.get("tool_cost"), dict):
                    d["tool_cost"] = {}
                    for k, v in raw["tool_cost"].items():
                        try:
                            d["tool_cost"][str(k)] = _clamp(int(v))
                        except (TypeError, ValueError):
                            continue
                if isinstance(raw.get("seq"), int):
                    d["seq"] = raw["seq"]
                if isinstance(raw.get("tool_name"), dict):
                    d["tool_name"] = {str(k): str(v).strip()
                                      for k, v in raw["tool_name"].items()
                                      if isinstance(v, str) and v.strip()}
                if isinstance(raw.get("tool_order"), dict):
                    d["tool_order"] = {}
                    for k, v in raw["tool_order"].items():
                        try:
                            d["tool_order"][str(k)] = int(v)
                        except (TypeError, ValueError):
                            continue
                d["updated_at"] = raw.get("updated_at") or ""
        except FileNotFoundError:
            pass
        except Exception:  # noqa: BLE001 - 配置损坏时退回默认，别把平台拖垮
            pass
        # 系统分类必须存在，否则工具会「无家可归」
        if not any(c.get("id") == UNCATEGORIZED for c in d["categories"]):
            d["categories"].append({"id": UNCATEGORIZED, "name": "未分类", "icon": "📦",
                                    "order": 999, "system": True})
        self._data = d
        return d

    def _save(self, d: dict) -> None:
        d["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except Exception:  # noqa: BLE001 - 落盘失败不影响本次进程内的配置
            pass

    # ------------------------------------------------------------ 读
    def categories(self) -> list[dict]:
        with self._lock:
            d = self._load()
            out = []
            for c in d["categories"]:
                item = {"id": c["id"], "name": c.get("name") or c["id"],
                        "icon": c.get("icon") or "📁",
                        "order": int(c.get("order") or 1000),
                        "system": bool(c.get("system"))}
                out.append(item)
            out.sort(key=lambda c: (c["order"], c["name"]))
            return out

    def category_ids(self) -> set:
        return {c["id"] for c in self.categories()}

    def category_of(self, tid: str) -> str:
        with self._lock:
            d = self._load()
            cid = d["tool_cat"].get(tid) or UNCATEGORIZED
            return cid if any(c["id"] == cid for c in d["categories"]) else UNCATEGORIZED

    def cost_of(self, tid: str) -> int:
        with self._lock:
            d = self._load()
            if tid in d["tool_cost"]:
                return _clamp(d["tool_cost"][tid])
            return DEFAULT_COST

    def state(self) -> dict:
        with self._lock:
            d = self._load()
            return {
                "categories": self.categories(),
                "tool_cat": dict(d["tool_cat"]),
                "tool_cost": dict(d["tool_cost"]),
                "tool_name": dict(d["tool_name"]),
                "tool_order": dict(d["tool_order"]),
                "default_cost": DEFAULT_COST,
                "updated_at": d.get("updated_at") or "",
            }

    def names_of(self, tids) -> dict:
        """{tid: 自定义名}，只返回**设了**自定义名的（覆盖显示用）。"""
        with self._lock:
            d = self._load()
            return {t: v.strip() for t in tids
                    if (d["tool_name"].get(t) or "").strip()
                    for v in [d["tool_name"][t]]}

    def custom_name(self, tid: str) -> str:
        """管理员给工具起的显示名；没设过返回空串。"""
        with self._lock:
            return (self._load()["tool_name"].get(tid) or "").strip()

    def order_of(self, tid: str) -> int:
        """分类内顺序；没配过的排最后（再按名称）。"""
        with self._lock:
            v = self._load()["tool_order"].get(tid)
        return int(v) if v is not None else BIG_ORDER

    def annotate(self, tids: list[str]) -> dict:
        """给一批工具补上 category / cost / 自定义名 / 顺序，供列表接口合并。"""
        with self._lock:
            d = self._load()
            return {
                "cats": {t: self.category_of(t) for t in tids},
                "costs": {t: self.cost_of(t) for t in tids},
                "names": {t: (d["tool_name"].get(t) or "").strip() for t in tids},
                "orders": {t: self.order_of(t) for t in tids},
            }

    # ------------------------------------------------------------ 写：分类
    def add_category(self, name: str, icon: str = "", order: int | None = None) -> dict:
        name = (name or "").strip()
        if not name:
            raise CatalogError("分类名称不能为空")
        if len(name) > 24:
            raise CatalogError("分类名称最多 24 个字")
        with self._lock:
            d = self._load()
            if any(c.get("name") == name for c in d["categories"]):
                raise CatalogError("已有同名分类：%s" % name)
            if order is None:
                order = max([int(c.get("order") or 0) for c in d["categories"]
                             if not c.get("system")] + [0]) + 10
            d["seq"] = int(d.get("seq") or 0) + 1
            cid = "c%d" % d["seq"]
            while any(c["id"] == cid for c in d["categories"]):
                d["seq"] += 1
                cid = "c%d" % d["seq"]
            cat = {"id": cid, "name": name, "icon": (icon or "📁").strip()[:4],
                   "order": int(order)}
            d["categories"].append(cat)
            self._save(d)
            return dict(cat)

    def update_category(self, cid: str, name: str | None = None,
                        icon: str | None = None, order: int | None = None) -> dict:
        with self._lock:
            d = self._load()
            cat = next((c for c in d["categories"] if c["id"] == cid), None)
            if cat is None:
                raise CatalogError("分类不存在：%s" % cid)
            if name is not None:
                name = name.strip()
                if not name:
                    raise CatalogError("分类名称不能为空")
                if len(name) > 24:
                    raise CatalogError("分类名称最多 24 个字")
                if cat.get("system"):
                    raise CatalogError("系统分类不能改名")
                if any(c.get("name") == name and c["id"] != cid for c in d["categories"]):
                    raise CatalogError("已有同名分类：%s" % name)
                cat["name"] = name
            if icon is not None:
                cat["icon"] = (icon or "📁").strip()[:4] or "📁"
            if order is not None:
                cat["order"] = int(order)
            self._save(d)
            return {k: cat.get(k) for k in ("id", "name", "icon", "order", "system")}

    def delete_category(self, cid: str) -> dict:
        with self._lock:
            d = self._load()
            cat = next((c for c in d["categories"] if c["id"] == cid), None)
            if cat is None:
                raise CatalogError("分类不存在：%s" % cid)
            if cat.get("system"):
                raise CatalogError("系统分类不能删除")
            d["categories"] = [c for c in d["categories"] if c["id"] != cid]
            moved = [t for t, v in d["tool_cat"].items() if v == cid]
            for t in moved:
                d["tool_cat"][t] = UNCATEGORIZED
            self._save(d)
            return {"id": cid, "moved_tools": moved}

    def move_category(self, cid: str, delta: int) -> list[dict]:
        """上移 / 下移一位：直接交换 order，最省事也不会把序弄乱。"""
        with self._lock:
            d = self._load()
            cats = sorted([c for c in d["categories"] if not c.get("system")],
                          key=lambda c: (int(c.get("order") or 1000), c.get("name") or ""))
            idx = next((i for i, c in enumerate(cats) if c["id"] == cid), -1)
            if idx < 0:
                raise CatalogError("分类不存在或不可排序：%s" % cid)
            j = idx + int(delta)
            if j < 0 or j >= len(cats):
                return self.categories()
            cats[idx], cats[j] = cats[j], cats[idx]
            for n, c in enumerate(cats):
                c["order"] = (n + 1) * 10
            self._save(d)
            return self.categories()

    # ------------------------------------------------------------ 写：工具
    def set_tool(self, tid: str, cid: str | None = None, cost: int | None = None,
                 name: str | None = None, order: int | None = None) -> dict:
        if not tid:
            raise CatalogError("缺少工具 ID")
        with self._lock:
            d = self._load()
            if cid is not None:
                if cid not in {c["id"] for c in d["categories"]}:
                    raise CatalogError("分类不存在：%s" % cid)
                d["tool_cat"][tid] = cid
            if cost is not None:
                if cost < 0:
                    raise CatalogError("积分不能为负数")
                d["tool_cost"][tid] = _clamp(int(cost))
            if name is not None:
                # 空串 = 恢复 tool.json 里的原名
                name = name.strip()
                if len(name) > 40:
                    raise CatalogError("自定义名称最多 40 个字")
                if name:
                    d["tool_name"][tid] = name
                else:
                    d["tool_name"].pop(tid, None)
            if order is not None:
                d["tool_order"][tid] = int(order)
            self._save(d)
            return {"tool_id": tid, "category": self.category_of(tid),
                    "cost": self.cost_of(tid), "name": self.custom_name(tid),
                    "order": self.order_of(tid)}

    def move_tool(self, tid: str, delta: int, all_tids: list[str],
                  names: dict | None = None) -> dict:
        """在同一分类内上移 / 下移一位。

        做法：列出同分类下全部工具（按当前顺序），把目标挪到相邻位置，
        然后**整组重写 order = (下标+1)*10** —— 有并列、有缺号都不会越排越乱。

        names = {tid: 显示名}：组内排序基准必须和门户一致（order → 显示名）。
        都没配过 order 时按 tid 排的话，用户在门户看到的相邻关系和这里算出的
        「上一位」对不上，点一下顺序就跳到莫名其妙的地方。
        """
        if tid not in all_tids:
            raise CatalogError("工具不存在：%s" % tid)
        names = names or {}
        with self._lock:
            group = sorted(
                [t for t in all_tids if self.category_of(t) == self.category_of(tid)],
                key=lambda t: (self.order_of(t), names.get(t) or "", t))
            idx = group.index(tid)
            j = idx + int(delta)
            if j < 0 or j >= len(group):
                return {"tool_id": tid, "moved": False}
            group.insert(j, group.pop(idx))
            d = self._load()
            for i, t in enumerate(group):
                d["tool_order"][t] = (i + 1) * 10
            self._save(d)
            return {"tool_id": tid, "moved": True, "order": self.order_of(tid)}

    def reset(self) -> dict:
        """恢复内置默认分类与价格（工具归属也一并回到默认）。"""
        with self._lock:
            d = self._default()
            self._data = d
            self._save(d)
            return self.state()


def _clamp(n: int) -> int:
    return max(0, min(MAX_COST, int(n)))
