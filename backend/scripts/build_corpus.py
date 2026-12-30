"""Rebuild the four-vertical corpus from the pinned local CSV snapshot."""
import argparse
import csv
import hashlib
import json
import math
import re
import shutil
import tempfile
import urllib.request
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path

from backend.app.schemas import CORPUS_DIR, ROOT
from backend.app.store import save

CONFIG = ROOT / "config/corpus.json"
CFG = json.loads(CONFIG.read_text(encoding="utf-8"))
RAW = ROOT / "data/raw" / CFG["file"]
URL = "https://huggingface.co/datasets/{dataset}/resolve/{revision}/{file}".format(**CFG)
FIELDS = {
    "likes": "liked_count",
    "favorites": "collected_count",
    "shares": "shared_count",
    "comments": "comments_count",
}
WEIGHTS = dict(likes=1, favorites=2, shares=3, comments=1.5)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source(download=False):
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
        raise ValueError("原始文件已改变。请另存后重新下载固定快照。")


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


def write_csv(path, fields, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def dump(path, items):
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for item in items:
            f.write(json.dumps(item, ensure_ascii=False, allow_nan=False) + "\n")


def prepare(rows):
    stats = {
        k: Counter(dict.fromkeys(("raw", "empty", "short", "duplicate_id", "duplicate_body", "clean"), 0))
        for k in CFG["verticals"]
    }
    posts, ids, bodies = [], set(), set()
    other = Counter()
    for i, row in enumerate(rows, 1):
        v = row["vertical"]
        # Deduplication uses the first readable occurrence in the entire snapshot.
        counts = stats.get(v, other)
        counts["raw"] += 1
        key = row["note_id"].strip()
        text = clean(row["post_text"])
        if not key:
            raise ValueError(f"第 {i} 条缺少帖子 ID")
        if len(re.findall(r"[\u3400-\u9fff]", text)) < 30:
            counts["short" if row["post_text"].strip() else "empty"] += 1
            continue
        body = re.sub(r"[\W_]+", "", text.casefold())
        if key in ids or body in bodies:
            counts["duplicate_id" if key in ids else "duplicate_body"] += 1
            ids.add(key)
            continue
        ids.add(key)
        bodies.add(body)
        if v not in stats:
            continue
        counts["clean"] += 1
        interactions = {k: number(row[col]) for k, col in FIELDS.items()}
        posts.append(
            dict(
                post_id="xhs:" + key,
                source_record=i,
                vertical=v,
                search_keyword=clean(row["search_keyword"]),
                title=clean(row["title"]),
                tags=[s for t in row["tags"].split("|") if (s := clean(t))],
                text=text,
                published_at=published(row["published_at"]),
                counts=interactions,
                score=score(interactions),
            )
        )
    return sorted(posts, key=lambda p: p["post_id"]), stats


def build(out=CORPUS_DIR, *, download=False):
    source(download)
    if sha(RAW) != CFG["sha256"] or RAW.name != CFG["file"]:
        raise ValueError("原始语料校验失败")
    with RAW.open(encoding="utf-8-sig", newline="") as stream:
        posts, stats = prepare(csv.DictReader(stream))
    candidates, rows = [], []
    for v in CFG["verticals"]:
        group = sorted((p for p in posts if p["vertical"] == v), key=lambda p: -p["score"])
        dates = sorted(p["published_at"] for p in group if p["published_at"])
        rows.append(
            dict(
                vertical=v,
                **stats[v],
                earliest=dates[0],
                latest=dates[-1],
                unknown_date=len(group) - len(dates),
                months=json.dumps(Counter(d[:7] for d in dates)),
            )
        )
        candidates.extend(
            {k: p[k] for k in ("post_id", "vertical", "score")}
            for p in group[: math.ceil(len(group) * CFG["top_ratio"])]
        )
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        stage = Path(tmp)
        dump(stage / "community_pool.jsonl", posts)
        dump(stage / "candidates.jsonl", candidates)
        write_csv(stage / "vertical_stats.csv", list(rows[0]), rows)
        files = sorted(stage.iterdir())
        meta = dict(
            profile="v2",
            city="多垂类",
            scope="4垂类",
            verticals=CFG["verticals"],
            source={key: CFG[key] for key in ("file", "snapshot", "sha256")},
            flow=stats,
            selected={"community": len(posts), "pending": len(candidates)},
            inputs_sha256={
                p.relative_to(ROOT).as_posix(): sha(p)
                for p in (RAW, CONFIG, Path(__file__).resolve())
            },
            outputs_sha256={p.name: sha(p) for p in files},
        )
        save(stage / "manifest.json", meta)
        for p in [*files, stage / "manifest.json"]:
            p.replace(out / p.name)
    return meta


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download", action="store_true", help="Download the pinned CSV if absent")
    args = parser.parse_args()
    print(build(download=args.download)["flow"])
