"""Rebuild the four-vertical corpus from the pinned local CSV."""
import csv
import json
import math
import re
import tempfile
from collections import Counter
from pathlib import Path

from backend.app.schemas import ROOT, CORPUS_V2
from backend.app.store import save
from .build_corpus import RAW, FIELDS, clean, number, published, score, sha, dump, write_csv, source

CONFIG = ROOT / "config/corpus_v2.json"
CFG = json.loads(CONFIG.read_text("utf-8"))


def prepare(rows):
    stats = {k: Counter(dict.fromkeys(("raw", "empty", "short", "duplicate_id", "duplicate_body", "clean"), 0))
             for k in CFG["verticals"]}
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
        posts.append(dict(post_id="xhs:"+key, source_record=i, vertical=v,
                          search_keyword=clean(row["search_keyword"]), title=clean(row["title"]),
                          tags=[s for t in row["tags"].split("|") if (s := clean(t))],
                          text=text, published_at=published(row["published_at"]),
                          counts=interactions, score=score(interactions)))
    return sorted(posts, key=lambda p: p["post_id"]), stats


def build(out=CORPUS_V2):
    source(False)
    if sha(RAW) != CFG["sha256"] or RAW.name != CFG["file"]:
        raise ValueError("原始语料校验失败")
    with RAW.open(encoding="utf-8-sig", newline="") as stream:
        posts, stats = prepare(csv.DictReader(stream))
    candidates, rows = [], []
    for v in CFG["verticals"]:
        group = sorted((p for p in posts if p["vertical"] == v), key=lambda p: -p["score"])
        dates = sorted(p["published_at"] for p in group if p["published_at"])
        rows.append(dict(vertical=v, **stats[v], earliest=dates[0], latest=dates[-1],
                         unknown_date=len(group)-len(dates),
                         months=json.dumps(Counter(d[:7] for d in dates))))
        candidates.extend({k: p[k] for k in ("post_id", "vertical", "score")}
                          for p in group[:math.ceil(len(group)*CFG["top_ratio"])])
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        stage = Path(tmp)
        dump(stage/"community_pool.jsonl", posts)
        dump(stage/"candidates.jsonl", candidates)
        write_csv(stage/"vertical_stats.csv", list(rows[0]), rows)
        files = sorted(stage.iterdir())
        meta = dict(profile="v2", city="多垂类", scope="4垂类", verticals=CFG["verticals"],
                    source={key: CFG[key] for key in ("file", "snapshot", "sha256")},
                    flow=stats, selected={"community": len(posts), "pending": len(candidates)},
                    inputs_sha256={p.relative_to(ROOT).as_posix(): sha(p) for p in (RAW, CONFIG, Path(__file__).resolve())},
                    outputs_sha256={p.name: sha(p) for p in files})
        save(stage/"manifest.json", meta)
        for p in [*files, stage/"manifest.json"]:
            p.replace(out/p.name)
    return meta


if __name__ == "__main__":
    print(build()["flow"])
