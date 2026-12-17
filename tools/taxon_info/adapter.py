# -*- coding: utf-8 -*-
"""分类单元速查（TaxID → 等级 + 下属分类单元）

用户输入一个 NCBI TaxID，回答两件事：
  1. 它是哪一级？—— 属(genus) / 种(species) / 科(order…) / 株(strain)…
  2. 它下面有什么？—— 属→属下物种（含亚种）；种→种内亚种/株/分离株；其他→全部下级分布

数据来源与口径
--------------
* 单条详情走 **efetch db=taxonomy retmode=xml**：只有 XML 才带 `ParentTaxId` 和
  `LineageEx`（esummary 的精简 JSON 里这两项都是 null，别指望它）。
* 子树走 **esearch `txid<N>[subtree]`**，注意 NCBI 的 taxonomy 库**不支持 `[rank]` 字段过滤**
  （`AND species[rank]` 会直接返回 0 条），所以只能取回 id 列表后本地按 rank 分流。
* 批量详情走 **esummary POST**（一次 400 个 id 约 0.8s / 140KB），比 GET 稳，不怕 URL 超长。
* 无 API key 时 NCBI 限流 3 req/s，遇到 429 必须退避重试，否则连续拉几批就被掐。

本工具是「即时查询」，不建任务、不写任务中心，所以走 `ToolBase.query()` 而不是 `execute()`。
"""
from __future__ import annotations

import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from engine.tools import ToolBase, ToolError

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
UA = "Inno-Oligo/2.0 (taxon-explorer)"
MAX_SCAN = 2000          # 单次最多扫描多少个后代节点（超过则截断并提示）
BATCH = 500              # esummary POST 每批条数（实测 500 条约 0.8s / 140KB）
CACHE_TTL = 3600         # 同一 taxid 的结果缓存 1 小时（平台是常驻进程）

# 等级中文名——NCBI 的 rank 是英文小写，直接展示对用户不友好
RANK_ZH = {
    "acellular root": "非细胞生物根", "cellular root": "细胞生物根", "biota": "生物",
    "domain": "域", "realm": "界域", "subrealm": "亚界域",
    "superkingdom": "超界", "kingdom": "界", "subkingdom": "亚界",
    "superphylum": "超门", "phylum": "门", "subphylum": "亚门",
    "superclass": "超纲", "class": "纲", "subclass": "亚纲", "infraclass": "下纲",
    "superorder": "超目", "order": "目", "suborder": "亚目", "infraorder": "下目",
    "superfamily": "超科", "family": "科", "subfamily": "亚科", "tribe": "族",
    "subtribe": "亚族", "genus": "属", "subgenus": "亚属",
    "species group": "种组", "species subgroup": "种亚组", "species": "种",
    "subspecies": "亚种", "varietas": "变种", "forma": "变型",
    "forma specialis": "专化型", "strain": "株", "isolate": "分离株",
    "serotype": "血清型", "serogroup": "血清群", "biotype": "生物型",
    "genotype": "基因型", "clade": "演化支", "section": "组", "subsection": "亚组",
    "series": "系", "pathogroup": "致病群", "morph": "形态型",
    "no rank": "未分级",
}

# 展示顺序：从高到低。高等级节点（科/目/病毒根）下面混着属和种时，
# 不排序会把几千个种排在最前面，用户看不到「有几个属」。
RANK_ORDER = {r: i for i, r in enumerate([
    "acellular root", "cellular root", "biota", "domain", "realm", "subrealm",
    "superkingdom", "kingdom", "subkingdom", "superphylum", "phylum", "subphylum",
    "superclass", "class", "subclass", "infraclass", "superorder", "order",
    "suborder", "infraorder", "superfamily", "family", "subfamily", "tribe",
    "subtribe", "genus", "subgenus", "species group", "species subgroup",
    "species", "subspecies", "varietas", "forma", "forma specialis",
    "genotype", "serotype", "serogroup", "biotype", "pathogroup", "strain",
    "isolate", "clade", "section", "subsection", "series", "morph", "", "no rank",
])}

# 「属下面有什么物种」的口径：种 + 亚种
SPECIES_LIKE = ("species", "subspecies")
# 「种下面有什么」的口径：种下各级
INFRASPECIFIC = ("subspecies", "varietas", "forma", "forma specialis", "strain",
                 "isolate", "serotype", "serogroup", "biotype", "genotype",
                 "clade", "pathogroup", "morph", "section", "subsection")

_cache: dict = {}

# ---------------------------------------------------------------- 中文名
# NCBI 分类库本身没有中文名，英文俗名（commonname）也不是中文。
# 中文名来源分两层：
#   1. ZH_DICT —— 内置词典，常用病原体 / 模式生物 / 家畜，离线即时命中
#   2. Wikidata SPARQL —— 按学名(P225)批量查中文标签，覆盖广但依赖外网
# 两层结果都进 _zh_cache 并落盘 data/zh_names.json，重启后不用重查。
ZH_FILE = os.path.join("data", "zh_names.json")
ZH_CACHE_V = 2          # 缓存格式版本：变了就丢弃旧的负结果（判定标准可能已变）
ZH_CHUNK = 150          # SPARQL VALUES 单次批量的学名数（再大查询会变慢且容易超时）
# 公共 SPARQL 端点。query.wikidata.org 在国内网络基本连不上（实测超时），
# QLever 是 Wikidata 的完整索引镜像，实测可用且更快。
SPARQL_SOURCES = [
    ("qlever", "https://qlever.dev/api/wikidata", "tsv"),
    ("wdqs", "https://query.wikidata.org/sparql", "json"),
]
# 语言标签优先级：简体在前
LANG_RANK = {"zh-cn": 0, "zh-hans": 1, "zh-sg": 2, "zh": 3,
             "zh-hant": 4, "zh-hk": 5, "zh-tw": 6}
_src_fail_until: dict = {}
_src_ok: dict = {}
_processed: set = set()
_zh_last_src = ""
_zh_cache: dict = {}
_zh_loaded = False


# 常见病原体 + 模式生物 + 家畜。学名必须与 NCBI scientificname 完全一致
# （大小写敏感），否则匹配不上。
ZH_DICT = {
    # 人 / 模式生物
    "Homo sapiens": "智人", "Homo sapiens neanderthalensis": "尼安德特人",
    "Homo sapiens subsp. 'Denisova'": "丹尼索瓦人",
    "Homo sapiens sapiens": "现代智人",
    "Mus musculus": "小鼠", "Rattus norvegicus": "褐家鼠",
    "Danio rerio": "斑马鱼", "Drosophila melanogaster": "黑腹果蝇",
    "Caenorhabditis elegans": "秀丽隐杆线虫", "Arabidopsis thaliana": "拟南芥",
    "Saccharomyces cerevisiae": "酿酒酵母", "Oryza sativa": "水稻", "Zea mays": "玉米",
    "Bos taurus": "牛", "Sus scrofa": "野猪（家猪）", "Gallus gallus": "原鸡",
    "Canis lupus familiaris": "家犬", "Felis catus": "家猫",
    "Capra hircus": "山羊", "Ovis aries": "绵羊", "Equus caballus": "马",
    # 病毒
    "Orthoflavivirus": "正黄病毒属", "Flavivirus": "黄病毒属",
    "Dengue virus": "登革病毒", "Zika virus": "寨卡病毒", "West Nile virus": "西尼罗病毒",
    "Japanese encephalitis virus": "乙型脑炎病毒", "Yellow fever virus": "黄热病毒",
    "Tick-borne encephalitis virus": "蜱传脑炎病毒",
    "Severe acute respiratory syndrome coronavirus 2": "新型冠状病毒（SARS-CoV-2）",
    "Severe acute respiratory syndrome-related coronavirus": "SARS相关冠状病毒",
    "Middle East respiratory syndrome-related coronavirus": "中东呼吸综合征相关冠状病毒",
    "Influenza A virus": "甲型流感病毒", "Influenza B virus": "乙型流感病毒",
    "Influenza C virus": "丙型流感病毒",
    "Human immunodeficiency virus 1": "人类免疫缺陷病毒1型",
    "Human immunodeficiency virus 2": "人类免疫缺陷病毒2型",
    "Hepatitis B virus": "乙型肝炎病毒", "Hepatitis C virus": "丙型肝炎病毒",
    "Hepatitis A virus": "甲型肝炎病毒", "Hepatitis E virus": "戊型肝炎病毒",
    "Hepatitis D virus": "丁型肝炎病毒",
    "Human gammaherpesvirus 4": "EB病毒", "Human betaherpesvirus 5": "人巨细胞病毒",
    "Human alphaherpesvirus 1": "单纯疱疹病毒1型", "Human alphaherpesvirus 2": "单纯疱疹病毒2型",
    "Human alphaherpesvirus 3": "水痘-带状疱疹病毒",
    "Human betaherpesvirus 6A": "人疱疹病毒6A型", "Human betaherpesvirus 6B": "人疱疹病毒6B型",
    "Human betaherpesvirus 7": "人疱疹病毒7型", "Human gammaherpesvirus 8": "人疱疹病毒8型",
    "Measles morbillivirus": "麻疹病毒", "Mumps orthorubulavirus": "腮腺炎病毒",
    "Rubella virus": "风疹病毒", "Rabies lyssavirus": "狂犬病病毒",
    "Ebola virus": "埃博拉病毒", "Marburg virus": "马尔堡病毒",
    "Lassa mammarenavirus": "拉沙病毒",
    "Human metapneumovirus": "人偏肺病毒", "Human orthopneumovirus": "人呼吸道合胞病毒",
    "Human adenovirus": "人腺病毒", "Human mastadenovirus": "人乳腺腺病毒属（人腺病毒属）",
    "Human coronavirus 229E": "人冠状病毒229E", "Human coronavirus OC43": "人冠状病毒OC43",
    "Human coronavirus NL63": "人冠状病毒NL63", "Human coronavirus HKU1": "人冠状病毒HKU1",
    "Human orthopneumovirus A": "人呼吸道合胞病毒A型",
    "Enterovirus": "肠病毒属", "Enterovirus A": "肠病毒A种", "Enterovirus B": "肠病毒B种",
    "Enterovirus C": "肠病毒C种", "Enterovirus D": "肠病毒D种",
    "Human enterovirus A": "人肠病毒A种", "Human enterovirus B": "人肠病毒B种",
    "Human enterovirus C": "人肠病毒C种",
    "Enterovirus D68": "肠病毒D68型",
    "Coxsackievirus": "柯萨奇病毒", "Echovirus": "埃可病毒",
    "Poliovirus": "脊髓灰质炎病毒", "Rhinovirus A": "鼻病毒A种", "Rhinovirus B": "鼻病毒B种",
    "Rhinovirus C": "鼻病毒C种", "Parechovirus A": "副肠孤病毒A种",
    "Norovirus": "诺如病毒属", "Norwalk virus": "诺如病毒（诺瓦克病毒）",
    "Rotavirus A": "轮状病毒A群", "Sapovirus": "札幌病毒属",
    "Astrovirus": "星状病毒属", "Human astrovirus": "人星状病毒",
    "Alphapapillomavirus": "甲型乳头瘤病毒属",
    "Human papillomavirus": "人乳头瘤病毒", "Adeno-associated virus": "腺相关病毒",
    "Vaccinia virus": "痘苗病毒", "Variola virus": "天花病毒",
    "Monkeypox virus": "猴痘病毒", "Orf virus": "羊口疮病毒",
    "Hantavirus": "汉坦病毒属", "Seoul virus": "首尔病毒",
    "Crimean-Congo hemorrhagic fever orthonairovirus": "克里米亚-刚果出血热病毒",
    "Nipah virus": "尼帕病毒", "Parainfluenza virus": "副流感病毒",
    "Human respirovirus 1": "人副流感病毒1型", "Human respirovirus 3": "人副流感病毒3型",
    "Alphacoronavirus": "甲型冠状病毒属", "Betacoronavirus": "乙型冠状病毒属",
    "Gammacoronavirus": "丙型冠状病毒属", "Deltacoronavirus": "丁型冠状病毒属",
    "Torque teno virus": "细环病毒",
    # 细菌
    "Escherichia": "埃希菌属", "Escherichia coli": "大肠埃希菌",
    "Salmonella": "沙门菌属", "Salmonella enterica": "肠沙门菌",
    "Shigella": "志贺菌属", "Shigella flexneri": "弗氏志贺菌",
    "Shigella sonnei": "宋内志贺菌", "Shigella dysenteriae": "痢疾志贺菌",
    "Klebsiella": "克雷伯菌属", "Klebsiella pneumoniae": "肺炎克雷伯菌",
    "Klebsiella oxytoca": "产酸克雷伯菌",
    "Pseudomonas": "假单胞菌属", "Pseudomonas aeruginosa": "铜绿假单胞菌",
    "Acinetobacter": "不动杆菌属", "Acinetobacter baumannii": "鲍曼不动杆菌",
    "Neisseria": "奈瑟菌属", "Neisseria meningitidis": "脑膜炎奈瑟菌",
    "Neisseria gonorrhoeae": "淋病奈瑟菌",
    "Haemophilus influenzae": "流感嗜血杆菌", "Legionella pneumophila": "嗜肺军团菌",
    "Helicobacter pylori": "幽门螺杆菌", "Vibrio cholerae": "霍乱弧菌",
    "Vibrio parahaemolyticus": "副溶血弧菌", "Campylobacter jejuni": "空肠弯曲菌",
    "Listeria monocytogenes": "产单核细胞李斯特菌", "Bacillus cereus": "蜡样芽孢杆菌",
    "Bacillus anthracis": "炭疽芽孢杆菌", "Clostridioides difficile": "艰难梭菌",
    "Clostridium tetani": "破伤风梭菌", "Clostridium perfringens": "产气荚膜梭菌",
    "Corynebacterium diphtheriae": "白喉棒杆菌", "Bordetella pertussis": "百日咳鲍特菌",
    "Yersinia pestis": "鼠疫耶尔森菌", "Yersinia enterocolitica": "小肠结肠炎耶尔森菌",
    "Yersinia pseudotuberculosis": "假结核耶尔森菌",
    "Francisella tularensis": "土拉弗朗西斯菌", "Brucella": "布鲁氏菌属",
    "Burkholderia pseudomallei": "类鼻疽伯克霍尔德菌",
    "Burkholderia cepacia": "洋葱伯克霍尔德菌",
    "Leptospira": "钩端螺旋体属", "Treponema pallidum": "苍白密螺旋体",
    "Borrelia burgdorferi": "伯氏疏螺旋体", "Rickettsia": "立克次体属",
    "Bartonella henselae": "汉赛巴尔通体", "Enterobacter cloacae": "阴沟肠杆菌",
    "Enterobacter aerogenes": "产气肠杆菌", "Proteus mirabilis": "奇异变形杆菌",
    "Proteus vulgaris": "普通变形杆菌", "Serratia marcescens": "粘质沙雷菌",
    "Citrobacter freundii": "弗氏柠檬酸杆菌", "Morganella morganii": "摩根摩根菌",
    "Stenotrophomonas maltophilia": "嗜麦芽窄食单胞菌",
    "Staphylococcus": "葡萄球菌属", "Staphylococcus aureus": "金黄色葡萄球菌",
    "Staphylococcus epidermidis": "表皮葡萄球菌", "Staphylococcus haemolyticus": "溶血葡萄球菌",
    "Staphylococcus saprophyticus": "腐生葡萄球菌",
    "Streptococcus": "链球菌属", "Streptococcus pyogenes": "化脓链球菌",
    "Streptococcus agalactiae": "无乳链球菌", "Streptococcus pneumoniae": "肺炎链球菌",
    "Streptococcus mutans": "变异链球菌", "Streptococcus mitis": "缓症链球菌",
    "Streptococcus salivarius": "唾液链球菌", "Streptococcus gallolyticus": "解没食子酸链球菌",
    "Streptococcus anginosus": "咽峡炎链球菌", "Streptococcus constellatus": "星座链球菌",
    "Streptococcus intermedius": "中间链球菌",
    "Enterococcus": "肠球菌属", "Enterococcus faecalis": "粪肠球菌",
    "Enterococcus faecium": "屎肠球菌", "Enterococcus casseliflavus": "铅黄肠球菌",
    "Mycobacterium": "分枝杆菌属", "Mycobacterium tuberculosis": "结核分枝杆菌",
    "Mycobacterium leprae": "麻风分枝杆菌",
    "Mycobacterium avium": "鸟分枝杆菌",
    "Mycobacterium intracellulare": "胞内分枝杆菌",
    "Mycobacterium abscessus": "脓肿分枝杆菌",
    "Mycobacterium kansasii": "堪萨斯分枝杆菌",
    "Mycobacterium fortuitum": "偶发分枝杆菌",
    "Chlamydia trachomatis": "沙眼衣原体", "Chlamydia pneumoniae": "肺炎衣原体",
    "Chlamydia psittaci": "鹦鹉热衣原体", "Chlamydia abortus": "流产衣原体",
    "Mycoplasma": "支原体属", "Mycoplasma pneumoniae": "肺炎支原体",
    "Mycoplasma hominis": "人型支原体", "Mycoplasma genitalium": "生殖支原体",
    "Ureaplasma urealyticum": "解脲脲原体", "Ureaplasma parvum": "微小脲原体",
    # 真菌
    "Candida": "念珠菌属", "Candida albicans": "白念珠菌",
    "Candida auris": "耳念珠菌", "Candida glabrata": "光滑念珠菌",
    "Candida parapsilosis": "近平滑念珠菌", "Candida tropicalis": "热带念珠菌",
    "Candida krusei": "克柔念珠菌", "Aspergillus": "曲霉属",
    "Aspergillus fumigatus": "烟曲霉", "Aspergillus flavus": "黄曲霉",
    "Aspergillus niger": "黑曲霉", "Aspergillus terreus": "土曲霉",
    "Cryptococcus neoformans": "新生隐球菌", "Cryptococcus": "隐球菌属",
    "Pneumocystis jirovecii": "耶氏肺孢子菌", "Pneumocystis": "肺孢子菌属",
    "Mucor": "毛霉属", "Rhizopus": "根霉属", "Fusarium": "镰刀菌属",
    "Trichophyton": "毛癣菌属", "Microsporum": "小孢子菌属",
    "Sporothrix": "孢子丝菌属", "Histoplasma": "组织胞浆菌属",
    "Talaromyces marneffei": "马尔尼菲篮状菌",
    # 寄生虫
    "Plasmodium": "疟原虫属", "Plasmodium falciparum": "恶性疟原虫",
    "Plasmodium vivax": "间日疟原虫", "Plasmodium malariae": "三日疟原虫",
    "Plasmodium ovale": "卵形疟原虫", "Toxoplasma gondii": "刚地弓形虫",
    "Cryptosporidium": "隐孢子虫属", "Giardia lamblia": "蓝氏贾第鞭毛虫",
    "Entamoeba histolytica": "溶组织内阿米巴", "Ascaris lumbricoides": "似蚓蛔线虫",
    "Schistosoma": "血吸虫属", "Schistosoma mansoni": "曼氏血吸虫",
    "Taenia solium": "猪带绦虫", "Echinococcus granulosus": "细粒棘球绦虫",
    "Ancylostoma duodenale": "十二指肠钩虫", "Trichuris trichiura": "毛首鞭形线虫",
    "Strongyloides stercoralis": "粪类圆线虫", "Leishmania": "利什曼原虫属",
    "Trypanosoma": "锥虫属", "Wuchereria bancrofti": "班氏吴策线虫",
    "Enterobius": "蛲虫属", "Enterobius vermicularis": "蠕形住肠线虫（蛲虫）",
    # 常用菌株（tNGS 报告里最常出现的写法）
    "Escherichia coli K-12": "大肠埃希菌K-12",
    "Escherichia coli O157:H7": "大肠埃希菌O157:H7",
    "Escherichia coli K1": "大肠埃希菌K1",
    "Mycobacterium tuberculosis H37Rv": "结核分枝杆菌H37Rv",
    "Mycobacterium tuberculosis Beijing": "北京结核分枝杆菌",
    "Staphylococcus aureus subsp. aureus": "金黄色葡萄球菌",
    "Salmonella enterica subsp. enterica": "肠沙门菌",
    "Mycobacterium bovis": "牛分枝杆菌",
    "Mycobacterium bovis BCG": "卡介苗",
    "Bacillus anthracis Anthrax": "炭疽芽孢杆菌（炭疽）",
    # 补充：属级中文名（属 → 属下物种的列表里属名也会出现）
    "Adenovirus": "腺病毒属", "Orthopoxvirus": "正痘病毒属",
    "Herpesviridae": "疱疹病毒科", "Herpesvirus": "疱疹病毒属",
    "Paramyxovirus": "副黏病毒属", "Togavirus": "套膜病毒属",
    "Phlebovirus": "白蛉病毒属", "Orthonairovirus": "正奈罗病毒属",
    "Arenavirus": "沙粒病毒属", "Rotavirus": "轮状病毒属",
    "Chlamydia": "衣原体属", "Vibrio": "弧菌属", "Campylobacter": "弯曲菌属",
    "Helicobacter": "幽门螺杆菌属", "Listeria": "李斯特菌属",
    "Bacillus": "芽孢杆菌属", "Clostridium": "梭菌属", "Clostridioides": "艰难梭菌属",
    "Corynebacterium": "棒杆菌属", "Bordetella": "鲍特菌属",
    "Yersinia": "耶尔森菌属", "Francisella": "弗朗西斯菌属",
    "Legionella": "军团菌属", "Haemophilus": "嗜血杆菌属",
    "Treponema": "密螺旋体属", "Borrelia": "疏螺旋体属",
    "Bartonella": "巴尔通体属", "Proteus": "变形杆菌属",
    "Serratia": "沙雷菌属", "Citrobacter": "柠檬酸杆菌属",
    "Morganella": "摩根菌属", "Enterobacter": "肠杆菌属",
    "Stenotrophomonas": "窄食单胞菌属", "Burkholderia": "伯克霍尔德菌属",
    "Nocardia": "诺卡菌属", "Actinomyces": "放线菌属",
    "Talaromyces": "篮状菌属", "Toxoplasma": "弓形虫属",
    "Giardia": "贾第虫属", "Entamoeba": "内阿米巴属", "Ascaris": "蛔虫属",
    "Taenia": "带绦虫属", "Echinococcus": "棘球绦虫属", "Trichuris": "鞭虫属",
    "Strongyloides": "类圆线虫属", "Wuchereria": "吴策线虫属",
    "Clonorchis": "支睾吸虫属", "Fasciola": "片吸虫属",
    "Diphyllobothrium": "裂头绦虫属", "Toxocara": "弓首蛔虫属",
    "Enterobacteriaceae": "肠杆菌科", "Mycobacteriaceae": "分枝杆菌科",
    # 补充：临床常见的种 / 血清型 / 毒力型
    "Salmonella typhi": "伤寒沙门菌", "Salmonella paratyphi": "副伤寒沙门菌",
    "Salmonella Typhi": "伤寒沙门菌", "Salmonella Typhimurium": "鼠伤寒沙门菌",
    "Salmonella Enteritidis": "肠炎沙门菌", "Salmonella Choleraesuis": "猪霍乱沙门菌",
    "Salmonella Gallinarum": "鸡白痢沙门菌", "Salmonella Pullorum": "禽白痢沙门菌",
    "Brucella melitensis": "马耳他布鲁氏菌", "Brucella abortus": "流产布鲁氏菌",
    "Brucella suis": "猪布鲁氏菌", "Brucella canis": "犬布鲁氏菌",
    "Clostridium botulinum": "肉毒梭菌", "Clostridium septicum": "败血梭菌",
    "Clostridium sordellii": "索氏梭菌", "Bacillus thuringiensis": "苏云金芽孢杆菌",
    "Legionella longbeachae": "长滩军团菌", "Mycobacterium ulcerans": "溃疡分枝杆菌",
    "Mycobacterium marinum": "海洋分枝杆菌", "Mycobacterium haemophilum": "嗜血分枝杆菌",
    "Corynebacterium ulcerans": "溃疡棒杆菌", "Orientia tsutsugamushi": "恙虫病东方体",
    "Rickettsia prowazekii": "普氏立克次体", "Rickettsia rickettsii": "立克次体",
    "Leptospira interrogans": "问号钩端螺旋体",
    "Acinetobacter pittii": "皮特不动杆菌", "Klebsiella variicola": "变栖克雷伯菌",
    "Chlamydia psittaci": "鹦鹉热衣原体",
    # 补充：常见病毒种与血清型
    "SARS coronavirus": "SARS冠状病毒", "Avian influenza virus": "禽流感病毒",
    "Swine influenza virus": "猪流感病毒", "Mumps virus": "腮腺炎病毒",
    "Measles virus": "麻疹病毒", "Cytomegalovirus": "巨细胞病毒",
    "Epstein-Barr virus": "EB病毒", "Herpes simplex virus 1": "单纯疱疹病毒1型",
    "Herpes simplex virus 2": "单纯疱疹病毒2型",
    "Varicella-zoster virus": "水痘-带状疱疹病毒",
    "Human herpesvirus 6": "人疱疹病毒6型", "Human herpesvirus 7": "人疱疹病毒7型",
    "Human herpesvirus 8": "人疱疹病毒8型",
    "Human papillomavirus 16": "人乳头瘤病毒16型",
    "Human papillomavirus 18": "人乳头瘤病毒18型",
    "Human papillomavirus 6": "人乳头瘤病毒6型",
    "Human bocavirus": "人博卡病毒", "Enterovirus 71": "肠道病毒71型",
    "Coxsackievirus A16": "柯萨奇病毒A16型", "Coxsackievirus B3": "柯萨奇病毒B3型",
    "Mpox virus": "猴痘病毒", "Hendra virus": "亨德拉病毒",
    "Rift Valley fever virus": "裂谷热病毒", "Chikungunya virus": "基孔肯雅病毒",
    "Ross River virus": "罗斯河病毒",
    "Porcine reproductive and respiratory syndrome virus": "猪繁殖与呼吸综合征病毒",
    "Bovine viral diarrhea virus": "牛病毒性腹泻病毒",
    "Canine distemper virus": "犬瘟热病毒",
    "Feline immunodeficiency virus": "猫免疫缺陷病毒",
    "Feline leukemia virus": "猫白血病病毒",
    "Lymphocytic choriomeningitis virus": "淋巴细胞性脉络丛脑膜炎病毒",
    "Machupo virus": "马丘波病毒", "Junin virus": "胡宁病毒",
    # 补充：寄生虫
    "Giardia duodenalis": "蓝氏贾第鞭毛虫",
    "Leishmania donovani": "杜氏利什曼原虫",
    "Trypanosoma brucei": "布氏锥虫",
    "Schistosoma japonicum": "日本血吸虫",
    "Schistosoma haematobium": "埃及血吸虫",
    "Clonorchis sinensis": "华支睾吸虫", "Fasciola hepatica": "肝片吸虫",
    "Diphyllobothrium latum": "阔节裂头绦虫",
    "Echinococcus multilocularis": "多房棘球绦虫",
    "Toxocara canis": "犬弓首蛔虫",
    # 补充：真菌
    "Fusarium solani": "茄镰孢菌", "Histoplasma capsulatum": "组织胞浆菌",
    "Blastomyces dermatitidis": "皮炎芽生菌", "Coccidioides immitis": "粗球孢子菌",
    "Sporothrix schenckii": "申克孢子丝菌",
    # 补充：常见黄病毒 / 脑炎病毒 / 出血热病毒
    "Pegivirus": "丙肝病毒属", "Sindbis virus": "辛德毕斯病毒",
    "O'nyong-nyong virus": "奥尼昂尼昂病毒", "Mayaro virus": "马亚罗病毒",
    "La Crosse virus": "拉各斯病毒", "Powassan virus": "鲍安氏病毒",
    "California encephalitis virus": "加利福尼亚脑炎病毒",
    "Eastern equine encephalitis virus": "东部马脑炎病毒",
    "Western equine encephalitis virus": "西部马脑炎病毒",
    "Venezuelan equine encephalitis virus": "委内瑞拉马脑炎病毒",
    "Murray Valley encephalitis virus": "墨累河脑炎病毒",
    "Classical swine fever virus": "经典猪瘟病毒",
    "Border disease virus": "边界病病毒",
    "Bovine viral diarrhea virus 1": "牛病毒性腹泻病毒1型",
    "Bunyavirus": "布尼亚病毒属", "Phlebovirus": "白蛉病毒属",
    "Arenavirus": "沙粒病毒属", "Nairovirus": "奈罗病毒属",
    "Togavirus": "套膜病毒属", "Rubella virus": "风疹病毒",
    "Eastern equine encephalitis": "东部马脑炎病毒",
    "Bovine ephemeral fever virus": "牛暂时热病毒",
    "Rift Valley fever orthonairovirus": "裂谷热病毒",
}


def _variants(n: str) -> list:
    """NCBI 的学名与 Wikidata P225 的大小写习惯不完全一致
    （NCBI: "Salmonella typhi"，Wikidata: "Salmonella Typhi"），
    所以一个名字生成几种写法一起查，命中后再映射回原名。
    """
    parts = n.split()
    if not parts:
        return [n]
    out = [n]
    low = " ".join([parts[0][:1].upper() + parts[0][1:].lower()] +
                   [p.lower() for p in parts[1:]])
    cap = " ".join([p[:1].upper() + p[1:].lower() for p in parts])
    for v in (low, cap):
        if v not in out:
            out.append(v)
    return out


def _zh_load() -> None:
    """启动后第一次用时读落盘缓存。"""
    global _zh_loaded
    if _zh_loaded:
        return
    _zh_loaded = True
    try:
        with open(ZH_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("names"), dict):
            if d.get("v") == ZH_CACHE_V:
                for k, v in d["names"].items():
                    if isinstance(k, str) and isinstance(v, str):
                        _zh_cache[k] = v
            else:
                # 缓存格式变了（负结果的判定标准可能变了），只沿用正向结果
                for k, v in d["names"].items():
                    if isinstance(k, str) and isinstance(v, str) and v:
                        _zh_cache[k] = v
    except Exception:  # noqa: BLE001 - 缓存丢了就重查，不是错误
        pass


def _zh_save() -> None:
    try:
        os.makedirs(os.path.dirname(ZH_FILE), exist_ok=True)
        tmp = ZH_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"v": ZH_CACHE_V, "names": _zh_cache}, f, ensure_ascii=False)
        os.replace(tmp, ZH_FILE)
    except Exception:  # noqa: BLE001 - 落盘失败不影响查询
        pass


def _sparql_query(names: list) -> str:
    vals = " ".join('"%s"' % n.replace('"', "") for n in names)
    return ("PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>\n"
            "PREFIX wdt: <http://www.wikidata.org/prop/direct/>\n"
            "SELECT ?sci ?zh WHERE {\n"
            "  VALUES ?sci { %s }\n"
            "  ?item wdt:P225 ?sci .\n"
            "  ?item rdfs:label ?zh FILTER(STRSTARTS(LANG(?zh),'zh'))\n}" % vals)


def _pick(best: dict, sci: str, zh: str, lang: str) -> None:
    """同一个学名可能有多条中文标签，按语言优先级取最好的那条。"""
    if not sci or not zh:
        return
    r = LANG_RANK.get(lang, 9)
    cur = best.get(sci)
    if cur is None or r < cur[1]:
        best[sci] = (zh, r)


def _parse_tsv(raw: str) -> dict:
    best: dict = {}
    for line in raw.splitlines():
        if not line.strip() or line.startswith("?"):
            continue
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        sci = parts[0].strip().strip('"')
        cell = parts[1].strip()
        lang = ""
        if "@" in cell:
            cell, lang = cell.rsplit("@", 1)
        zh = cell.strip().strip('"')
        _pick(best, sci, zh, lang)
    return {k: v[0] for k, v in best.items()}


def _parse_json(raw: str) -> dict:
    best: dict = {}
    try:
        d = json.loads(raw)
    except ValueError:
        return {}
    for b in (d.get("results") or {}).get("bindings") or []:
        sci = (b.get("sci") or {}).get("value") or ""
        zh = (b.get("zh") or {}).get("value") or ""
        lang = (b.get("zh") or {}).get("xml:lang") or ""
        _pick(best, sci, zh, lang)
    return {k: v[0] for k, v in best.items()}


def _query_chunk(url: str, fmt: str, chunk: list, deadline: float, depth: int = 0):
    """向端点问一个批次。返回 (原始文本, 是否成功)。

    端点对大批次不稳定（超时/连接中断），失败时把批次对半拆开重试，
    但拆分受总时限约束 —— 不然一次超时会被放大成几分钟。
    """
    if time.time() > deadline:
        return None, False
    q = _sparql_query(chunk)
    params = {"query": q}
    params["action" if fmt == "tsv" else "format"] = "tsv_export" if fmt == "tsv" else "json"
    raw = None
    # 1) POST（没有 URL 长度限制）
    try:
        body = urllib.parse.urlencode(params).encode()
        req = urllib.request.Request(
            url, data=body,
            headers={"User-Agent": UA,
                     "Content-Type": "application/x-www-form-urlencoded",
                     "Accept": "text/tab-separated-values" if fmt == "tsv"
                     else "application/sparql-results+json"})
        with urllib.request.urlopen(req, timeout=8, context=_ctx()) as r:
            raw = r.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        raw = None
    # 2) GET 兜底（URL 太长时就算了）
    if raw is None:
        try:
            full = url + "?" + urllib.parse.urlencode(params)
            if len(full) <= 6000:
                req = urllib.request.Request(full, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=8, context=_ctx()) as r:
                    raw = r.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            raw = None
    if raw is not None:
        return raw, True
    # 3) 对半拆开再问（最多拆一层，且要还有时间）
    if len(chunk) > 30 and depth < 1 and time.time() < deadline - 6:
        mid = len(chunk) // 2
        r1, ok1 = _query_chunk(url, fmt, chunk[:mid], deadline, depth + 1)
        r2, ok2 = _query_chunk(url, fmt, chunk[mid:], deadline, depth + 1)
        parts = [x for x in (r1, r2) if x]
        return ("\n".join(parts) if parts else None), (ok1 or ok2)
    return None, False


def _sparql_zh(names: list, key: str, url: str, fmt: str, budget: float = 20.0) -> dict:
    """向一个公共 SPARQL 端点批量查中文标签；失败返回空 dict。

    实际查过哪些名字记在 _processed 里，负缓存只覆盖查过的那些。
    """
    global _src_ok
    out: dict = {}
    errs = 0
    deadline = time.time() + budget
    for i in range(0, len(names), ZH_CHUNK):
        if time.time() > deadline:
            break
        chunk = names[i:i + ZH_CHUNK]
        raw, ok = _query_chunk(url, fmt, chunk, deadline)
        if not ok or raw is None:
            errs += 1
            continue
        _src_ok[key] = True
        _processed.update(chunk)
        got = _parse_tsv(raw) if fmt == "tsv" else _parse_json(raw)
        for k, v in got.items():
            out.setdefault(k, v)
        if len(chunk) == ZH_CHUNK:
            time.sleep(0.15)
    if names and errs and not out:
        _src_fail_until[key] = time.time() + 600
    return out


def _wikidata_zh(names: list) -> dict:
    """依次尝试各个 SPARQL 源，返回 学名 → 中文名。"""
    global _zh_last_src
    out: dict = {}
    for key, url, fmt in SPARQL_SOURCES:
        if time.time() < _src_fail_until.get(key, 0):
            continue
        got = _sparql_zh(names, key, url, fmt)
        if got:
            out.update(got)
            _zh_last_src = key
            break          # 第一个可用源命中就够了，不重复打扰其它端点
    return out


def _zh_priority(n: str) -> tuple:
    """排序键：越可能查到中文名越靠前。"""
    s = n.lower()
    # "sp." / "strain" / "isolate" / 以数字结尾的，基本没有中文名条目
    noisy = 0
    if " sp." in s or s.startswith("sp.") or "strain" in s or "isolate" in s:
        noisy = 2
    if re.search(r"\d", s):
        noisy = max(noisy, 1)
    words = len(n.split())
    # 两三个词的属/种级名字最可能有中文名
    shape = 0 if 2 <= words <= 3 else 1
    return (noisy, shape, len(n))


def zh_names(payload, online: bool = False) -> dict:
    """批量学名 → 中文名。payload 接受 list 或 '|' 连接的字符串。

    online=False：只查内置词典与本地缓存，**瞬时返回**；
    online=True ：再走公共 SPARQL 端点在线补齐（可能要几秒到几十秒）。
    分两步是必须的 —— 否则一次慢查询会把本该立刻显示的词典命中一起拖住。
    """
    _zh_load()
    if isinstance(payload, str):
        raw = [x.strip() for x in payload.split("|")]
    elif isinstance(payload, (list, tuple)):
        raw = [str(x).strip() for x in payload]
    else:
        raise ToolError("names 参数应为学名列表")
    # 去重、去空、大小写规整（NCBI 学名是首字母大写 + 种加词小写）
    names, seen = [], set()
    for n in raw:
        if not n or n in seen:
            continue
        seen.add(n)
        names.append(n)
    names = names[:900]  # 单次上限，防止恶意大载荷

    out: dict = {}
    miss: list = []
    for n in names:
        zh = ZH_DICT.get(n)
        if zh:
            out[n] = zh
            continue
        if n in _zh_cache:
            # 已在缓存里：空串表示「查过，确实没有中文名」，不再打扰外部端点
            v = _zh_cache[n]
            if v:
                out[n] = v
            continue
        miss.append(n)

    got = {}
    if miss and online:
        # 优先查「有希望查到中文名」的学名：属/种级的两段式名字排在前面，
        # 菌株号、"sp. 123" 这类基本查不到，放后面，预算不够就放弃它们。
        miss.sort(key=_zh_priority)
        # 学名大小写与 Wikidata 不一致是常态（Salmonella typhi / Salmonella Typhi），
        # 一个名字展开成几种写法一起查，命中后映射回原名
        pairs = []
        for n in miss:
            for v in _variants(n):
                pairs.append((v, n))
        vs = list(dict.fromkeys(v for v, _ in pairs))
        got = _wikidata_zh(vs)
        for v, orig in pairs:
            if v in got and orig not in out:
                out[orig] = got[v]
    hit_wd = sum(1 for n in out if n in miss)
    # 只有在外部端点确实响应过、且这个名字真的被查过的时候，才写负缓存 ——
    # 否则一次网络抖动就会把这些名字永久标记成「没有中文名」。
    reachable = any(_src_ok.get(k) for k, _, _ in SPARQL_SOURCES)
    for n in miss:
        if n in out or not reachable:
            continue
        # 查的是「变体」名，判断时要按变体回查（Salmonella typhi → Salmonella Typhi）
        if any(v in _processed for v in _variants(n)):
            _zh_cache[n] = ""   # 负缓存：空串表示「查过，没有」

    fresh = {k: v for k, v in out.items() if v}
    if fresh or miss:
        _zh_cache.update(fresh)
        _zh_save()
    return {
        "names": {k: v for k, v in out.items() if v},
        "asked": len(names),
        "hit_dict": len(out) - hit_wd,
        "hit_wikidata": hit_wd,
        "source": _zh_last_src,
    }



# ---------------------------------------------------------------- HTTP

def _ctx():
    c = ssl.create_default_context()
    c.check_hostname = False
    c.verify_mode = ssl.CERT_NONE
    return c


def _get(url: str, data: bytes = None, timeout: float = 45, tries: int = 4) -> str:
    """带 429/5xx 指数退避的请求。NCBI 无 key 时 3 req/s，批量拉取很容易撞限流。"""
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout, context=_ctx()) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (429, 500, 502, 503, 504) and i < tries - 1:
                time.sleep(1.2 * (i + 1))
                continue
            raise ToolError(f"NCBI 返回 HTTP {e.code}（可能被限流，稍后再试）")
        except Exception as e:  # 网络层
            last = e
            if i < tries - 1:
                time.sleep(0.8 * (i + 1))
                continue
            raise ToolError(f"连不上 NCBI：{type(e).__name__} {e}")
    raise ToolError(f"NCBI 请求失败：{last}")


def _eutils(endpoint: str, params: dict, data: bool = False, api_key: str = "") -> str:
    p = dict(params)
    if api_key:
        p["api_key"] = api_key
    time.sleep(0.12 if api_key else 0.34)
    url = f"{EUTILS}/{endpoint}"
    if data:
        return _get(url, urllib.parse.urlencode(p).encode())
    return _get(url + "?" + urllib.parse.urlencode(p))


# ---------------------------------------------------------------- 解析

def _taxon_xml(taxid: str, api_key: str = "") -> dict:
    """efetch 单条 —— 只有 XML 带 ParentTaxId 与 LineageEx。"""
    try:
        raw = _eutils("efetch.fcgi", {"db": "taxonomy", "id": str(taxid), "retmode": "xml"},
                      api_key=api_key)
    except ToolError as e:
        # efetch 对不存在的 id 直接 400，和"被限流"是两回事，别给用户错误暗示
        if "HTTP 400" in str(e):
            raise ToolError(f"NCBI 里查不到 TaxID {taxid}（编号可能不存在或已废弃）")
        raise
    root = ET.fromstring(raw)
    if root.tag == "ERROR" or root.find(".//ERROR") is not None:
        msg = (root.findtext(".//ERROR") or "").strip()
        raise ToolError(msg or f"NCBI 查询失败（TaxID {taxid}）")
    t = root.find(".//Taxon")
    if t is None:
        raise ToolError(f"NCBI 里查不到 TaxID {taxid} 这个分类单元")
    lineage = []
    for x in t.findall("LineageEx/Taxon"):
        lineage.append({
            "taxid": x.findtext("TaxId") or "",
            "name": x.findtext("ScientificName") or "",
            "rank": (x.findtext("Rank") or "").lower(),
        })
    common = (t.findtext("OtherNames/CommonName")
              or t.findtext("OtherNames/GenbankCommonName") or "")
    # 旧 TaxID 会被 NCBI 合并（如 11051 Flavivirus → 3044782 Orthoflavivirus）。
    # efetch 会正常返回合并后那条记录，但 esearch 用**旧 id** 查子树是 0 条，
    # 所以下面查子树必须用这里的 real id，而不是用户输入的那个。
    real = (t.findtext("TaxId") or str(taxid)).strip()
    return {
        "taxid": real,
        "requested": str(taxid),
        "redirected": real != str(taxid),
        "name": t.findtext("ScientificName") or "",
        "rank": (t.findtext("Rank") or "").lower(),
        "parent": t.findtext("ParentTaxId") or "",
        "common_name": common,
        "lineage": lineage,
        "division": t.findtext("Division") or "",
    }


def _esummary_batch(ids: list, api_key: str = "") -> dict:
    """批量拿 rank / 学名 / 常用名；POST 避免 id 太多把 URL 撑爆。"""
    out = {}
    for i in range(0, len(ids), BATCH):
        chunk = ids[i:i + BATCH]
        raw = _eutils("esummary.fcgi",
                      {"db": "taxonomy", "id": ",".join(chunk), "retmode": "json"},
                      data=True, api_key=api_key)
        try:
            res = (json.loads(raw) or {}).get("result") or {}
        except ValueError:
            raise ToolError("NCBI 返回了非 JSON（可能被网关拦截）")
        for k, v in res.items():
            if k == "uids" or not isinstance(v, dict):
                continue
            out[str(v.get("taxid") or k)] = {
                "taxid": str(v.get("taxid") or k),
                "name": v.get("scientificname") or "",
                "rank": (v.get("rank") or "").lower(),
                "common_name": v.get("commonname") or "",
            }
    return out


def _descendants(taxid: str, api_key: str = "") -> tuple:
    """返回 (总数, id 列表)。NCBI 的 [subtree] 会把自身也算进去。"""
    raw = _eutils("esearch.fcgi",
                  {"db": "taxonomy", "term": f"txid{taxid}[subtree]",
                   "retmode": "json", "retmax": MAX_SCAN},
                  api_key=api_key)
    try:
        r = (json.loads(raw) or {}).get("esearchresult") or {}
    except ValueError:
        raise ToolError("NCBI 返回了非 JSON（可能被网关拦截）")
    if r.get("ERROR"):
        raise ToolError(str(r["ERROR"]))
    ids = [str(x) for x in (r.get("idlist") or []) if str(x) != str(taxid)]
    return int(r.get("count") or 0), ids


# ---------------------------------------------------------------- 主逻辑

def _level(rank: str) -> str:
    if rank == "genus":
        return "genus"
    if rank == "species":
        return "species"
    if rank in ("subgenus",):
        return "subgenus"
    if rank in INFRASPECIFIC:
        return "infra"
    return "other"


def _hint(level: str, rank: str, n: int) -> str:
    zh = RANK_ZH.get(rank, rank or "未分级")
    if level == "genus":
        return f"这是一个属（genus），下面共 {n} 个物种（含亚种）。"
    if level == "species":
        return f"这是一个种（species），下面共 {n} 个种内分类单元（亚种 / 株 / 分离株等）。"
    if level == "subgenus":
        return f"这是一个亚属（subgenus），下面共 {n} 个物种。"
    if level == "infra":
        return f"这是一个种下单元（{zh}），它属于某个种，本身通常不再细分。"
    return f"这是一个「{zh}」（{rank}），不是属也不是种；下面共 {n} 个下级分类单元。"


def explore(taxid: str, api_key: str = "") -> dict:
    tid = re.sub(r"\D", "", str(taxid or ""))
    if not tid:
        raise ToolError("请输入数字 TaxID（例如 9606），不是物种名")
    if len(tid) > 9:
        raise ToolError(f"TaxID 格式不对：{taxid}")

    ck = (tid, api_key or "")
    hit = _cache.get(ck)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]

    meta = _taxon_xml(tid, api_key)
    real = meta["taxid"]
    rank = meta["rank"] or "no rank"
    level = _level(rank)

    # 必须用 real（合并后的新 id）查子树，否则旧 id 会返回空
    total, ids = _descendants(real, api_key)
    truncated = total > len(ids) + 1
    nodes = _esummary_batch(ids, api_key) if ids else {}
    for v in nodes.values():
        v["rank"] = (v.get("rank") or "").lower().strip() or "no rank"
        v["rank_zh"] = RANK_ZH.get(v["rank"], v["rank"])
    meta["rank_zh"] = RANK_ZH.get(rank, rank)

    # 按等级决定「下面有什么」
    items = list(nodes.values())
    if level in ("genus", "subgenus"):
        main = [x for x in items if x["rank"] in SPECIES_LIKE]
        extra = [x for x in items if x["rank"] == "subgenus"]
        mode = "species_of_genus"
    elif level == "species":
        main = [x for x in items if x["rank"] in INFRASPECIFIC]
        extra = [x for x in items if x["rank"] not in INFRASPECIFIC][:200]
        mode = "infra_of_species"
    else:
        main = items
        extra = []
        mode = "descendants"

    # 高层节点（病毒根、真核域）下面属和种混在一起，必须按等级从高到低排，
    # 否则几千个 species 会把 genus 全挤到看不见的地方
    main.sort(key=lambda x: (RANK_ORDER.get(x["rank"], 99), x["name"].lower()))

    # 等级分布
    groups: dict = {}
    for x in items:
        g = groups.setdefault(x["rank"], {"rank": x["rank"],
                                          "rank_zh": RANK_ZH.get(x["rank"], x["rank"]),
                                          "n": 0})
        g["n"] += 1
    glist = sorted(groups.values(), key=lambda g: (RANK_ORDER.get(g["rank"], 99), -g["n"]))

    # 提示里的「共 N 个」要用 NCBI 的真实总数，不能用本次扫描到的条数
    if mode == "descendants":
        n_hint = max(0, total - 1)
    else:
        n_hint = len(main)

    res = {
        "taxid": real,
        "requested": meta["requested"],
        "redirected": meta["redirected"],
        "name": meta["name"],
        "common_name": meta["common_name"],
        "rank": rank,
        "rank_zh": meta["rank_zh"],
        "level": level,
        "parent": meta["parent"],
        "lineage": meta["lineage"],
        "division": meta["division"],
        "total_descendants": max(0, total - 1) if total else 0,
        "scanned": len(items),
        "truncated": truncated,
        "mode": mode,
        "hint": _hint(level, rank, n_hint),
        "groups": glist,
        "items": main[:800],
        "extra": extra[:200],
        "shown": min(len(main), 800),
    }
    _cache[ck] = (time.time(), res)
    return res


class TaxonInfoTool(ToolBase):
    """即时查询型工具：没有 execute 任务体，只提供 query()。"""

    def execute(self, ctx) -> None:
        ctx.write_state(finished=True, total=0, done=0, error=0,
                        message="该工具为即时查询，不产生后台任务。")

    def query(self, action: str, params: dict) -> dict:
        if action == "explore":
            return explore(params.get("taxid") or "", params.get("api_key") or "")
        if action == "zh":
            online = str(params.get("online") or "").strip().lower() in ("1", "true", "yes", "on")
            return zh_names(params.get("names"), online=online)
        raise ToolError(f"未知查询动作：{action}")


TOOL = TaxonInfoTool()
