"""Two BM25 indexes and deterministic, budgeted evidence merging."""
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
from rank_bm25 import BM25Okapi

from .schemas import CONFIG, LEAVES

TAG, COMMUNITY = "tag_search", "community_search"
MODES = {"community":(COMMUNITY,), "tag":(TAG,), "dual":(TAG,COMMUNITY)}
STOP = set("北京 旅游 旅行 攻略 分享 到底 可以 怎么 如何 一个 什么 有没有 请问 推荐 需要 今天 适合 还有 能否 这里 这个 行程 我们 现在 想要 哪里 多少 计划 附近 哪些 一下 能不 能不能 时间 路线".split())


def norm(text):
    text = unicodedata.normalize("NFKC", text).lower()
    for term, alias in CONFIG["aliases"].items():
        text = text.replace(term,alias)
    text = re.sub(r"(?<=\d)\s*km(?![a-z])", "公里",text)
    text = re.sub(r"(?<=\d)\s*m(?![a-z])", "米", text)
    text = re.sub(r"(?<=\d)\s+(?=公里|米|元|号线)", "", text)
    return " ".join(text.split())


@lru_cache(maxsize=1)
def tokenizer():
    jieba.setLogLevel(logging.ERROR)
    cut = jieba.Tokenizer()
    cut.initialize()
    for word in CONFIG["words"] + CONFIG["places"]:
        cut.add_word(word, 100000)
    return cut


def tokens(text):
    return [t for t in tokenizer().cut_for_search(norm(text), HMM=False)
            if len(t)>1 and t not in STOP and re.fullmatch(r"[\u4e00-\u9fffa-z0-9]+",t)]


def decay(day, snapshot):
    age = (date.fromisoformat(snapshot)-date.fromisoformat(day)).days
    return 2 ** (-max(age,0)/CONFIG["half_life_days"])


def excerpt(text, terms):
    size = CONFIG["excerpt_chars"]
    if len(text) <= size:
        return text
    offsets = {max(0,min(len(text)-size,m.start()-80)) for t in terms
               for m in re.finditer(re.escape(t),text.lower())}
    def relevance(i):
        piece = text[i:i+size].lower()
        return (sum(len(t) for t in terms if t in piece), -i)
    best = max(offsets or {0},key=relevance)
    return text[best:best+size]


class Index:
    def __init__(self, posts, labels):
        self.posts = list(posts)
        self.terms = []
        for p in self.posts:
            fields = [p["title"],p["text"],*p["tags"]]
            fields.extend(LEAVES[t][-1] for t in labels.get(p["post_id"],[]))
            self.terms.append(tokens(" ".join(fields)))
        self.bm = BM25Okapi(self.terms) if any(self.terms) else None

    def rank(self, terms, allowed=None, places=()):
        if not self.bm or not terms:
            return []
        scores = self.bm.get_scores(sorted(terms))
        rows = []
        for i,p in enumerate(self.posts):
            if allowed is not None and p["post_id"] not in allowed:
                continue
            if not terms.intersection(self.terms[i]):
                continue
            if places and not any(site in p["text"] or site in p["title"] for site in places):
                continue
            rows.append((p,float(scores[i])))
        return sorted(rows,key=lambda pair:(-pair[1],pair[0]["post_id"]))


class Retriever:
    def __init__(self, corpus, labels, *, embedder=None, doc_embeddings=None, router=None):
        self.labels = labels
        self.router = router
        self.hybrid = None
        self.weights = {k:decay(p["published_at"],corpus.snapshot)
                        for k,p in corpus.posts.items() if p["published_at"]}
        self.default = median(self.weights.values()) if self.weights else 1.0
        if embedder is None:
            self.community = Index(corpus.posts.values(),{})
            self.curated = Index([corpus.posts[k] for k in labels],labels)
        else:
            from .hybrid import HybridSearch
            self.hybrid = HybridSearch(corpus, labels, doc_embeddings, embedder, router, self.weights, self.default)
            self.community, self.curated = self.hybrid.community, self.hybrid.curated

    def search(self, tool, request, limit, round_no, call_id, *, use_analysis_cache=True):
        if tool not in MODES["dual"] or not 1 <= limit <= CONFIG["per_call"]:
            raise ValueError("非法工具或返回数")
        if self.hybrid:
            return self.hybrid.search(tool, request, limit, round_no, call_id,
                                      use_analysis_cache=use_analysis_cache)
        terms = set(tokens(request.query))
        places = [w for w in CONFIG["places"] if w in norm(request.query)]
        fallback = False
        if tool == TAG:
            if not self.labels:
                raise ValueError("尚无精选库")
            allowed = {k for k,tags in self.labels.items() if set(tags).intersection(request.tag_ids)}
            rows = self.curated.rank(terms, allowed, places) if allowed else []
            if not rows:
                fallback = True
                rows = self.curated.rank(terms, places=places)
        else:
            rows = self.community.rank(terms, places=places)
        hits = []
        for i,(p,bm) in enumerate(rows,1):
            weight = self.weights.get(p["post_id"],self.default) if tool==COMMUNITY else 1.0
            hits.append(dict(post_id=p["post_id"],title=p["title"],published_at=p["published_at"],
                             unknown_date=not p["published_at"],tool=tool, round=round_no,call_id=call_id,
                             excerpt=excerpt(p["text"],terms),bm25=bm, bm25_rank=i,
                             time_weight=weight,score=weight/(10+i)))
        hits.sort(key=lambda h:(-h["score"],h["post_id"]))
        hits = hits[:limit]
        for i,h in enumerate(hits,1):
            h["rank"] = i
        return {"status":"ok" if hits else "empty", "fallback":fallback, "hits":hits,
                "decay_enabled":tool==COMMUNITY and bool(self.weights)}


def merge(sources, outputs, cap):
    """Preserve V1 order. Compare V2 hits at equal rank across the parallel tools."""
    known = {s["post_id"]:s for s in sources}
    for rank in range(CONFIG["per_call"]):
        candidates = [r["hits"][rank] for r in outputs if len(r["hits"]) > rank]
        if candidates and all("relevance" in h for h in candidates):
            candidates.sort(key=lambda h: (-h["score"], h["post_id"]))
        for hit in candidates:
            key = hit["post_id"]
            if key not in known:
                if len(sources) >= cap:
                    continue
                source = {k:hit[k] for k in ("post_id","title","published_at","excerpt")}
                source.update(ref=len(sources)+1,via=[])
                known[key] = source
                sources.append(source)
            known[key]["via"].append({k:hit[k] for k in ("round","call_id","tool","rank")})
