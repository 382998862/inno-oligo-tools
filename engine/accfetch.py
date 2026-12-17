# -*- coding: utf-8 -*-
"""engine.accfetch — 按 accession 批量取 NCBI 核酸序列。

用途
----
「引物探针通用性检查」的参考序列原来只能上传 FASTA / 粘贴。这里补上
「填 accession → 直接取回并填进参考序列框」的入口，方便拿 GenBank 上的
不同毒株 / 分离株做通用性比对。

为什么走服务端而不是浏览器直连
------------------------------
eutils 虽然返回 `Access-Control-Allow-Origin: *`，但国内网络对
eutils.ncbi.nlm.nih.gov 的 DNS 会间歇性解析失败（见 engine/net.py 的说明）。
服务端走 `net.fetch` 有重试 + 公共 DNS 兜底；顺带能统一做批量化
（一次 efetch 多条）、磁盘缓存与体积上限。

体积上限
--------
通用性检查的对象是「同一段靶标的不同株」，病毒基因组（10–200 kb）是常态。
单条超过 3 Mb、合计超过 12 Mb 就没有意义了（浏览器逐条比对会被拖死），
所以超限的记录只回状态不回序列，并给出改用「基因序列下载」截取区段的建议。

对外契约
--------
`fetch(ids)` 返回 dict，**不抛业务异常**：

    {"ok": True, "requested": 3, "records": [
        {"accession": "NC_045512.2", "name": "...", "length": 29903,
         "seq": "ATTAAAGGTT...", "status": "ok", "cached": True},
        {"accession": "XXXX", "status": "notfound", "message": "..."}]}

records 的顺序与用户输入一致；`status ∈ ok|notfound|toolarge|error`。
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.parse

from . import net
from .platform import DATA_DIR

_EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
_TIMEOUT = 60
_BATCH = 20                 # 一次 efetch 的条数（NCBI 建议少量多次）
_MAX_IDS = 50
_MAX_LEN = 3_000_000        # 单条上限 3 Mb
_MAX_TOTAL = 12_000_000     # 单次合计上限 12 Mb
_CACHE_DIR = DATA_DIR / "acc_cache"
_CACHE_TTL = 30 * 24 * 3600   # 带版本号的记录不会变；不带版本号的 30 天后重新取一次

# 允许的形态：NC_045512.2 / MN908947.3 / gb|MN908947.3| / CM000001.1
_ACC_RE = re.compile(r"^[A-Z]{1,8}_?\d+(\.[0-9]+)?$")


class AccFetchError(Exception):
    """整体性错误（参数不合法、NCBI 不可达）。逐条问题走 records.status。"""


# ---------------------------------------------------------------- 对外入口


def normalize_ids(raw) -> list[str]:
    """把字符串 / 列表整理成去重、保序的 accession 列表。

    支持逗号、分号、空白、换行分隔，也支持直接粘贴 `gb|MN908947.3|`
    或一整行 FASTA 头（只取第一个 token）。
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw
        items: list[str] = []
        for line in text.splitlines():
            line = line.strip()
            if line.startswith(">"):
                items.append(line[1:].strip().split()[0] if line[1:].strip() else "")
            else:
                items.extend(re.split(r"[\s,;，；]+", line))
    elif isinstance(raw, (list, tuple)):
        items = [str(x) for x in raw]
    else:
        items = [str(raw)]

    out: list[str] = []
    seen: set[str] = set()
    for it in items:
        a = (it or "").strip().upper()
        if not a:
            continue
        # gb|MN908947.3| / ref|NC_045512.2|
        if a.count("|") >= 2:
            a = a.split("|")[1].strip()
        if not _ACC_RE.match(a):
            continue
        if a in seen:
            continue
        seen.add(a)
        out.append(a)
    return out


def fetch(raw_ids) -> dict:
    """取回一批 accession 的 FASTA 序列（逐条给状态）。"""
    ids = normalize_ids(raw_ids)
    if not ids:
        raise AccFetchError("没有识别到有效的 accession（例：NC_045512.2、MN908947.3）")
    if len(ids) > _MAX_IDS:
        raise AccFetchError(f"一次最多 {_MAX_IDS} 条，当前 {len(ids)} 条；请分批取回")

    records: dict[str, dict] = {}
    pending: list[str] = []

    for acc in ids:
        cached = _cache_get(acc)
        if cached:
            cached["cached"] = True
            records[acc] = cached
        else:
            pending.append(acc)

    for i in range(0, len(pending), _BATCH):
        batch = pending[i:i + _BATCH]
        try:
            got = _efetch(batch)
        except Exception as e:  # noqa: BLE001 - 逐条降级，不能因为一条坏号整批失败
            if len(batch) > 1 and _looks_like_id_error(e):
                # efetch 遇到不认识的 id 会整批回错误页 → 拆成单条重试，
                # 把真正有问题的那条标出来，其余照常返回
                for acc in batch:
                    try:
                        one = _efetch([acc])
                    except Exception as e2:  # noqa: BLE001
                        records[acc] = _err_rec(acc, e2)
                        continue
                    rec = _match(one, acc)
                    records[acc] = _judge(rec) if rec else _notfound(acc)
            else:
                for acc in batch:
                    records[acc] = _err_rec(acc, e)
            continue
        for acc in batch:
            rec = _match(got, acc)
            records[acc] = _judge(rec) if rec else _notfound(acc)

    total = 0
    out: list[dict] = []
    for acc in ids:
        rec = records.get(acc) or {"accession": acc, "status": "error", "message": "未取到"}
        if rec.get("status") == "ok":
            n = len(rec.get("seq") or "")
            total += n
            if total > _MAX_TOTAL:
                rec = {"accession": acc, "status": "toolarge", "length": n,
                       "message": f"本次累计超过 {_MAX_TOTAL // 1_000_000} Mb；"
                                  f"请分批取，或先用「基因序列下载」截取靶标区段"}
            else:
                _cache_put(acc, rec)
        out.append(rec)
    return {"ok": True, "requested": len(ids), "records": out}


# ---------------------------------------------------------------- 内部实现


def _efetch(ids: list[str]) -> dict[str, dict]:
    """一次 efetch，返回 {accession: record}（accession 含版本号）。"""
    params = {
        "db": "nuccore",
        "id": ",".join(ids),
        "rettype": "fasta",
        "retmode": "text",
        "tool": "CrossRx",
        "email": "crossrx@local",
    }
    url = _EUTILS + "?" + urllib.parse.urlencode(params)
    text = net.fetch(url, timeout=_TIMEOUT, retries=3)
    recs = _parse_fasta(text)
    if not recs and text.strip():
        # efetch 找不到 id 时会回一段纯文本（Error: ...），当成整体失败更有用
        raise RuntimeError(text.strip().splitlines()[0][:160])
    return recs


def _parse_fasta(text: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    cur_acc = None
    cur_desc = ""
    chunks: list[str] = []

    def flush():
        if cur_acc is None:
            return
        seq = "".join(chunks)
        out[cur_acc] = {"accession": cur_acc, "name": cur_desc,
                        "length": len(seq), "seq": seq, "status": "ok"}

    for line in text.splitlines():
        if line.startswith(">"):
            flush()
            head = line[1:].strip()
            parts = head.split(None, 1)
            cur_acc = (parts[0] if parts else "").upper()
            cur_desc = (parts[1].strip() if len(parts) > 1 else "")[:120]
            chunks = []
        elif cur_acc:
            s = re.sub(r"[^A-Za-z]", "", line).upper()
            if s:
                chunks.append(s)
    flush()
    return {k: v for k, v in out.items() if k}


def _match(got: dict[str, dict], want: str) -> dict | None:
    """按 accession 匹配；用户没写版本号时按主号匹配（唯一才认）。"""
    if want in got:
        return got[want]
    base = want.split(".")[0]
    hits = [v for k, v in got.items() if k.split(".")[0] == base]
    return hits[0] if len(hits) == 1 else None


def _judge(rec: dict) -> dict:
    n = len(rec.get("seq") or "")
    if n == 0:
        return {"accession": rec["accession"], "status": "error",
                "message": "取回的序列为空"}
    if n > _MAX_LEN:
        return {"accession": rec["accession"], "name": rec.get("name", ""),
                "length": n, "status": "toolarge",
                "message": f"{n:,} bp 超过单条上限 {_MAX_LEN // 1_000_000} Mb；"
                           f"通用性检查请先用「基因序列下载」取靶标区段"}
    return rec


def _notfound(acc: str) -> dict:
    return {"accession": acc, "status": "notfound",
            "message": "NCBI 没有返回这条记录（accession 拼写、版本号或所属库是否有误）"}


def _looks_like_id_error(e: Exception) -> bool:
    return "failedtounderstandid" in re.sub(r"\s+", "", str(e)).lower()


def _err_rec(acc: str, e: Exception) -> dict:
    """区分『这个号不存在』和『网络连不上』：前者给人改的机会，后者叫重试。"""
    if _looks_like_id_error(e):
        rec = _notfound(acc)
        rec["message"] = "NCBI 不认识这个 accession（拼写、版本号或所属库不对）"
        return rec
    return {"accession": acc, "status": "error", "message": _short_err(e)}


def _short_err(e: Exception) -> str:
    s = re.sub(r"\s+", " ", str(e)).strip()
    if _looks_like_id_error(e):
        return "NCBI 不认识这个 accession（拼写、版本号或所属库不对）"
    if not s:
        return "连不上 NCBI（网络或 DNS 抖动，可稍后重试）"
    return ("连不上 NCBI：" + s[:140]) if ("NCBI" not in s) else s[:160]


# ---------------------------------------------------------------- 缓存


def _cache_path(acc: str):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", acc)
    return _CACHE_DIR / (safe + ".json")


def _cache_get(acc: str) -> dict | None:
    p = _cache_path(acc)
    try:
        if not p.exists():
            return None
        d = json.loads(p.read_text(encoding="utf-8"))
        if time.time() - int(d.get("ts") or 0) > _CACHE_TTL:
            return None
        if d.get("status") == "ok" and d.get("seq") and len(d["seq"]) <= _MAX_LEN:
            d.pop("cached", None)
            return d
    except Exception:  # noqa: BLE001 - 缓存坏了就当没有
        pass
    return None


def _cache_put(acc: str, rec: dict) -> None:
    if rec.get("status") != "ok" or not rec.get("seq"):
        return
    try:
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        p = _cache_path(acc)
        tmp = str(p) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"accession": rec["accession"], "status": "ok",
                       "name": rec.get("name", ""), "length": rec.get("length"),
                       "seq": rec["seq"], "ts": int(time.time())}, f)
        os.replace(tmp, p)
    except Exception:  # noqa: BLE001 - 缓存失败不影响结果
        pass
