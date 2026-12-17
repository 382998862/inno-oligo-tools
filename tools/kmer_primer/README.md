# k-mer 引物分析（kmer_primer）

> 平台标识：`tools/kmer_primer/` ｜ 工具 ID：`kmer_primer` ｜ 接入形态：**内嵌式**（custom + iframe）

## 这是什么

原单文件应用 `kmer-引物分析工具.html`（团队内已使用），按 k-mer 长度区间滑动窗口批量计算：

- Tm / GC% / ΔG37（校准版 NN + 盐校准，口径同 `tm_calc_calibrated.py`：MFEprimer NN +
  盐校准系数 r=1.009465 + 对称性修正 sym=-1.4；默认 mv=50, dv=1.5, oligo=50nM, dntp=0.25mM）
- 发夹 ΔG、自身二聚体 ΔG（**内嵌 primer3 WASM**，参数同 `Hairpin_calculate.py` /
  `Homodimer_calculate.py` 的纯默认参数；WASM 不可用时回退本地后端 `:8765`）

带评分排序、筛选、分布图（按长度切换）、CSV 导出、ASCII 结构图示。

## 平台接入方式

`web/app.html` 是原应用的**逐字节拷贝**（只把文件名改成 ASCII，内容未动一行），
`web/workspace.html` 用 iframe 装它。**升级 = 直接覆盖 `web/app.html`**，然后把
`tool.json` 的 `version` 加一（外壳靠 `?v=` 破缓存）。

## 边界

- 计算全部发生在浏览器本地，**不产生服务端任务**，也不进「我的任务」；
  留档用应用自带的 CSV 导出。
- 图表依赖 CDN 的 Chart.js（原应用如此），离线时图表区可能空白，数值计算不受影响。
