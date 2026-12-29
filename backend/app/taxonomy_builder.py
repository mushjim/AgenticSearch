"""Ward taxonomy, class TF-IDF naming and stratified curation."""
import asyncio
from collections import Counter
import math
import re

import numpy as np
from scipy.cluster.hierarchy import cut_tree, linkage
from sklearn.metrics import silhouette_samples

from backend.scripts.build_corpus_v2 import CFG
from .embeddings import normalize
from .retrieval import jieba
from .schemas import ROOT, Record, Text, Review
from .store import fingerprint, save
from .llm import validated
from . import prompts


def partition(x, sizes, minimum):
    if len(x) < max(3, minimum*2):
        return [(np.arange(len(x)), 0.0)]
    hierarchy = linkage(x, method="ward")
    best = None
    for count in sizes:
        labels = cut_tree(hierarchy, n_clusters=min(count, len(x)-1)).ravel()
        while True:
            keys, counts = np.unique(labels, return_counts=True)
            if len(keys) == 1 or min(counts) >= minimum:
                break
            small = keys[counts.argmin()]
            centers = normalize([x[labels == k].mean(axis=0) for k in keys])
            sims = centers @ centers[counts.argmin()]
            sims[counts.argmin()] = -np.inf
            labels[labels == small] = keys[sims.argmax()]
        scores = silhouette_samples(x, labels) if len(keys) > 1 else np.zeros(len(x))
        if best is None or scores.mean() > best[0]:
            best = scores.mean(), [(np.flatnonzero(labels == k), float(scores[labels == k].mean())) for k in keys]
    return best[1]


def name_clusters(tree, members, posts):
    import jieba.posseg as pos
    stop = set("自己 大家 真的 分享 推荐 感觉 一些 个人 时间 小红书 今天 日常 朋友 东西 姐妹 生活 笔记 时候 视频 样子 经验 方式 地方 问题".split())
    stop.update("内裤 亲戚家 人类 365 live 生活化 旅游 旅行 试试 人生 挑战".split())

    def terms(p):
        title = p["title"]
        doc = title + " " + " ".join(p["tags"]) + " " + p["text"][:100]
        return Counter({word: 2 if word in title else 1
                        for word, flag in pos.cut(doc, HMM=False)
                        if flag.startswith(("n", "vn", "eng")) and 2 <= len(word) <= 9 and word not in stop})
    features = [terms(p) for p in posts]
    used = {k: set() for k in tree["l1"]}
    for level in ("l2", "l3"):
        total, counts = Counter(), {}
        for key in tree[level]:
            tf = Counter()
            for i in members[key]:
                tf.update(features[i])
            total.update(tf)
            counts[key] = tf
        avg = total.total()/len(counts)
        for key, tf in counts.items():
            node = tree[level][key]
            words = sorted(tf, key=lambda w: (-tf[w]*math.log1p(avg/total[w]), w))[:8]
            node["keywords"] = words
            taken = used[node["vertical"]]
            name = next((words[0]+"与"+w for w in words[1:] if words[0]+"与"+w not in taken),
                        "与".join(words[:2]) or tree["l1"][node["vertical"]]["name"])
            base, n = name, 2
            while name in taken:
                name = f"{base} {n}"
                n += 1
            node["name"] = name
            taken.add(name)


def build_taxonomy(posts, matrix, cfg=CFG):
    tree = dict(l1={}, l2={}, l3={}, naming_provider="offline")
    centers, members = [], {}
    primary = [""] * len(posts)

    def add(level, key, indices, v, parent, score):
        center = normalize(matrix[indices].mean(axis=0))
        top = indices[np.argsort(-(matrix[indices] @ center), kind="stable")[:3]]
        tree[level][key] = dict(vertical=v, parent=parent, size=len(indices), centroid=len(centers),
                                silhouette=score, representatives=[posts[i]["post_id"] for i in top])
        centers.append(center)
        members[key] = indices

    minimum = cfg["min_cluster_size"]
    for v, name in cfg["verticals"].items():
        group = np.array([i for i, p in enumerate(posts) if p["vertical"] == v])
        if not len(group):
            raise ValueError(f"垂类 {v} 无语料")
        tree["l1"][v] = dict(name=name, size=len(group))
        low, high = cfg["l2_per_vertical"]
        branches = partition(matrix[group], range(low, high+1), minimum*3)
        for i, (local, score) in enumerate(branches, 1):
            branch, idx = f"{v}_l2_{i:02}", group[local]
            add("l2", branch, idx, v, v, score)
            low, high = cfg["l3_per_l2"]
            count = max(low, min(high, round(len(idx)/55)))
            for j, (sub, quality) in enumerate(partition(matrix[idx], [count], minimum), 1):
                key = f"{branch}_l3_{j:02}"
                add("l3", key, idx[sub], v, branch, quality)
                for k in idx[sub]:
                    primary[k] = key
    name_clusters(tree, members, posts)
    return tree, np.stack(centers), primary


PROMO = re.compile(r"立即咨询|私信我|私聊我|加微信|加微|扫码|引流|进群|主页链接|领取优惠券|评论区扣|点击下方|找我报名|橱窗下单")


def curate_offline(posts, matrix, tree, centers, primary, cfg=CFG):
    groups = {}
    for i, post in enumerate(posts):
        for key in (post["vertical"], primary[i]):
            groups.setdefault(key, []).append(i)
    eligible = set()
    for key, group in groups.items():
        ratio = cfg["top_ratio"] if key in tree["l1"] else cfg["leaf_ratio"]
        group.sort(key=lambda i: (-posts[i]["score"], posts[i]["post_id"]))
        eligible.update(group[:math.ceil(len(group)*ratio)])
    pool = []
    for i in sorted(eligible):
        p, main = posts[i], primary[i]
        han = re.findall(r"[一-鿿]", p["text"])
        if PROMO.search(p["title"] + p["text"]) or len(han) < cfg["min_han_curated"] or len(set(han)) < 45:
            continue
        scores = {key: float(matrix[i] @ centers[node["centroid"]])
                  for key, node in tree["l3"].items() if node["vertical"] == p["vertical"]}
        if scores[main] < cfg["min_centroid_sim"]:
            continue
        secondary = [k for k in sorted(scores, key=scores.get, reverse=True)
                     if k != main and scores[k] >= cfg["secondary_sim"] and abs(scores[main]-scores[k]) <= .05]
        pool.append(dict(post_id=p["post_id"], tag_ids=[main, *secondary[:2]],
                         centroid_sim=scores[main], provider="offline"))
    return pool


class ClusterName(Record):
    name: Text
    description: Text


class Names(Record):
    nodes: dict[str, ClusterName]


async def polish(tree, posts, client):
    titles = {p["post_id"]: p["title"][:70] for p in posts}
    for v, root in tree["l1"].items():
        nodes = {k: n for layer in ("l2", "l3") for k, n in tree[layer].items() if n["vertical"] == v}
        batch = {k: dict(keywords=n["keywords"][:5], titles=[titles[t] for t in n["representatives"]])
                 for k, n in nodes.items()}
        result = await validated(client, "cluster_name", dict(vertical=root["name"], nodes=batch), Names)
        if result.nodes.keys() != nodes.keys() or len({n.name for n in result.nodes.values()}) != len(nodes):
            raise ValueError("润色标签缺漏或重名")
        for k, item in result.nodes.items():
            nodes[k].update(item.model_dump())
    tree["naming_provider"] = "live"


async def review_pool(pool, posts, tree, client, limit=None, cache=ROOT/"runs/v2/reviews"):
    by_id = {p["post_id"]: p for p in posts}
    semaphore = asyncio.Semaphore(4)
    remaining = limit
    pending = []

    async def one(path, data):
        async with semaphore:
            if not path.exists():
                result = await validated(client, "review_v2", data, Review, context={"leaves": data["taxonomy"]})
                save(path, result.model_dump())

    for item in pool:
        p = by_id[item["post_id"]]
        data = dict(title=p["title"], text=p["text"],
                    taxonomy={k: tree["l3"][k]["name"] for k in item["tag_ids"]})
        key = fingerprint([client.model, prompts.COMMON_V2, prompts.REVIEW_V2, data])
        path = cache/(key+".json")
        if path.exists() or remaining is None or remaining > 0:
            pending.append((item, path, data))
            if remaining is not None and not path.exists():
                remaining -= 1
    await asyncio.gather(*(one(path, data) for _, path, data in pending))
    decisions = {}
    for item, path, data in pending:
        result = Review.model_validate_json(path.read_bytes(), context={"leaves": data["taxonomy"]})
        result.verify(data["text"])
        decisions[item["post_id"]] = result
    reviewed = []
    for item in pool:
        result = decisions.get(item["post_id"])
        if result is None:
            reviewed.append(item)
        elif result.keep:
            reviewed.append(dict(item, tag_ids=result.tag_ids, provider="live", review=result.model_dump()))
    return reviewed
