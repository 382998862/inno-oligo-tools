# 名称查 TaxID（name2taxid）

输入中文名 / 英文学名 / 英文俗名 → 返回 NCBI TaxID。

## 为什么中文要自建名录

NCBI 的 taxonomy 库**只有英文学名与英文俗名，没有中文**。实测：

| 尝试 | 结果 |
|---|---|
| `esearch db=taxonomy term=大肠杆菌` | **count=0**（`人`、`金黄色葡萄球菌` 同样 0） |
| Wikidata 中文标签反查（QLever） | **HTTP 502** —— QLever 按 P225 学名建索引，"标签→条目"这个方向查不动 |
| GBIF `q=大肠杆菌` | 返回 `Cladosporium ramotenellum`（真菌），不相干 |
| GBIF `vernacular=大肠杆菌` | 参数被忽略，返回 4888 万条 |
| Catalogue of Life | 返回两栖动物，不相干 |

所以中文名走**自建索引**：先换成学名，再拿学名去 NCBI 换 TaxID ——
TaxID 永远是 NCBI 的权威值，不是猜的。

## 中文索引怎么来（A + B）

* **A｜自动收割**：`_harvest_zh_names.py`
  - 来源①`tools/taxon_info/adapter.py` 的 `ZH_DICT`（405 条手工名录）
  - 来源②`data/zh_names.json`（taxon_info 运行时从 Wikidata 缓存的）
  - 来源③**Wikidata 经 QLever**：按 P225 学名取多语言中文标签（zh / zh-cn / zh-hans / zh-hant …）
  - 产出 `data/zh_alias.json`（中文写法 → 学名列表）
* **B｜人工清单**：`data/manual_zh.tsv`，每行 `中文名<TAB>学名`，**优先级最高，会覆盖自动结果**

改完清单后在本机跑：

```bash
python _harvest_zh_names.py      # 增量补全
python _harvest_zh_names.py --full
```

服务端按文件 mtime **热加载**索引，不用重启；换索引只需重新部署。

### 两个坑

1. **「去属字」别名会串种**：曾自动把「丙型肝炎病毒属」生成「丙型肝炎病毒」，
   把真正的物种（Hepatitis C virus）抢走，导致「丙肝病毒」查到 Pegivirus 属。
   现在只有在短名**没有被占用**时才生成简化别名，且人工清单可强制覆盖。
2. **QLever 偶尔 502 / 超时**：收割脚本对每批做 3 次重试并降级到更小的批次；
   失败批次不会写坏索引（全量重建时建议跑两次比对条数）。

## 检索逻辑

| 输入 | 处理 |
|---|---|
| 含中文 | 索引精确命中 → 编辑距离近似（≥0.7，含"少一个字"如「金黄葡萄球菌」）→ 都给不出就提示 |
| 英文 | `esearch db=taxonomy`（NCBI 索引了俗名，human / mouse / fruit fly 可行）→ 精确短语优先 |
| 属名缩写 | `B. henselae` / `B.henselae` / `E. coli`：先走 `TaxonIndex.lookup_abbrev` 按「首字母 + 种加词」扫本地全量学名表；严格命中优先，没有则退回「学名含该种加词」的候选 |
| 属名缩写 | `B. henselae` / `B.henselae` / `E. coli`：先走 `TaxonIndex.lookup_abbrev` 按「首字母 + 种加词」扫本地全量学名表；严格命中优先，没有则退回「学名含该种加词」的候选 |

排序：**精确 > 近似**，同级按 **种 > 亚种 > 株 > 属 > 科**，再看名称长度；
同一 TaxID 去重（「金黄色葡萄球菌」会同时映射到种与亚种名，只保留一条）。

`tuberculosis` 这类**病名**在 taxonomy 里查不到（count=0），会明确提示改用物种名。

**为什么缩写要自己做**：NCBI 分类库不认属名缩写（`esearch "B. henselae"` 返回 0 条），
本地表存的是完整学名，直接查同样不命中；所以按种加词扫一遍（约 70 万条、0.2–0.5 秒，结果按
`(首字母, 种加词)` 缓存），把 `B. henselae` 还原成 `Bartonella henselae` 再返回，行标签写「缩写补全」。
只写 `B.`（没有种加词）会直接提示补全写法，不拿近似项凑数。

**为什么缩写要自己做**：NCBI 分类库不认属名缩写（`esearch "B. henselae"` 返回 0 条），
本地表存的是完整学名，直接查同样不命中；所以按种加词扫一遍（约 70 万条、0.2–0.5 秒，结果按
`(首字母, 种加词)` 缓存），把 `B. henselae` 还原成 `Bartonella henselae` 再返回，行标签写「缩写补全」。
只写 `B.`（没有种加词）会直接提示补全写法，不拿近似项凑数。

## 与其他工具的衔接

结果里的「查分类 / 下基因组」带参数跳转：

* `/?tool=taxon_info&ask=1&taxid=562` —— `ask=1` 表示**只预填不自动查**
  （taxon_info 原本 `?taxid=` 会自动查询，那会替用户再花 10 积分）
* `/?tool=genome_download&taxids=562` —— 只预填，点「查询」才走

## 验证

`_e2e_name2taxid.js`：中文精确（大肠杆菌→562）、口语近似（金黄葡萄球菌→1280）、
英文（human→9606 / E. coli→562）、歧义排序（HIV→12721 在前）、病名提示、
点 TaxID 复制、跳转链接带 `ask=1`、扣分各 10。
