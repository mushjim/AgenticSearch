"""Online answers: check evidence locally, review each statement, then compose fluent prose."""
import asyncio
from dataclasses import dataclass
import json
import re
import time
import unicodedata
from typing import Annotated

from pydantic import Field, StringConstraints, ValidationInfo, model_validator

from .freshness import confuses_dates, realtime_notice
from .hybrid import ADMIN_LOCATIONS, ATTR_STOP, GENERIC, parse_salient_entities, v2_tokens
from .retrieval import jieba
from .latency import (
    LatencyFlags,
    SpeculativeGuard,
    conservative_prompt_tokens,
    estimate_speculative_call_cost,
)
from .llm import ModelError, validated
from .prompts import COMMON_V2, COMPOSE_V2, PROMPT_VERSIONS
from .schemas import Record, Text


_DIGITS = dict(zip("一二两三四五六七八九", "1223456789"))
ComposeText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2500)]
_MULTI_TOPIC_RE = re.compile(r"两个独立问题|分别告诉我|两件事|另想问|分开答|顺便问|另外一个问题")
_UNMAPPED_CODE_QUERY_RE = re.compile(r"(?:\d{2,4}[、,/\s]+){2,}\d{2,4}|名称和编号|色号对应|编号对应")
_BAD_LEAD_START_RE = re.compile(
    r"^(?:它|这|那|该帖|该攻略|原帖|本帖|另外|此外|同时|还有|不过|但是|然后|其次|第二|第三|最后|"
    r"其中|上述|前者|后者|另一款|并且|而且|如果|若|因为|所以|[-•])"
)
_DEFENSIVE_REALTIME_MISSING_RE = re.compile(
    r"官方实时|实时(?:价格|租金|库存|余票|票价|现价|状态|信息|情况|收费|政策)|"
    r"即时(?:价格|售价|租金|库存)|当日(?:实时|库存|现价|价格|余票)|"
    r"最新(?:政策|价格|租金|收费|营业时间|菜单|规定|情况)|官方最新"
)
_DEFENSIVE_BOILERPLATE_RE = re.compile(
    r"(?:"
    r"(?:出发前|前往前|购买前|选购时|去之前|安排前|点单前)(?:最好|建议|还请|请)?(?:再)?(?:向|找|联系)?(?:官方|门店|店家|餐厅|景区|品牌方|当地|原帖)?[^。！？\n]{0,10}(?:确认|核对|核实|查一下)"
    r"|(?:建议|最好|还请)(?:你)?(?:直接)?(?:再)?(?:联系(?:店家|门店|官方)|向(?:官方|门店|店家|餐厅|品牌方)[^。！？\n]{0,6}(?:确认|核对)|核对(?:一下)?(?:原帖|官方|门店|最新|店铺位置|菜单)|找(?:更完整的|专门的)[^。！？\n]{0,12}(?:核对|确认)|结合(?:实车|其他|实际)[^。！？\n]{0,8}(?:确认|核对)|到店(?:或看官方菜单)?确认)"
    r"|(?:还)?需要(?:你)?结合(?:实车|实际)[^。！？\n]{0,8}(?:确认|核对)"
    r"|(?:具体|最新情况|实际)?(?:还)?请以[^。！？\n]{0,6}(?:官方|原帖|门店|现场)[^。！？\n]{0,8}为准"
    r"|具体以[^。！？\n]{0,6}(?:官方|原帖|门店|现场)[^。！？\n]{0,8}为准"
    r"|不同笔记(?:的)?反馈(?:略有|有)出入"
    r"|(?:以上|内容)?仅供参考"
    r"|(?:政策|价格|收费|菜单|规则|情况)可能(?:会|有)?(?:调整|变动|变化)"
    r")"
)
_UNPROMPTED_MISSING_TAIL_RE = re.compile(
    r"(?:这几篇|现有|本地)笔记(?:里)?(?:都)?(?:没有|未)(?:提到|提及|涉及|写到)"
)

_UNIT_CANON = {
    "个小时": "小时",
    "小时": "小时",
    "分钟": "分钟",
    "分": "分钟",
    "千克": "千克",
    "公斤": "千克",
    "kg": "千克",
    "克": "克",
    "g": "克",
    "斤": "斤",
    "两": "两",
    "毫升": "毫升",
    "ml": "毫升",
    "升": "升",
    "米": "米",
    "公里": "公里",
    "千米": "公里",
    "km": "公里",
    "厘米": "厘米",
    "公分": "厘米",
    "cm": "厘米",
    "毫米": "毫米",
    "mm": "毫米",
    "℃": "度",
    "°c": "度",
    "摄氏度": "度",
    "度": "度",
    "天": "天",
    "周": "周",
    "星期": "周",
    "礼拜": "周",
    "个月": "个月",
    "月龄": "个月",
    "岁": "岁",
    "元": "元",
    "块钱": "元",
    "块": "元",
    "勺": "勺",
    "杯": "杯",
    "寸": "寸",
    "样": "样",
    "张": "张",
    "支": "支",
    "层": "层",
}
_UNIT_PATTERN = "|".join(sorted((re.escape(k) for k in _UNIT_CANON), key=len, reverse=True))
_NUM_UNIT_RE = re.compile(
    rf"(?<![\d.])(\d+(?:\.\d+)?)(?:\s*[-]\s*(\d+(?:\.\d+)?))?\s*({_UNIT_PATTERN})(?![a-z])"
)

_NEG_PREFIX = r"(?:不用|无需|不必|不需要|不能|不可|不得|不要|不建议|不推荐|无法|难以|并未|没有出现|没有|没|并非|非|别|禁止|切忌|不)"
_POLARITY_ANCHORS = (
    "冷藏", "烘烤", "烤箱", "预约", "售票", "现场售票", "免费", "收费", "闭馆",
    "沾杯", "卡粉", "浮粉", "拔干", "直达", "停车", "电子玩具", "声光电",
    "一开始就放", "先涂完整张脸", "分区上妆", "叠涂", "焯水", "腌制",
    "洗澡", "晃动", "退掉", "外车", "进不去", "严丝合缝", "缝隙",
    "好清理", "易清理", "省心", "遮盖", "显白", "荧光",
)
_ANTONYM_PAIRS = (
    ("免费", "收费"),
    ("严丝合缝", "缝隙大"),
    ("严丝合缝", "缝隙超大"),
    ("好清理", "难清理"),
    ("易清理", "难清理"),
    ("省心", "费劲"),
    ("淡雅", "浓烈"),
)
_FOCUS_STOP = (
    GENERIC
    | ATTR_STOP
    | set(
        "什么 怎么 如何 哪些 还有 可以 时候 多久 多少 游戏 玩具 东西 问题 方法 做法 建议 推荐 适合 "
        "体会 同月龄 月龄 体验 分别 告诉 一下 应该 需要 比较 哪个 哪支 哪里 哪条 几点 几度 几分钟 "
        "几样 几个 几张 怎么去 怎么走 怎么买 怎么选 能不能 有没有 要不要 是不是 真的 特别 非常 "
        "日常 通勤 素颜 个人 原帖 帖子 笔记 攻略 摘录 原文 名称 编号 对应 关系 "
        "不用 不要 不能 没有 没用 如果 要是 除了 还是 或者 以及 自己 刚才 那个 那里 这里 这样 "
        "一样 什么样 为什么 具体 重点 的话 改成 保证 考虑 直说 外面 进去 更好 一次 一支 一款 "
        "两个 三个 五个 第一 第二 开始 正常 以内 分开 两件 独立 每天 安排 方式 超过 完整 精简".split()
    )
)


def canonical(text):
    """Compare equivalent units and punctuation without changing the cited source."""
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(
        r"(?<![零一二两三四五六七八九十百])([一二两三四五六七八九])(?=分钟|个小时|小时|个月|月龄|周|克|样|天|勺|寸|层)",
        lambda m: _DIGITS[m[1]],
        text,
    )
    text = re.sub(r"(?<!\d)([1-9])、([1-9])(00|000)(?=米|克|元)", r"\1\3-\2\3", text)
    return re.sub(r"(?<=\d)\s*[-—–~至]\s*(?=\d)", "-", text)


def compact(text):
    return re.sub(r"\s+", "", canonical(text))


def numbers(text):
    return set(re.findall(r"\d+(?:\.\d+)?", canonical(text)))


def extract_num_units(text: str) -> set[tuple[str, str]]:
    """Extract canonical (number, unit) pairs from text after stripping citations."""
    cleaned = re.sub(r"\[\d+\]", " ", canonical(text))
    pairs: set[tuple[str, str]] = set()
    for m in _NUM_UNIT_RE.finditer(cleaned):
        n1, n2, raw_unit = m.group(1), m.group(2), m.group(3)
        unit = _UNIT_CANON.get(raw_unit, raw_unit)
        pairs.add((n1, unit))
        if n2:
            pairs.add((n2, unit))
    return pairs


def _date_numbers(iso_text):
    if not iso_text:
        return set()
    out = set()
    for token in re.findall(r"\d+", str(iso_text)):
        out.add(token)
        out.add(str(int(token)))
    return out


def _extract_entities_for_fact(text: str) -> set[str]:
    norm_text = canonical(text)
    entities: set[str] = set()
    for code in re.findall(r"(?<![a-z0-9])[a-z]{2,}[- ]?\d{2,}[a-z0-9-]*", norm_text):
        entities.add(code.replace(" ", "").replace("-", ""))
    for shade in re.findall(r"#[a-z]?\d{2,4}", norm_text):
        entities.add(shade)
    for spec in parse_salient_entities(text, {}, 100):
        entities.add(spec.core.lower())
        entities.add(spec.label.lower())
    for bold in re.findall(r"\*\*([^*]{2,20})\*\*", text):
        cleaned = canonical(bold).strip()
        if cleaned and cleaned not in _FOCUS_STOP:
            entities.add(cleaned)
    for quoted in re.findall(r"[“「《]([^”」》]{2,16})[”」》]", text):
        cleaned = canonical(quoted).strip()
        if cleaned and cleaned not in _FOCUS_STOP and not re.search(r"[，。！？]", cleaned):
            entities.add(cleaned)
    return entities


def _extract_polarity(text: str) -> tuple[set[str], set[str]]:
    """Return (positive_anchors, negated_anchors) for domain actions and explicit negated phrases."""
    c = canonical(text)
    pos: set[str] = set()
    neg: set[str] = set()
    for anchor in _POLARITY_ANCHORS:
        if anchor not in c:
            continue
        neg_pat = re.compile(rf"{_NEG_PREFIX}(?:[\u4e00-\u9fff]{{0,2}})?{re.escape(anchor)}")
        # Check every occurrence so mixed contexts don't misclassify.
        found_neg = False
        found_pos = False
        for m in re.finditer(re.escape(anchor), c):
            window = c[max(0, m.start() - 6):m.end()]
            if neg_pat.search(window):
                found_neg = True
            else:
                found_pos = True
        if found_neg and not found_pos:
            neg.add(anchor)
        elif found_pos and not found_neg:
            pos.add(anchor)
    return pos, neg


def _polarity_conflicts(bound_texts: list[str], seg_text: str) -> list[str]:
    """Detect negation reversals or antonym contradictions between bound facts and a segment."""
    fact_pos: set[str] = set()
    fact_neg: set[str] = set()
    for t in bound_texts:
        p, n = _extract_polarity(t)
        fact_pos |= p
        fact_neg |= n
    # If facts themselves express both polarities for an anchor, treat as ambiguous (no conflict).
    shared = fact_pos & fact_neg
    fact_pos -= shared
    fact_neg -= shared

    seg_pos, seg_neg = _extract_polarity(seg_text)
    conflicts: list[str] = []
    for term in sorted(fact_pos & seg_neg):
        conflicts.append(f"否定了已核验事实中的「{term}」")
    for term in sorted(fact_neg & seg_pos):
        conflicts.append(f"反转了已核验事实中对「{term}」的否定限定")

    combined_facts = canonical(" ".join(bound_texts))
    seg_c = canonical(seg_text)
    for a, b in _ANTONYM_PAIRS:
        if a in combined_facts and b not in combined_facts and b in seg_c and a not in seg_c:
            # Allow "不收费" when fact says "免费"
            if not re.search(rf"{_NEG_PREFIX}{re.escape(b)}", seg_c):
                conflicts.append(f"将「{a}」改写为相反表述「{b}」")
        if b in combined_facts and a not in combined_facts and a in seg_c and b not in seg_c:
            if not re.search(rf"{_NEG_PREFIX}{re.escape(a)}", seg_c):
                conflicts.append(f"将「{b}」改写为相反表述「{a}」")
    return conflicts


def _cut_clean_tokens(text: str) -> list[str]:
    norm_text = unicodedata.normalize("NFKC", text).lower()
    return [
        t for t in jieba.cut(norm_text, HMM=False)
        if len(t) >= 2 and t not in _FOCUS_STOP and not t.isdigit() and re.fullmatch(r"[\u4e00-\u9fffa-z0-9]+", t)
    ]


def _distinctive_tokens(text: str) -> set[str]:
    return set(_cut_clean_tokens(text))


def _extract_focus_terms(data: dict) -> list[str]:
    """Extract high-signal focus terms from original/resolved query and hard constraints."""
    parts = [data.get("original") or "", data.get("resolved_query") or ""]
    parts.extend(data.get("hard") or [])
    raw = " ".join(parts)
    tokens = _cut_clean_tokens(raw)
    return list(dict.fromkeys(tokens))


def _subquestion_clauses(query: str) -> list[str]:
    """Split a query into meaningful question/request clauses to check single-fact completeness."""
    raw = re.split(r"[？?；;！!]", query or "")
    clauses = [c.strip() for c in raw if len(c.strip()) >= 4]
    # Also detect comma-separated independent attribute questions like "空气炸锅要几度几分钟，做完冷藏多久"
    expanded: list[str] = []
    q_cue = re.compile(r"几|多少|多久|哪|怎么|是否|免费|收费|可以|能|吗|呢|为什么|什么|缺点|区别|对比")
    for clause in clauses:
        subs = [s.strip() for s in re.split(r"[，,]", clause) if s.strip()]
        q_subs = [s for s in subs if q_cue.search(s)]
        if len(q_subs) >= 2:
            expanded.extend(q_subs)
        else:
            expanded.append(clause)
    return expanded


def _term_matches_text(term: str, text: str) -> bool:
    c_text = canonical(text)
    c_term = canonical(term)
    if c_term in c_text:
        return True
    # Match 2-char core prefix for 4-char compounds like 因果关系 -> 因果
    if len(c_term) >= 4 and c_term[:2] in c_text:
        return True
    return False


class Fact(Record):
    text: Text
    ref: int = Field(ge=1)
    quotes: list[Text] = Field(min_length=1, max_length=5)

    def local_support_reason(self, sources, ctx) -> str | None:
        source = sources.get(self.ref)
        if not source:
            return "missing_ref"
        if re.search(r"[\[\]]", self.text):
            return "bracket_in_text"
        if confuses_dates(self.text, ctx):
            return "date_confusion"
        fields = [source[k] for k in ("title", "excerpt")]
        normalized = [compact(s) for s in fields]
        for quote in self.quotes:
            span = compact(quote)
            if len(span) < 2 or not any(span in field for field in normalized):
                return "quote_not_found"
        # Use the entire cited window for model numbers or amounts preceding
        # a short quote. Never bridge separate posts or infer a catalogue mapping.
        context = canonical(" ".join(fields))
        without_lists = re.sub(r"(?<![\d.])\d+(?:\s*[,、/]+\s*\d+)+(?![\d.])", " ", context)
        if not (numbers(self.text) <= numbers(without_lists)):
            return "number_mismatch"
        return None

    def supported_locally(self, sources, ctx):
        return self.local_support_reason(sources, ctx) is None

    def with_evidence(self, source):
        if (numbers(self.text) <= numbers(" ".join(self.quotes))
                and all(q in source["title"] or q in source["excerpt"] for q in self.quotes)):
            return self
        # Supply the original spans to the semantic reviewer, not normalized
        # spellings generated by the model. The excerpt is capped at 400 chars.
        return self.model_copy(update={"quotes": [s for s in (source["title"], source["excerpt"]) if s]})


@dataclass(frozen=True)
class IndexedFact:
    fact_id: int
    fact: Fact
    ref: int
    published_at: str | None
    required: bool
    num_unit_pairs: frozenset[tuple[str, str]]
    numbers_set: frozenset[str]
    date_numbers: frozenset[str]
    entities: frozenset[str]
    distinctive_tokens: frozenset[str]

    @classmethod
    def from_fact(cls, fact_id: int, fact: Fact, source: dict, *, required: bool = True) -> "IndexedFact":
        pub = source.get("published_at")
        return cls(
            fact_id=fact_id,
            fact=fact,
            ref=fact.ref,
            published_at=pub,
            required=required,
            num_unit_pairs=frozenset(extract_num_units(fact.text)),
            numbers_set=frozenset(numbers(fact.text)),
            date_numbers=frozenset(_date_numbers(pub)),
            entities=frozenset(_extract_entities_for_fact(fact.text)),
            distinctive_tokens=frozenset(_distinctive_tokens(fact.text)),
        )


class Draft(Record):
    facts: list[Fact] = Field(max_length=20)
    missing: list[Text] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def evidence_matches(self, info: ValidationInfo):
        ctx = info.context
        if not ctx:
            return self
        bad = [i for i, f in enumerate(self.facts, 1) if not f.supported_locally(ctx["by_ref"], ctx)]
        # One repair attempt for a bad quote. On retry keep only grounded items.
        if bad and not ctx.get("retrying"):
            raise ValueError(f"第{bad}项缺少原文连续引文或数值不匹配。修正引文、保留原数字或删除该项")
        return self


class ReviewIds(Record):
    supported: list[int]

    @model_validator(mode="after")
    def known(self, info: ValidationInfo):
        count = info.context["count"]
        if len(set(self.supported)) != len(self.supported) or any(not 1 <= i <= count for i in self.supported):
            raise ValueError("仅可列出不重复且真实存在的事实 id")
        return self


def _filter_missing(raw_missing: list[str], data: dict, ctx: dict) -> list[str]:
    q_text = f"{data.get('original', '')} {data.get('resolved_query') or ''}"
    out: list[str] = []
    for item in raw_missing:
        if len(item) > 60 or re.search(r"[\[\]\n。！？]", item) or confuses_dates(item, ctx):
            continue
        if not ctx.get("realtime_requested"):
            m = _DEFENSIVE_REALTIME_MISSING_RE.search(item)
            if m and m.group(0) not in q_text:
                continue
        out.append(item)
    return out


def _validate_composed_text(text: str, ctx: dict) -> None:
    if confuses_dates(text, ctx):
        raise ValueError("日期表述混淆了今天/明天与语料快照日")
    if ctx.get("realtime_requested"):
        if ctx["current_date"] not in text or ctx["snapshot"] not in text:
            raise ValueError("实时问题必须同时写明今日日期 current_date 与快照日期 snapshot")
    allowed_refs = ctx["allowed_refs"]
    found_refs = re.findall(r"\[([^\[\]\n]+)\]", text)
    invalid = [r for r in found_refs if not (r.isdigit() and int(r) in allowed_refs)]
    if invalid:
        raise ValueError(f"存在无效或未通过核验的引用编号：{invalid}，请写成纯数字方括号如 [1]、[2]")
    if allowed_refs and not found_refs:
        raise ValueError(f"正文至少需要保留已核验来源的纯数字引用编号（如 [{min(allowed_refs)}]）")
    stripped = re.sub(r"\[\d+\]", " ", text)
    extra_nums = numbers(stripped) - ctx["allowed_numbers"]
    if extra_nums:
        raise ValueError(f"正文新增了事实白名单之外的数字：{sorted(extra_nums)}")
    facts_text = ctx.get("facts_text", "")
    defensive = _DEFENSIVE_BOILERPLATE_RE.search(stripped)
    if defensive and defensive.group(0) not in facts_text:
        raise ValueError(
            f"正文包含防御性免责话术「{defensive.group(0)}」，请直接删除只为防止被质疑的收尾或提醒句"
        )
    if not ctx.get("has_missing") and not ctx.get("realtime_requested"):
        unprompted = _UNPROMPTED_MISSING_TAIL_RE.search(stripped)
        if unprompted and unprompted.group(0) not in facts_text:
            raise ValueError(
                f"missing 为空时不得额外补写防御性缺口句（「{unprompted.group(0)}」），请删除该句直接收尾"
            )


class ComposedAnswer(Record):
    answer: ComposeText

    @model_validator(mode="after")
    def grounded(self, info: ValidationInfo):
        ctx = info.context
        if not ctx:
            return self
        _validate_composed_text(self.answer, ctx)
        return self


class ContinuationSegment(Record):
    text: ComposeText
    fact_ids: list[int] = Field(min_length=1, max_length=20)


class ComposedContinuation(Record):
    segments: list[ContinuationSegment] = Field(min_length=1, max_length=8)

    @property
    def continuation(self) -> str:
        return "\n\n".join(seg.text.strip() for seg in self.segments if seg.text.strip())

    @model_validator(mode="after")
    def grounded(self, info: ValidationInfo):
        ctx = info.context
        if not ctx:
            return self
        validate_continuation_segments(self.segments, ctx)
        return self


def validate_continuation_segments(segments: list[ContinuationSegment], ctx: dict) -> None:
    """Strictly verify per-segment fact binding, numbers/units, entity isolation, polarity, and coverage."""
    fixed_prefix: str = ctx["fixed_prefix"]
    lead_fact: IndexedFact = ctx["lead_indexed"]
    remaining_by_id: dict[int, IndexedFact] = ctx["remaining_by_id"]
    all_by_id: dict[int, IndexedFact] = ctx["all_by_id"]
    required_ids: set[int] = {fid for fid, f in remaining_by_id.items() if f.required}
    query_entities: set[str] = ctx.get("query_entities", set())
    missing_numbers: set[str] = ctx.get("missing_numbers", set())
    global_date_nums: set[str] = ctx.get("global_date_nums", set())

    rendered_blocks = [seg.text.strip() for seg in segments if seg.text.strip()]
    if not rendered_blocks:
        raise ValueError("后文不能为空")
    cont_full = "\n\n".join(rendered_blocks)

    if cont_full.startswith(fixed_prefix):
        raise ValueError("后文不得重复已展示的首段 fixed_prefix，请只返回续写部分")
    lead_compact = compact(lead_fact.fact.text)
    if len(lead_compact) >= 12 and lead_compact in compact(cont_full):
        raise ValueError("后文重复了首段核心句，请只续写剩余事实")

    full_text = f"{fixed_prefix}\n\n{cont_full}"
    _validate_composed_text(full_text, ctx)

    covered_ids: set[int] = set()
    texts_by_fid: dict[int, list[str]] = {fid: [] for fid in remaining_by_id}

    for seg_idx, seg in enumerate(segments, 1):
        seg_fids = list(dict.fromkeys(seg.fact_ids))
        bad_fids = [fid for fid in seg_fids if fid not in remaining_by_id]
        if bad_fids:
            raise ValueError(f"第{seg_idx}段引用了无效或已由首段覆盖的 fact_id：{bad_fids}")

        bound_facts = [remaining_by_id[fid] for fid in seg_fids]
        bound_refs = {f.ref for f in bound_facts}
        seg_refs_raw = re.findall(r"\[([^\[\]\n]+)\]", seg.text)
        invalid_seg_refs = [r for r in seg_refs_raw if not (r.isdigit() and int(r) in bound_refs)]
        if invalid_seg_refs:
            raise ValueError(f"第{seg_idx}段引用编号 {invalid_seg_refs} 与其绑定的 fact_ids 来源 {sorted(bound_refs)} 不一致")
        if not seg_refs_raw:
            raise ValueError(f"第{seg_idx}段缺少对应来源引用编号（允许 {sorted(bound_refs)}）")

        # 1. Per-segment number scoping (cannot borrow numbers from unbound facts or fixed_prefix!).
        seg_allowed_nums = set(missing_numbers) | set(global_date_nums)
        seg_allowed_pairs: set[tuple[str, str]] = set()
        for f in bound_facts:
            seg_allowed_nums |= set(f.numbers_set) | set(f.date_numbers)
            seg_allowed_pairs |= set(f.num_unit_pairs)
        seg_stripped = re.sub(r"\[\d+\]", " ", seg.text)
        seg_extra_nums = numbers(seg_stripped) - seg_allowed_nums
        if seg_extra_nums:
            raise ValueError(
                f"第{seg_idx}段出现不属于所绑定事实 {seg_fids} 的数字：{sorted(seg_extra_nums)}"
            )

        # 2. Per-segment (number, unit) pair scoping (catches e.g. 25分钟 -> 25小时, 4小时 -> 4分钟).
        seg_pairs = extract_num_units(seg.text)
        if seg_pairs:
            # Allow date numbers attached to date units only if present in allowed pairs or date nums.
            bad_pairs = [
                pair for pair in sorted(seg_pairs)
                if pair not in seg_allowed_pairs
                and not (pair[1] in ("天", "周", "个月") and pair[0] in global_date_nums)
            ]
            if bad_pairs:
                raise ValueError(
                    f"第{seg_idx}段存在数值与单位错配：{bad_pairs}，绑定事实允许的数值单位为 {sorted(seg_allowed_pairs)}"
                )

        # 3. Cross-entity / cross-product attribute swap guard.
        bound_entities = set().union(*(f.entities for f in bound_facts))
        other_entities = set().union(
            *(f.entities for fid, f in all_by_id.items() if fid not in seg_fids)
        ) - bound_entities - query_entities
        seg_c = canonical(seg.text)
        seg_compact_code = seg_c.replace(" ", "").replace("-", "")
        swapped = [
            ent for ent in sorted(other_entities)
            if len(ent) >= 2 and (ent in seg_c or (ent.isalnum() and ent in seg_compact_code))
        ]
        if swapped:
            raise ValueError(f"第{seg_idx}段混入了其他未绑定事实的对象/属性：{swapped}")

        # 4. Polarity / negation / antonym contradiction check.
        conflicts = _polarity_conflicts([f.fact.text for f in bound_facts], seg.text)
        if conflicts:
            raise ValueError(f"第{seg_idx}段与绑定事实含义矛盾：{'；'.join(conflicts)}")

        for fid in seg_fids:
            covered_ids.add(fid)
            texts_by_fid[fid].append(seg.text)

    # 5. Full required-fact coverage check (cannot drop a required fact even if its source ref is cited!).
    missing_fids = sorted(required_ids - covered_ids)
    if missing_fids:
        raise ValueError(f"后文遗漏了必须覆盖的事实 fact_ids：{missing_fids}")

    lead_pairs = set(lead_fact.num_unit_pairs)
    lead_nums = set(lead_fact.numbers_set)
    for fid in sorted(required_ids):
        fact_obj = remaining_by_id[fid]
        combined_seg = " ".join(texts_by_fid[fid])
        seg_pairs = extract_num_units(combined_seg)
        # Pairs already explicitly stated in fixed_prefix (e.g. "450克吐司", "5月龄") need not be repeated verbatim.
        req_pairs = set(fact_obj.num_unit_pairs) - lead_pairs
        missing_pairs = sorted(req_pairs - seg_pairs)
        if missing_pairs:
            raise ValueError(f"事实 fact_id={fid} 遗漏了关键数值/单位：{missing_pairs}")
        seg_nums = numbers(re.sub(r"\[\d+\]", " ", combined_seg))
        req_nums = set(fact_obj.numbers_set) - set(fact_obj.date_numbers) - lead_nums
        missing_nums = sorted(req_nums - seg_nums)
        if missing_nums:
            raise ValueError(f"事实 fact_id={fid} 遗漏了关键数值：{missing_nums}")
        if not req_pairs and not req_nums and fact_obj.distinctive_tokens:
            if not any(_term_matches_text(tok, combined_seg) for tok in fact_obj.distinctive_tokens):
                raise ValueError(f"事实 fact_id={fid} 未在对应段落中体现核心内容")


def _ensure_period(text):
    text = text.strip()
    return text if text and text[-1] in "。！？!?." else (text + "。" if text else "")


def _fallback_compose(accepted, by_ref, missing, data, *, include_notice=True):
    """Group consecutive same-ref facts into coherent paragraphs with one citation per group."""
    blocks = []
    if include_notice:
        notice = realtime_notice(data)
        if notice:
            blocks.append(notice)
    groups = []
    for fact in accepted:
        if groups and groups[-1][0] == fact.ref:
            groups[-1][1].append(fact.text)
        else:
            groups.append((fact.ref, [fact.text]))
    for ref, texts in groups:
        day = by_ref[ref]["published_at"]
        prefix = f"据 {day} 的笔记，" if day and data.get("time_sensitive") else ""
        merged = "".join(_ensure_period(t) for t in texts)
        blocks.append(f"{prefix}{merged}[{ref}]")
    unique_missing = list(dict.fromkeys(missing))
    if unique_missing:
        joined = "、".join(unique_missing)
        if accepted:
            blocks.append(f"笔记未提及{joined}。")
        else:
            blocks.append(f"本地笔记未提及{joined}。")
    elif not accepted and include_notice:
        blocks.append("本地笔记中没有找到直接对应的内容。")
    return blocks


def _fallback_continuation_segments(
    remaining_indexed: list[IndexedFact], by_ref: dict, missing: list[str], data: dict
) -> list[ContinuationSegment]:
    """Build deterministic continuation segments preserving exact fact_id bindings for validation."""
    groups: list[tuple[int, list[IndexedFact]]] = []
    for item in remaining_indexed:
        if groups and groups[-1][0] == item.ref:
            groups[-1][1].append(item)
        else:
            groups.append((item.ref, [item]))
    segments: list[ContinuationSegment] = []
    for ref, items in groups:
        day = by_ref[ref]["published_at"]
        prefix = f"据 {day} 的笔记，" if day and data.get("time_sensitive") else ""
        merged = "".join(_ensure_period(it.fact.text) for it in items)
        segments.append(
            ContinuationSegment(
                text=f"{prefix}{merged}[{ref}]",
                fact_ids=[it.fact_id for it in items],
            )
        )
    unique_missing = list(dict.fromkeys(missing))
    if unique_missing and segments:
        joined = "、".join(unique_missing)
        last = segments[-1]
        segments[-1] = ContinuationSegment(
            text=f"{last.text}\n\n笔记未提及{joined}。",
            fact_ids=last.fact_ids,
        )
    return segments


def _split_blocks(text):
    raw = text.replace("\r\n", "\n").strip()
    return [part.strip() for part in re.split(r"\n{2,}", raw) if part.strip()]


def facts_input_signature(data: dict, *, model: str, prompt_version: str) -> dict:
    """Canonical field-by-field signature confirming exact match for speculative facts_v2 reuse."""
    return {
        "original": data.get("original", ""),
        "context": data.get("context"),
        "resolved_query": data.get("resolved_query", ""),
        "hard": list(data.get("hard") or []),
        "soft": list(data.get("soft") or []),
        "sources": [
            (s.get("ref"), s.get("title"), s.get("published_at"), s.get("excerpt"))
            for s in (data.get("sources") or [])
        ],
        "first_round_gap": data.get("first_round_gap", ""),
        "conflict": bool(data.get("conflict")),
        "current_date": data.get("current_date"),
        "tomorrow": data.get("tomorrow"),
        "snapshot": data.get("snapshot"),
        "realtime_requested": bool(data.get("realtime_requested")),
        "time_sensitive": bool(data.get("time_sensitive")),
        "failed_calls": list(data.get("failed_calls") or []),
        "model": model,
        "prompt_version": prompt_version,
    }


def diff_signatures(expected: dict, actual: dict) -> list[str]:
    keys = sorted(set(expected) | set(actual))
    return [k for k in keys if expected.get(k) != actual.get(k)]


def build_compose_inputs(accepted, by_ref, missing, data, ctx):
    allowed_refs = {f.ref for f in accepted}
    allowed_numbers = set()
    for f in accepted:
        allowed_numbers |= numbers(f.text)
        allowed_numbers |= _date_numbers(by_ref[f.ref]["published_at"])
    for item in missing:
        allowed_numbers |= numbers(item)
    for key in ("current_date", "tomorrow", "snapshot"):
        allowed_numbers |= _date_numbers(ctx[key])
    compose_payload = {
        "original": data["original"],
        **({"resolved_query": data["resolved_query"]} if data.get("resolved_query") else {}),
        **({"hard": data["hard"]} if data.get("hard") else {}),
        **({"soft": data["soft"]} if data.get("soft") else {}),
        **ctx,
        "time_sensitive": bool(data.get("time_sensitive")),
        "conflict": bool(data.get("conflict")),
        "facts": [
            {"text": f.text, "ref": f.ref, "published_at": by_ref[f.ref]["published_at"]}
            for f in accepted
        ],
        "missing": list(dict.fromkeys(missing)),
    }
    compose_ctx = {
        **ctx,
        "allowed_refs": allowed_refs,
        "allowed_numbers": allowed_numbers,
        "facts_text": " ".join(f.text for f in accepted),
        "has_missing": bool(compose_payload["missing"]),
    }
    return compose_payload, compose_ctx


def compose_input_signature(compose_payload: dict, compose_ctx: dict, *, model: str, prompt_version: str) -> dict:
    return {
        "original": compose_payload.get("original", ""),
        "resolved_query": compose_payload.get("resolved_query", ""),
        "hard": list(compose_payload.get("hard") or []),
        "soft": list(compose_payload.get("soft") or []),
        "facts": [
            (f["text"], f["ref"], f["published_at"])
            for f in compose_payload.get("facts") or []
        ],
        "missing": list(compose_payload.get("missing") or []),
        "current_date": compose_payload.get("current_date"),
        "tomorrow": compose_payload.get("tomorrow"),
        "snapshot": compose_payload.get("snapshot"),
        "realtime_requested": bool(compose_payload.get("realtime_requested")),
        "time_sensitive": bool(compose_payload.get("time_sensitive")),
        "conflict": bool(compose_payload.get("conflict")),
        "allowed_refs": sorted(compose_ctx["allowed_refs"]),
        "allowed_numbers": sorted(compose_ctx["allowed_numbers"]),
        "model": model,
        "prompt_version": prompt_version,
    }


def _mentioned_cities(text: str) -> set[str]:
    if not text:
        return set()
    return {city for city in ADMIN_LOCATIONS if city in text}


def _has_city_ambiguity(data: dict, facts: list[Fact], by_ref: dict) -> bool:
    q_text = f"{data.get('resolved_query') or ''} {data.get('original', '')}"
    q_cities = _mentioned_cities(q_text)
    if not q_cities:
        return False
    for f in facts:
        src = by_ref.get(f.ref)
        if not src:
            continue
        body = f"{src.get('title', '')} {src.get('excerpt', '')}"
        src_cities = _mentioned_cities(body)
        if src_cities and not (q_cities & src_cities):
            return True
    return False


def uncovered_focus_terms_in_sources(
    data: dict, accepted: list[Fact], missing: list[str], by_ref: dict
) -> list[str]:
    """Identify core query/hard-constraint focus terms absent from accepted facts but present in excerpts."""
    focus_terms = _extract_focus_terms(data)
    if not focus_terms:
        return []
    accepted_blob = " ".join(f.text for f in accepted)
    missing_blob = " ".join(missing)
    sources_blob = " ".join(f"{s.get('title', '')} {s.get('excerpt', '')}" for s in by_ref.values())
    uncovered: list[str] = []
    for term in focus_terms:
        if _term_matches_text(term, accepted_blob) or _term_matches_text(term, missing_blob):
            continue
        if _term_matches_text(term, sources_blob):
            uncovered.append(term)
    return uncovered


def is_early_lead_eligible_request(
    data: dict,
    facts: list[Fact],
    missing: list[str],
    by_ref: dict,
    *,
    routed_l1: list[str] | tuple[str, ...] = (),
    local_rejections: int = 0,
    semantic_rejections: int = 0,
) -> tuple[bool, str | None]:
    """Conservative batch-1 gate for early fixed first paragraph."""
    if not facts:
        return False, "no_facts"
    if local_rejections > 0:
        return False, "local_fact_rejected"
    if semantic_rejections > 0:
        return False, "semantic_fact_rejected"
    if data.get("realtime_requested"):
        return False, "realtime_requested"
    if data.get("time_sensitive"):
        return False, "time_sensitive"
    if data.get("conflict"):
        return False, "conflict"
    if (data.get("first_round_gap") or "").strip():
        return False, "first_round_gap"
    if data.get("failed_calls"):
        return False, "failed_calls"
    if missing:
        return False, "has_missing"
    effective_l1 = routed_l1 or data.get("routed_l1") or ()
    if len(set(effective_l1)) > 1:
        return False, "multi_vertical"
    q_text = f"{data.get('original', '')} {data.get('resolved_query') or ''}"
    if _MULTI_TOPIC_RE.search(q_text):
        return False, "multi_topic_cue"
    if _UNMAPPED_CODE_QUERY_RE.search(q_text):
        return False, "code_mapping_query"
    if _has_city_ambiguity(data, facts, by_ref):
        return False, "city_ambiguity"
    focus_terms = _extract_focus_terms(data)
    if focus_terms:
        accepted_blob = " ".join(f.text for f in facts)
        if not any(_term_matches_text(t, accepted_blob) for t in focus_terms):
            return False, "uncovered_focus_in_sources"
    return True, None


def _lead_covers_focus(fact_text: str, data: dict) -> bool:
    """Require lead sentence to directly address high-signal focus intent (not just generic nouns)."""
    focus_terms = _extract_focus_terms(data)
    if not focus_terms:
        q_text = f"{data.get('resolved_query') or ''} {data.get('original', '')}"
        fallback_terms = [t for t in v2_tokens(q_text) if t not in ATTR_STOP]
        return not fallback_terms or any(_term_matches_text(t, fact_text) for t in fallback_terms)
    # For follow-up queries with resolved_query, require matching a focus term from the current question!
    orig_focus = _extract_focus_terms({"original": data.get("original", ""), "hard": data.get("hard") or []})
    if orig_focus:
        if not any(_term_matches_text(t, fact_text) for t in orig_focus):
            return False
    return any(_term_matches_text(t, fact_text) for t in focus_terms)


def _single_fact_is_complete(fact_text: str, data: dict) -> bool:
    """When only 1 fact exists, verify it does not leave a sub-question or hard constraint unanswered."""
    if not _lead_covers_focus(fact_text, data):
        return False
    clauses = _subquestion_clauses(data.get("original") or "")
    if len(clauses) >= 2:
        for clause in clauses:
            clause_focus = _cut_clean_tokens(clause)
            if clause_focus and not any(_term_matches_text(t, fact_text) for t in clause_focus):
                return False
    return True


def select_early_lead(
    accepted: list[Fact],
    by_ref: dict,
    data: dict,
    ctx: dict,
    allowed_refs: set[int],
    allowed_numbers: set[str],
) -> tuple[int, str] | None:
    """Pick a single self-contained, focus-relevant verified fact as fixed first paragraph, or None."""
    if not accepted:
        return None
    q_text = f"{data.get('resolved_query') or ''} {data.get('original', '')}"
    q_cities = _mentioned_cities(q_text)
    for idx, fact in enumerate(accepted):
        text = fact.text.strip()
        if not (12 <= len(text) <= 180):
            continue
        if "\n" in text or "[" in text or "]" in text:
            continue
        if _BAD_LEAD_START_RE.search(text):
            continue
        if len(accepted) == 1:
            if not _single_fact_is_complete(text, data):
                continue
        else:
            if not _lead_covers_focus(text, data):
                continue
        if q_cities:
            src = by_ref.get(fact.ref) or {}
            src_cities = _mentioned_cities(f"{src.get('title', '')} {src.get('excerpt', '')}")
            if src_cities and not (q_cities & src_cities):
                continue
        lead = f"{_ensure_period(text)}[{fact.ref}]"
        if fact.ref not in allowed_refs or fact.ref not in by_ref:
            continue
        if not fact.supported_locally(by_ref, ctx):
            continue
        if confuses_dates(lead, ctx):
            continue
        if re.findall(r"\[([^\[\]\n]+)\]", lead) != [str(fact.ref)]:
            continue
        stripped = re.sub(r"\[\d+\]", " ", lead)
        if not (numbers(stripped) <= allowed_numbers):
            continue
        return idx, lead
    return None


def _mark_records(records: list[dict], status: str, reason: str | None = None) -> None:
    for rec in records:
        if rec.get("candidate_status") == "cancelled" and status == "discarded":
            continue
        rec["candidate_status"] = status
        if reason:
            rec["discard_reason"] = reason


async def _cancel_task(task: asyncio.Task | None) -> None:
    if task is None:
        return
    if not task.done():
        task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


def _merge_verified_facts(primary: list[Fact], recovered: list[Fact]) -> list[Fact]:
    seen = {compact(f.text) for f in primary}
    merged = list(primary)
    for f in recovered:
        key = compact(f.text)
        if key not in seen:
            seen.add(key)
            merged.append(f)
    return merged


async def verified_facts_events(
    client,
    data,
    cancelled,
    *,
    flags: LatencyFlags | None = None,
    precomputed_draft: Draft | None = None,
    spec_guard: SpeculativeGuard | None = None,
    timing_out: dict | None = None,
    routed_l1: list[str] | tuple[str, ...] = (),
    include_eval_diagnostics: bool = False,
):
    """Verify V2 facts and yield formal answer blocks incrementally, ending with audit dict."""
    active_flags = flags if flags is not None else LatencyFlags.baseline()
    guard = spec_guard if spec_guard is not None else SpeculativeGuard(active_flags)
    timings = timing_out if timing_out is not None else {}

    ctx = {k: data[k] for k in ("current_date", "tomorrow", "snapshot", "realtime_requested")}
    by_ref = {s["ref"]: s for s in data["sources"]}
    model_name = getattr(client, "model", "")

    if precomputed_draft is not None:
        draft = precomputed_draft
        timings["facts_reused_speculative"] = True
    else:
        t_facts = time.monotonic()
        draft = await validated(client, "facts_v2", data, Draft, context={**ctx, "by_ref": by_ref},
                                cancelled=cancelled)
        timings["facts_ms"] = int((time.monotonic() - t_facts) * 1000)
        timings["facts_reused_speculative"] = False

    draft_records: list[dict] = []
    facts: list[Fact] = []
    fact_draft_ids: list[int] = []
    for draft_id, f in enumerate(draft.facts, 1):
        reason = f.local_support_reason(by_ref, ctx)
        draft_records.append(
            {
                "draft_id": draft_id,
                "text": f.text,
                "ref": f.ref,
                "quotes": list(f.quotes),
                "local_supported": reason is None,
                "local_reject_reason": reason,
            }
        )
        if reason is None:
            facts.append(f.with_evidence(by_ref[f.ref]))
            fact_draft_ids.append(draft_id)
    local_rejections = len(draft.facts) - len(facts)
    missing = _filter_missing(draft.missing, data, ctx)

    eligible_early, early_skip_reason = (
        is_early_lead_eligible_request(
            data,
            facts,
            missing,
            by_ref,
            routed_l1=routed_l1,
            local_rejections=local_rejections,
        )
        if active_flags.early_first_paragraph
        else (False, "flag_disabled")
    )
    planned_early = False
    if eligible_early and facts:
        _, pre_ctx = build_compose_inputs(facts, by_ref, missing, data, ctx)
        planned_early = select_early_lead(
            facts, by_ref, data, ctx, pre_ctx["allowed_refs"], pre_ctx["allowed_numbers"]
        ) is not None
        if not planned_early:
            early_skip_reason = "no_eligible_lead_fact"

    spec_compose_task: asyncio.Task | None = None
    spec_compose_sig: dict | None = None
    spec_compose_records: list[dict] = []
    spec_compose_status = "not_started"

    approved = set()
    try:
        if facts and not cancelled():
            # Step 3B: only run verify + speculative full compose when NOT planning early first paragraph.
            if active_flags.parallel_verify_compose and not planned_early:
                spec_payload, spec_ctx = build_compose_inputs(facts, by_ref, missing, data, ctx)
                est_prompt = conservative_prompt_tokens(
                    COMMON_V2 + COMPOSE_V2, json.dumps(spec_payload, ensure_ascii=False)
                )
                est_cost = estimate_speculative_call_cost(est_prompt, 2000)
                acquired, pause_reason = guard.try_acquire(client, estimated_cost=est_cost)
                if acquired:
                    spec_compose_sig = compose_input_signature(
                        spec_payload,
                        spec_ctx,
                        model=model_name,
                        prompt_version=PROMPT_VERSIONS["compose_v2"],
                    )

                    async def _run_spec_compose():
                        try:
                            return await validated(
                                client,
                                "compose_v2",
                                spec_payload,
                                ComposedAnswer,
                                context=spec_ctx,
                                cancelled=cancelled,
                                max_attempts=1,
                                speculative=True,
                                allow_network_retry=False,
                                records_out=spec_compose_records,
                            )
                        except ModelError:
                            return None
                        finally:
                            guard.release()

                    spec_compose_task = asyncio.create_task(_run_spec_compose())
                    spec_compose_status = "launched"
                else:
                    spec_compose_status = f"skipped:{pause_reason}"

            t_verify = time.monotonic()
            review_data = {**data, "facts": [dict(id=i, **f.model_dump()) for i, f in enumerate(facts, 1)]}
            verdict = await validated(client, "verify_v2", review_data, ReviewIds,
                                      context={"count": len(facts)}, cancelled=cancelled)
            timings["verify_ms"] = int((time.monotonic() - t_verify) * 1000)
            approved = set(verdict.supported)

        accepted = [f for i, f in enumerate(facts, 1) if i in approved]
        semantic_rejections = len(facts) - len(accepted)
        rejected = local_rejections + semantic_rejections
        gap_recovery_attempted = False
        gap_recovery_succeeded = False
        recovered_focus_terms: list[str] = []

        # Targeted focus-gap recovery: when facts were rejected and a core focus term is present
        # in the retrieved excerpts yet absent from accepted facts, re-extract once & re-verify!
        uncovered_focus = uncovered_focus_terms_in_sources(data, accepted, missing, by_ref)
        if (
            (local_rejections > 0 or semantic_rejections > 0)
            and uncovered_focus
            and not cancelled()
        ):
            gap_recovery_attempted = True
            recovered_focus_terms = list(uncovered_focus)
            focus_hint = (
                f"上轮事实提取后仍有核心要点未覆盖（{'、'.join(uncovered_focus)}），"
                "但已取回的 sources 摘录中存在相关原文。请仅从现有 sources 中重新提取直接回答这些核心要点的事实，"
                "逐字复制连续原文作为 quotes，禁止用无关条目替代或脑补效果说明。"
            )
            try:
                rec_draft = await validated(
                    client,
                    "facts_v2",
                    {**data, "focus_recovery": focus_hint},
                    Draft,
                    context={**ctx, "by_ref": by_ref, "retrying": True},
                    cancelled=cancelled,
                    max_attempts=1,
                )
                rec_facts = [
                    f.with_evidence(by_ref[f.ref])
                    for f in rec_draft.facts
                    if f.supported_locally(by_ref, ctx)
                ]
                if rec_facts and not cancelled():
                    rec_review = {
                        **data,
                        "facts": [dict(id=i, **f.model_dump()) for i, f in enumerate(rec_facts, 1)],
                    }
                    rec_verdict = await validated(
                        client,
                        "verify_v2",
                        rec_review,
                        ReviewIds,
                        context={"count": len(rec_facts)},
                        cancelled=cancelled,
                    )
                    rec_accepted = [f for i, f in enumerate(rec_facts, 1) if i in set(rec_verdict.supported)]
                    if rec_accepted:
                        # Prefer recovered focused facts first so core answer leads cleanly.
                        accepted = _merge_verified_facts(rec_accepted, accepted)
                        still_uncovered = uncovered_focus_terms_in_sources(data, accepted, missing, by_ref)
                        gap_recovery_succeeded = len(still_uncovered) < len(uncovered_focus)
            except ModelError:
                pass

        composed = False
        early_first_paragraph = False
        fallback_continuation = False

        if cancelled():
            _mark_records(spec_compose_records, "cancelled", "request_cancelled")
            await _cancel_task(spec_compose_task)
            return

        if not accepted:
            if spec_compose_task is not None:
                await _cancel_task(spec_compose_task)
                _mark_records(spec_compose_records, "discarded", "no_accepted_facts")
                spec_compose_status = "discarded:no_accepted_facts"
            blocks = _fallback_compose(accepted, by_ref, missing, data)
            for block in blocks:
                yield ("block", block)
        else:
            compose_payload, compose_ctx = build_compose_inputs(accepted, by_ref, missing, data, ctx)
            eligible_post_verify, post_skip_reason = (
                is_early_lead_eligible_request(
                    data,
                    accepted,
                    missing,
                    by_ref,
                    routed_l1=routed_l1,
                    local_rejections=local_rejections,
                    semantic_rejections=semantic_rejections,
                )
                if active_flags.early_first_paragraph
                else (False, "flag_disabled")
            )
            lead_pick = (
                select_early_lead(
                    accepted,
                    by_ref,
                    data,
                    ctx,
                    compose_ctx["allowed_refs"],
                    compose_ctx["allowed_numbers"],
                )
                if eligible_post_verify
                else None
            )
            if not eligible_post_verify:
                early_skip_reason = post_skip_reason
            elif lead_pick is None:
                early_skip_reason = "no_eligible_lead_fact"

            if lead_pick is not None:
                lead_idx, lead_paragraph = lead_pick
                indexed_all = [
                    IndexedFact.from_fact(i, f, by_ref[f.ref], required=True)
                    for i, f in enumerate(accepted, 1)
                ]
                lead_indexed = indexed_all[lead_idx]
                remaining_indexed = [it for i, it in enumerate(indexed_all) if i != lead_idx]
                remaining = [it.fact for it in remaining_indexed]
                early_first_paragraph = True

                # Cancel any speculative full compose if present (early lead takes precedence).
                if spec_compose_task is not None:
                    await _cancel_task(spec_compose_task)
                    _mark_records(spec_compose_records, "discarded", "early_lead_path")
                    spec_compose_status = "discarded:early_lead_path"
                    spec_compose_task = None

                # Emit the verified fixed first paragraph immediately.
                yield ("block", lead_paragraph)
                if cancelled():
                    return

                if not remaining and not missing and not data.get("conflict"):
                    # Single self-contained verified sentence answers the question completely.
                    composed = True
                    timings["compose_ms"] = 0
                else:
                    missing_nums: set[str] = set()
                    for item in missing:
                        missing_nums |= numbers(item)
                    global_date_nums: set[str] = set()
                    for key in ("current_date", "tomorrow", "snapshot"):
                        global_date_nums |= _date_numbers(ctx[key])
                    q_entities = _extract_entities_for_fact(
                        f"{data.get('original', '')} {data.get('resolved_query') or ''}"
                    )

                    cont_payload = {
                        **compose_payload,
                        "fixed_prefix": lead_paragraph,
                        "lead_fact": {
                            "fact_id": lead_indexed.fact_id,
                            "text": lead_indexed.fact.text,
                            "ref": lead_indexed.ref,
                            "published_at": lead_indexed.published_at,
                        },
                        "remaining_facts": [
                            {
                                "fact_id": it.fact_id,
                                "text": it.fact.text,
                                "ref": it.ref,
                                "published_at": it.published_at,
                                "required": it.required,
                            }
                            for it in remaining_indexed
                        ],
                    }
                    cont_ctx = {
                        **compose_ctx,
                        "fixed_prefix": lead_paragraph,
                        "lead_indexed": lead_indexed,
                        "remaining_by_id": {it.fact_id: it for it in remaining_indexed},
                        "all_by_id": {it.fact_id: it for it in indexed_all},
                        "query_entities": q_entities,
                        "missing_numbers": missing_nums,
                        "global_date_nums": global_date_nums,
                    }
                    t_compose = time.monotonic()
                    try:
                        cont_result = await validated(
                            client,
                            "compose_continuation_v2",
                            cont_payload,
                            ComposedContinuation,
                            context=cont_ctx,
                            cancelled=cancelled,
                        )
                        timings["compose_ms"] = int((time.monotonic() - t_compose) * 1000)
                        cont_blocks = _split_blocks(cont_result.continuation)
                        composed = True
                        for blk in cont_blocks:
                            if cancelled():
                                return
                            yield ("block", blk)
                    except ModelError:
                        timings["compose_ms"] = int((time.monotonic() - t_compose) * 1000)
                        if cancelled():
                            return
                        # Try deterministic local merge using ONLY remaining verified facts,
                        # and run the EXACT SAME segment + full-concatenation validation!
                        fb_segments = _fallback_continuation_segments(remaining_indexed, by_ref, missing, data)
                        if not fb_segments:
                            raise ModelError("后文生成未完成，已保留首段，请重试。", True) from None
                        try:
                            validate_continuation_segments(fb_segments, cont_ctx)
                        except ValueError:
                            raise ModelError("后文生成未完成，已保留首段，请重试。", True) from None
                        fallback_continuation = True
                        composed = False
                        for blk in _split_blocks("\n\n".join(seg.text for seg in fb_segments)):
                            if cancelled():
                                return
                            yield ("block", blk)
            else:
                # Standard full compose path, optionally adopting speculative compose_v2 if inputs match 100%.
                adopted_blocks: list[str] | None = None
                if spec_compose_task is not None:
                    official_sig = compose_input_signature(
                        compose_payload,
                        compose_ctx,
                        model=model_name,
                        prompt_version=PROMPT_VERSIONS["compose_v2"],
                    )
                    if spec_compose_sig == official_sig:
                        t_wait = time.monotonic()
                        cand = await spec_compose_task
                        spec_compose_task = None
                        timings["compose_ms"] = int((time.monotonic() - t_wait) * 1000)
                        if cancelled():
                            _mark_records(spec_compose_records, "cancelled", "request_cancelled")
                            return
                        if cand is not None:
                            try:
                                ComposedAnswer.model_validate({"answer": cand.answer}, context=compose_ctx)
                                adopted_blocks = _split_blocks(cand.answer)
                                _mark_records(spec_compose_records, "adopted")
                                spec_compose_status = "adopted"
                                composed = True
                            except (ValueError, TypeError):
                                _mark_records(spec_compose_records, "discarded", "post_verify_validation_failed")
                                spec_compose_status = "discarded:post_verify_validation_failed"
                        else:
                            _mark_records(spec_compose_records, "discarded", "speculative_error")
                            spec_compose_status = "discarded:speculative_error"
                    else:
                        diff = diff_signatures(official_sig, spec_compose_sig or {})
                        reason = "input_mismatch:" + ",".join(diff)
                        await _cancel_task(spec_compose_task)
                        spec_compose_task = None
                        _mark_records(spec_compose_records, "discarded", reason)
                        spec_compose_status = f"discarded:{reason}"

                if adopted_blocks is not None:
                    blocks = adopted_blocks
                else:
                    t_compose = time.monotonic()
                    try:
                        result = await validated(
                            client,
                            "compose_v2",
                            compose_payload,
                            ComposedAnswer,
                            context=compose_ctx,
                            cancelled=cancelled,
                        )
                        timings["compose_ms"] = int((time.monotonic() - t_compose) * 1000)
                        blocks = _split_blocks(result.answer)
                        composed = True
                    except ModelError:
                        timings["compose_ms"] = int((time.monotonic() - t_compose) * 1000)
                        if cancelled():
                            return
                        blocks = _fallback_compose(accepted, by_ref, missing, data)

                for block in blocks:
                    if cancelled():
                        return
                    yield ("block", block)

        timings["early_first_paragraph"] = early_first_paragraph
        timings["early_skip_reason"] = None if early_first_paragraph else early_skip_reason
        timings["speculative_compose_status"] = spec_compose_status
        timings["gap_recovery_attempted"] = gap_recovery_attempted
        timings["gap_recovery_succeeded"] = gap_recovery_succeeded
        timings["recovered_focus_terms"] = recovered_focus_terms
        result_payload = dict(
            accepted=[f.model_dump() for f in accepted],
            rejected=rejected,
            local_rejections=local_rejections,
            semantic_rejections=semantic_rejections,
            missing=missing,
            composed=composed,
            early_first_paragraph=early_first_paragraph,
            fallback_continuation=fallback_continuation,
            early_skip_reason=None if early_first_paragraph else early_skip_reason,
            gap_recovery_attempted=gap_recovery_attempted,
            gap_recovery_succeeded=gap_recovery_succeeded,
        )
        if include_eval_diagnostics:
            rejected_facts = [
                {
                    "draft_id": rec["draft_id"],
                    "text": rec["text"],
                    "ref": rec["ref"],
                    "stage": "local",
                    "reason": rec["local_reject_reason"],
                }
                for rec in draft_records
                if not rec["local_supported"]
            ]
            for idx, (f, d_id) in enumerate(zip(facts, fact_draft_ids), 1):
                if idx not in approved:
                    rejected_facts.append(
                        {
                            "draft_id": d_id,
                            "verify_id": idx,
                            "text": f.text,
                            "ref": f.ref,
                            "stage": "semantic",
                            "reason": "verify_v2_rejected",
                        }
                    )
            result_payload["eval_diagnostics"] = {
                "draft_facts": draft_records,
                "verified_input_draft_ids": list(fact_draft_ids),
                "approved_verify_ids": sorted(approved),
                "approved_draft_ids": [
                    fact_draft_ids[idx - 1]
                    for idx in sorted(approved)
                    if 1 <= idx <= len(fact_draft_ids)
                ],
                "rejected_facts": rejected_facts,
                "accepted_facts": [
                    {"fact_id": i, "text": f.text, "ref": f.ref}
                    for i, f in enumerate(accepted, 1)
                ],
                "fallback_composed": bool(not composed),
                "fallback_continuation": bool(fallback_continuation),
                "recovered_focus_terms": list(recovered_focus_terms),
            }
        yield ("result", result_payload)
    finally:
        if spec_compose_task is not None:
            _mark_records(spec_compose_records, "cancelled" if cancelled() else "discarded", "cleanup")
            await _cancel_task(spec_compose_task)


async def verified_facts(client, data, cancelled, *, flags: LatencyFlags | None = None,
                         precomputed_draft: Draft | None = None, spec_guard: SpeculativeGuard | None = None,
                         routed_l1: list[str] | tuple[str, ...] = ()):
    """Do not publish draft text, even in a partial SSE event."""
    blocks = []
    audit = None
    async for kind, payload in verified_facts_events(
        client,
        data,
        cancelled,
        flags=flags,
        precomputed_draft=precomputed_draft,
        spec_guard=spec_guard,
        routed_l1=routed_l1,
    ):
        if kind == "block":
            blocks.append(payload)
        elif kind == "result":
            audit = payload
    return blocks, audit
