"""Load and verify the local multi-vertical corpus, taxonomy, embeddings, and router."""
import hashlib
import json
from pathlib import Path
import tempfile

from .schemas import CORPUS_DIR, load_taxonomy


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(obj):
    return digest(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode())


def save(path, obj, lines=False):
    path.parent.mkdir(exist_ok=True, parents=True)
    text = (
        "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in obj)
        if lines
        else json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    )
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(text.encode())
    Path(f.name).replace(path)


def read_lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class Corpus:
    def __init__(self, folder=None):
        folder = Path(folder) if folder else CORPUS_DIR
        self.folder = folder
        self.meta = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        if self.meta.get("profile") == "v1":
            raise ValueError("检测到旧版单城语料清单，请使用四垂类语料目录或重新运行 build")
        self.verticals = list(self.meta.get("verticals", {}).values())
        for name in ("community_pool.jsonl", "candidates.jsonl", "vertical_stats.csv"):
            if digest((folder / name).read_bytes()) != self.meta["outputs_sha256"][name]:
                raise ValueError(f"{name} 与语料清单不一致")
        self.posts = {p["post_id"]: p for p in read_lines(folder / "community_pool.jsonl")}
        self.candidates = [self.posts[r["post_id"]] for r in read_lines(folder / "candidates.jsonl")]
        self.snapshot = self.meta["source"]["snapshot"]
        self.city = self.meta["city"]


INDEX_FILES = (
    "taxonomy_v2.json",
    "centroids.npy",
    "embedding_ids.json",
    "embeddings.npy",
    "embedding_meta.json",
    "tag_pool.jsonl",
    "router_v2.npz",
    "router_meta.json",
)


def load_bundle(corpus_dir=CORPUS_DIR, *, corpus=None):
    import numpy as np
    from .embeddings import BGEOnnxEmbedder, DeterministicHashEmbedder, REVISION
    from .router import Router

    corpus = corpus or Corpus(corpus_dir)
    folder = corpus.folder
    hashes = corpus.meta["outputs_sha256"]
    for name in INDEX_FILES:
        if digest((folder / name).read_bytes()) != hashes.get(name):
            raise ValueError(f"{name} 与语料索引清单不一致")
    tree = load_taxonomy(folder / "taxonomy_v2.json")
    nodes = [*tree["l2"].values(), *tree["l3"].values()]
    if (
        sorted(n["centroid"] for n in nodes) != list(range(len(nodes)))
        or any(n["vertical"] != tree["l2"][n["parent"]]["parent"] for n in tree["l3"].values())
    ):
        raise ValueError("标签树的质心或垂类不一致")
    ids = json.loads((folder / "embedding_ids.json").read_text("utf-8"))
    meta = json.loads((folder / "embedding_meta.json").read_text("utf-8"))
    if (
        ids != list(corpus.posts)
        or meta["corpus_sha256"] != hashes["community_pool.jsonl"]
        or meta["sha256"] != hashes["embeddings.npy"]
    ):
        raise ValueError("向量与语料行序不一致")
    matrix = np.load(folder / "embeddings.npy", allow_pickle=False)
    centers = np.load(folder / "centroids.npy", allow_pickle=False)
    for x, size in ((matrix, len(ids)), (centers, len(tree["l2"]) + len(tree["l3"]))):
        if (
            x.shape != (size, meta["dimension"])
            or x.dtype != np.float32
            or not np.allclose(np.linalg.norm(x, axis=1), 1, atol=1e-5)
        ):
            raise ValueError("向量格式无效")
    labels = {}
    for item in read_lines(folder / "tag_pool.jsonl"):
        key, tags = item["post_id"], item["tag_ids"]
        if (
            key in labels
            or not 1 <= len(tags) <= 3
            or len(set(tags)) != len(tags)
            or any(tree["l3"][t]["vertical"] != corpus.posts[key]["vertical"] for t in tags)
        ):
            raise ValueError("精选标签无效")
        labels[key] = tags
    if not labels:
        raise ValueError("精选库为空")
    if meta["model"] == BGEOnnxEmbedder.model and meta["revision"] == REVISION:
        embedder = BGEOnnxEmbedder()
    elif meta["model"] == DeterministicHashEmbedder.model:
        embedder = DeterministicHashEmbedder(meta["dimension"])
    else:
        raise ValueError("模型版本不匹配")
    if embedder.dimension != meta["dimension"]:
        raise ValueError("编码器与向量维度不一致")
    router = Router(folder, tree, embedder, matrix=matrix, posts=corpus.posts.values())
    return dict(labels=labels, embedder=embedder, doc_embeddings=matrix, router=router)
