"""Local rule baseline for exercising the pipeline. No model requests."""
import re

from .retrieval import norm, tokens
from .schemas import CONFIG


# Only infer a label when an unmodified, contiguous piece of text supports it.
PATTERNS = {
    "metro": r"地铁.{0,9}(?:号线|站|口|线)|[0-9]号线.{1,20}站",
    "bus": r"公交：.{4,40}|[0-9]+路/.{2,12}",
    "walking": r"(?:全程|步行|走路).{0,5}\d+(?:km|米|分钟|公里)|每天.{1,4}万步",
    "booking": r"门票.{0,5}提前约|提前[0-9]+天.{0,8}放票",
    "ticket": r"门票.{0,6}\d+[元r]|免费无门票|徒步免费|不用门票",
    "sequence": r"路线.{0,50}(?:➠|→).{2,30}|(?:过桥|不过桥).{0,22}直行.{0,18}|午门.{0,18}珍宝馆",
}

OUTSIDE_RE = r"上海|成都|西安|深圳|杭州|广州|重庆|南京|长沙|香港|武汉|厦门"
SOLO_RE = r"一个人|独自|自己去|单独去|不带父母|不带老人|不带爸妈|不带长辈|只有我"
COMPANION_WORDS = ("父母", "老人", "长辈", "孩子", "带娃")
TRANSPORT_WORDS = ("高铁", "直通车", "地铁", "公交", "大巴", "缆车", "自驾", "打车", "火车", "动车")
FOLLOWUP_CUE_RE = (
    r"^(?:那|如果|要是|还有|换成|改成|另外)|呢[？?]?$|的话|怎么坐|怎么买|多少钱|门票|预约|"
    r"时间|开放|台阶|轮椅|步行|距离|路线|附近|出口|租借|缆车|高铁|直通车|地铁|公交|大巴"
)
DEICTIC_RE = r"那里|那儿|那边|这个地方|那地方"


def _extract_places(text):
    q = norm(text)
    found = sorted((w for w in CONFIG["places"] if w in q), key=lambda w: (q.index(w), -len(w)))
    dedup = []
    for place in found:
        if any(place in existing for existing in dedup):
            continue
        dedup.append(place)
    return dedup


def _extract_companions(text):
    q = norm(text)
    if re.search(SOLO_RE, q):
        return "solo", []
    found = [w for w in COMPANION_WORDS if w in q]
    return ("group", found) if found else ("none", [])


def _extract_transports(text):
    q = norm(text)
    return [w for w in TRANSPORT_WORDS if w in q]


def resolve_context(original, context):
    """Resolve bounded multi-turn context without using past answers as evidence.

    Returns (effective_query, resolved_query, clarify_question).
    When context is empty or absent, returns (original, "", None) to preserve Part 2 behavior.
    """
    if not context:
        return original, "", None

    q = norm(original)
    if re.search(OUTSIDE_RE, q) and "北京" not in q:
        return original, "", None

    cur_places = _extract_places(q)
    cur_comp_mode, cur_companions = _extract_companions(q)
    cur_transports = _extract_transports(q)

    pending = (context.get("pending_clarification") or "").strip()
    if pending:
        if cur_places:
            joined = "、".join(cur_places)
            if re.search(DEICTIC_RE, pending):
                combined = re.sub(DEICTIC_RE, joined, pending, count=1)
                extra = original
                for place in cur_places:
                    extra = extra.replace(place, "")
                extra = re.sub(r"^[去到想到，,。！？?\s]+", "", extra).strip()
                if extra and extra not in combined:
                    combined = f"{combined} {extra}"
            else:
                combined = f"{pending}（补充：{original}）"
            return combined, combined, None
        if len(q) < 20 and not cur_transports:
            return original, "", "你想去北京的哪个景点？"

    recent = context.get("recent") or []
    if not recent:
        return original, "", None

    # If the user names a new Beijing destination, do not carry over unrelated prior topics.
    if cur_places:
        return original, "", None

    prev_places = []
    prev_companions = []
    companion_decided = False
    prev_transports = []

    for item in reversed(recent):
        text = f"{item.get('question', '')} {item.get('summary', '')}".strip()
        if not prev_places:
            prev_places = _extract_places(text)
        if not companion_decided:
            mode, comps = _extract_companions(text)
            if mode == "solo":
                companion_decided = True
                prev_companions = []
            elif mode == "group":
                companion_decided = True
                prev_companions = comps
        if not prev_transports:
            prev_transports = _extract_transports(text)

    if not prev_places:
        if re.search(r"怎么去|怎么走|如何到|路线|坐车|那里|那儿|那边|这个|那个", q) and len(q) < 20:
            return original, "", "你想去北京的哪个景点？"
        return original, "", None

    has_followup_cue = bool(
        cur_transports or cur_comp_mode != "none" or re.search(FOLLOWUP_CUE_RE, q)
    )
    if not has_followup_cue:
        if re.search(r"那里|那儿|那边|这个|那个|它", q) and len(q) < 24:
            return original, "", f"你是想继续问「{'、'.join(prev_places)}」的行程吗？请补充想了解的具体方面或景点。"
        return original, "", None

    parts = []
    if cur_comp_mode == "none" and prev_companions:
        parts.append("带" + "、".join(prev_companions))
    elif cur_comp_mode == "group":
        # already stated in original
        pass
    # If cur_comp_mode == "solo", explicitly drop prior companions.
    parts.append("、".join(prev_places))
    if cur_comp_mode == "solo" and not cur_transports and prev_transports:
        parts.append(" ".join(prev_transports))
    parts.append(original.strip())
    resolved = " ".join(p for p in parts if p).strip()
    return resolved, resolved, None


def review(text):
    if re.search(r"立即咨询|了解北京本地团详情", text):
        return dict(keep=False, tag_ids=[], evidence_spans=[], reason="离线规则命中跟团引流语句")
    ids, spans = [], []
    for tag, pattern in PATTERNS.items():
        m = re.search(pattern, text, re.I)
        if m:
            ids.append(tag)
            spans.append(text[max(0, m.start() - 10):m.end() + 20])
        if len(ids) == 3:
            break
    return dict(
        keep=bool(ids),
        tag_ids=ids,
        evidence_spans=spans,
        reason="离线规则命中正文锚点" if ids else "离线规则未发现明确的标签证据",
    )


def plan_v2(data):
    original = data["original"].strip()
    context = data.get("context") or {}
    recent = context.get("recent") or []
    previous = context.get("pending_clarification")
    if not previous and recent and re.search(r"^(那|它|这个|那里|换成|还有)|呢[？?]?$", original):
        previous = recent[-1]["question"]
    q = f"{previous[:180]} {original}" if previous else original
    pieces = [p.strip()[:500] for p in re.split("[，,？?。；;！!]", q) if p.strip()]
    hard = [p for p in pieces if re.search(r"\d|不要|不能|避免|不去|不得|上限|必须|不含", p)]
    soft = [p for p in pieces if p not in hard and re.search("希望|偏好|尽量|最好|喜欢|少走路", p)]
    queries = [q[:500]]
    if len(pieces) >= 2 and len(pieces[0]) > 3:
        queries.append(pieces[0])
    return dict(action="search", hard=hard, soft=soft, resolved_query=q if previous else "",
                queries=[dict(query=s, tag_ids=[]) for s in dict.fromkeys(queries)])


def plan(data):
    if data.get("profile") == "v2":
        return plan_v2(data)
    original = data["original"]
    context = data.get("context")
    effective, resolved_query, clarify_question = resolve_context(original, context)
    q = norm(effective)
    hard = [
        x
        for x in re.split("[，。？！；,?]", effective)
        if x.strip() and re.search(r"\d|不要|不能|避免|不去|不得|上限", x)
    ]
    soft_source = q
    if re.search(SOLO_RE, norm(original)):
        soft_source = norm(original)
    base = dict(
        hard=hard,
        soft=[v for v in ("少步行", "长辈", "父母", "地铁") if v in soft_source],
        resolved_query=resolved_query,
        queries=[],
    )
    if re.search(OUTSIDE_RE, q) and "北京" not in q:
        return dict(base, action="outside")
    if clarify_question:
        return dict(base, action="clarify", question=clarify_question)
    if re.search(r"怎么去|怎么走|如何到|路线|坐车", q) and not any(w in q for w in CONFIG["places"]) and len(q) < 18:
        return dict(base, action="clarify", question="你想去北京的哪个景点？")
    ids = []
    for tag, pattern in (
        ("metro", "地铁|换乘|几号线"),
        ("bus", "直通车|公交|大巴"),
        ("ticket", "票价|门票|费用"),
        ("walking", "公里|步行|距离|台阶|轮椅"),
        ("sequence", "路线|顺序|怎么走"),
    ):
        if re.search(pattern, q):
            ids.append(tag)
    rewrite = q
    phrases = [v.strip() for v in re.split("[？?]", rewrite) if v.strip()]
    if len(phrases) > 1 and any(word in phrases[0] for word in CONFIG["places"]):
        area = " ".join(word for word in CONFIG["places"] if word in phrases[0])
        base["queries"] = [
            {"query": ((area + " " if i else "") + v)[:500], "tag_ids": ids[:3]}
            for i, v in enumerate(phrases[:3])
        ]
    else:
        if "父母" in q and not re.search(SOLO_RE, norm(original)):
            rewrite += " 老人 长辈"
        base["queries"] = [{"query": rewrite[:500], "tag_ids": ids[:3]}]
        # Also search the starting point on multi-stop trips. Otherwise newer
        # posts mentioning only the destination can displace route evidence.
        places = sorted((w for w in CONFIG["places"] if w in q), key=lambda w: (q.index(w), -len(w)))
        if places and any(w not in places[0] for w in places[1:]):
            base["queries"].append({"query": places[0] + " 地铁 出口", "tag_ids": ["metro", "sequence"]})
    return dict(base, action="search")


class Offline:
    kind = "offline"
    model = "local-rules-v1"

    def __init__(self, profile="v1"):
        if profile == "v2":
            self.model = "local-rules-v2"
        self.usage = []

    async def close(self):
        pass

    async def structured(self, stage, data):
        if stage == "review":
            return review(data["text"])
        if stage == "plan":
            return plan(data)
        if data.get("profile") == "v2":
            return dict(action="answer", gap="", covered=[], queries=[])
        q = data.get("resolved_query") or data["original"]
        text = "".join(s["excerpt"] for s in data["sources"])
        gap, queries = "", []
        if re.search("公里|全程多远|无台阶|轮椅", q) and not re.search(r"全程.{0,3}\d+公里", text):
            gap = "缺少整段步行里程或无障碍依据"
            locations = [word for word in CONFIG["places"] if word in norm(q)]
            queries = [
                {
                    "query": " ".join(locations + ["步行距离", "无障碍", "台阶", "公里"]),
                    "tag_ids": ["walking", "accessible"],
                }
            ]
        return dict(action="follow_up" if queries else "answer", gap=gap, covered=[], queries=queries)

    async def answer(self, data):
        tokenize = tokens
        if data.get("profile") == "v2":
            from .hybrid import v2_tokens
            tokenize = v2_tokens
        effective = data.get("resolved_query") or data["original"]
        terms = set(tokenize(effective))
        rows = []
        for source in data["sources"]:
            parts = re.split(r"[。！？\n]|【|】", source["excerpt"])
            best = max(parts, key=lambda x: len(terms.intersection(tokenize(x))))
            match = terms.intersection(tokenize(best))
            if not match:
                if data.get("profile") == "v2":
                    rows.append((0, f"相关摘录（{source['published_at'] or '日期未知'}）{source['excerpt'][:150]} [{source['ref']}]"))
                continue
            offset = max(0, min((best.find(t) for t in match if t in best), default=0) - 24)
            line = best[offset:offset + 170].strip()
            rows.append((len(match), f"摘录（{source['published_at'] or '日期未知'}）{line} [{source['ref']}]"))
        rows.sort(key=lambda p: -p[0])
        output = "\n".join(s for score, s in rows[:2] if score * 2 >= rows[0][0])
        if data["first_round_gap"] and data.get("profile") != "v2":
            output += "\n现有摘录无法确认全程里程或无障碍条件，不能保证满足该限制。"
        output = (output.strip() or "缺乏可核实的信息。") + "\n以上仅为离线检索摘录，未核实当前情况。"
        for i in range(0, len(output), 24):
            yield output[i:i + 24]
