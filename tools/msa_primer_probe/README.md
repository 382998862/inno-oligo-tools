# MSA 引物探针设计（msa_primer_probe）

> 平台标识：`tools/msa_primer_probe/` ｜ 工具 ID：`msa_primer_probe` ｜ 接入形态：**内嵌式**（custom + iframe）

## 这是什么

原单文件应用 `msa-引物探针设计工具.html`：导入多重比对（FASTA，含 gap，可载入示例），
设定反应体系（Tm 与 `tm_calc_calibrated.py` 同口径）与筛选参数后**开始设计**：

- 保守区概览（灰=可设计保守区 · 红线=gap 密度 · 蓝框=当前选中扩增子）
- 比对视图·引物位置（滚轮/Shift+滚轮/拖拽平移，突出不一致碱基）
- 设计结果表（导出 CSV）＋ 简并展开·逐条参数（F / Probe / R 同时展开，
  每条真实序列独立计算 Tm / GC% / ΔG37 / 发夹 / 自二聚）＋ 方案详情

## 平台接入方式

`web/app.html` 是原应用的逐字节拷贝（仅文件名改为 ASCII）；升级 = 覆盖该文件 +
`tool.json` 的 `version` 加一（外壳靠 `?v=` 破缓存）。

## 边界

浏览器本地计算，**不产生服务端任务**；留档用应用自带的 CSV 导出。完全自包含，无外部依赖。
