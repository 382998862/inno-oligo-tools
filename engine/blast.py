# -*- coding: utf-8 -*-
"""
engine.blast — NCBI BLAST URL API 客户端 + 离线 mock 通道。

真实通道(BlastClient)
---------------------
BLAST URL API 三阶段：PUT 提交拿 RID -> GET 轮询状态 -> GET 取 XML。
官方限速：无 API key 约 3 qps / 提交间隔建议 >= 10s；RID 轮询建议 >= 30s。
API key 提升到 10 qps。本模块把限速责任交给 worker（按 RunParams 的
submit_gap / poll_interval 控制），client 本身只做单次 HTTP 操作。
参数名遵循 ncbi.github.io/blast-cloud/dev/api.html；数据库名（nt 等）
与 entrez_query 语法（txid[ORGN:exp]）遵循 NCBI 官方约定。

mock 通道(MockBlast)
--------------------
不联网，为每个 (oligo, layer, target) 生成确定性 QueryResult，
用于：UI 全流程演示、几何判定的离线演示、坐标自检不依赖网络。
Mock 结果刻意覆盖 signal_chain / primer_pair / none 三档，
并保证 demo 靶标“近缘层”出命中、“宿主层”全空，便于肉眼核对报告语义。
"""
from __future__ import annotations

import re
import time
import urllib.error
import urllib.parse
import urllib.request

from . import net
from .models import (
    CH_MOCK, CH_NCBI, Hit, Hsp, QueryResult, TaxonTarget, TargetLayer,
)

UA = "Mozilla/5.0 (CrossRx-assessment/1.0; python-urllib)"
_TIMEOUT = 60


class _HttpError(Exception):
    """BLAST 请求异常。retryable=False 表示重试无意义（如 HTTP 4xx）。"""

    def __init__(self, message: str, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


class BlastClient:
    """NCBI BLAST URL API 客户端。线程安全（每次调用独立连接）。"""

    def __init__(self, base_url: str, api_key: str = ""):
        self.base_url = base_url
        self.api_key = (api_key or "").strip()

    # ---------------- 提交 ----------------
    def submit(self, seq: str, database: str, entrez_query: str,
               expect: float = 1000.0, word_size: int = 7,
               hitlist_size: int = 200, megablast: bool = False) -> tuple[str, int]:
        """提交一次 blastn，返回 (RID, RTOE)。失败抛 _HttpError。"""
        form = {
            "CMD": "Put",
            "PROGRAM": "blastn",
            "DATABASE": database,
            "QUERY": f">query\n{seq}\n",
            "ENTREZ_QUERY": entrez_query,
            "EXPECT": str(expect),
            "WORD_SIZE": str(int(word_size)),
            "HITLIST_SIZE": str(int(hitlist_size)),
            "MEGABLAST": "F" if not megablast else "T",
            "FILTER": "F",              # 引物短序列不做过低复杂度过滤
            "FORMAT_TYPE": "XML",
            "NUM_OVERVIEW": "0",
            "DESCRIPTIONS": str(int(hitlist_size)),
            "ALIGNMENTS": str(int(hitlist_size)),
        }
        if self.api_key:
            form["api_key"] = self.api_key
        body = urllib.parse.urlencode(form).encode("utf-8")
        html = self._req(self.base_url, data=body,
                         headers={"Content-Type": "application/x-www-form-urlencoded"})
        rid, rtoe = _extract_rid(html)
        if not rid:
            raise _HttpError("提交响应中未解析到 RID（页面可能改版或被拒）")
        return rid, rtoe

    # ---------------- 轮询 ----------------
    def poll(self, rid: str) -> str:
        """返回状态字符串：WAITING / READY / UNKNOWN / ERROR..."""
        url = f"{self.base_url}?CMD=Get&RID={rid}&FORMAT_TYPE=Text"
        text = self._req(url)
        # 注意：NCBI 返回的行首带缩进制表符（"\tStatus=READY"）且包裹在 HTML 注释中，
        # 必须先 strip 再判断 —— 否则永远匹配不到，任务全被误判为 UNKNOWN。
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("Status="):
                return s.split("=", 1)[1].strip()
        return "UNKNOWN"

    # ---------------- 取结果 ----------------
    def fetch_xml(self, rid: str) -> str:
        url = f"{self.base_url}?CMD=Get&RID={rid}&FORMAT_TYPE=XML"
        return self._req(url)

    def _req(self, url: str, data: bytes | None = None,
             headers: dict | None = None) -> str:
        """单次 HTTP，交给 engine.net 做重试 + DNS 兜底（抗运营商 DNS 抖动）。"""
        hdr = {}
        if self.api_key:
            hdr["X-BLAST-API-KEY"] = self.api_key
        if headers:
            hdr.update(headers)
        try:
            return net.fetch(url, data=data, headers=hdr, timeout=_TIMEOUT)
        except net.NetError as e:
            raise _HttpError(f"网络错误: {e}", retryable=e.retryable) from e


def _extract_rid(html: str) -> tuple[str, int]:
    """从提交返回页解析 RID 与 RTOE（BLAST 返回 HTML 但字段是明文）。"""
    import re
    rid = ""
    m = re.search(r"RID\s*=\s*['\"]?([A-Z0-9-]+)['\"]?", html)
    if m:
        rid = m.group(1)
    rtoe = 0
    m = re.search(r"RTOE\s*=\s*['\"]?(\d+)['\"]?", html)
    if m:
        rtoe = int(m.group(1))
    if not rid:  # 老式页面 RID= 在 <input> value 中
        m = re.search(r'name="RID"[^>]*value="([A-Z0-9-]+)"', html)
        if m:
            rid = m.group(1)
    return rid, rtoe


# ================================================================ Mock 通道


def _mk_hsp(s_lo: int, s_hi: int, dir_plus: bool, mm_total: int = 0,
            mm_3end: int = 0, last_base_ok: bool = True,
            covers_3end: bool = True, identity: float = 1.0) -> Hsp:
    lo, hi = min(s_lo, s_hi), max(s_lo, s_hi)
    return Hsp(
        accession="", s_lo=lo, s_hi=hi, dir_plus=dir_plus,
        anchor3=hi if dir_plus else lo,
        mm_total=mm_total, mm_3end=mm_3end,
        last_base_ok=last_base_ok, covers_3end=covers_3end,
        identity=identity, evalue=1e-8,
    )


class MockBlast:
    """离线确定性结果生成器（演示/自检）。命中档位由 group 决定：
      PaBV-1-1 系 -> chain；PaBV-1-2 系 -> pair；其余 -> md5(group) 稳定三选一
      layer 为宿主(非近缘)层: 全部 none（演示干净背景）
    关键模拟约定：
      * 同一 (group, taxon) 的 F/R/P 三条检索命中【同一批 accession / hit_def】——
        真实 BLAST 中它们查同一物种库、落同一 subject 分子，判定引擎恰恰是按
        accession 成对枚举的；若 mock 每条角色给不同 accession（历史缺陷），
        演示将永远判不出扩增子（全部 none）。
      * chain 档刻意构造【同属多物种】+【同物种双 isolate】：演示“属级检索、
        命中拆到物种级展示”的甲+ 语义：
          sp.1 两个 isolate accession（isolate A / strain B，hit_def 前 40 字符
          不同 => judge 去冗余不会合并；但 make_species_key 归并为同一物种）;
          sp.2 独立一个 accession。sp.1 探针齐备(chain)，sp.2 探针不齐(pair)。
      * hit_def 用虚构学名（Mock-{属名词干} {种序号} ...），刻意不与真实分类
        （如 Psittaciform N orthobornavirus）混淆。
    """

    def submit(self, seq: str, database: str, entrez_query: str, **kw) -> tuple[str, int]:
        rid = f"MOCK-{int(time.time() * 1000)}-{abs(hash(seq + entrez_query)) % 999999}"
        return rid, 30

    def poll(self, rid: str) -> str:
        return "READY"   # mock 立即可取

    def fetch_xml(self, rid: str) -> str:
        return ""        # mock 不走 XML（result 由 make_result 直接构造）

    def make_result(self, oligo_id: str, seq_len: int, layer: TargetLayer,
                    taxon: TaxonTarget, group: str, role: str) -> QueryResult:
        qr = QueryResult(oligo_id=oligo_id, layer_id=layer.id,
                         target_id=taxon.id, db="nt(demo)", fetched_at=_now())
        is_near = ("近缘" in layer.name) or layer.id.upper().startswith("R2")
        if not is_near:
            return qr  # 宿主层无命中（演示干净背景）

        mode = self._mode_for(group)
        if mode == "none":
            return qr

        stem = _demo_stem(taxon.label)
        # subjects: (acc 后缀, hit_def, 探针 minus anchor3 位置)
        # 几何约定（与 judge 的 plus/minus 判定一致）：
        #   F: plus  结合 100..(100+Lf-1), anchor3 = 100+Lf-1
        #   R: minus 结合 250..(250+Lr-1), anchor3 = 250
        #   est_amp = 250 - anchor3(F) + Lf = 151（与引物长度无关）
        #   P 落在 170 -> 扩增子内 => 探针齐备；P 落在 600 -> 扩增子外 => 探针不齐
        if mode == "chain":
            subjects = [
                (f"{stem}_1a", f"Mock-{stem} 1 isolate A, complete genome", 170),
                (f"{stem}_1b", f"Mock-{stem} 1 strain B, complete genome", 170),
                (f"{stem}_2",  f"Mock-{stem} 2 strain C, complete genome", 600),
            ]
        else:  # pair
            subjects = [
                (f"{stem}_3", f"Mock-{stem} 3 isolate C, complete genome", 600),
            ]

        qr.hits = []
        for tag, defn, p_at in subjects:
            acc = f"mock_{tag}"
            if role == "F":
                qr.hits.append(self._hit(acc, defn, plus=True, at=100, seq_len=seq_len))
            elif role == "R":
                qr.hits.append(self._hit(acc, defn, plus=False, at=250, seq_len=seq_len))
            else:  # P
                qr.hits.append(self._hit(acc, defn, plus=False, at=p_at, seq_len=seq_len))
        return qr

    def _mode_for(self, group: str) -> str:
        if _demo_chain_group(group):
            return "chain"
        if _demo_pair_group(group):
            return "pair"
        # str hash() 每次进程随机化（PYTHONHASHSEED）-> 演示不可复现；
        # 用 md5 稳定映射保证同一 group 每次运行结论一致。
        digest = _md5(group)
        return ("chain", "pair", "none")[digest % 3]

    def _hit(self, acc: str, defn: str, plus: bool, at: int, seq_len: int) -> Hit:
        # plus 命中: 区间 [at, at+len-1]；minus 命中: 反链，anchor3=at
        if plus:
            hsp = _mk_hsp(at, at + seq_len - 1, True)
        else:
            hsp = _mk_hsp(at, at + seq_len - 1, False)  # anchor3 = at
        return Hit(accession=acc, hit_def=defn, hsps=[hsp])


def _demo_stem(label: str) -> str:
    """从靶标 label 取首个 ASCII 词作演示属名词干（如 'Orthobornavirus(示例)' -> 'Orthobornavirus'）。"""
    m = re.search(r"[A-Za-z][A-Za-z0-9]*", label or "")
    return m.group(0) if m else "Genus"


def _md5(s: str) -> int:
    import hashlib
    return hashlib.md5(s.encode("utf-8")).digest()[0]


def _demo_chain_group(g: str) -> bool:
    return g.strip().lower().startswith(("pabv-1-1", "demo1", "组1")) or g in ("PaBV-1-1", "A")


def _demo_pair_group(g: str) -> bool:
    return g.strip().lower().startswith(("pabv-1-2", "demo2", "组2")) or g in ("PaBV-1-2", "B")


def _now() -> str:
    import datetime as dt
    return dt.datetime.now().isoformat(timespec="seconds")


def make_client(channel: str, params) -> BlastClient | MockBlast:
    if channel == CH_MOCK:
        return MockBlast()
    return BlastClient(base_url=params.base_url, api_key=params.api_key)
