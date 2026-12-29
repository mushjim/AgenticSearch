"""Bind curation results to the exact input, configuration and provider."""
import hashlib
import json
from pathlib import Path
import tempfile

from . import prompts
from .llm import validated, ModelError
from .schemas import CORPUS, CORPUS_V2, RUNS, TREE, LEAVES, Review, active_profile, load_taxonomy


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(obj):
    return digest(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode())


def save(path, obj, lines=False):
    path.parent.mkdir(exist_ok=True, parents=True)
    text = ("".join(json.dumps(x, ensure_ascii=False)+"\n" for x in obj) if lines
            else json.dumps(obj, ensure_ascii=False, indent=2)+"\n")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(text.encode())
    Path(f.name).replace(path)


def read_lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class Corpus:
    def __init__(self, folder=None, profile=None):
        self.profile = active_profile(profile)
        folder = Path(folder) if folder else (CORPUS_V2 if self.profile == "v2" else CORPUS)
        self.folder = folder
        self.meta = json.loads((folder/"manifest.json").read_text(encoding="utf-8"))
        if self.meta.get("profile", "v1") != self.profile:
            raise ValueError("语料版本不匹配")
        self.verticals = list(self.meta.get("verticals", {}).values())
        names = ["community_pool.jsonl", "candidates.jsonl"]
        if self.profile == "v2":
            names.append("vertical_stats.csv")
        for name in names:
            if digest((folder/name).read_bytes()) != self.meta["outputs_sha256"][name]:
                raise ValueError(f"{name} 与语料清单不一致")
        self.posts = {p["post_id"]:p for p in read_lines(folder/"community_pool.jsonl")}
        self.candidates = [self.posts[r["post_id"]] for r in read_lines(folder/"candidates.jsonl")]
        self.snapshot = self.meta["source"]["snapshot"]
        self.city = self.meta["city"]


V2_FILES = ("taxonomy_v2.json", "centroids.npy", "embedding_ids.json", "embeddings.npy",
            "embedding_meta.json", "tag_pool.jsonl", "router_v2.npz", "router_meta.json")


def load_v2_bundle(corpus_dir=CORPUS_V2, *, corpus=None):
    import numpy as np
    from .embeddings import BGEOnnxEmbedder, DeterministicHashEmbedder, REVISION
    from .router import Router

    corpus = corpus or Corpus(corpus_dir, profile="v2")
    folder = corpus.folder
    hashes = corpus.meta["outputs_sha256"]
    for name in V2_FILES:
        if digest((folder/name).read_bytes()) != hashes.get(name):
            raise ValueError(f"{name} 与 V2 清单不一致")
    tree = load_taxonomy(folder/"taxonomy_v2.json")
    nodes = [*tree["l2"].values(), *tree["l3"].values()]
    if (sorted(n["centroid"] for n in nodes) != list(range(len(nodes)))
            or any(n["vertical"] != tree["l2"][n["parent"]]["parent"] for n in tree["l3"].values())):
        raise ValueError("标签树的质心或垂类不一致")
    ids = json.loads((folder/"embedding_ids.json").read_text("utf-8"))
    meta = json.loads((folder/"embedding_meta.json").read_text("utf-8"))
    if (ids != list(corpus.posts) or meta["corpus_sha256"] != hashes["community_pool.jsonl"]
            or meta["sha256"] != hashes["embeddings.npy"]):
        raise ValueError("向量与语料行序不一致")
    matrix = np.load(folder/"embeddings.npy", allow_pickle=False)
    centers = np.load(folder/"centroids.npy", allow_pickle=False)
    for x, size in ((matrix, len(ids)), (centers, len(tree["l2"])+len(tree["l3"]))):
        if (x.shape != (size, meta["dimension"]) or x.dtype != np.float32
                or not np.allclose(np.linalg.norm(x, axis=1), 1, atol=1e-5)):
            raise ValueError("向量格式无效")
    labels = {}
    for item in read_lines(folder/"tag_pool.jsonl"):
        key, tags = item["post_id"], item["tag_ids"]
        if (key in labels or not 1 <= len(tags) <= 3 or len(set(tags)) != len(tags)
                or any(tree["l3"][t]["vertical"] != corpus.posts[key]["vertical"] for t in tags)):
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


def run_dir(client):
    return RUNS / client.kind


def version(client):
    return fingerprint([client.kind, client.model, TREE, prompts.COMMON, prompts.REVIEW, "review-v1"])


def key_for(client, p):
    return fingerprint([version(client), p["post_id"], p["title"], p["text"]])


def destination(corpus, client):
    return (corpus.folder if client.kind == "live" else run_dir(client)) / "tag_pool.jsonl"


def load_pool(corpus, client):
    path = destination(corpus, client)
    if not path.exists():
        raise ModelError("尚未建立匹配的精选库。请运行 review，或使用 --mode community。")
    items = read_lines(path)
    candidates = {p["post_id"]: p for p in corpus.candidates}
    ready = run_dir(client)/"ready.json"
    if not ready.exists() or json.loads(ready.read_text("utf-8")) != ready_info(corpus, client, items):
        raise ModelError("审核未完成或数据版本已变化，请重新运行 review。")
    result = {}
    for item in items:
        post = candidates[item["post_id"]]
        if item["cache_key"] != key_for(client, post) or item["post_id"] in result:
            raise ModelError("精选记录与语料不一致。")
        review = Review.model_validate(item["review"])
        review.verify(post["text"])
        if not review.keep or review.tag_ids != item["tag_ids"]:
            raise ModelError("精选记录标签无效。")
        result[post["post_id"]] = review.tag_ids
    if not result:
        raise ModelError("精选库为空，请复查资料覆盖与标签。")
    return result


def ready_info(corpus, client, items):
    return {"provider":client.kind, "model":client.model, "version":version(client),
            "candidates":fingerprint([key_for(client,p) for p in corpus.candidates]),
            "pool":fingerprint(items)}


async def curate(corpus, client, limit=None):
    folder = run_dir(client)
    ready = folder/"ready.json"
    queue = corpus.candidates[:limit]
    records, approved = [], []
    for p in queue:
        key = key_for(client,p)
        path = folder/"cache"/(key+".json")
        record = {"post_id":p["post_id"], "cache_key":key, "review_version":version(client),
                  "model":client.model, "provider":client.kind, "cached":path.exists()}
        try:
            if path.exists():
                try:
                    review = Review.model_validate_json(path.read_bytes())
                    review.verify(p["text"])
                except ValueError:
                    record["cached"] = False
            if not record["cached"]:
                review = await validated(client,"review",{"title":p["title"], "text":p["text"],
                                                           "taxonomy":LEAVES},Review)
                save(path,review.model_dump())
            record.update(status="keep" if review.keep else "reject",review=review.model_dump())
            if review.keep:
                item = {k:v for k,v in record.items() if k!="cached"}
                item.update(tag_ids=review.tag_ids,paths=[LEAVES[t] for t in review.tag_ids],
                            evidence_spans=review.evidence_spans)
                approved.append(item)
        except (ModelError, ValueError) as exc:
            record.update(status="pending",error=str(exc) if isinstance(exc,ModelError) else "缓存损坏")
        records.append(record)
        save(folder/"reviews.jsonl", records, lines=True)
        if client.usage or not (folder/"review_usage.json").exists():
            save(folder/"review_usage.json",client.usage)
        if record["status"]=="pending":
            break
    if len(records) < len(corpus.candidates) or any(r["status"]=="pending" for r in records):
        for p in corpus.candidates[len(records):]:
            records.append({"post_id":p["post_id"],"provider":client.kind,"status":"pending"})
        save(folder/"reviews.jsonl",records,lines=True)
        if any("error" in r for r in records):
            raise ModelError(next(r["error"] for r in records if "error" in r))
        return records
    if not approved:
        raise ModelError("没有帖子通过审核，未启用精选库。")
    save(destination(corpus,client),approved,lines=True)
    save(ready,ready_info(corpus,client,approved))
    return records
