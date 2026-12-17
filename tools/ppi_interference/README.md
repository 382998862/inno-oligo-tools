# 引物探针干扰分析（ppi_interference）

> 平台标识：`tools/ppi_interference/` ｜ 工具 ID：`ppi_interference` ｜ 接入形态：**内嵌式**（custom + iframe）

## 这是什么

原单文件应用 `ppi-引物探针干扰分析工具.html`（PPI · 3'EndBadness）：
分析**引物/探针两两之间**在 3' 端可能形成的二聚体干扰。

- **输入**：粘贴或上传序列（`.fa/.fasta/.txt/.tsv/.csv/.xls`），可载入示例数据；
  引物与探针都可参与两两比较；同一条序列（不同名）自动去重（与 perl 按 sequence 为 key
  的行为一致，保留最后一个 id）；自身与自身不比较。
- **算法**（与 Linux 版 `sub.get_3EndBadness.pl` + `sub.badness.reverse_complementary.mismatch2.py`
  完全一致）：对每对序列取反向互补，动态规划寻找允许 ≤N 个错配（默认 2）的最长公共子串，

  `badness = P × 2^len ÷ ((d1+1) × (d2+1))`

  其中 len 为反向互补匹配长度，d1/d2 为匹配区到两侧 3' 末端的距离，
  末端权重 P：两端都顶到 3' 末端 =100，仅一端 =10，其余 =1。
  输出过滤 `badness > 10`（四舍五入 2 位后比较，与 perl 一致），按 badness 降序。
- **风险等级**（源自 MultiPrime 文献阈值）：`log10(badness) ≥ 3.5` 高风险；
  `3 ≤ log10 < 3.5` 中风险；`< 3` 低风险。
- **结果**：sub_rev / rev.len / rev.d1 / rev.d2；展开行可看**二聚体比对图**
  （下游引物按 3'→5' 逆序展示与上游互补配对，红色错配，`|` 完全匹配、
  `|` G-T/A-G 摆动配对，行首缩进为悬垂区）。
- **导出**：`.xls`（与 perl 输出同格式）、复制结果。
- **容错**：序列含 N 等非 ACGT 碱基时按不同碱基处理（perl/py 版遇 N 会报错，本工具已容错）。

## 平台接入方式

`web/app.html` 是原应用的逐字节拷贝（md5 与原文件一致，仅文件名改为 ASCII）；
升级 = 覆盖该文件 + `tool.json` 的 `version` 加一（外壳靠 `?v=` 破缓存）。

## 边界

纯前端单文件，**数据不出本机、不产生服务端任务**；留档用应用自带的导出功能。
完全自包含，无外部依赖。
