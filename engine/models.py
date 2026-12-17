# -*- coding: utf-8 -*-
"""
engine.models — 共享数据模型与枚举。

所有模块（parse / judge / store / worker / server）都依赖本文件定义的数据契约。
数据语义尽量贴近 V1.1 方案文档，字段名与报告表头一一对应，便于追溯。
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import uuid as _uuid


# ---------------------------------------------------------------- 常量枚举
ROLE_F = "F"
ROLE_R = "R"
ROLE_P = "P"
VALID_ROLES = (ROLE_F, ROLE_R, ROLE_P)
ROLE_LABEL = {ROLE_F: "正向引物", ROLE_R: "反向引物", ROLE_P: "水解探针"}

CH_NCBI = "ncbi"   # 真实 NCBI BLAST URL API
CH_MOCK = "mock"   # 本地确定性 mock（演示 / 自检），不联网

# job 状态机: queued -> submitting -> submitted -> polling -> done
#             任一步可 -> error；暂停只影响 queued/submitted/polling 的推进
ST_QUEUED = "queued"
ST_SUBMITTING = "submitting"
ST_SUBMITTED = "submitted"   # 已拿 RID，等待到可轮询时间
ST_POLLING = "polling"
ST_DONE = "done"
ST_ERROR = "error"

# 判定结论（report 矩阵单元）
VD_NONE = "none"          # 该靶标上无成对扩增
VD_PAIR = "primer_pair"   # 引物对可扩增（染料/熔解通道即构成信号）
VD_CHAIN = "signal_chain" # F/R/P 三者齐备（水解探针通道的潜在交叉信号）

VERDICT_META = {
    VD_NONE:  {"label": "无成对扩增", "level": 0},
    VD_PAIR:  {"label": "引物对可扩增", "level": 1},
    VD_CHAIN: {"label": "F/R/P 信号链齐备", "level": 2},
}

# 默认检索/判定参数（B 级工程值；依据与免责见 README 与报告脚注）
DEFAULTS = {
    "database": "nt",          # 参考库；可换 refseq_genomic 等（NCBI 库名）
    "word_size": 7,            # 短序列必须 < 默认 11（Primer-BLAST 同款策略）
    "expect": 1000.0,          # 短序列需大幅放宽（Primer-BLAST 用 30000 量级，可自行调）
    "hitlist_size": 200,
    "megablast": False,        # 短序列不用 megablast
    "amp_min": 60,             # 扩增子跨距近似值下界（按你的设计长度填）
    "amp_max": 600,            # 上界
    # ---- 判定阈值：上游引物 F/R（同时决定 judge 成对扩增与下钻"合格序列"筛选）----
    "mm_total_max": 3,         # 引物命中允许总错配数上限（B 级）
    "mm_3end_max": 2,          # 引物 3' 端 5 nt 内允许错配数上限（B 级）
    "gap_max": 1,              # 引物对齐允许的 GAP 列数上限（B 级；0 = 不允许任何 gap）
    "require_last_base": True, # 引物 3' 末端碱基必须配对（B 级）
    # ---- 判定阈值：探针 P（独立于引物；探针不延伸，故不适用"末端必须配对"）----
    "probe_mm_total_max": 3,   # 探针命中允许总错配数上限（B 级）
    "probe_mm_3end_max": 2,    # 探针 3' 端 5 nt 内允许错配数上限（B 级）
    "probe_gap_max": 1,        # 探针对齐允许的 GAP 列数上限（B 级）
    "poll_interval": 30,       # RID 轮询最小间隔（秒）。NCBI 建议 >= 30
    "submit_gap": 10,          # 两次提交最小间隔（秒）。无 key 时官方建议 >= 10
    "api_key": "",
    "base_url": "https://blast.ncbi.nlm.nih.gov/blast/Blast.cgi",
}

# ---------------------------------------------------------------- 领域对象


@dataclasses.dataclass
class Oligo:
    """一条寡核苷酸。note 可标注 5'/3' 修饰（不参与比对计算）。"""
    id: str
    group: str        # 组名，如 "PaBV-1-1"
    role: str         # F / R / P
    seq: str
    note: str = ""
    channel_probe: bool = True   # 该组是否为水解探针法通道（决定三要件判读）

    @property
    def is_probe(self) -> bool:
        return self.role == ROLE_P

    def validate(self) -> list[str]:
        """返回问题列表；空列表 = 可提交。只做本地语法校验，不做生物校验。"""
        errs = []
        if not self.group.strip():
            errs.append(f"{self.id}: 组名不能为空")
        if self.role not in VALID_ROLES:
            errs.append(f"{self.id}: role 必须是 F/R/P")
        s = self.seq.upper().replace("U", "T").strip()
        if not s:
            errs.append(f"{self.id} ({self.group}-{self.role}): 序列为空")
        elif not all(c in "ACGT" for c in s):
            bad = sorted({c for c in s if c not in "ACGT"})
            errs.append(f"{self.id}: 含非 ACGT 字符 {bad}（IUPAC 简并碱基/修饰需单独说明，不进比对）")
        elif len(s) < 12:
            errs.append(f"{self.id}: 序列过短({len(s)}nt)，blastn 短序列检索不可靠")
        elif len(s) > 60:
            errs.append(f"{self.id}: 序列过长({len(s)}nt)，请核对是否整段 ORF 而非寡核苷酸")
        return errs


@dataclasses.dataclass
class TaxonTarget:
    """一个物种/分类节点检索目标。txid 需用户按 NCBI Taxonomy 核验。"""
    id: str
    label: str      # 展示名，如 "Psittaciformes 鹦鹉目"
    txid: int


@dataclasses.dataclass
class TargetLayer:
    """一轮检索层：V1.1 的 R2 近缘病毒 / R3 宿主 等。层内 txid 逐个独立成 job。"""
    id: str
    name: str                    # 层名
    taxons: list[TaxonTarget]
    # 层是否用 [ORGN:exp] 展开后代；默认展开（覆盖近缘属下全部收录种）
    expand_subtree: bool = True


@dataclasses.dataclass
class RunParams:
    """全局检索/判定参数。字段即 DEFAULTS 键的超集。"""
    database: str = DEFAULTS["database"]
    word_size: int = DEFAULTS["word_size"]
    expect: float = DEFAULTS["expect"]
    hitlist_size: int = DEFAULTS["hitlist_size"]
    megablast: bool = DEFAULTS["megablast"]
    amp_min: int = DEFAULTS["amp_min"]
    amp_max: int = DEFAULTS["amp_max"]
    mm_total_max: int = DEFAULTS["mm_total_max"]
    mm_3end_max: int = DEFAULTS["mm_3end_max"]
    gap_max: int = DEFAULTS["gap_max"]
    require_last_base: bool = DEFAULTS["require_last_base"]
    probe_mm_total_max: int = DEFAULTS["probe_mm_total_max"]
    probe_mm_3end_max: int = DEFAULTS["probe_mm_3end_max"]
    probe_gap_max: int = DEFAULTS["probe_gap_max"]
    poll_interval: int = DEFAULTS["poll_interval"]
    submit_gap: int = DEFAULTS["submit_gap"]
    api_key: str = DEFAULTS["api_key"]
    base_url: str = DEFAULTS["base_url"]

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)

    def limits(self, is_probe: bool) -> dict:
        """按角色取判定阈值：引物 F/R 与探针 P 各一套，互不影响。

        返回 {"mm_total", "mm_3end", "gap", "require_last_base"}。
        探针不延伸，因此 require_last_base 恒为 False（不套用引物的末端配对规则）。
        """
        if is_probe:
            return {"mm_total": self.probe_mm_total_max,
                    "mm_3end": self.probe_mm_3end_max,
                    "gap": self.probe_gap_max,
                    "require_last_base": False}
        return {"mm_total": self.mm_total_max,
                "mm_3end": self.mm_3end_max,
                "gap": self.gap_max,
                "require_last_base": self.require_last_base}

    @classmethod
    def from_dict(cls, d: dict) -> "RunParams":
        field_names = {f.name for f in dataclasses.fields(cls)}
        ok = {k: v for k, v in (d or {}).items() if k in field_names}
        return cls(**ok)


# ---------------------------------------------------------------- 命中模型

@dataclasses.dataclass
class Hsp:
    """单条 HSP，已换算到 subject 正链坐标。所有坐标 1-based、含端点。

    dir_plus=True  : 引物 5'→3' 与 subject 正链同向（正向命中），3' 端在坐标大端
    dir_plus=False : 引物以反向互补结合，3' 端在正链坐标小端
    anchor3        : 引物 3' 端在正链上的投影坐标
    mm_total       : 全长错配数（不含 gap 悬空；同一位置重复计数按列计）
    mm_3end        : 3' 端 5 个有效比对列内的错配数
    last_base_ok   : 3' 末端列配对（False 表示末端错配或悬空）
    covers_3end    : HSP 是否覆盖到引物 3' 端（不覆盖则延伸无从谈起）
    qseq/hseq      : 对齐文本（含 gap '-'），等长；qseq 按 query 5'->3' 书写。
                     逐位点可视化（模板实际碱基、错配着色）依赖这两列。
    """
    accession: str
    s_lo: int
    s_hi: int
    dir_plus: bool
    anchor3: int
    mm_total: int
    mm_3end: int
    last_base_ok: bool
    covers_3end: bool
    identity: float      # 0..1
    evalue: float
    midline: str = ""    # 原始比对中线（'|' 匹配 / ' ' 错配；gap 列不参与）
    qseq: str = ""       # 引物(query)对齐文本（逐位点可视化用；旧数据可能为空）
    hseq: str = ""       # 模板(subject)对齐文本（逐位点可视化用；旧数据可能为空）

    @property
    def s_span(self) -> int:
        return self.s_hi - self.s_lo + 1

    @property
    def n_gap(self) -> int:
        """对齐文本里的 GAP 列数（qseq / hseq 任一侧为 '-' 记一列）。

        与 mm_total（错配）是**两条独立轴**：mm_total 只统计有效比对列上的
        碱基替换，GAP 悬空不计入。旧数据若没有 qseq/hseq（早期版本未落盘），
        返回 0 表示"无从判定"，不会误判为不合格。
        """
        q, h = self.qseq or "", self.hseq or ""
        if not q or not h:
            return 0
        return max(q.count("-"), h.count("-"))


@dataclasses.dataclass
class Hit:
    """一条 query 对一个 subject(accession) 的全部 HSP。"""
    accession: str
    hit_def: str
    hsps: list[Hsp]


@dataclasses.dataclass
class QueryResult:
    """一条 oligo × 一个靶标的一次 BLAST 返回（parsed）。"""
    oligo_id: str
    layer_id: str
    target_id: str
    program: str = ""
    db: str = ""                 # BlastOutput_db
    db_len: int = 0              # 库规模（statistics db-len）
    hits: list[Hit] = dataclasses.field(default_factory=list)
    raw_error: str = ""          # 非空表示本次检索失败/无可用结果
    fetched_at: str = ""         # ISO 时间戳（证据追溯字段）


# ---------------------------------------------------------------- 判定结果

@dataclasses.dataclass
class AmpliconCandidate:
    """一组潜在交叉扩增候选（几何成立）。"""
    accession: str
    hit_def: str
    plus_oligo: str        # 以正链方向命中的那条引物 id（F 或 R）
    minus_oligo: str       # 反向命中引物 id
    amp_span_est: int      # 扩增子跨距近似值（详见 judge 注释）
    plus_hsp: Hsp | None = None
    minus_hsp: Hsp | None = None
    probe_ok: bool = False       # 探针信号链是否齐备
    probe_hsp: Hsp | None = None
    note: str = ""


@dataclasses.dataclass
class GroupTargetVerdict:
    """报告矩阵单元：一个组 × 一个靶标 的综合判定。"""
    group: str
    layer_id: str
    target_id: str
    target_label: str
    verdict: str = VD_NONE
    candidates: list[AmpliconCandidate] = dataclasses.field(default_factory=list)
    dedup_note: str = ""       # 去冗余说明（同一毒株多 accession 合并）
    needs_wetlab: bool = False # verdict>=PAIR 且判据为 B 级 -> 建议进湿实验矩阵
    summary: str = ""


# ---------------------------------------------------------------- 任务模型

@dataclasses.dataclass
class Job:
    """单个检索任务 = 1 条 oligo × 1 个靶标。RID 落盘即证据。"""
    job_id: str
    oligo_id: str
    group: str
    role: str
    layer_id: str
    target_id: str
    target_label: str
    seq: str
    status: str = ST_QUEUED
    rid: str = ""
    rtoe: int = 0                 # RTOE 秒
    created_at: str = ""
    submitted_at: str = ""
    last_poll_at: str = ""
    finished_at: str = ""
    error: str = ""
    retries: int = 0              # 提交/轮询失败的可重试计数（网络抖动兜底）
    result: QueryResult | None = None

    @classmethod
    def new(cls, oligo: Oligo, layer: TargetLayer, taxon: TaxonTarget) -> "Job":
        now = _dt.datetime.now().isoformat(timespec="seconds")
        return cls(
            job_id=_uuid.uuid4().hex[:12],
            oligo_id=oligo.id, group=oligo.group, role=oligo.role,
            layer_id=layer.id, target_id=taxon.id, target_label=f"{taxon.label} (txid {taxon.txid})",
            seq=oligo.seq, created_at=now,
        )

    def to_jsonable(self) -> dict:
        d = dataclasses.asdict(self)
        d["result"] = None if self.result is None else _result_to_dict(self.result)
        return d

    @classmethod
    def from_jsonable(cls, d: dict) -> "Job":
        r = d.pop("result", None)
        field_names = {f.name for f in dataclasses.fields(cls)}
        job = cls(**{k: v for k, v in d.items() if k in field_names})
        job.result = None if r is None else _result_from_dict(r)
        return job


def _result_to_dict(qr: QueryResult) -> dict:
    return {
        "oligo_id": qr.oligo_id, "layer_id": qr.layer_id, "target_id": qr.target_id,
        "program": qr.program, "db": qr.db, "db_len": qr.db_len,
        "raw_error": qr.raw_error, "fetched_at": qr.fetched_at,
        "hits": [
            {"accession": h.accession, "hit_def": h.hit_def,
             "hsps": [dataclasses.asdict(x) for x in h.hsps]}
            for h in qr.hits
        ],
    }


def _result_from_dict(d: dict) -> QueryResult:
    return QueryResult(
        oligo_id=d.get("oligo_id", ""), layer_id=d.get("layer_id", ""),
        target_id=d.get("target_id", ""), program=d.get("program", ""),
        db=d.get("db", ""), db_len=d.get("db_len", 0),
        raw_error=d.get("raw_error", ""), fetched_at=d.get("fetched_at", ""),
        hits=[
            Hit(accession=h["accession"], hit_def=h.get("hit_def", ""),
                hsps=[Hsp(**x) for x in h.get("hsps", [])])
            for h in d.get("hits", [])
        ],
    )


def now_iso() -> str:
    return _dt.datetime.now().isoformat(timespec="seconds")
