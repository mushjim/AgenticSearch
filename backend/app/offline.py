"""Local rule baseline for exercising the pipeline without external model requests."""
import re


def plan(data):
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
    return dict(
        action="search",
        hard=hard,
        soft=soft,
        resolved_query=q if previous else "",
        queries=[dict(query=s, tag_ids=[]) for s in dict.fromkeys(queries)],
    )


class Offline:
    kind = "offline"
    model = "local-rules"

    def __init__(self):
        self.usage = []

    async def close(self):
        pass

    async def structured(self, stage, data):
        if stage == "plan":
            return plan(data)
        return dict(action="answer", gap="", covered=[], queries=[])

    async def answer(self, data):
        from .hybrid import v2_tokens

        effective = data.get("resolved_query") or data["original"]
        terms = set(v2_tokens(effective))
        rows = []
        for source in data["sources"]:
            parts = re.split(r"[。！？\n]|【|】", source["excerpt"])
            best = max(parts, key=lambda x: len(terms.intersection(v2_tokens(x))))
            match = terms.intersection(v2_tokens(best))
            if not match:
                rows.append((0, f"相关摘录（{source['published_at'] or '日期未知'}）{source['excerpt'][:150]} [{source['ref']}]"))
                continue
            offset = max(0, min((best.find(t) for t in match if t in best), default=0) - 24)
            line = best[offset : offset + 170].strip()
            rows.append((len(match), f"摘录（{source['published_at'] or '日期未知'}）{line} [{source['ref']}]"))
        rows.sort(key=lambda p: -p[0])
        output = "\n".join(s for score, s in rows[:2] if score * 2 >= rows[0][0])
        output = (output.strip() or "缺乏可核实的信息。") + "\n以上仅为离线检索摘录，未核实当前情况。"
        for i in range(0, len(output), 24):
            yield output[i : i + 24]
