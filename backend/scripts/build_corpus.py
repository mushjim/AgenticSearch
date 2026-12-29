"""Rebuild the audited, single-city corpus from a pinned public snapshot."""
import argparse
import csv
import hashlib
import json
import re
import shutil
import tempfile
import urllib.request
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "config/corpus.json"
REVIEWS = ROOT / "config/destinations.csv"
CFG = json.loads(CONFIG.read_text(encoding="utf-8"))
RAW = ROOT / "data/raw" / CFG["file"]
OUT = ROOT / "data/corpus"
URL = "https://huggingface.co/datasets/{dataset}/resolve/{revision}/{file}".format(**CFG)
FIELDS = {"likes": "liked_count", "favorites": "collected_count",
          "shares": "shared_count", "comments": "comments_count"}
WEIGHTS = dict(likes=1, favorites=2, shares=3, comments=1.5)
AXES = ["route", "transit", "cost", "walking"]
HEADERS = ["路线", "公共交通", "费用", "步行或无障碍"]


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source(download):
    if not RAW.exists():
        if not download:
            raise FileNotFoundError("缺少固定版本的 CSV，请使用 --download")
        RAW.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=RAW.parent) as d:
            tmp = Path(d) / "raw.csv"
            with urllib.request.urlopen(URL, timeout=90) as response, tmp.open("wb") as f:
                shutil.copyfileobj(response, f)
            if sha(tmp) != CFG["sha256"]:
                raise ValueError("下载文件校验失败，未写入数据目录")
            tmp.replace(RAW)
    if sha(RAW) != CFG["sha256"]:
        raise ValueError("原始文件已改变。请另存后重新下载，不能复用其他快照的归属核对表。")


def clean(value):
    x = value.replace("\ufeff", "").replace("\u200b", "")
    x = re.sub(r"https?://[^\s]+|#[^#\n]{1,90}?\[话题\]#|\[[^]\n]{1,10}R\]", " ", x)
    x = re.sub(r"@[\w.-]+|(?<!\d)1[3-9]\d{9}(?!\d)|[\w.+-]+@[\w.-]+", " ", x)
    return " ".join(x.split()).strip("# ")


def number(value):
    value = value.strip().replace(",", "")
    if value.lower() in {"", "null", "na", "nan", "none"}:
        return None
    n = Decimal(value)
    if not n.is_finite() or n < 0 or n != int(n):
        raise ValueError(f"无效互动数 {value!r}")
    return int(n)


def published(value):
    try:
        day = date.fromisoformat(value.strip()[:10]).isoformat()
        return day if day <= CFG["snapshot"] else None
    except ValueError:
        return None


def score(counts):
    return sum((counts[key] or 0) * w for key, w in WEIGHTS.items())


def candidates(posts):
    ordered = sorted(posts, key=lambda p: (-p["score"], p["post_id"]))
    return [{"post_id": p["post_id"], "score": p["score"]} for p in ordered[:(3*len(posts)+9)//10]]


def prepare(rows):
    posts, seen_id, seen_body, dupes = {}, {}, {}, []
    stats = Counter(dict.fromkeys(("raw", "other_vertical", "travel", "empty",
                                  "no_readable_text", "duplicate_id", "duplicate_body", "clean"), 0))
    missing = Counter(dict.fromkeys(FIELDS, 0))
    for rowno, row in enumerate(rows, 1):
        stats["raw"] += 1
        if row["vertical"] != "travel":
            stats["other_vertical"] += 1
            continue
        stats["travel"] += 1
        counts = {k: number(row[col]) for k, col in FIELDS.items()}
        missing.update(k for k, v in counts.items() if v is None)
        key = row["note_id"].strip()
        if not key:
            raise ValueError(f"第 {rowno} 条无编号")
        text = clean(row["post_text"])
        if not row["post_text"].strip():
            stats["empty"] += 1
            continue
        if len(re.findall(r"[\u3400-\u9fff]", text)) < 30:
            stats["no_readable_text"] += 1
            continue
        signature = re.sub(r"[\W_]+", "", text.casefold())
        if key in seen_id or signature in seen_body:
            reason = "duplicate_id" if key in seen_id else "duplicate_body"
            keep = seen_id.get(key, seen_body.get(signature))
            stats[reason] += 1
            dupes.append(dict(record=rowno, removed=key, retained=keep, reason=reason))
            seen_id[key] = keep
            continue
        seen_id[key] = seen_body[signature] = key
        posts[key] = dict(post_id="xhs:"+key, source=CFG["dataset"], source_record=rowno,
                          title=clean(row["title"]), text=text,
                          tags=[v for s in row["tags"].split("|") if (v := clean(s))],
                          published_at=published(row["published_at"]), counts=counts,
                          score=score(counts))
    stats["clean"] = len(posts)
    return posts, dict(stats), dict(missing), dupes


def hits(posts):
    for key, p in posts.items():
        fields = [p["title"], p["text"], *p["tags"]]
        for city, terms in CFG["aliases"].items():
            if any(term in field for field in fields for term in terms):
                yield city, key


def read_raw():
    with RAW.open(encoding="utf-8-sig", newline="") as f:
        return prepare(csv.DictReader(f))


def write_csv(path, fields, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def dump(path, items):
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for item in items:
            f.write(json.dumps(item, ensure_ascii=False, allow_nan=False) + "\n")


def read_reviews(posts):
    """Apply fixed-snapshot destination decisions; never infer location from an IP."""
    grouped = defaultdict(list)
    remaining = set(hits(posts))
    screened = Counter(city for city, _ in remaining)
    reasons = defaultdict(Counter)
    evidence = []
    with REVIEWS.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            city, key = row["city"], row["note_id"]
            remaining.remove((city, key))  # fail on stale or duplicate review
            reasons[city][row["decision"]] += 1
            if row["decision"] != "keep":
                continue
            p = dict(posts[key], city=city)
            body = p["text"]
            start = body.index(row["start"]) if row["start"] else 0
            end = body.index(row["end"], start) if row["end"] else len(body)
            if end <= start:
                raise ValueError(key)
            if row["start"] or row["end"]:
                # Keep only the audited section; the original title/tags may describe other cities.
                p.update(text=body[start:end].strip(), title="", tags=[], section_start=start)
            for axis in AXES:
                if row[axis] and row[axis] not in p["text"]:
                    raise ValueError(f"无法定位片段 {city}/{key}/{axis}")
            grouped[city].append(p)
            evidence.append({"city": city, "post_id": p["post_id"], "record": p["source_record"],
                             **{a: row[a] for a in AXES}})
    if remaining:
        raise ValueError(f"还有 {len(remaining)} 个未核对的城市命中")
    coverage = []
    for city in CFG["aliases"]:
        counts = [sum(bool(e[a]) for e in evidence if e["city"] == city) for a in AXES]
        coverage.append({"城市": city, "初筛": screened[city], "有效帖": len(grouped[city]),
                         **dict(zip(HEADERS, counts)), "覆盖类别": sum(n > 0 for n in counts),
                         "最弱项": min(counts)})
    coverage.sort(key=lambda r: (-r["覆盖类别"], -r["最弱项"], -r["有效帖"], r["城市"]))
    return grouped, coverage, reasons, evidence


def selection(coverage, grouped, pool, shortlist, stats):
    city = coverage[0]["城市"]
    def label(p):
        return f'{p["post_id"]}（{p["published_at"]}，CSV 第 {p["source_record"]} 条）'

    def excerpt(key, needle, last_words):
        p = next(item for item in pool if item["post_id"] == "xhs:"+key)
        start = p["text"].index(needle)
        end = p["text"].index(last_words, start) + len(last_words)
        return f'- {label(p)}\n\n  > {p["text"][start:end]}'

    table = ["| 城市 | 初筛 | 有效帖 | 路线 | 公共交通 | 费用 | 步行或无障碍 | 覆盖类别 | 最弱项 |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    table.extend("| " + " | ".join(map(str, row.values())) + " |" for row in coverage)
    cases = {
        "北京": ("6a19ae8a000000000803c0ed", "地坛与胡同半日游如何坐地铁衔接？", "无法保证整段步行距离"),
        "上海": ("6a87e2070000000005014d96", "下班后怎么坐地铁去北外滩看夜景？", "步行强度证据少"),
        "广州": ("69117a8e0000000004021a20", "怎么乘地铁到枫下湿地公园？", "多日路线资料少"),
        "成都": ("6a7861ca000000003301b759", "从市区到灌县古城怎么换乘？", "交通信息集中于少数帖子"),
        "深圳": ("6a373b0500000000220140af", "带长辈登莲花山怎么少爬楼梯？", "出行费用资料有限"),
        "杭州": ("69cb91e8000000002200c399", "灵隐到法喜寺如何少走上坡路？", "全日步行里程证据少"),
    }
    examples = []
    for row in coverage:
        name = row["城市"]
        key, question, gap = cases[name]
        if not any(p["post_id"] == "xhs:"+key for p in grouped[name]):
            raise ValueError(f"{name} 例证需重新核对")
        examples.append(f"- **{name}**　{question} 依据为 xhs:{key}。{gap}。")
    if city != "北京":
        raise ValueError("首选城市变化，需要重新核对多条件案例")
    winner = coverage[0]
    selected = {p["post_id"] for p in shortlist}
    with REVIEWS.open(encoding="utf-8-sig", newline="") as f:
        pending = [r for r in csv.DictReader(f) if r["city"] == city and "xhs:"+r["note_id"] in selected]
    candidate_counts = "、".join(f"{h} {sum(bool(r[a]) for r in pending)} 篇"
                                for h,a in zip(HEADERS, AXES))
    return "\n\n".join([
        "# 第一部分验收记录｜北京旅游语料",
        f"在六个候选城市中选择 **{city}**。四类证据均有覆盖，最少的一类也有 {winner['最弱项']} 篇。"
        f"社区库有 **{len(pool)} 篇**，其中按互动分进入待审清单的有 **{len(shortlist)} 篇**。"
        "这是单个公开快照的选择结果，不代表平台上所有城市的相对质量。",
        "## 清洗与选城",
        f"原始 {stats['raw']:,} 条 → 旅游 {stats['travel']:,} 条 → 去掉空正文 {stats['empty']} 条、"
        f"去噪后不足 30 个汉字 {stats['no_readable_text']} 条、重复编号 {stats['duplicate_id']} 条、"
        f"重复正文 {stats['duplicate_body']} 条 → 可供筛选 {stats['clean']:,} 条。",
        "\n".join(table),
        "初筛检查标题、正文及标签中的地名或景点。复查时排除出发地、地名误匹配、无法定位的周边游和没有具体内容的求助帖。"
        "跨城游记只截取归属于该城的部分。每类按独立帖子编号计数，一帖可覆盖多类。排序依次看覆盖类别、最弱项、有效帖数。",
        "例如，“北京出发”去外地的攻略不能算北京证据。写到“瘦西湖”的扬州游记也不能算杭州西湖。"
        "帖子数不等于独立作者数，营销笔记可能存在偏差。证据片段只说明有人这样记录，不能据此确认当前价格或政策。",
        "## 待审核候选的覆盖情况",
        f"第 {len(shortlist)} 名互动分为 {shortlist[-1]['score']:g}。按选城时核对的正文片段统计，"
        f"候选中有{candidate_counts}。这些数量可重叠，尚未做模型审核和标签分类。"
        "高互动不能保证内容适用，尤其要注意跟团推广和过时预约信息。",
        "## 每城抽查",
        "\n".join(examples),
        "## 能回答的需求",
        "带家人去八达岭，想比较高铁与前门直通车，体力有限时有哪些选择？",
        "帖子分别记录了地铁接高铁、前门直通车下车位置和单程缆车方案。可以对照不同出行方式和体力要求。"
        "直通车帖带有推广性质，价格及运营信息只作历史参考。",
        excerpt("6a4a8931000000001101b4db", "往返公共交通", "40元。"),
        excerpt("6a56440c0000000011015db1", "距离徒步登城口", "10分钟"),
        excerpt("6a4e4833000000001503f54f", "体力不太行", "爬下去。"),
        "## 不能承诺的需求",
        "从和平里北街出站，经地坛和五道营到雍和宫，能保证全程不超过 3 公里且无台阶吗？",
        excerpt("6a19ae8a000000000803c0ed", "地铁5号线", "收尾离开"),
        "原帖给出了起止站和游览顺序，但没有逐段里程、完整无障碍路径或电梯状态。"
        "可以给出参考走法，不应把“不费腿”换算成 3 公里以内。临时闭园、余票、当日票价同样无法由静态快照确认。",
        "## 交接",
        "所有编号以 xhs: 开头。CSV 记录从表头后的第一条起按 1 计数。"
        "核对记录见 city_evidence.csv，来源、清洗数量和校验值见 manifest.json。"
        "candidates.jsonl 只用于下一部分的审核，不等于精选库。正式评测题尚未生成。",
    ]) + "\n"


def build(out=OUT, download=False):
    source(download)
    posts, stats, missing, dupes = read_raw()
    grouped, coverage, reasons, evidence = read_reviews(posts)
    city = coverage[0]["城市"]
    pool = sorted(grouped[city], key=lambda p: p["post_id"])
    shortlist = candidates(pool)
    report = selection(coverage, grouped, pool, shortlist, stats)
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as temp:
        stage = Path(temp)
        dump(stage/"community_pool.jsonl", pool)
        dump(stage/"candidates.jsonl", shortlist)
        write_csv(stage/"city_coverage.csv", list(coverage[0]), coverage)
        write_csv(stage/"city_evidence.csv", list(evidence[0]), evidence)
        write_csv(stage/"dedup.csv", ["record", "removed", "retained", "reason"], dupes)
        (stage/"selection.md").write_bytes(report.encode("utf-8"))
        files = sorted(stage.iterdir())
        meta = {
            "version": CFG["version"], "city": city, "data_url": URL,
            "source": {k: v for k, v in CFG.items() if k != "aliases"},
            "mapping": {"post_id": "xhs: + note_id", "title": "title", "text": "post_text",
                        "tags": "tags (split |)", "published_at": "published_at", "counts": FIELDS,
                        "city": "audited destinations.csv", "source_record": "1-based CSV record"},
            "rules": {"vertical": "travel", "min_han": 30, "weights": WEIGHTS,
                      "order": "score desc, post_id asc", "take": "ceil(n * 0.30)",
                      "coverage_sort": ["覆盖类别 desc", "最弱项 desc", "有效帖 desc", "城市 asc"]},
            "flow": stats, "missing_interactions_travel": {
                k: {"count": n, "share": n / stats["travel"]} for k,n in missing.items()},
            "city_rank": coverage, "review_counts": reasons,
            "selected": {"community": len(pool), "pending": len(shortlist),
                         "lowest_candidate_score": shortlist[-1]["score"],
                         "unknown_date": sum(not p["published_at"] for p in pool),
                         "clipped": sum("section_start" in p for p in pool)},
            "inputs_sha256": {path.relative_to(ROOT).as_posix():sha(path)
                              for path in (CONFIG, REVIEWS, Path(__file__).resolve(), RAW)},
            "outputs_sha256": {path.name:sha(path) for path in files},
        }
        manifest = stage/"manifest.json"
        manifest.write_bytes((json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True)+"\n").encode())
        for path in [*files, manifest]:
            path.replace(out/path.name)
    return meta


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download", action="store_true", help="Download the pinned CSV if absent")
    args = parser.parse_args()
    result = build(download=args.download)
    print(result["city"], result["flow"], result["selected"])
