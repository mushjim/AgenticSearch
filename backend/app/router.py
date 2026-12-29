"""Cascade training and NumPy-only prediction. All query state is request-local."""
from dataclasses import dataclass, field
from collections import Counter
import json
import re
import time

import numpy as np

from .embeddings import normalize
from .store import save
from backend.scripts.build_corpus_v2 import CFG


def softmax(logits):
    exp = np.exp(logits - logits.max(axis=-1, keepdims=True))
    return exp / exp.sum(axis=-1, keepdims=True)


def fit_stage(x, y):
    from sklearn.linear_model import LogisticRegression
    classes = np.unique(y)
    if len(classes) == 1:
        return classes.tolist(), np.zeros((1, x.shape[1]), np.float32), np.zeros(1, np.float32)
    # scikit-learn 1.10 uses alpha = 1/C.
    clf = LogisticRegression(alpha=0.5, class_weight="balanced", max_iter=300).fit(x, y)
    w, b = clf.coef_, clf.intercept_
    if len(classes) == 2 and len(w) == 1:
        w, b = np.vstack((-w, w))/2, np.concatenate((-b, b))/2
    return classes.tolist(), w.astype(np.float32), b.astype(np.float32)


def fit(x, vertical, leaf):
    classes, w, b = fit_stage(x, vertical)
    labels, params = {"l1": classes}, {"W_l1": w, "b_l1": b}
    for v in classes:
        idx = vertical == v
        labels[v], params["W_"+v], params["b_"+v] = fit_stage(x[idx], leaf[idx])
        params["C_"+v] = normalize([x[leaf == k].mean(axis=0) for k in labels[v]])
    return labels, params


def active(prob):
    order = np.argsort(-prob, kind="stable")
    if len(order) == 1 or (prob[order[0]] >= .65 and prob[order[0]] - prob[order[1]] >= .15):
        return order[:1]
    return order[:2]


def leaf_scores(q, v, weights, overlap=0):
    linear = softmax(q @ weights["W_"+v].T + weights["b_"+v])
    return .60*linear + .30*(q @ weights["C_"+v].T) + .10*overlap


def cross_validate(x, vertical, leaf):
    """Fixed Ward assignments are pseudo-labels. Refit classifiers and prototypes per fold."""
    from sklearn.model_selection import StratifiedKFold
    from sklearn.metrics import f1_score
    folds = min(5, int(np.unique(leaf, return_counts=True)[1].min()))
    if folds < 2:
        return {"folds": 0}
    pred = np.empty_like(vertical)
    top2 = top1_leaf = top3_leaf = cascade = 0
    for train, test in StratifiedKFold(folds, shuffle=True, random_state=42).split(x, leaf):
        labels, w = fit(x[train], vertical[train], leaf[train])
        probs = softmax(x[test] @ w["W_l1"].T + w["b_l1"])
        scores = {v: leaf_scores(x[test], v, w) for v in labels["l1"]}
        for row, i in enumerate(test):
            order = np.argsort(-probs[row])
            pred[i] = labels["l1"][order[0]]
            top2 += int(vertical[i] in [labels["l1"][j] for j in order[:2]])
            v = vertical[i]
            conditional = [labels[v][j] for j in np.argsort(-scores[v][row])[:3]]
            top1_leaf += int(leaf[i] == conditional[0])
            top3_leaf += int(leaf[i] in conditional)
            candidates = [(float(s), k) for j in active(probs[row])
                          for k, s in zip(labels[labels["l1"][j]], scores[labels["l1"][j]][row])
                          if s >= CFG["min_l3_conf"]]
            cascade += int(leaf[i] in [k for _, k in sorted(candidates, reverse=True)[:3]])
    return dict(folds=folds, l1_top1=float((pred == vertical).mean()), l1_top2=top2/len(x),
                macro_f1=float(f1_score(vertical, pred, average="macro")),
                l3_top1=top1_leaf/len(x), l3_top3=top3_leaf/len(x), cascade_top3=cascade/len(x))


def train_router(folder, posts, x, primary, tree):
    from threadpoolctl import threadpool_limits
    vertical, leaf = np.array([p["vertical"] for p in posts]), np.array(primary)
    with threadpool_limits(limits=1):
        cv = cross_validate(x, vertical, leaf)
        labels, params = fit(x, vertical, leaf)
    np.savez(folder/"router_v2.npz", **params)
    meta = dict(classes=labels, cv=cv, keywords={k: n["keywords"] for k, n in tree["l3"].items()})
    save(folder/"router_meta.json", meta)
    return meta


@dataclass
class RouteResult:
    l1_labels: list[str]
    l1_scores: list[float]
    tag_ids: list[str]
    l3_scores: list[float]
    confidence: float
    fallback_to_l2: bool
    elapsed_ms: float
    l2_ids: list[str]
    explicit: bool = False

    def event(self, tree):
        return dict(l1=[tree["l1"][v]["name"] for v in self.l1_labels],
                    l3=[tree["l3"][k]["name"] for k in self.tag_ids],
                    confidence=self.confidence, ms=self.elapsed_ms, explicit=self.explicit,
                    fallback_to_l2=self.fallback_to_l2)


@dataclass
class RoutedQuery:
    query: str
    vector: np.ndarray
    route: RouteResult
    community_scores: np.ndarray | None = None
    freshness: str | None = None
    analysis_cache: dict = field(default_factory=dict, repr=False, compare=False)

    @property
    def tag_ids(self):
        return self.route.tag_ids


PRIORS = {
    "food": ("美食", "火锅", "烘焙", "餐厅", "吃什么", "食谱", "减脂餐"),
    "beauty": ("口红", "彩妆", "面膜", "护肤", "粉底", "防晒"),
    "parenting": ("带娃", "宝宝", "育儿", "新生儿", "母婴", "辅食"),
    "travel": ("旅游", "景点", "门票", "高铁", "旅行", "徒步", "露营"),
}


class Router:
    def __init__(self, folder, tree, embedder, *, matrix=None, posts=None):
        self.tree, self.embedder = tree, embedder
        self.meta = json.loads((folder/"router_meta.json").read_text("utf-8"))
        self.classes = self.meta["classes"]
        with np.load(folder/"router_v2.npz", allow_pickle=False) as data:
            self.weights = dict(data)
        if set(self.classes["l1"]) != set(tree["l1"]):
            raise ValueError("路由垂类与标签树不一致")
        for v, labels in self.classes.items():
            expected = tree["l1"] if v == "l1" else {k for k, n in tree["l3"].items() if n["vertical"] == v}
            if set(labels) != set(expected):
                raise ValueError("路由标签与标签树不一致")
            for key in (["W_", "b_"] if v == "l1" else ["W_", "b_", "C_"]):
                a = self.weights[key+v]
                shape = (len(labels),) if key == "b_" else (len(labels), embedder.dimension)
                if a.shape != shape or not np.isfinite(a).all():
                    raise ValueError("路由权重无效")
        self.matrix = matrix
        # Generic shared words (e.g. 路线) cannot distinguish travel destinations.
        travel = {k: self.meta["keywords"][k] for k in self.classes.get("travel", [])}
        frequency = Counter(t for terms in travel.values() for t in terms)
        self.topics = {k: [t for t in terms[:2] if frequency[t] == 1] for k, terms in travel.items()}
        self.distinct_terms = {t for t, count in frequency.items() if count == 1}
        if matrix is not None:
            # Assign every post to its closest prototype within its own vertical.
            # The curated subset alone misses uncommon destinations and products.
            domains = np.asarray([p["vertical"] for p in posts])
            self.post_text = [" ".join((p["title"], *p["tags"], p["text"])).lower() for p in posts]
            if domains.shape != (len(matrix),) or set(domains) != set(self.classes["l1"]):
                raise ValueError("文档垂类与路由向量不一致")
            self.post_leaves = np.empty(len(matrix), dtype=object)
            for v in self.classes["l1"]:
                mask = domains == v
                closest = (matrix[mask] @ self.weights["C_"+v].T).argmax(axis=1)
                self.post_leaves[mask] = np.asarray(self.classes[v])[closest]

    def _support(self, text, similarities):
        """Prefer a shared phrase. Without one, require multiple close neighbours."""
        if similarities is None:
            return {}, ""
        count = min(8, len(similarities))
        top = np.argpartition(-similarities, count-1)[:count]
        top = top[similarities[top] >= CFG["min_dense_sim"]]
        if not len(top):
            return {}, ""
        best = similarities[top].max()
        phrases = {part[i:i+3] for part in re.findall(r"[一-鿿a-z0-9]{3,}", text.lower())
                   for i in range(len(part)-2)}
        matches = {i for i in top if similarities[i] >= best-.12 and
                   any(term in self.post_text[i] for term in phrases)}
        close = [i for i in top if similarities[i] >= best-.06 or i in matches]
        context = " ".join(self.post_text[i] for i in close)
        if not matches and len(close) < 2:
            return {}, context
        votes = Counter()
        for i in close:
            votes[self.post_leaves[i]] += float(np.exp((similarities[i]-best)/.04))
        total = votes.total()
        return {k: weight/total for k, weight in votes.items()}, context

    def prepare(self, text, tags=()):
        vector = self.embedder.encode_query(text)
        start = time.perf_counter()
        similarities = self.matrix @ vector if self.matrix is not None else None
        route = self._route(text, vector, tags, similarities, start)
        return RoutedQuery(text, vector, route, similarities)

    def route(self, text, vector=None, tags=()):
        q = self.embedder.encode_query(text) if vector is None else vector
        start = time.perf_counter()
        similarities = self.matrix @ q if self.matrix is not None and not tags else None
        return self._route(text, q, tags, similarities, start)

    def _route(self, text, q, tags, similarities, start):
        nodes = self.tree["l3"]
        if tags:
            if len(set(tags)) != len(tags) or len(tags) > 3 or not set(tags) <= nodes.keys():
                raise ValueError("无效的 V2 叶标签")
            selected = list(dict.fromkeys(nodes[k]["vertical"] for k in tags))
            ids = list(tags)
            l1, scores = [1.0]*len(selected), [1.0]*len(tags)
            branches = [nodes[k]["parent"] for k in tags]
        else:
            w = self.weights
            prior = np.array([.45*any(t in text for t in PRIORS.get(v, ())) for v in self.classes["l1"]])
            probs = softmax(w["W_l1"] @ q + w["b_l1"] + prior)
            order = active(probs)
            support, context = self._support(text, similarities)
            if len(order) == 2 and support and not prior[order[1]]:
                if all(nodes[k]["vertical"] == self.classes["l1"][order[0]] for k in support):
                    order = order[:1]
            selected = [self.classes["l1"][j] for j in order]
            l1 = probs[order].tolist()
            ranked, branches = [], []
            for v in selected:
                keys = self.classes[v]
                overlap = np.array([float(any(t in text for t in self.meta["keywords"][k])) for k in keys])
                values = leaf_scores(q, v, w, overlap)
                evidence = np.array([support.get(k, 0.) for k in keys])
                if evidence.sum() >= .5:
                    # Keep model evidence for ambiguous queries. A concentrated
                    # neighbourhood can promote a leaf absent from the initial top 3.
                    values = .6*values + .4*evidence
                branch = keys[values.argmax()]
                if v == "travel" and similarities is not None:
                    for i, key in enumerate(keys):
                        topics = self.topics[key]
                        if any(term in text for term in topics):
                            values[i] += .2*(1-values[i])
                        elif (topics and not any(term in context for term in topics)
                              and not any(term in self.distinct_terms and term in text
                                          for term in self.meta["keywords"][key])):
                            # Don't route to a named destination unsupported by
                            # either the query or its nearest posts.
                            values[i] = 0
                branches.append(nodes[branch]["parent"])
                cutoff = max(CFG["min_l3_conf"], .60*values.max())
                ranked.extend((float(s), k) for k, s in zip(keys, values) if s >= cutoff)
            top = sorted(ranked, reverse=True)[:3]
            ids, scores = [k for _, k in top], [s for s, _ in top]
            if ids:
                branches = [nodes[k]["parent"] for k in ids]
        ms = (time.perf_counter()-start)*1000
        return RouteResult(selected, l1, ids, scores, l1[0], not ids, ms, list(dict.fromkeys(branches)), bool(tags))
