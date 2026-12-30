"""Dense and lexical candidate fusion for the four-vertical index."""
from collections import Counter
from dataclasses import dataclass
import re
import unicodedata

import numpy as np
from rank_bm25 import BM25Okapi

from backend.scripts.build_corpus import CFG
from .retrieval import COMMUNITY, STOP, jieba, excerpt
from .router import RoutedQuery
from .freshness import PENALTY, freshness_policy

jieba.setLogLevel(40)
GENERIC = (STOP - {"北京", "旅游", "路线"}) | set(
    "门票 预约 多少钱 方便 怎么样 购买 有没有 价格 便宜 好吃 开车 介绍 教程 选择 办法 直接".split())
ATTR_STOP = set(
    "宝宝 孩子 妈妈 爸爸 家长 老人 父母 黄调 粉调 冷调 暖调 中性调 涂抹 卡粉 斑驳 换乘 汤底 "
    "干皮 油皮 混干 混油 黄皮 白皮 深唇 浅唇 橄榄皮 显白 素颜 试色 持妆 遮瑕 补水 保湿 控油 "
    "克重 安全性 性价比 实用性 舒适度 保质期 持久度 持妆力 遮盖力 适配度".split())
GENERIC_STEMS = set(
    "湿地 森林 主题 人民 城市 生态 亲子 免费 附近 网红 这家 那家 一个 儿童 宝宝 "
    "持妆 养肤 控油 保湿 美白 抗老 清爽 物理 化学 防水 野生 海洋 植物 动物".split())
ADMIN_LOCATIONS = set(
    "北京 上海 天津 重庆 广州 深圳 杭州 成都 南京 西安 武汉 苏州 厦门 青岛 长沙 郑州 合肥 福州 济南 宁波 "
    "无锡 佛山 东莞 珠海 中山 昆明 大理 丽江 三亚 海口 哈尔滨 沈阳 大连 长春 太原 石家庄 南昌 南宁 贵阳 兰州 "
    "银川 西宁 拉萨 乌鲁木齐 香港 澳门 台湾 台北 广东 浙江 江苏 四川 云南 山东 福建 河南 河北 湖北 湖南 安徽 "
    "江西 陕西 山西 辽宁 吉林 黑龙江 广西 贵州 甘肃 青海 海南 新疆 西藏 内蒙古 宁夏 浦东 朝阳 海淀 西城 东城 "
    "丰台 通州 顺义 昌平 怀柔 延庆 密云 徐汇 静安 黄浦 虹口 杨浦 闵行 黄埔 天河 越秀 海珠 番禺 南山 福田 罗湖 "
    "宝安 龙华 西湖 余杭 拱墅 滨江 萧山 锦江 武侯 青羊 金牛 成华 高新".split())
ADMIN_ENDINGS = ("省", "市", "区", "县", "镇", "州")
TOPO_NEXT = set("巷街路桥村山湖河江溪谷湾岛峰麓岭崖")

PLACE_SUFFIX_WORDS = (
    "野生动物园|动物园|游乐园|乐园|公园|影城|博物馆|会员店|火锅店|餐厅|烤肉店|咖啡馆|"
    "幼儿园|早教中心|托育中心|亲子馆"
)
PRODUCT_SUFFIX_WORDS = "精华液|防晒霜|粉底液"
SUFFIX_WORDS = f"{PLACE_SUFFIX_WORDS}|{PRODUCT_SUFFIX_WORDS}"
PLACE_SUFFIX_SET = set(PLACE_SUFFIX_WORDS.split("|"))
PRODUCT_SUFFIX_SET = set(PRODUCT_SUFFIX_WORDS.split("|"))

SUFFIX = re.compile(rf"([\u4e00-\u9fffa-z0-9]{{2,14}}?)({SUFFIX_WORDS})")
PREFIX = re.compile(r"^(?:(?:请问|想问|我想|带娃|带孩子|怎么|推荐|有没有|去|到|在|买|想|找|看|从|用|的|和) *)+")
NUM_UNIT = re.compile(
    r"(?<![a-z0-9])(\d+(?:\.\d+)?\s*(?:千克|公斤|毫升|厘米|毫米|公里|千米|分钟|小时|个月|"
    r"kg|mg|ml|cm|mm|km|[克斤两升米度℃天周岁元块人个只片勺杯寸gl]))(?=[\u4e00-\u9fff])"
)


@dataclass(frozen=True)
class EntitySpec:
    label: str
    core: str
    prefixes: tuple[str, ...] = ()
    parts: tuple[str, ...] = ()
    strong: bool = True

    def matches(self, body: str) -> bool:
        if self.prefixes:
            return self.core in body and any(_prefix_in(p, body) for p in self.prefixes)
        if self.label in body:
            return True
        if self.parts:
            return all(part in body for part in self.parts)
        return self.core in body

    @property
    def terms(self) -> set[str]:
        return {t for t in (self.label, self.core, *self.prefixes, *self.parts) if len(t) >= 2}


def _prefix_in(prefix: str, body: str) -> bool:
    if prefix in body:
        return True
    if len(prefix) >= 3 and prefix.endswith(ADMIN_ENDINGS):
        return prefix[:-1] in body
    return False


def _is_admin_token(word: str, flag: str, df_map: dict) -> bool:
    if len(word) < 2:
        return False
    if word in ADMIN_LOCATIONS or (len(word) >= 3 and word.endswith(ADMIN_ENDINGS) and flag == "ns"):
        return True
    return flag == "ns" and bool(df_map) and df_map.get(word, 0) > 0


def _split_place_prefixes(pos, stem: str, suffix: str, df_map: dict) -> tuple[tuple[str, ...], str]:
    tokens = [(w, f) for w, f in pos.cut(stem) if w.strip()]
    prefixes = []
    consumed = 0
    for idx, (word, flag) in enumerate(tokens):
        if word == "的" and prefixes:
            consumed += len(word)
            continue
        if not _is_admin_token(word, flag, df_map):
            break
        rest = stem[consumed + len(word):].lstrip("的")
        if len(rest) < 2 or rest in GENERIC_STEMS or rest[0] in TOPO_NEXT:
            break
        prefixes.append(word)
        consumed += len(word)
        if idx + 1 < len(tokens) and tokens[idx + 1][0] == "的":
            continue
    if not prefixes:
        return (), stem + suffix
    core_stem = stem[consumed:].lstrip("的")
    if len(core_stem) < 2 or core_stem in GENERIC_STEMS:
        return (), stem + suffix
    return tuple(prefixes), core_stem + suffix


def _preceding_admin_prefixes(pos, text_before: str, df_map: dict) -> tuple[str, ...]:
    chunk = re.split(r"[，。！？、；：,\.!?;:\n]", text_before)[-1].strip()
    if not chunk:
        return ()
    tokens = [(w, f) for w, f in pos.cut(chunk) if w.strip()]
    prefixes = []
    for word, flag in reversed(tokens):
        if word == "的":
            continue
        if _is_admin_token(word, flag, df_map):
            prefixes.append(word)
        else:
            break
    return tuple(reversed(prefixes))


def _split_product_parts(pos, stem: str, suffix: str) -> tuple[str, ...]:
    tokens = [(w, f) for w, f in pos.cut(stem) if w.strip()]
    if len(tokens) < 2:
        return ()
    brand, flag = tokens[0]
    if len(brand) >= 2 and flag in ("nr", "nz", "nt", "eng") and brand not in ATTR_STOP and brand not in GENERIC:
        return (brand, suffix)
    return ()


def _split_compound_ns(word: str, df_map: dict) -> EntitySpec:
    if len(word) >= 4 and (not df_map or df_map.get(word, 0) == 0):
        for size in (3, 2):
            head, tail = word[:size], word[size:]
            if head in ADMIN_LOCATIONS and len(tail) >= 2 and tail not in GENERIC and tail[0] not in TOPO_NEXT:
                return EntitySpec(label=word, core=tail, prefixes=(head,), strong=False)
    return EntitySpec(label=word, core=word, strong=False)


def v2_tokens(text):
    text = unicodedata.normalize("NFKC", text).lower()
    return [t for t in jieba.cut_for_search(text, HMM=False)
            if len(t) > 1 and t not in GENERIC and re.fullmatch(r"[一-鿿a-z0-9]+", t)]


def parse_salient_entities(query, df_map, n_docs) -> list[EntitySpec]:
    import jieba.posseg as pos
    q = NUM_UNIT.sub(r"\1 ", unicodedata.normalize("NFKC", query).lower())
    strong: list[EntitySpec] = []
    for m in SUFFIX.finditer(q):
        raw_stem, suffix = m.group(1), m.group(2)
        stem = PREFIX.sub("", raw_stem).strip()
        if len(stem) < 2 or stem in GENERIC or stem in GENERIC_STEMS:
            continue
        label = stem + suffix
        if suffix in PLACE_SUFFIX_SET:
            prefixes, core = _split_place_prefixes(pos, stem, suffix, df_map)
            if not prefixes and raw_stem == stem:
                prefixes = _preceding_admin_prefixes(pos, q[:m.start()], df_map)
                if prefixes:
                    label = "".join(prefixes) + core
            strong.append(EntitySpec(label=label, core=core, prefixes=prefixes, strong=True))
        elif suffix in PRODUCT_SUFFIX_SET:
            parts = _split_product_parts(pos, stem, suffix)
            strong.append(EntitySpec(label=label, core=label, parts=parts, strong=True))
        else:
            strong.append(EntitySpec(label=label, core=label, strong=True))
    for code in re.findall(r"[a-z]{2,}[- ]?\d{2,}[a-z0-9-]*", q):
        strong.append(EntitySpec(label=code, core=code, strong=True))
    for quoted in re.findall(r"[「《“](.{2,24}?)[」》”]", q):
        if quoted not in GENERIC:
            strong.append(EntitySpec(label=quoted, core=quoted, strong=True))

    strong = list({spec.label: spec for spec in strong if len(spec.label) >= 2 and spec.label not in GENERIC}.values())
    if strong:
        return strong

    weak: list[EntitySpec] = []
    seen = set()
    for word, flag in pos.cut(q):
        if len(word) < 2 or word in GENERIC or word in ATTR_STOP or word in seen:
            continue
        df = df_map.get(word, 0)
        if flag.startswith(("ns", "nt", "nr", "nz")) and (flag == "ns" or df <= max(2, n_docs*.03)):
            seen.add(word)
            weak.append(_split_compound_ns(word, df_map) if flag == "ns" else EntitySpec(label=word, core=word, strong=False))
    return weak


def extract_salient_entities(query, df_map, n_docs):
    return [spec.label for spec in parse_salient_entities(query, df_map, n_docs)]


class HybridIndex:
    def __init__(self, posts, terms, matrix, embedder):
        self.posts = list(posts)
        self.matrix, self.embedder = matrix, embedder
        self.bm = BM25Okapi(terms) if any(terms) else None

    def candidates(self, scores, cosine, mask, mode):
        rows = np.flatnonzero(mask)
        lexical = rows[scores[rows] > 0]
        k = CFG["candidate_k"]
        bm = lexical[np.argsort(-scores[lexical], kind="stable")[:k]]
        dense = rows[np.argsort(-cosine[rows], kind="stable")[:k]]
        br = {i: j for j, i in enumerate(bm, 1)} if mode != "dense" else {}
        dr = {i: j for j, i in enumerate(dense, 1)} if mode != "bm25" else {}
        for i in br.keys() | dr.keys():
            rrf = sum(weight/(CFG["rrf_k"]+ranks[i]) for ranks, weight in
                      ((br, CFG["bm25_weight"]), (dr, CFG["dense_weight"])) if i in ranks)
            yield self.posts[i], dict(bm25=float(scores[i]), bm25_rank=br.get(i), dense_rank=dr.get(i),
                                      dense_sim=float(cosine[i]), rrf_score=rrf)


@dataclass(frozen=True)
class QueryAnalysis:
    terms: frozenset[str]
    sorted_terms: tuple[str, ...]
    entity_specs: tuple[EntitySpec, ...]
    entities: tuple[str, ...]
    entity_terms: frozenset[str]
    term_weights: dict[str, float]
    total_weight: float


class HybridSearch:
    def __init__(self, corpus, labels, matrix, embedder, router, weights, default):
        self.posts, self.labels, self.router = corpus.posts, labels, router
        self.weights, self.default = weights, default
        if matrix is None or len(matrix) != len(corpus.posts):
            raise ValueError("缺少对应的文档向量")
        terms = {k: v2_tokens(" ".join([p["title"], p["text"], *p["tags"]])) for k, p in self.posts.items()}
        self.df = Counter(t for row in terms.values() for t in set(row))
        self.idf = {t: float(np.log1p(len(terms)/df)) for t, df in self.df.items()}
        self.community = HybridIndex(self.posts.values(), list(terms.values()), matrix, embedder)
        rows = {k: i for i, k in enumerate(self.posts)}
        tagged = [terms[k] + [w for t in tags for w in router.tree["l3"][t]["keywords"][:3]]
                  for k, tags in labels.items()]
        self.curated = HybridIndex([self.posts[k] for k in labels], tagged,
                                   matrix[[rows[k] for k in labels]], embedder)

    def analyze_query(self, query: str, *, gated: bool = True) -> QueryAnalysis:
        terms = frozenset(v2_tokens(query))
        entity_specs = tuple(parse_salient_entities(query, self.df, len(self.posts))) if gated else ()
        entities = tuple(spec.label for spec in entity_specs)
        entity_terms = frozenset(t for spec in entity_specs for t in spec.terms)
        term_weights = {t: self.idf[t] for t in terms if t in self.idf}
        total_weight = sum(term_weights.values()) or 1.0
        return QueryAnalysis(
            terms=terms,
            sorted_terms=tuple(sorted(terms)),
            entity_specs=entity_specs,
            entities=entities,
            entity_terms=entity_terms,
            term_weights=term_weights,
            total_weight=total_weight,
        )

    def prepare_request(self, request: RoutedQuery, *, gated: bool = True) -> QueryAnalysis:
        cache = getattr(request, "analysis_cache", None)
        key = (request.query, bool(gated), id(self.df), len(self.posts))
        if isinstance(cache, dict) and key in cache:
            return cache[key]
        analysis = self.analyze_query(request.query, gated=gated)
        if isinstance(cache, dict):
            cache[key] = analysis
        return analysis

    def scopes(self, tool, request):
        if tool == COMMUNITY:
            yield False, np.ones(len(self.posts), dtype=bool)
            return
        if not self.labels or not request.route:
            raise ValueError("精选检索缺少路由或标签")
        route = request.route

        def matching(tags):
            return [bool(tags.intersection(row)) for row in self.labels.values()]

        if route.tag_ids:
            yield False, matching(set(route.tag_ids))
        leaves = self.router.tree["l3"]
        yield "l2", matching({k for k, n in leaves.items() if n["parent"] in route.l2_ids})
        yield "l1", [p["vertical"] in route.l1_labels for p in self.curated.posts]

    def search(self, tool, request, limit, round_no=1, call_id="eval", *, mode="hybrid", gated=True,
               decay_on=True, use_analysis_cache=True):
        if mode not in ("bm25", "dense", "hybrid"):
            raise ValueError("未知召回模式")
        if not isinstance(request, RoutedQuery):
            if self.router:
                request = self.router.prepare(request.query, request.tag_ids)
            else:
                request = RoutedQuery(request.query, self.community.embedder.encode_query(request.query), None)
        index = self.community if tool == COMMUNITY else self.curated
        analysis = (
            self.prepare_request(request, gated=gated)
            if use_analysis_cache
            else self.analyze_query(request.query, gated=gated)
        )
        terms = analysis.terms
        entity_specs = analysis.entity_specs
        entities = list(analysis.entities)
        entity_terms = analysis.entity_terms
        scores = index.bm.get_scores(list(analysis.sorted_terms)) if index.bm and terms else np.zeros(len(index.posts))
        # Reuse the router's dot product only for the matching full index.
        if (tool == COMMUNITY and request.community_scores is not None
                and index.matrix is getattr(self.router, "matrix", None)):
            cosine = request.community_scores
        else:
            cosine = index.matrix @ request.vector
        use_time = tool == COMMUNITY and decay_on
        policy = request.freshness or freshness_policy(request.query)
        penalty = PENALTY[policy] if use_time else 0.0
        term_weights = analysis.term_weights
        total = analysis.total_weight
        for fallback, mask in self.scopes(tool, request):
            hits = []
            for p, detail in index.candidates(scores, cosine, mask, mode):
                body = " ".join([p["title"], p["text"], *p["tags"]]).lower()
                if gated and not any(spec.matches(body) for spec in entity_specs):
                    cutoff = CFG["entity_override_sim"] if entity_specs else CFG["min_dense_sim"]
                    if detail["dense_sim"] < cutoff:
                        continue
                # RRF compresses neighbouring ranks. Retain absolute semantic strength
                # and term coverage, then apply a bounded recency discount.
                fused = detail["rrf_score"] * (CFG["rrf_k"] + 1)
                coverage = sum(w for t, w in term_weights.items() if t in body) / total
                if mode == "hybrid":
                    relevance = .50*fused + .35*max(0., detail["dense_sim"]) + .15*coverage
                else:
                    relevance = fused
                decay = self.weights.get(p["post_id"], self.default)
                weight = 1.0 - penalty*(1.0-decay)
                hits.append(dict(post_id=p["post_id"], title=p["title"], published_at=p["published_at"],
                                 unknown_date=not p["published_at"], tool=tool, round=round_no, call_id=call_id,
                                 **detail, term_coverage=coverage, relevance=relevance,
                                 time_weight=weight, score=weight*relevance))
            if hits:
                break
        hits.sort(key=lambda h: (-h["score"], h["post_id"]))
        hits = hits[:limit]
        for i, hit in enumerate(hits, 1):
            hit["rank"] = i
            hit["excerpt"] = excerpt(self.posts[hit["post_id"]]["text"], terms | entity_terms)
        return dict(status="ok" if hits else "empty", hits=hits, fallback=fallback, freshness=policy,
                    decay_enabled=use_time, retrieval_mode=mode, gated_entities=entities if not hits else [])
