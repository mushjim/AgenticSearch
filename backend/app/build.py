"""Build in a private staging directory and publish the checksum manifest last."""
import tempfile
from pathlib import Path

import numpy as np
from threadpoolctl import threadpool_limits

from backend.scripts.build_corpus import build, sha
from .embeddings import BGEOnnxEmbedder, encode_pool
from .router import train_router
from .schemas import CORPUS_DIR
from .store import INDEX_FILES, read_lines, save
from .taxonomy_builder import build_taxonomy, curate_offline, polish, review_pool


async def build_index(
    out=CORPUS_DIR,
    *,
    download=False,
    embedder=None,
    naming=None,
    reviewer=None,
    limit=None,
):
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        stage = Path(tmp)
        meta = build(stage, download=download)
        posts = read_lines(stage / "community_pool.jsonl")
        encoder = embedder or BGEOnnxEmbedder(download=True)
        print(f"向量化 {len(posts)} 篇 · {encoder.model}", flush=True)
        matrix = encode_pool(stage, posts, encoder, cache=out)
        print("Ward 聚类与标签命名", flush=True)
        with threadpool_limits(limits=1):
            tree, centers, primary = build_taxonomy(posts, matrix)
        if naming:
            await polish(tree, posts, naming)
        save(stage / "taxonomy_v2.json", tree)
        np.save(stage / "centroids.npy", centers, allow_pickle=False)
        items = curate_offline(posts, matrix, tree, centers, primary)
        if reviewer:
            items = await review_pool(items, posts, tree, reviewer, limit)
        if not items:
            raise ValueError("精选库为空，未发布")
        save(stage / "tag_pool.jsonl", items, lines=True)
        print(f"精选 {len(items)} 篇 · 路由训练与交叉验证", flush=True)
        train_router(stage, posts, matrix, primary, tree)
        meta["taxonomy"] = {level: len(tree[level]) for level in ("l1", "l2", "l3")}
        meta["selected"]["curated"] = len(items)
        meta["outputs_sha256"].update({name: sha(stage / name) for name in INDEX_FILES})
        save(stage / "manifest.json", meta)
        for name in [*meta["outputs_sha256"], "manifest.json"]:
            (stage / name).replace(out / name)
    return meta
