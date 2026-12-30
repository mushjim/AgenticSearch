"""Reproducible offline retrieval ablations on held-out titles and authored queries."""
import json
import math
import random
import time
from types import SimpleNamespace

import numpy as np

from .embeddings import REVISION
from .retrieval import COMMUNITY, TAG, Retriever
from .schemas import ROOT, RUNS_DIR
from .store import Corpus, fingerprint, load_bundle, save

OUT = RUNS_DIR
CASES = json.loads((ROOT / "config/retrieval_cases.json").read_text("utf-8"))
T15 = "北京野生动物园门票怎么预约，开车去方便吗？"


def body_index(corpus, encoder):
    """Remove title and tags from every document for title-derived queries."""
    posts = {
        key: dict(p, title="", tags=[], text=p["text"].replace(p["title"], " ").strip())
        for key, p in corpus.posts.items()
    }
    stamp = fingerprint([corpus.meta["outputs_sha256"]["community_pool.jsonl"], encoder.model, REVISION, "body-v1"])
    OUT.mkdir(exist_ok=True, parents=True)
    path = OUT / f"body-{stamp}.npy"
    if not path.exists():
        vectors = encoder.encode_documents([p["text"][:512] for p in posts.values()])
        temp = path.with_suffix(".tmp.npy")
        np.save(temp, vectors, allow_pickle=False)
        temp.replace(path)
    plain = SimpleNamespace(posts=posts, snapshot=corpus.snapshot)
    return Retriever(plain, {}, embedder=encoder, doc_embeddings=np.load(path, allow_pickle=False), router=None).hybrid


def queries(corpus):
    by_record = {str(p["source_record"]): p for p in corpus.posts.values()}
    seen = set()
    for v, group in CASES["rewrites"].items():
        for n, q in group.items():
            p = by_record[n]
            assert p["vertical"] == v
            seen.add(p["post_id"])
            yield "manual", q, p
    rng = random.Random(42)
    import jieba.posseg as pos

    for v in corpus.meta["verticals"]:
        pool = [
            p
            for p in corpus.posts.values()
            if p["vertical"] == v and p["post_id"] not in seen and len(p["text"]) > 120 and len(p["title"]) >= 9
        ]
        rng.shuffle(pool)
        count = 0
        for p in pool:
            words = list(
                dict.fromkeys(
                    w
                    for w, flag in pos.cut(p["title"], HMM=False)
                    if flag.startswith(("n", "vn", "eng")) and 2 <= len(w) <= 8
                )
            )
            if len(words) < 2:
                continue
            q = f"想了解{words[-1]}，有哪些关于{'、'.join(words[:2] if len(words) > 2 else words[:1])}的经验？"
            if q in seen or q in p["text"]:
                continue
            seen.add(q)
            yield "title", q, p
            count += 1
            if count == 30:
                break
        if count < 30:
            raise ValueError(f"{v} 可评测标题不足")


def ranking_metrics(records, key):
    ranks = [r["ranks"][key] for r in records]
    n = len(ranks)
    return dict(
        recall3=sum(0 < r <= 3 for r in ranks) / n,
        recall6=sum(r > 0 for r in ranks) / n,
        mrr6=sum(1 / r for r in ranks if r) / n,
        ndcg6=sum(1 / math.log2(1 + r) for r in ranks if r) / n,
    )


def ablate(corpus, retriever):
    router = retriever.router
    body = body_index(corpus, router.embedder)
    results, latency = [], []
    router.prepare("本地检索预热")
    methods = ("bm25", "dense", "rrf", "hybrid")
    for group, text, target in queries(corpus):
        t = time.perf_counter()
        request = router.prepare(text)
        latency.append([request.route.elapsed_ms, (time.perf_counter() - t) * 1000])
        index = body if group == "title" else retriever.hybrid
        ranks = {}
        for method in methods:
            result = index.search(
                COMMUNITY,
                request,
                6,
                mode="hybrid" if method == "rrf" else method,
                gated=method == "hybrid",
            )
            ranks[method] = next((h["rank"] for h in result["hits"] if h["post_id"] == target["post_id"]), 0)
        results.append(
            dict(group=group, vertical=target["vertical"], query=text, target=target["post_id"], ranks=ranks)
        )
    metrics = {}
    for name in ("title", "manual", "all"):
        subset = [r for r in results if name == "all" or r["group"] == name]
        metrics[name] = {k: ranking_metrics(subset, k) for k in methods}
    timings = {
        key: dict(zip(("p50", "p95", "p99"), values.tolist()))
        for key, values in zip(("router_ms", "encode_and_route_ms"), np.percentile(latency, [50, 95, 99], axis=0).T)
    }
    return metrics, timings, results


def stress(corpus, retriever):
    fields = {k: " ".join([p["title"], p["text"], *p["tags"]]) for k, p in corpus.posts.items()}
    suffix = dict(
        food="好吃吗，人均价格多少？",
        travel="门票怎么预约？",
        beauty="适合干皮吗，怎么用？",
        parenting="适合几岁宝宝，怎么报名？",
    )
    examples = [("T15", "北京野生动物园", T15)]
    examples.extend((v, name, name + suffix[v]) for v, names in CASES["missing"].items() for name in names)
    rows = []
    for v, entity, q in examples:
        if any(entity in body for body in fields.values()):
            raise ValueError(f"负例已在库内 {entity}")
        request = retriever.router.prepare(q)
        ungated = retriever.hybrid.search(COMMUNITY, request, 3, gated=False)
        gated = [retriever.search(tool, request, 3, 1, "eval") for tool in (COMMUNITY, TAG)]
        rows.append(
            dict(
                category=v,
                query=q,
                ungated=len(ungated["hits"]),
                gated=sum(len(r["hits"]) for r in gated),
                entities=gated[0]["gated_entities"],
            )
        )
    positive = []
    for entity in CASES["present"]:
        assert any(entity in s for s in fields.values())
        req = retriever.router.prepare(entity)
        hits = {}
        for gated in [False, True]:
            result = retriever.hybrid.search(COMMUNITY, req, 6, gated=gated)
            hits["gated" if gated else "ungated"] = any(entity in fields[h["post_id"]] for h in result["hits"])
        positive.append(dict(entity=entity, **hits))
    return dict(
        t15=rows[0],
        missing=rows[1:],
        present=positive,
        false_recall={k: sum(row[k] > 0 for row in rows[1:]) / len(rows[1:]) for k in ("ungated", "gated")},
        present_recall6={k: sum(row[k] for row in positive) / len(positive) for k in ("ungated", "gated")},
    )


def clustering(retriever):
    tree = retriever.router.tree
    tags = {t for labels in retriever.labels.values() for t in labels}
    sizes = [n["size"] for n in tree["l3"].values()]
    return dict(
        counts={layer: len(tree[layer]) for layer in ("l1", "l2", "l3")},
        sizes=[min(sizes), float(np.median(sizes)), max(sizes)],
        curated=len(retriever.labels),
        coverage=len(tags) / len(sizes),
        silhouette={
            level: sum(n["size"] * n["silhouette"] for n in tree[level].values()) / sum(sizes)
            for level in ("l2", "l3")
        },
    )


def report(data):
    cluster, cv, stress_test = data["clusters"], data["cv"], data["entities"]
    t15 = stress_test["t15"]
    text = [
        "# 检索与路由离线评测",
        "",
        f"快照 {data['snapshot']}，社区 {data['count']} 篇，精选 {cluster['curated']} 篇。模型 {data['model']}。",
        "",
        "## 聚类与路由",
        "",
        f"L1 / L2 / L3 节点数为 {' / '.join(map(str, cluster['counts'].values()))}。"
        f"叶簇最小、中位、最大规模为 {' / '.join(map(str, cluster['sizes']))} 篇，精选叶覆盖率 {cluster['coverage']:.1%}。",
        f"在各自父簇内按样本数加权的轮廓系数为 L2 {cluster['silhouette']['l2']:.4f}、L3 {cluster['silhouette']['l3']:.4f}。",
        "",
        f"{cv['folds']} 折分层验证按文档划分，每折重训分类器并重算质心。L3 标签来自全库固定聚类，"
        "衡量分类器复现聚类的能力，未使用关键词先验，不能解释为真实用户查询的人工标注准确率。",
        "",
        "| L1 Top-1 | L1 Top-2 | Macro-F1 | 条件 L3 Top-1 | 条件 L3 Top-3 | 级联 Top-3 |",
        "|---:|---:|---:|---:|---:|---:|",
        "| "
        + " | ".join(
            f"{cv[k]:.2%}" for k in ("l1_top1", "l1_top2", "macro_f1", "l3_top1", "l3_top3", "cascade_top3")
        )
        + " |",
        "",
        "预热后逐条测量 140 个查询，耗时单位为毫秒。",
        "",
        "| 阶段 | P50 | P95 | P99 |",
        "|---|---:|---:|---:|",
    ]
    for k, label in (("router_ms", "路由"), ("encode_and_route_ms", "编码与路由")):
        text.append(f"| {label} | " + " | ".join(f"{v:.3f}" for v in data["latency"][k].values()) + " |")
    text.extend(
        [
            "",
            "## 社区库检索消融",
            "",
            "每类随机取 30 个标题，固定种子 42，抽取名词重组问题。该组从全部文档移除标题、标签和正文中的完整标题，重新编码正文。"
            "另外 20 条逐篇编写的改写题每类 5 条，在原始社区索引测试。检索只接收查询，不接收目标 ID 或垂类。",
            "各方法使用 90 天半衰期的有界时间折扣，每路前 50 个候选。RRF 与 Hybrid 均使用相关性重排，Hybrid 另加双门控。"
            "每题只有一个来源帖作相关标注，其他相关帖子可能被低估。合计值为两组按题量加权。",
            "",
            "| 题组 | 方法 | Recall@3 | Recall@6 | MRR@6 | nDCG@6 |",
            "|---|---|---:|---:|---:|---:|",
        ]
    )
    for group, scores in data["retrieval"].items():
        for method, row in scores.items():
            text.append(f"| {group} | {method} | " + " | ".join(f"{x:.4f}" for x in row.values()) + " |")
    totals = data["retrieval"]["all"]
    for key in ("bm25", "dense", "rrf"):
        text.append(
            f"\nHybrid 相对 {key} 的 Recall@6 变化为 {(totals['hybrid']['recall6'] - totals[key]['recall6']) * 100:+.2f} 个百分点。"
        )
    rates, control = stress_test["false_recall"], stress_test["present_recall6"]
    text.extend(
        [
            "",
            "## 专名误召回",
            "",
            f"T15「{T15}」的返回条数为无门控社区 {t15['ungated']}、启用门控双路合计 {t15['gated']}。",
            f"另测 20 个未收录专名，每类 5 个。任一结果即算误召回。无门控社区 {rates['ungated']:.1%}，"
            f"启用门控双路 {rates['gated']:.1%}。",
            f"10 个在库专名的社区前六条精确匹配率，门控前 {control['ungated']:.1%}，门控后 {control['gated']:.1%}。",
            "",
            "逐题排名与门控明细见同目录 metrics.json。排名 0 表示前六条中没有目标帖。",
        ]
    )
    return "\n".join(text) + "\n"


def main():
    corpus = Corpus()
    retriever = Retriever(corpus, **load_bundle(corpus=corpus))
    metrics, latency, rows = ablate(corpus, retriever)
    data = dict(
        snapshot=corpus.snapshot,
        count=len(corpus.posts),
        model=retriever.router.embedder.model,
        checksums=corpus.meta["outputs_sha256"],
        clusters=clustering(retriever),
        cv=retriever.router.meta["cv"],
        latency=latency,
        retrieval=metrics,
        entities=stress(corpus, retriever),
        queries=rows,
    )
    save(OUT / "metrics.json", data)
    result = report(data)
    (OUT / "retrieval_eval_report.md").write_text(result, encoding="utf-8")
    print(result)


if __name__ == "__main__":
    main()
