# 代表基因组下载（genome_download）

输入 NCBI TaxID（单个或批量）→ 返回该物种的**参考 / 代表基因组** → 直接点链接从 NCBI 下载。

## 为什么单独做一个工具

「分类单元速查」里一个属下面常有上百个物种，绝大多数是病毒/菌株，**每个物种的代表基因组各不相同**；
在列表里逐行挂链接命中率低、还会诱发误点。所以做成独立页面：按 TaxID 精确查，一次可以批量查 20 个。

## 数据口径

| 内容 | 来源 | 说明 |
|---|---|---|
| 组装信息 | `api.ncbi.nlm.nih.gov/datasets/v2alpha/genome/taxon/{taxid}/dataset_report` | 先带 `filters.reference_only=true`；为空再查一次不带过滤 |
| 等级 / 学名 | `eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=taxonomy&retmode=xml` | **不能用 esummary**：被合并的旧 TaxID（11051 → 3044782）在 esummary 里查不到 |
| 文件大小 | 对 `ftp.ncbi.nlm.nih.gov` 的直链发 `HEAD` | 浏览器侧 HEAD 会被 CORS 挡，只能服务端做 |

## 几个容易踩的点

1. **v2 接口不再返回 `ftp_path`**，下载目录要用 accession + assembly_name 自己拼：
   `GCF_000005845.2` + `ASM584v2` → `/genomes/all/GCF/000/005/845/GCF_000005845.2_ASM584v2/`
2. **一个物种可能有多个 reference genome**（大肠杆菌 K-12 与 O157:H7 都是）。
   - `reference_only` 的结果**保持 NCBI 自己的顺序**（他们把最权威的排第一）；
   - 只有回退批次（无 RefSeq 分类）才按 `assembly_level` + 长度自己打分；
   - 主组装之外再列 2–4 个备选，避免用户下错株。
3. **属/科级 TaxID 没有「代表基因组」**，NCBI 会把下级物种的组装全返回来。
   工具会识别 `rank ∈ {genus, family, order, class, phylum, kingdom, superkingdom}`，
   直接提示「请用物种级 TaxID」并给几个下级物种当示例，**不拿某个下级物种冒充**。
4. **文件大小取 0 只缓存 10 分钟**：一次网络抖动不该让文件「消失」一周（正样本缓存 7 天）。
5. `_taxon_info()` 的逐个补查只允许顶层执行（`_retry=False` 透传），
   否则无效 TaxID 会导致**无限递归**（实测会直接把进程拖死）。

## 平台约定

- 即时查询型：实现 `query()`，不建任务、不写任务中心。
- 每次查询扣 10 积分：页面在**扣分成功之后**才发请求，扣不动就退回原界面（`spendCredit()`）。
- 内嵌式工具必须有 `adapter.py` + `README.md`，否则线上会 503「适配器加载失败」。

## 验证

- 后端：`562`（大肠杆菌 K-12 主 + O157:H7 备选）、`9606`（GRCh38.p14，927.83 MB）、
  `11051`（属级 → 提示 + 示例）、`123456789`（不存在）、`abc 562`（忽略非数字）。
- 前端：`_e2e_genome_download.js` —— 查询、下载链接真实可达（HEAD 200）、属级提示、批量、扣分。
