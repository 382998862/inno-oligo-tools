# -*- coding: utf-8 -*-
"""
engine.seqfetch — 按需取 NCBI 模板序列片段（截图谱详情"完整模板行"用）。

为什么需要
----------
blastn 只返回**引物结合区**的对齐文本（Hsp_qseq/Hsp_hseq），
引物之间的间隔区碱基不在结果里。要显示"完整模板序列"，必须按 accession 回 NCBI 取。

做法
----
用 efetch nuccore + `seq_start/seq_stop/strand`，**只取需要的区间**（通常一两百 bp），
不下载整条基因组。结果按 `{acc}_{start}_{end}_{strand}` 落盘缓存于 data/seq/，
同一条序列再次点击时零请求。

失败一律降级（返回空串），由调用方决定如何提示 —— 不影响其它功能。
"""
from __future__ import annotations

import os
import urllib.parse

from . import net

_EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
_TIMEOUT = 60


def fetch_segment(accession: str, start: int, end: int,
                  strand: int = 1, cache_dir: str | None = None) -> str:
    """返回该 accession 在 [start, end]（1-based，含端点）上的正链序列片段。

    失败返回 ""（不抛异常）。命中缓存则不发请求。
    """
    if not accession or start <= 0 or end < start:
        return ""
    key = f"{accession}_{start}_{end}_{strand}"

    if cache_dir:
        path = os.path.join(cache_dir, key + ".txt")
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    cached = f.read().strip()
                if cached:
                    return cached
            except Exception:
                pass

    params = {
        "db": "nuccore", "id": accession, "rettype": "fasta", "retmode": "text",
        "seq_start": str(int(start)), "seq_stop": str(int(end)), "strand": str(int(strand)),
        "tool": "CrossRx", "email": "crossrx@local",
    }
    url = f"{_EUTILS}/efetch.fcgi?" + urllib.parse.urlencode(params)
    try:
        raw = net.fetch(url, timeout=_TIMEOUT, retries=3)
    except Exception:
        return ""

    seq = "".join(line.strip() for line in raw.splitlines() if not line.startswith(">")).upper()
    seq = "".join(c for c in seq if c in "ACGTN")

    if seq and cache_dir:
        try:
            os.makedirs(cache_dir, exist_ok=True)
            tmp = os.path.join(cache_dir, key + ".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(seq)
            os.replace(tmp, os.path.join(cache_dir, key + ".txt"))
        except Exception:
            pass
    return seq
