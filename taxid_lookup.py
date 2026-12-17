# -*- coding: utf-8 -*-
"""按学名核验 NCBI Taxonomy 的 txid，并生成可直接粘贴进 CrossRx 的靶标层 JSON。

背景：txid 是本工具唯一不能拍脑袋的字段 —— 它决定 entrez_query 的检索范围。
本脚本只走 NCBI E-utilities（esearch + esummary），仅用标准库，不联网时不产生任何本地副作用。

用法
----
  python taxid_lookup.py Orthobornavirus Siadenovirus Psittaciformes
  python taxid_lookup.py "Psittaciform orthobornavirus 1" --layer-name "R2-近缘病毒种"
  python taxid_lookup.py -f taxa.txt                 # 每行一个学名，# 开头为注释
  python taxid_lookup.py Orthobornavirus --json out.json

输出
----
  1) 终端表格：学名 / txid / rank / lineage（截断）
  2) --json 时写出 CrossRx 层配置片段（可直接贴到 config.json 的 layers[]，或手抄进 UI）

注意
----
  · 若网络出口已被 NCBI 判定为滥用（返回 misuse.ncbi.nlm.nih.gov 的 Access Denied），
    本脚本会明确报 blocked，不会返回任何"猜测值"。换网络或按 NCBI 指引解封后再跑。
  · 同一学名返回多个 id 时，脚本取第一个并给出 WARNING，请人工确认。
"""
import argparse
import json
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
UA = "crossrx-taxid-lookup/1.0 (local IVD primer cross-reactivity tooling)"
TIMEOUT = 20


def _get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        raw = r.read().decode("utf-8", "replace")
    if "misuse.ncbi.nlm.nih.gov" in raw or "Access Denied" in raw:
        raise RuntimeError("blocked: 本网络出口被 NCBI 临时封禁（abuse/misuse），无法核验，请换网络后重试")
    return raw


def esearch_taxid(name: str) -> list[str]:
    """按学名查 taxonomy id 列表。"""
    term = urllib.parse.quote(f"{name}[Scientific Name]")
    url = f"{EUTILS}/esearch.fcgi?db=taxonomy&term={term}&retmode=json"
    try:
        raw = _get(url)
    except RuntimeError:
        raise
    except Exception as e:
        raise RuntimeError(f"esearch 请求失败: {e}")
    try:
        d = json.loads(raw)
    except json.JSONDecodeError:
        raise RuntimeError("esearch 返回非 JSON（可能被拦截）")
    return [str(x) for x in (d.get("esearchresult", {}).get("idlist") or [])]


def esummary_taxid(txid: str) -> dict:
    """取该 txid 的学名 / rank / lineage。"""
    url = f"{EUTILS}/esummary.fcgi?db=taxonomy&id={txid}&retmode=xml"
    raw = _get(url)
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        raise RuntimeError(f"esummary 返回非 XML（txid={txid}）")
    # esummary 的 Item Name 是 CamelCase，映射到本脚本的内部键
    field = {"ScientificName": "scientific_name", "Rank": "rank", "Lineage": "lineage"}
    out = {"txid": txid, "scientific_name": "", "rank": "", "lineage": ""}
    for doc in root.iter("DocSum"):
        for it in doc.iter("Item"):
            k = field.get(it.get("Name"))
            if k:
                out[k] = (it.text or "").strip()
    return out


def suggest_expand(rank: str) -> bool:
    """展开后代建议：属及以上展开，种及以下不展开（甲+ 路线靠属级一把梭）。"""
    rank = (rank or "").lower()
    return rank in {"family", "order", "genus", "subfamily", "class", "phylum", "kingdom", "superkingdom"}


def main() -> int:
    ap = argparse.ArgumentParser(description="NCBI Taxonomy txid 核验 + CrossRx 靶标层生成")
    ap.add_argument("names", nargs="*", help="学名，如 Orthobornavirus / Psittaciformes")
    ap.add_argument("-f", "--file", help="学名清单文件，每行一个，# 开头为注释")
    ap.add_argument("--layer-name", default="R2-近缘病毒种", help="生成层配置时的层名")
    ap.add_argument("--layer-id", default="L1", help="生成层配置时的层 id")
    ap.add_argument("--json", dest="json_out", help="写出层配置 JSON 到文件")
    args = ap.parse_args()

    names = list(args.names)
    if args.file:
        with open(args.file, encoding="utf-8") as fh:
            names += [ln.strip() for ln in fh
                      if ln.strip() and not ln.strip().startswith("#")]
    if not names:
        ap.error("至少给一个学名，或用 -f 指定清单文件")

    rows, ok = [], True
    for n in names:
        try:
            ids = esearch_taxid(n)
        except RuntimeError as e:
            print(f"[ERROR] {n}: {e}")
            rows.append({"query": n, "txid": 0, "scientific_name": "-", "rank": "-", "lineage": str(e)})
            ok = False
            continue
        if not ids:
            print(f"[WARN ] {n}: Taxonomy 无匹配，请核对学名拼写或用属/科名重试")
            rows.append({"query": n, "txid": 0, "scientific_name": "-", "rank": "-", "lineage": "无匹配"})
            ok = False
            continue
        if len(ids) > 1:
            print(f"[WARN ] {n}: 命中 {len(ids)} 个 txid，取第一个 {ids[0]}，请人工确认: {ids}")
        info = esummary_taxid(ids[0])
        info["query"] = n
        info["expand"] = suggest_expand(info["rank"])
        info["entrez"] = f"txid{info['txid']}[ORGN:exp]" if info["expand"] else f"txid{info['txid']}[ORGN]"
        rows.append(info)

    print("\n" + "=" * 96)
    print(f"{'查询学名':<38}{'txid':<12}{'rank':<14}{'展开':<8}{'学名(NCBI)'}")
    print("-" * 96)
    for r in rows:
        print(f"{r['query'][:37]:<38}{str(r['txid']):<12}{r.get('rank','-'):<14}"
              f"{('是' if r.get('expand') else '否'):<8}{r.get('scientific_name','-')}")
    print("-" * 96)
    for r in rows:
        if r.get("txid"):
            print(f"  entrez_query: {r['entrez']}   # {r['query']}")
            if r.get("lineage"):
                print(f"      lineage : {r['lineage']}")
    print("=" * 96)

    layer = {
        "id": args.layer_id,
        "name": args.layer_name,
        "expand_subtree": True,
        "taxons": [
            {"id": f"{args.layer_id}_{i}", "label": r.get("scientific_name") or r["query"], "txid": int(r["txid"])}
            for i, r in enumerate(rows) if r.get("txid")
        ],
    }
    payload = json.dumps([layer], ensure_ascii=False, indent=2)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            fh.write(payload)
        print(f"\n层配置已写出: {args.json_out}")
    else:
        print("\n层配置片段（可贴进 config.json 的 layers[]）:")
        print(payload)

    print("\n提示: 工具里每个 txid 独立成一个 job —— 任务数 = 21(oligo) × txid 个数。")
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
