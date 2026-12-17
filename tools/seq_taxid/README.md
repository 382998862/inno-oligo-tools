# 序列物种基因识别（seq_taxid）

> 平台标识：`tools/seq_taxid/` ｜ 工具 ID：`seq_taxid` ｜ 接入形态：**任务型**（自有页面 + 服务端任务）

## 这是什么

把一段核酸序列定位到参考基因组上，回答「它落在哪个物种 / 哪个基因上」：

- **输入**：DNA 序列（FASTA 或纯序列，≤5 条逐条比对；内置示例 = 人类 TP53 片段）
- **比对**：**服务端**调 EBI Job Dispatcher `ncbiblast`（即 NCBI BLAST+ blastn，库为 ENA/EMBL 镜像）
  → 轮询状态 → 取文本结果 → 解析 Top 命中（物种 / TaxID / 覆盖率 / 一致性 / E 值）
- **注释**：NCBI E-utilities —— esummary（25 条/请求）取 organism/taxid/strain，
  efetch `rettype=ft`（5 条/请求）取特征表，用 Sbjct 区间与 gene/CDS 求交集**精确定位基因**
- **产出**：报告页命中表 + 导出 CSV + 回看原始 BLAST 输出

## 为什么是「任务型」而不是浏览器直连

BLAST 慢（实测 30 秒 ~ 10 分钟，取决于 EBI 队列）。浏览器直连版一关页面结果就没了；
任务型把任务挂在「我的任务」里：**提交后可以走人，回来点「查看报告」**。
配置页右上角仍保留「↗ 浏览器直连版」（原单文件应用，适合临时快速试），两者互不影响。

## 结果展示（与线下单机版对齐）

报告页刻意与单文件版**用同一套展示口径** —— 同一个任务，在线下和云上看到的东西要对得上：

| 位置 | 展示 |
|---|---|
| 顶部 KPI | Top1 物种 · Top1 基因/注释 · Top1 一致性（含 identities 分数，如 `100%(142/142)`） · 涉及物种数 |
| 每条序列 | 区块标题：`「序列名」（201 nt）· 库 em_hum · 20 命中` |
| 命中表 | `# / 物种 / 基因·注释 / Accession（链到 NCBI）/ 描述 / 覆盖率 / 一致性（彩色徽章 + n/d）/ E 值 / Bits / NCBI 注释` |
| 一致性配色 | ≥99% 绿 · ≥95% 蓝 · ≥90% 琥珀 · 其余灰（阈值取自原工具 `identBadge()`） |
| 行内下钻 | 点任意一行 → `accession + 覆盖率/一致性/E 值 pill + 定义行 + 该命中自身的比对文本`（深色块） |
| E 值格式 | `2e-65` / `0.0` / `0.50`（照搬原工具 `fmtE()`） |
| 导出 | `⬇ 导出 CSV`（列序同 JS/perl 版）· `查看原始 BLAST 输出` |

下钻用的比对文本由**服务端按命中切好**（`parse_blast()` 给每条命中留 `raw`：
Score / Identities / Query / Sbjct 四类行，单条最多 80 行），所以点开就能看，
不必让用户去翻整份原始输出 —— 这一点与原工具的 `h.raw` 完全一致。

## 实现要点

- **网络 I/O 全部在 `asyncio.to_thread` 里跑**：绝不能在事件循环里阻塞，否则一次 10 分钟的
  BLAST 会把整个平台的 HTTP 服务卡死。
- **公共服务的网络抖动不当失败**：`_get_retry()` 退避重试（EBI 状态查询实测会 read timeout），
  4xx 直接抛（参数问题重试无意义）；注释阶段失败只丢注释，不影响比对结果。
- **HTTP 错误要把服务端说明带出来**：EBI 的 `<description>` 会被解析成人类可读消息
  （否则只看到 "HTTP 400"，用户没法自助排查）。
- **库名必须用 EBI 的合法取值**（`em_all / em_vrl / em_hum / ...`）：写错直接被判 400。
- 原始 BLAST 输出按序列落盘（`raw_1.txt`…），报告页通过 `x/raw?seq=N` 回看，不用重跑。

## 自检

    PYTHONPATH=. ./.venv/Scripts/python.exe tools/seq_taxid/adapter.py     # 解析器自检
    ./.venv/Scripts/python.exe _e2e_seq_taxid.py                          # 真跑一次（需外网，约 1–10 分钟）
