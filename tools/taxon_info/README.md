# 分类单元速查（taxon_info）

输入一个 NCBI **TaxID**，回答两件事：**它是哪一级**、**它下面有什么**。

## 用它做什么

设计引物、评估交叉扩增时，经常拿到一个 TaxID 却不确定它是属还是种：

- 填错层级 → 定位范围全错。属级 TaxID 当作种用，会把几十个近缘种全当成"种内株"，交叉扩增风险被严重低估；
- 反过来把种级当成属，又会漏掉同属的其它种。

本工具直接给出等级、谱系和下级清单，省掉去 NCBI 网页逐层点开。

## 等级口径

| 输入的 rank | 判定 | 下面列出什么 |
|---|---|---|
| `genus` | **属** | 属下全部 `species`（种）+ `subspecies`（亚种） |
| `species` | **种** | 种内 `subspecies` / `strain` / `isolate` / `serotype` / `genotype` / `varietas` 等 |
| `subgenus` | 亚属 | 属下物种 |
| `strain` / `isolate` / `subspecies` … | 种下单元 | 说明它属于某个种、通常不再细分 |
| `family` / `order` / `class` … | 科 / 目 / 纲 | 全部后代，并给出「含 N 属 / M 种」的等级分布 |

## 数据来源与几个必须知道的坑

- **单条详情必须走 `efetch` XML**。`esummary` 的 taxonomy 精简 JSON 里 `parenttaxid` 与
  `lineage` 都是 `null`，只有 XML 带 `ParentTaxId` 和 `LineageEx`。
- **taxonomy 库不支持 `[rank]` 过滤**。`txid562[subtree] AND species[rank]` 会直接返回 0 条，
  所以只能取回子树 id 列表后本地按 rank 分流。
- **子树用 `txid<N>[subtree]`**（等价于 `[Organism:exp]`），结果包含自身，需要剔除。
- **批量详情用 `esummary` POST**，一次 400 个 id 约 0.8 s / 140 KB；用 GET 会撞 URL 长度上限。
- **无 API key 时 NCBI 限流 3 req/s**，连续拉几批必然 429，`_get()` 里做了指数退避。
- 单次最多扫描 5000 个后代节点，超出会置 `truncated` 并在界面上明确提示。

## 接口

即时查询，**不建任务**（走 `ToolBase.query()`，不是 `execute()`）：

```
GET /api/tools/taxon_info/q/explore?taxid=11051
    &xauth=<v1.xxx>          # 或请求头 X-Auth-Token
→ { ok, taxid, name, common_name, rank, rank_zh, level,
    parent, lineage[], total_descendants, scanned, truncated,
    mode, hint, groups[], items[], shown }
```

结果按 `(taxid, api_key)` 缓存 1 小时，避免同一页面反复下钻把 NCBI 拖慢。

## 前端

`web/app.html` 是自包含单文件（iframe 装载，`?v=<version>` 破缓存，`?taxid=` 可直接定位），
`web/workspace.html` 是外壳内嵌片段，`web/app.js` 只负责给 iframe 填带令牌的 src。
列表支持按学名 / 中文名即时筛选、逐行下钻（点任意一行查它的下级）、谱系面包屑逐级回跳、导出 CSV。
