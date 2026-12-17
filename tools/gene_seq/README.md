# 基因序列下载（gene_seq）

输入 **物种 TaxID** → 下载整基因组 FASTA；再加上**基因名称** → 定位 NCBI Gene 注释 → 下载该基因的序列。

支持三种产物、整基因组，以及一条 accession 兜底路径：

| 类型 | 取法 | 用途 |
|---|---|---|
| 整基因组（v1.1.0） | Datasets `genome/taxon/{taxid}/dataset_report` 选组装 → `genome/accession/{acc}/sequence_reports` 拿序列清单 → `efetch` 全部记录拼多记录 FASTA | 本地库、全基因组比对、找未注释基因 |
| 基因组区段（默认） | `esummary` 的 `genomicinfo` 拿坐标 → `efetch` 区间 | 引物 / 扩增子 / 含内含子 |
| CDS | 找 RefSeq `NM_`/`XM_` → `rettype=fasta_cds_na` | 表达载体、翻译 |
| 转录本 | `rettype=fasta` on RefSeq | 剪接异构体、UTR |
| accession 直取 | `efetch db=nuccore id=<acc>` | 没有 Gene 注释的物种、线粒体基因 |

## 整基因组（v1.1.0）

- 列表：`GET api.ncbi.nlm.nih.gov/datasets/v2alpha/genome/taxon/{taxid}/dataset_report?page_size=40&filters.reference_only=true`
  → 组装编号 / 名称 / 水平 / 参考标记 / 总长 / contig 数 / 日期。
- 排序是**稳定排序**：`(组装水平, 参考|代表, GCF 优先)`，其余保留 NCBI 原始顺序 ——
  自己按长度排会把 K-12 MG1655 换成 O157:H7（和租 `gene` 排序踩的是同一个坑）。
- 序列清单：`/genome/accession/{acc}/sequence_reports`，只留 `Primary Assembly` + `non-nuclear`
  （ALT/PATCHES 会让整基因组重复计数；人的 MT 属于 non-nuclear）。
- 取序列：`efetch db=nuccore&id=acc1,acc2,...`（每批 10 条），拼成多记录 FASTA。
- **直传上限 16 Mb**（酵母 12.1 Mb 能过）。超过则报错并引导到官方 zip
  `.../genome/accession/{acc}/download?include_annotation_type=GENOME_FASTA`（浏览器直连 NCBI，不计积分）。
- 响应里的 `seq` 只给前 1200 bp（预览用），完整内容在 `fasta`；否则整基因组会让响应体积翻倍。

## 数据口径

| 内容 | 来源 |
|---|---|
| 基因定位 | `esearch db=gene&term=SYMBOL[gene] AND txid<T>[Organism]` + `esummary db=gene` |
| 坐标 / 链 / 外显子数 | `esummary` 的 `genomicinfo[0]`：`chraccver` / `chrstart` / `chrstop` / `exoncount` |
| 序列 | `efetch db=nuccore&seq_start=&seq_stop=&strand=`（1-based 闭区间） |
| RefSeq 转录本 | `esearch db=nuccore` + `biomol_mrna[prop] AND srcdb_refseq[prop]` |

## 几个容易踩的点

1. **`chrstart > chrstop` 是负链，不是数据错误。** 取序列时 `strand=2`，NCBI 直接返回反向互补后的 5'→3'。
2. **`txid` 检索含子树。** 填 562（大肠杆菌）搜 `lacZ` 会返回 59 条，来自不同菌株与质粒，
   坐标完全不同。所以结果**必须显示真实来源物种**，不能只显示用户填的 taxid。
3. **候选排序不要自己重排。** 最初按 `gene_id` 数值 + 区间长度排序，结果把 K-12 MG1655 挤到后面
   （O157:H7 的 gene_id 更小）。NCBI 的 relevance 对同源多拷贝是有判断的，正确做法是
   **只把「不精确同名」和「没有坐标」的往后挪，其余保持原序**（Python `sort` 稳定）。
4. **不要解析 `efetch db=gene retmode=xml` 取外显子。** BRCA1 的 Gene XML 有 **40 MB**
   （含全部文献与序列比对），而 `fasta_cds_na` 直接给拼接好的 CDS。
5. **非模式物种注释很稀疏。** 虎皮鹦鹉（13146）有 `GAPDH`，但 `COI`/`cytb` 是 0 ——
   线粒体基因常直接挂在序列记录上、不进 Gene 库。因此必须保留 accession 兜底。
6. **基因名只认 NCBI symbol 与别名**，中文名不支持。`p53[gene]` 能命中 TP53 + 两个假基因，
   这类假基因没有 `genomicinfo`，要标「无坐标」而不是报错。
7. **区间上限 5 Mb。** DMD（2.22 Mb）实测 2 秒返回；再大改走 CDS 或 `seq_extract`。

## 平台约定

- 即时查询型：实现 `query()`，不建任务、不写任务中心。
- 每次成功取到序列扣一次积分；**搜索候选不扣分**（避免选错候选也收费）。
- 内嵌式工具必须有 `adapter.py` + `README.md`，否则线上 503「适配器加载失败」。

## 验证

- 后端：`9606 + BRCA1`（126,033 bp / 31 外显子 / 负链）、`562 + lacZ`（59 候选，K-12 第一）、
  `9606 + p53`（TP53 第一 + 2 个假基因）、`13146 + COI`（0 结果 + 提示）、
  `NC_012920.1`（16,569 bp 线粒体）。
- 前端：`_e2e_gene_seq.js` —— 搜索、候选选中、三种模式取序、侧翼、下载 Blob 内容、accession 路径、无注释提示；
  另含整基因组章节（562 → GCF_000005845.2 → 4,641,652 bp / GC 50.8 / 1 条；9606 → 超限提示指向 zip）。
- 整基因组后端实测：E. coli 4.6 Mb ≈ 3.9 s、酵母 12.1 Mb / 17 条 ≈ 7.6 s、SARS 29.9 kb ≈ 4 s、人线粒体 16,569 bp。
