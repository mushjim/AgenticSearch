"""Time, grounding and ranking regression cases. No live model calls."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend.app.agent import Agent
from backend.app.freshness import request_dates, confuses_dates, freshness_policy
from backend.app.grounding import verified_facts, Fact
from backend.app.llm import ModelError
from backend.app.retrieval import merge
from backend.app.router import RouteResult, RoutedQuery


DATES = dict(current_date="2026-12-26", tomorrow="2026-12-27", snapshot="2026-09-03", realtime_requested=False)
SOURCE = dict(ref=1, title="丝绒口红200/217/314", published_at="2026-08-02",
              excerpt="圆舞｜焦糖南瓜，适合黄皮深唇。现货色号：200，217，314。")
FACT = dict(text="帖主推荐黄皮深唇考虑圆舞。", ref=1, quotes=["圆舞｜焦糖南瓜，适合黄皮深唇"])
DATA = dict(original="黄皮深唇适合哪个色号？", sources=[SOURCE], time_sensitive=False, **DATES)


class VerifiedAnswers(unittest.IsolatedAsyncioTestCase):
    def test_profile_and_dates(self):
        from datetime import date
        with patch("backend.app.freshness.date") as clock:
            clock.today.return_value = date(2026, 12, 31)
            ctx = request_dates("今天还有票吗", "2026-09-03")
        self.assertEqual(ctx["current_date"], "2026-12-31")
        self.assertEqual(ctx["tomorrow"], "2027-01-01")
        self.assertTrue(confuses_dates("今天（2026-09-03）", ctx))
        self.assertFalse(confuses_dates("明天是2027年1月1日", ctx))
        self.assertEqual(freshness_policy("亲子共读每天多久"), "stable")
        self.assertEqual(freshness_policy("烤吐司要多少面粉"), "stable")
        self.assertEqual(freshness_policy("今天吐司到手价"), "volatile")
        self.assertEqual(freshness_policy("停车收费"), "volatile")

    def test_wrong_number_mapping_or_quote(self):
        for wrong in (dict(ref=2), dict(text="推荐314号。"),
                      dict(text="推荐314号。", quotes=["圆舞｜焦糖南瓜", "200，217，314"]),
                      dict(text="推荐圆舞[2]。"), dict(quotes=["圆舞适合冷白皮"]),
                      dict(text="今天（2026-09-03）仍有货。")):
            f = Fact(**{**FACT, **wrong})
            self.assertFalse(f.supported_locally({1: SOURCE}, DATES))
        self.assertTrue(Fact(**FACT).supported_locally({1: SOURCE}, DATES))

    def test_short_quote_can_use_its_own_context_and_equivalent_units(self):
        for claim, snippet, quote in [
            ("焯水1分钟", "西蓝花焯水一分钟。", "焯水一分钟"),
            ("步行约200-300米", "步行2、300米到达公园", "步行2、300米"),
            ("HC568好清理", "HC568 手动版，垫子严丝合缝，清洁省心", "清洁省心"),
            ("放2至3样东西", "内置2-3样相关物品", "内置2—3样相关物品"),
        ]:
            source = dict(SOURCE, title="经验", excerpt=snippet)
            fact = Fact(text=claim, ref=1, quotes=[quote])
            self.assertTrue(fact.supported_locally({1: source}, DATES), claim)
            proof = fact.with_evidence(source).quotes
            self.assertTrue(all(span in source["title"] or span in snippet for span in proof))
            if claim.startswith("HC") or quote not in snippet:
                self.assertIn(snippet, proof)
            wrong = fact.model_copy(update={"text": claim + "，另外加999克"})
            self.assertFalse(wrong.supported_locally({1: source}, DATES))

    async def test_semantic_rejection_before_output(self):
        draft = dict(facts=[FACT, dict(FACT, text="帖主推荐给冷白皮。")])
        composed = {"answer": "黄皮深唇可以优先看看圆舞这支焦糖南瓜色，显白又好驾驭。[1]"}
        client = SimpleNamespace(structured=AsyncMock(side_effect=[draft, {"supported": [1]}, composed]))
        blocks, audit = await verified_facts(client, DATA, lambda: False)
        self.assertIn("圆舞", blocks[0])
        self.assertIn("[1]", blocks[0])
        self.assertNotIn("冷白皮", str(blocks))
        self.assertNotIn("已省略", str(blocks))
        self.assertEqual(audit["rejected"], 1)
        self.assertTrue(audit["composed"])
        self.assertEqual([c.args[0] for c in client.structured.call_args_list], ["facts_v2", "verify_v2", "compose_v2"])

    async def test_compose_guard_blocks_extra_numbers_invalid_refs_and_falls_back(self):
        # First compose tries to invent shade 314 from original query; retry fixes it.
        draft = dict(facts=[FACT], missing=[])
        bad_num = {"answer": "黄皮深唇可以选 314 号圆舞。[1]"}
        good = {"answer": "有帖主推荐黄皮深唇看看圆舞这支焦糖南瓜色。[1]"}
        client = SimpleNamespace(structured=AsyncMock(side_effect=[draft, {"supported": [1]}, bad_num, good]))
        blocks, audit = await verified_facts(client, DATA, lambda: False)
        self.assertTrue(audit["composed"])
        self.assertNotIn("314", str(blocks))
        self.assertIn("圆舞", blocks[0])

        # Two invalid compose attempts fall back deterministically, merging consecutive same-ref facts.
        f2 = dict(FACT, text="这支质地顺滑不拔干。")
        draft2 = dict(facts=[FACT, f2], missing=["具体色号编号对应关系"])
        bad_ref = {"answer": "推荐圆舞。[9]"}
        client2 = SimpleNamespace(structured=AsyncMock(side_effect=[draft2, {"supported": [1, 2]}, bad_ref, bad_ref]))
        blocks2, audit2 = await verified_facts(client2, DATA, lambda: False)
        self.assertFalse(audit2["composed"])
        self.assertEqual(blocks2[0].count("[1]"), 1)
        self.assertIn("圆舞", blocks2[0])
        self.assertIn("顺滑不拔干", blocks2[0])
        self.assertNotIn("现有摘录无法确认：", str(blocks2))
        self.assertIn("具体色号编号对应关系", blocks2[-1])

    async def test_compose_enforces_realtime_dates(self):
        rt_data = dict(DATA, realtime_requested=True)
        draft = dict(facts=[FACT], missing=["今日库存"])
        missing_dates = {"answer": "黄皮深唇推荐圆舞。[1]"}
        with_dates = {"answer": "今天是 2026-12-26，本地笔记快照截至 2026-09-03，没法确认今日库存。历史笔记提到黄皮深唇推荐圆舞。[1]"}
        client = SimpleNamespace(structured=AsyncMock(side_effect=[draft, {"supported": [1]}, missing_dates, with_dates]))
        blocks, audit = await verified_facts(client, rt_data, lambda: False)
        self.assertTrue(audit["composed"])
        self.assertIn("2026-12-26", blocks[0])
        self.assertIn("2026-09-03", blocks[0])

    async def test_does_not_publish_repeated_bad_quotes_or_invented_ids(self):
        bad = dict(facts=[dict(FACT, quotes=["虚构的句子"])])
        client = SimpleNamespace(structured=AsyncMock(return_value=bad))
        lines, audit = await verified_facts(client, DATA, lambda: False)
        self.assertEqual(client.structured.await_count, 2)
        self.assertFalse(audit["accepted"])
        self.assertFalse(audit["composed"])
        self.assertNotIn("圆舞", str(lines))
        client.structured = AsyncMock(side_effect=[dict(facts=[FACT]), {"supported":[9]}, {"supported":[9]}])
        with self.assertRaises(ModelError):
            await verified_facts(client, DATA, lambda: False)

    async def test_live_sse_uses_reviewed_statements_and_dates(self):
        corpus = SimpleNamespace(city="多垂类", snapshot=DATES["snapshot"], verticals=["美妆"])
        router = SimpleNamespace(tree={"l1": {"beauty":{"name":"美妆"}}, "l3":{}})
        router.prepare = lambda q, tags: RoutedQuery(q, None, RouteResult(["beauty"], [.8], [], [], .8, True, .1, []))
        def search(tool, req, limit, n, cid):
            assert req.freshness == "volatile"
            return dict(status="ok", hits=[dict(SOURCE, post_id="post", tool=tool, rank=1, round=n, call_id=cid)])
        async def structured(stage, data):
            self.assertEqual(data["snapshot"], DATES["snapshot"])
            self.assertEqual(data["current_date"], DATES["current_date"])
            return {
                "plan": dict(action="search", hard=[], soft=[], queries=[dict(query="口红",tag_ids=[])]),
                "check": dict(action="answer", covered=[], gap="", queries=[]),
                "facts_v2": dict(facts=[FACT, dict(FACT, text="今日有货。")], missing=["实时库存"]),
                "verify_v2": dict(supported=[1]),
                "compose_v2": dict(answer="今天是 2026-12-26，本地笔记快照截至 2026-09-03，没法确认今日实时库存。2026年8月的笔记提到黄皮深唇适合圆舞。[1]"),
            }[stage]
        client = SimpleNamespace(kind="live", model="mock", usage=[], structured=structured)
        agent = Agent(corpus, SimpleNamespace(search=search), client, router)
        with patch("backend.app.agent.request_dates",return_value=dict(DATES,realtime_requested=True)):
            frames = [e async for e in agent.events("今天有货吗")]
        answer = "".join(e["text"] for e in frames if e["event"]=="answer_delta")
        self.assertNotIn("今日有货", str(frames))
        self.assertIn("今天是 2026-12-26", answer)
        self.assertIn("2026-09-03", answer)
        self.assertEqual(frames[-1]["answer"], answer)
        self.assertEqual(frames[-1]["citations"]["valid"], [1])
        self.assertEqual(frames[-1]["verification"]["rejected"], 1)
        self.assertTrue(frames[-1]["verification"]["composed"])

    def test_relevance_tiebreak_across_channels(self):
        def hit(key, score):
            return dict(SOURCE, post_id=key, rank=1, score=score, relevance=score, round=1, call_id=key, tool="tag_search")
        sources = []
        merge(sources, [{"hits":[hit("weak", .3)]}, {"hits":[hit("direct", .9)]}], 1)
        self.assertEqual(sources[0]["post_id"], "direct")

    async def test_facts_v2_normalization_handles_minor_schema_slips_without_weakening_grounding(self):
        # Extra top-level keys, >5 quotes, string ref "1", and one malformed empty-quote fact
        # should normalize cleanly instead of crashing the whole turn.
        noisy = {
            "facts": [
                {
                    "text": FACT["text"],
                    "ref": "1",
                    "quotes": [
                        "圆舞｜焦糖南瓜，适合黄皮深唇",
                        "圆舞｜焦糖南瓜",
                        "焦糖南瓜",
                        "适合黄皮深唇",
                        "圆舞",
                        "第6条超长冗余引用",
                    ],
                    "extra_field": "ignored",
                },
                {"text": "坏条目无引文", "ref": 1, "quotes": []},
            ],
            "missing": ["  具体色号编号  ", ""],
            "note": "extra top-level key",
        }
        composed = {"answer": "黄皮深唇可以看看圆舞这支焦糖南瓜色。[1]"}
        client = SimpleNamespace(structured=AsyncMock(side_effect=[noisy, {"supported": [1]}, composed]))
        blocks, audit = await verified_facts(client, DATA, lambda: False)
        self.assertTrue(audit["composed"])
        self.assertEqual(len(audit["accepted"]), 1)
        self.assertIn("圆舞", blocks[0])
        self.assertEqual(audit["missing"], ["具体色号编号"])

        # If ALL raw facts are malformed, normalization must NOT silently turn them into empty [].
        all_bad = {"facts": [{"text": "", "ref": 0, "quotes": []}], "missing": []}
        client_bad = SimpleNamespace(structured=AsyncMock(return_value=all_bad))
        with self.assertRaises(ModelError):
            await verified_facts(client_bad, DATA, lambda: False)
        self.assertEqual(client_bad.structured.await_count, 2)

    def test_realtime_notice_and_attribute_stopwords(self):
        from backend.app.freshness import realtime_notice
        from backend.app.hybrid import extract_salient_entities

        msg = realtime_notice(dict(DATES, realtime_requested=True))
        self.assertIn("今天是 2026-12-26", msg)
        self.assertIn("2026-09-03", msg)
        self.assertNotIn("余票", msg)
        self.assertNotIn("官方当日为准", msg)
        self.assertNotIn("克重", extract_salient_entities("减脂烩饭牛肋条和配菜克重", {}, 100))
        self.assertNotIn("安全性", extract_salient_entities("尿布台闲置与安全性争议", {}, 100))

    async def test_defensive_tails_and_unasked_realtime_missing_are_removed(self):
        erhai_src = dict(
            ref=1,
            title="大理洱海生态廊道骑行避坑",
            published_at="2026-08-10",
            excerpt="洱海生态廊道外面的车进不去，只能租里面的交通工具。电瓶车旺季租金20块/h，大狗车半小时40多块钱。",
        )
        erhai_facts = [
            dict(
                text="洱海生态廊道外面的车进不去，只能租廊道里面的交通工具。",
                ref=1,
                quotes=["洱海生态廊道外面的车进不去，只能租里面的交通工具"],
            ),
            dict(
                text="廊道内电瓶车旺季租金为20块/h，大狗车半小时40多块钱。",
                ref=1,
                quotes=["电瓶车旺季租金20块/h，大狗车半小时40多块钱"],
            ),
        ]
        erhai_data = dict(
            original="大理洱海生态廊道能骑外面的车进去吗，每小时租金多少？",
            sources=[erhai_src],
            time_sensitive=False,
            conflict=True,
            **DATES,
        )
        draft = dict(facts=erhai_facts, missing=["官方实时租金"])
        defensive_answer = {
            "answer": "洱海生态廊道外面的车进不去，只能租里面的交通工具 [1]。电瓶车旺季租金为20块/h，大狗车半小时40多块钱 [1]。不过这几篇笔记里没有提到淡季租金和官方实时租金，出发前最好再向官方确认一下。"
        }
        clean_answer = {
            "answer": "洱海生态廊道外面的车进不去，只能租里面的交通工具 [1]。电瓶车旺季租金为20块/h，大狗车半小时40多块钱 [1]。"
        }
        client = SimpleNamespace(
            structured=AsyncMock(side_effect=[draft, {"supported": [1, 2]}, defensive_answer, clean_answer])
        )
        blocks, audit = await verified_facts(client, erhai_data, lambda: False)
        self.assertEqual(audit["missing"], [])
        self.assertTrue(audit["composed"])
        joined = "\n".join(blocks)
        self.assertNotIn("官方确认", joined)
        self.assertNotIn("没有提到", joined)
        self.assertIn("20块/h", joined)

        # Fallback path must also omit defensive recommendation and conflict meta-disclaimer.
        client_fb = SimpleNamespace(
            structured=AsyncMock(side_effect=[draft, {"supported": [1, 2]}, defensive_answer, defensive_answer])
        )
        fb_blocks, fb_audit = await verified_facts(client_fb, erhai_data, lambda: False)
        self.assertFalse(fb_audit["composed"])
        fb_text = "\n".join(fb_blocks)
        self.assertNotIn("核对原帖", fb_text)
        self.assertNotIn("略有出入", fb_text)
        self.assertNotIn("以原帖为准", fb_text)
