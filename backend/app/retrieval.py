"""Shared tokenization, time decay, excerpting, retriever facade, and budgeted merging."""
from datetime import date
from functools import lru_cache
import logging
import re
from statistics import median
import unicodedata
import warnings

with warnings.catch_warnings():
    warnings.filterwarnings("ignore", message="pkg_resources is deprecated as an API.*")
    import jieba

from .schemas import CONFIG

TAG, COMMUNITY = "tag_search", "community_search"
MODES = {"community": (COMMUNITY,), "tag": (TAG,), "dual": (TAG, COMMUNITY)}
STOP = set(
    "北京 旅游 旅行 攻略 分享 到底 可以 怎么 如何 一个 什么 有没有 请问 推荐 需要 今天 适合 还有 能否 这里 这个 行程 我们 现在 想要 哪里 多少 计划 附近 哪些 一下 能不 能不能 时间 路线".split()
)


def norm(text):
    text = unicodedata.normalize("NFKC", text).lower()
    for term, alias in CONFIG["aliases"].items():
        text = text.replace(term, alias)
    text = re.sub(r"(?<=\d)\s*km(?![a-z])", "公里", text)
    text = re.sub(r"(?<=\d)\s*m(?![a-z])", "米", text)
    text = re.sub(r"(?<=\d)\s+(?=公里|米|元|号线)", "", text)
    return " ".join(text.split())


@lru_cache(maxsize=1)
def tokenizer():
    jieba.setLogLevel(logging.ERROR)
    cut = jieba.Tokenizer()
    cut.initialize()
    for word in CONFIG["words"]:
        cut.add_word(word, 100000)
    return cut


def tokens(text):
    return [
        t
        for t in tokenizer().cut_for_search(norm(text), HMM=False)
        if len(t) > 1 and t not in STOP and re.fullmatch(r"[\u4e00-\u9fffa-z0-9]+", t)
    ]


def decay(day, snapshot):
    age = (date.fromisoformat(snapshot) - date.fromisoformat(day)).days
    return 2 ** (-max(age, 0) / CONFIG["half_life_days"])


def excerpt(text, terms):
    size = CONFIG["excerpt_chars"]
    if len(text) <= size:
        return text
    offsets = {
        max(0, min(len(text) - size, m.start() - 80))
        for t in terms
        for m in re.finditer(re.escape(t), text.lower())
    }

    def relevance(i):
        piece = text[i : i + size].lower()
        return (sum(len(t) for t in terms if t in piece), -i)

    best = max(offsets or {0}, key=relevance)
    return text[best : best + size]


class Retriever:
    def __init__(self, corpus, labels, *, embedder, doc_embeddings, router):
        self.labels = labels
        self.router = router
        self.weights = {
            k: decay(p["published_at"], corpus.snapshot)
            for k, p in corpus.posts.items()
            if p["published_at"]
        }
        self.default = median(self.weights.values()) if self.weights else 1.0
        from .hybrid import HybridSearch

        self.hybrid = HybridSearch(corpus, labels, doc_embeddings, embedder, router, self.weights, self.default)
        self.community, self.curated = self.hybrid.community, self.hybrid.curated

    def search(self, tool, request, limit, round_no, call_id, *, use_analysis_cache=True):
        if tool not in MODES["dual"] or not 1 <= limit <= CONFIG["per_call"]:
            raise ValueError("非法工具或返回数")
        return self.hybrid.search(
            tool,
            request,
            limit,
            round_no,
            call_id,
            use_analysis_cache=use_analysis_cache,
        )


def merge(sources, outputs, cap):
    """Compare hits at equal rank across parallel tools and deduplicate by post_id."""
    known = {s["post_id"]: s for s in sources}
    for rank in range(CONFIG["per_call"]):
        candidates = [r["hits"][rank] for r in outputs if len(r["hits"]) > rank]
        if candidates and all("score" in h for h in candidates):
            candidates.sort(key=lambda h: (-h["score"], h["post_id"]))
        for hit in candidates:
            key = hit["post_id"]
            if key not in known:
                if len(sources) >= cap:
                    continue
                source = {k: hit[k] for k in ("post_id", "title", "published_at", "excerpt")}
                source.update(ref=len(sources) + 1, via=[])
                known[key] = source
                sources.append(source)
            known[key]["via"].append({k: hit[k] for k in ("round", "call_id", "tool", "rank")})
