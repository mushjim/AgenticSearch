"""Regression tests for V2 latency optimizations: flags, telemetry, pooling, parallelism, and early lead."""
import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from backend.app.agent import Agent
from backend.app.grounding import (
    ComposedContinuation,
    Fact,
    IndexedFact,
    is_early_lead_eligible_request,
    select_early_lead,
    verified_facts,
)
from backend.app.hybrid import HybridSearch, parse_salient_entities
from backend.app.latency import (
    LatencyFlags,
    RuntimeBudgetController,
    llm_wall_clock_ms,
    usage_cost_breakdown,
)
from backend.app.llm import DeepSeek, ModelError, validated
from backend.app.retrieval import COMMUNITY, TAG
from backend.app.router import RouteResult, RoutedQuery
from backend.app.schemas import Check
from backend.scripts.eval_latency import compare_arms, summarize_arm_runs

DATES = dict(current_date="2026-12-26", tomorrow="2026-12-27", snapshot="2026-09-03", realtime_requested=False)
SRC1 = dict(
    ref=1,
    title="免烤箱芝士蛋糕详细配方",
    published_at="2026-05-10",
    excerpt="不用烤箱也能做芝士蛋糕，把饼干碎和黄油压实作底，奶油奶酪拌匀后冷藏4小时即可定型。",
)
SRC2 = dict(
    ref=2,
    title="低糖免烤慕斯芝士蛋糕",
    published_at="2026-06-12",
    excerpt="怕甜可以用酸奶替代一半淡奶油，同样冰箱冷藏4小时脱模，口感清爽不腻。",
)
FACT1 = dict(
    text="免烤箱芝士蛋糕可将饼干碎与黄油压实作底，拌匀奶油奶酪后冷藏4小时定型。",
    ref=1,
    quotes=["不用烤箱也能做芝士蛋糕", "奶油奶酪拌匀后冷藏4小时即可定型"],
)
FACT2 = dict(
    text="偏好低糖版本可用酸奶替代一半淡奶油，冷藏4小时后脱模口感更清爽。",
    ref=2,
    quotes=["用酸奶替代一半淡奶油", "冷藏4小时脱模"],
)


def _mock_corpus_and_router(l1_labels=("food",)):
    corpus = SimpleNamespace(city="多垂类", snapshot=DATES["snapshot"], verticals=["美食", "旅游", "美妆", "育儿"])
    tree = {
        "l1": {"food": {"name": "美食"}, "travel": {"name": "旅游"}, "beauty": {"name": "美妆"}, "parenting": {"name": "育儿"}},
        "l3": {},
    }
    router = SimpleNamespace(tree=tree)
    router.prepare = lambda q, tags=(): RoutedQuery(
        q, None, RouteResult(list(l1_labels), [0.9] * len(l1_labels), [], [], 0.9, True, 0.1, [])
    )
    return corpus, router


class V2LatencyOptimizationTests(unittest.IsolatedAsyncioTestCase):
    def test_flags_from_env_and_baseline_rollback(self):
        default_flags = LatencyFlags.from_env({})
        self.assertTrue(all(default_flags.as_dict().values()))

        off_all = LatencyFlags.from_env({"AGENTIC_LATENCY_OPT": "0"})
        self.assertEqual(off_all, LatencyFlags.baseline())
        self.assertFalse(any(off_all.as_dict().values()))
        self.assertEqual(LatencyFlags.from_env({"AGENTIC_V2_LATENCY_OPT": "0"}), LatencyFlags.baseline())

        partial = LatencyFlags.from_env({
            "AGENTIC_PARALLEL_CHECK_FACTS": "1",
            "AGENTIC_PARALLEL_VERIFY_COMPOSE": "0",
            "AGENTIC_EARLY_FIRST_PARAGRAPH": "0",
        })
        self.assertTrue(partial.parallel_check_facts)
        self.assertFalse(partial.parallel_verify_compose)
        self.assertFalse(partial.early_first_paragraph)

    def test_wall_clock_union_and_cost_accounting_with_cancelled_upper_bound(self):
        usage = [
            {
                "stage": "check",
                "started_ms": 100,
                "ended_ms": 700,
                "elapsed_ms": 600,
                "attempt": 1,
                "speculative": False,
                "tokens": {"prompt_tokens": 1000, "prompt_cache_hit_tokens": 600, "completion_tokens": 100},
            },
            {
                "stage": "facts_v2",
                "started_ms": 120,
                "ended_ms": 1120,
                "elapsed_ms": 1000,
                "attempt": 1,
                "speculative": True,
                "candidate_status": "adopted",
                "tokens": {"prompt_tokens": 1500, "prompt_cache_hit_tokens": 500, "completion_tokens": 200},
            },
            {
                "stage": "compose_v2",
                "started_ms": 1300,
                "ended_ms": 1600,
                "elapsed_ms": 300,
                "attempt": 1,
                "speculative": True,
                "dispatched": True,
                "max_tokens": 2000,
                "status": "cancelled",
                "billing_state": "pending_reconciliation",
                "candidate_status": "cancelled",
                "tokens": None,
                "estimated_prompt_tokens": 800,
                "reserved_output_tokens": 2000,
            },
        ]
        # Overlapping [100,700] U [120,1120] = 1020ms + [1300,1600] = 300ms -> 1320ms (NOT 1900ms)
        self.assertEqual(llm_wall_clock_ms(usage), 1320)
        cost = usage_cost_breakdown(usage)
        self.assertEqual(cost["calls"], 3)
        self.assertEqual(cost["speculative_calls"], 2)
        self.assertEqual(cost["adopted_calls"], 1)
        self.assertEqual(cost["cancelled_calls"], 1)
        self.assertEqual(cost["pending_reconciliation_calls"], 1)
        self.assertTrue(cost["has_unreconciled_cost"])
        self.assertEqual(cost["cache_hit_tokens"], 1100)
        self.assertEqual(cost["cache_miss_tokens"], 400 + 1000 + 800)
        self.assertEqual(cost["output_tokens"], 100 + 200 + 2000)
        self.assertEqual(cost["pending_output_tokens"], 2000)
        self.assertGreater(cost["pending_reconciliation_cost"], 0)
        self.assertGreater(cost["actual_cost"], 0)

    async def test_shared_http_pool_reuse_and_isolation(self):
        c1 = DeepSeek(key="key-alpha", shared_pool=True)
        c2 = DeepSeek(key="key-alpha", shared_pool=True)
        c3 = DeepSeek(key="key-beta", shared_pool=True)
        c_dedicated = DeepSeek(key="key-alpha", shared_pool=False)
        try:
            self.assertIs(c1.client, c2.client)
            self.assertIsNot(c1.client, c3.client)
            self.assertIsNot(c1.client, c_dedicated.client)
            # Closing a pooled per-request client must not close the shared pool.
            await c1.close()
            self.assertFalse(c2.client.is_closed)
            # Usage lists are strictly independent per request.
            c1.usage.append({"stage": "plan"})
            self.assertEqual(c2.usage, [])
        finally:
            await c_dedicated.close()
            await DeepSeek.close_shared_pools()

    async def test_llm_records_validation_error_and_backoff_telemetry(self):
        calls = 0

        def handler(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(429)
            if calls == 2:
                # Bad check payload (follow_up without queries) -> triggers validation retry
                return httpx.Response(
                    200,
                    json={"choices": [{"message": {"content": json.dumps({"action": "follow_up", "covered": [], "gap": "缺口", "queries": []})}}]},
                )
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps({"action": "answer", "covered": [], "gap": "", "queries": []})}}]},
            )

        client = DeepSeek(key="mock", transport=httpx.MockTransport(handler))
        try:
            with patch("backend.app.llm.asyncio.sleep", new_callable=AsyncMock):
                res = await validated(client, "check", {"profile": "v2"}, Check, context={"leaves": {}})
            self.assertEqual(res.action, "answer")
            self.assertTrue(client.rate_limited)
            self.assertEqual(client.usage[0]["status"], 429)
            self.assertEqual(client.usage[0]["backoff_ms"], 1000)
            self.assertIn("validation_error", client.usage[1])
            self.assertEqual(client.usage[2]["validation_attempt"], 2)
        finally:
            await client.close()

    async def test_parallel_check_facts_adopt_and_overlap(self):
        corpus, router = _mock_corpus_and_router(("food",))
        started_stages = []
        both_in_flight = asyncio.Event()

        def search(tool, req, limit, n, cid):
            hit = SRC1 if tool == TAG else SRC2
            return dict(status="ok", hits=[dict(hit, post_id=f"p{hit['ref']}", tool=tool, rank=1, round=n, call_id=cid)])

        async def structured(stage, data):
            started_stages.append(stage)
            if stage == "plan":
                return dict(action="search", hard=[], soft=[], queries=[dict(query="免烤箱 芝士蛋糕", tag_ids=[])])
            if stage == "check":
                if "facts_v2" in started_stages:
                    both_in_flight.set()
                else:
                    await asyncio.wait_for(both_in_flight.wait(), timeout=1.0)
                return dict(action="answer", covered=["做法"], gap="", queries=[], conflict=False)
            if stage == "facts_v2":
                if "check" in started_stages:
                    both_in_flight.set()
                else:
                    await asyncio.wait_for(both_in_flight.wait(), timeout=1.0)
                return dict(facts=[FACT1], missing=[])
            if stage == "verify_v2":
                return dict(supported=[1])
            if stage == "compose_v2":
                return dict(answer="不用烤箱做芝士蛋糕可以把饼干碎与黄油压实作底，冷藏4小时定型。[1]")
            raise AssertionError(f"unexpected stage {stage}")

        client = SimpleNamespace(kind="live", model="mock", usage=[], structured=structured)
        flags = LatencyFlags(
            shared_http_pool=False,
            query_analysis_cache=True,
            parallel_check_facts=True,
            parallel_verify_compose=False,
            early_first_paragraph=False,
        )
        agent = Agent(corpus, SimpleNamespace(search=search), client, router, flags=flags)
        with patch("backend.app.agent.request_dates", return_value=DATES):
            frames = [e async for e in agent.events("不用烤箱怎么做芝士蛋糕？")]

        done = frames[-1]
        self.assertEqual(done["event"], "done")
        self.assertEqual(done["timing"]["speculative_facts_status"], "adopted")
        self.assertTrue(done["timing"]["facts_reused_speculative"])
        self.assertEqual(started_stages.count("facts_v2"), 1)

    async def test_parallel_check_facts_discards_on_followup_and_gap_and_no_spec_retry(self):
        corpus, router = _mock_corpus_and_router(("food",))

        def search(tool, req, limit, n, cid):
            return dict(status="ok", hits=[dict(SRC1, post_id="p1", tool=tool, rank=1, round=n, call_id=cid)])

        # 1. Follow-up discards speculative facts and runs round 2.
        calls_fu = []

        async def structured_fu(stage, data):
            calls_fu.append(stage)
            if stage == "plan":
                return dict(action="search", hard=[], soft=[], queries=[dict(query="芝士蛋糕", tag_ids=[])])
            if stage == "check":
                return dict(action="follow_up", covered=[], gap="缺少冷藏时间",
                            queries=[dict(query="芝士蛋糕 冷藏时间", tag_ids=[])], conflict=False)
            if stage == "facts_v2":
                if len(calls_fu) <= 3:
                    await asyncio.sleep(0.2)
                return dict(facts=[FACT1], missing=[])
            if stage == "verify_v2":
                return dict(supported=[1])
            if stage == "compose_v2":
                return dict(answer="免烤箱芝士蛋糕需要冷藏4小时定型。[1]")
            raise AssertionError(stage)

        client_fu = SimpleNamespace(kind="live", model="mock", usage=[], structured=structured_fu)
        flags = LatencyFlags(parallel_check_facts=True, parallel_verify_compose=False, early_first_paragraph=False)
        agent_fu = Agent(corpus, SimpleNamespace(search=search), client_fu, router, flags=flags)
        with patch("backend.app.agent.request_dates", return_value=DATES):
            ev_fu = [e async for e in agent_fu.events("免烤箱芝士蛋糕")]
        self.assertEqual(ev_fu[-1]["rounds"], 2)
        self.assertEqual(ev_fu[-1]["timing"]["speculative_facts_status"], "discarded:check_follow_up")
        self.assertFalse(ev_fu[-1]["timing"]["facts_reused_speculative"])

        # 2. Speculative facts_v2 error must NOT trigger a second speculative retry; primary flow runs fresh.
        facts_attempts = []

        async def structured_err(stage, data):
            if stage == "plan":
                return dict(action="search", hard=[], soft=[], queries=[dict(query="芝士蛋糕", tag_ids=[])])
            if stage == "check":
                await asyncio.sleep(0.02)
                return dict(action="answer", covered=["做法"], gap="", queries=[], conflict=False)
            if stage == "facts_v2":
                facts_attempts.append(bool(data.get("retry")))
                if len(facts_attempts) == 1:
                    # Fails local quote validation on speculative attempt 1 -> must NOT retry speculatively
                    return dict(facts=[dict(FACT1, quotes=["完全不存在的句子"])], missing=[])
                return dict(facts=[FACT1], missing=[])
            if stage == "verify_v2":
                return dict(supported=[1])
            if stage == "compose_v2":
                return dict(answer="免烤箱芝士蛋糕冷藏4小时即可定型。[1]")
            raise AssertionError(stage)

        client_err = SimpleNamespace(kind="live", model="mock", usage=[], structured=structured_err)
        agent_err = Agent(corpus, SimpleNamespace(search=search), client_err, router, flags=flags)
        with patch("backend.app.agent.request_dates", return_value=DATES):
            ev_err = [e async for e in agent_err.events("免烤箱芝士蛋糕")]
        self.assertEqual(ev_err[-1]["event"], "done")
        self.assertEqual(ev_err[-1]["timing"]["speculative_facts_status"], "discarded:speculative_error")
        # Attempt 1 was speculative (retry=False), attempt 2 was fresh primary (retry=False) -> no speculative retry!
        self.assertEqual(facts_attempts, [False, False])

    async def test_parallel_verify_compose_adopt_reject_and_verify_error(self):
        base_data = dict(
            profile="v2",
            original="不用烤箱怎么做芝士蛋糕？",
            sources=[SRC1, SRC2],
            time_sensitive=False,
            first_round_gap="",
            conflict=False,
            failed_calls=[],
            **DATES,
        )
        flags = LatencyFlags(
            parallel_check_facts=False,
            parallel_verify_compose=True,
            early_first_paragraph=False,
        )

        # Case A: All facts approved -> speculative compose adopted (compose_v2 called ONCE).
        compose_calls = 0

        async def structured_adopt(stage, data):
            nonlocal compose_calls
            if stage == "facts_v2":
                return dict(facts=[FACT1, FACT2], missing=[])
            if stage == "verify_v2":
                await asyncio.sleep(0.02)
                return dict(supported=[1, 2])
            if stage == "compose_v2":
                compose_calls += 1
                return dict(answer="免烤箱芝士蛋糕可用饼干碎压底冷藏4小时定型 [1]，低糖版可用酸奶替代一半淡奶油 [2]。")
            raise AssertionError(stage)

        client_a = SimpleNamespace(model="mock", structured=structured_adopt)
        blocks_a, audit_a = await verified_facts(client_a, base_data, lambda: False, flags=flags)
        self.assertTrue(audit_a["composed"])
        self.assertEqual(compose_calls, 1)
        self.assertIn("[2]", blocks_a[0])

        # Case B: verify_v2 rejects fact 2 -> speculative compose discarded, formal compose runs with fact 1 only.
        compose_fact_counts = []

        async def structured_reject(stage, data):
            if stage == "facts_v2":
                return dict(facts=[FACT1, FACT2], missing=[])
            if stage == "verify_v2":
                return dict(supported=[1])
            if stage == "compose_v2":
                compose_fact_counts.append(len(data["facts"]))
                if len(data["facts"]) == 2:
                    return dict(answer="含两条事实的候选 [1][2]")
                return dict(answer="仅含通过核验的第一条事实，冷藏4小时定型 [1]。")
            raise AssertionError(stage)

        client_b = SimpleNamespace(model="mock", structured=structured_reject)
        blocks_b, audit_b = await verified_facts(client_b, base_data, lambda: False, flags=flags)
        self.assertEqual(audit_b["semantic_rejections"], 1)
        self.assertIn(1, compose_fact_counts)
        self.assertNotIn("[2]", str(blocks_b))

        # Case C: verify_v2 fails -> never publishes speculative compose candidate!
        async def structured_vfail(stage, data):
            if stage == "facts_v2":
                return dict(facts=[FACT1], missing=[])
            if stage == "verify_v2":
                return dict(supported=[99])  # invalid id twice -> ModelError
            if stage == "compose_v2":
                return dict(answer="绝不可发布的候选 [1]")
            raise AssertionError(stage)

        client_c = SimpleNamespace(model="mock", structured=structured_vfail)
        with self.assertRaises(ModelError):
            await verified_facts(client_c, base_data, lambda: False, flags=flags)

    async def test_early_first_paragraph_append_only_and_single_fact_fast_path(self):
        corpus, router = _mock_corpus_and_router(("food",))
        continuation_started = asyncio.Event()
        release_continuation = asyncio.Event()
        stages_seen = []

        def search(tool, req, limit, n, cid):
            hit = SRC1 if tool == TAG else SRC2
            return dict(status="ok", hits=[dict(hit, post_id=f"p{hit['ref']}", tool=tool, rank=1, round=n, call_id=cid)])

        async def structured(stage, data):
            stages_seen.append(stage)
            if stage == "plan":
                return dict(action="search", hard=[], soft=[], queries=[dict(query="免烤箱 芝士蛋糕", tag_ids=[])])
            if stage == "check":
                return dict(action="answer", covered=["做法"], gap="", queries=[], conflict=False)
            if stage == "facts_v2":
                return dict(facts=[FACT1, FACT2], missing=[])
            if stage == "verify_v2":
                return dict(supported=[1, 2])
            if stage == "compose_continuation_v2":
                continuation_started.set()
                await release_continuation.wait()
                # First try returns invalid ref [9] -> must retry and succeed on attempt 2!
                if not data.get("retry"):
                    return dict(segments=[dict(text="低糖版可用酸奶替代一半淡奶油，冷藏4小时脱模。[9]", fact_ids=[2])])
                return dict(
                    segments=[
                        dict(
                            text="如果偏好低糖版本，也可以用酸奶替代一半淡奶油，同样冷藏4小时脱模，口感更清爽。[2]",
                            fact_ids=[2],
                        )
                    ]
                )
            raise AssertionError(f"unexpected stage {stage}")

        client = SimpleNamespace(kind="live", model="mock", usage=[], structured=structured)
        flags = LatencyFlags(
            parallel_check_facts=True,
            parallel_verify_compose=True,  # Must NOT launch full compose_v2 when early lead is planned!
            early_first_paragraph=True,
        )
        agent = Agent(corpus, SimpleNamespace(search=search), client, router, flags=flags)

        received = []
        with patch("backend.app.agent.request_dates", return_value=DATES):
            stream = agent.events("不用烤箱怎么做芝士蛋糕？")
            async for ev in stream:
                received.append(ev)
                if ev["event"] == "answer_delta" and len([e for e in received if e["event"] == "answer_delta"]) == 1:
                    # First paragraph arrived BEFORE continuation finished!
                    self.assertFalse(release_continuation.is_set())
                    self.assertIn("[1]", ev["text"])
                    self.assertIn("免烤箱芝士蛋糕", ev["text"])
                    # Ensure sources event was already emitted before first paragraph!
                    self.assertTrue(any(e["event"] == "sources" for e in received))
                    release_continuation.set()

        self.assertNotIn("compose_v2", stages_seen)
        deltas = [e["text"] for e in received if e["event"] == "answer_delta"]
        self.assertEqual(len(deltas), 2)
        done = received[-1]
        self.assertEqual(done["event"], "done")
        self.assertEqual(done["answer"], "".join(deltas))
        self.assertTrue(done["timing"]["early_first_paragraph"])
        self.assertTrue(done["verification"]["early_first_paragraph"])
        self.assertEqual(done["citations"]["valid"], [1, 2])

    async def test_single_fact_early_lead_skips_compose_call(self):
        base_data = dict(
            profile="v2",
            original="不用烤箱怎么做芝士蛋糕？",
            sources=[SRC1],
            time_sensitive=False,
            first_round_gap="",
            conflict=False,
            failed_calls=[],
            **DATES,
        )
        called = []

        async def structured(stage, data):
            called.append(stage)
            if stage == "facts_v2":
                return dict(facts=[FACT1], missing=[])
            if stage == "verify_v2":
                return dict(supported=[1])
            raise AssertionError(f"compose should not be called for complete single-fact answer: {stage}")

        client = SimpleNamespace(model="mock", structured=structured)
        flags = LatencyFlags(early_first_paragraph=True, parallel_verify_compose=True)
        blocks, audit = await verified_facts(client, base_data, lambda: False, flags=flags)
        self.assertEqual(called, ["facts_v2", "verify_v2"])
        self.assertEqual(len(blocks), 1)
        self.assertTrue(audit["early_first_paragraph"])
        self.assertTrue(audit["composed"])
        self.assertIn("[1]", blocks[0])

    def test_conservative_early_lead_gate_excludes_risky_queries(self):
        from backend.app.grounding import Fact

        f1 = Fact(**FACT1)
        by_ref = {1: SRC1}
        base = dict(
            original="不用烤箱怎么做芝士蛋糕？",
            first_round_gap="",
            conflict=False,
            failed_calls=[],
            time_sensitive=False,
            **DATES,
        )
        ok, _ = is_early_lead_eligible_request(base, [f1], [], by_ref, routed_l1=["food"])
        self.assertTrue(ok)

        # Dual-topic X4 (multi-vertical or multi-topic cue)
        self.assertFalse(is_early_lead_eligible_request(base, [f1], [], by_ref, routed_l1=["food", "parenting"])[0])
        self.assertFalse(is_early_lead_eligible_request({**base, "original": "两个独立问题：吐司干酵母？宝物篮？"}, [f1], [], by_ref)[0])
        # Realtime (故宫票务)
        self.assertFalse(is_early_lead_eligible_request({**base, "realtime_requested": True}, [f1], [], by_ref)[0])
        # B4 unmapped code / missing
        self.assertFalse(is_early_lead_eligible_request({**base, "original": "迪奥200、217、314哪支适合黄皮？"}, [f1], [], by_ref)[0])
        self.assertFalse(is_early_lead_eligible_request(base, [f1], ["色号编号对应关系"], by_ref)[0])
        # Tool failure & conflict & gap
        self.assertFalse(is_early_lead_eligible_request({**base, "failed_calls": ["r1-1"]}, [f1], [], by_ref)[0])
        self.assertFalse(is_early_lead_eligible_request({**base, "conflict": True}, [f1], [], by_ref)[0])
        self.assertFalse(is_early_lead_eligible_request({**base, "first_round_gap": "缺少温度"}, [f1], [], by_ref)[0])
        # City ambiguity (asking about 上海 while source is 广州)
        gz_src = dict(ref=1, title="广州枫下湿地公园", published_at="2026-05-01", excerpt="广州黄埔枫下湿地公园免费停车。")
        gz_fact = Fact(text="枫下湿地公园提供免费停车场。", ref=1, quotes=["免费停车"])
        self.assertFalse(
            is_early_lead_eligible_request({**base, "original": "上海枫下湿地公园停车免费吗？"}, [gz_fact], [], {1: gz_src})[0]
        )
        # Mechanical or pronoun lead sentence rejected by selector
        mech = Fact(text="该帖提到免烤箱芝士蛋糕需要冷藏4小时定型。", ref=1, quotes=["冷藏4小时"])
        self.assertIsNone(select_early_lead([mech], by_ref, base, DATES, {1}, {"4"}))

    async def test_continuation_failure_falls_back_or_emits_incomplete_error(self):
        corpus, router = _mock_corpus_and_router(("food",))

        def search(tool, req, limit, n, cid):
            hit = SRC1 if tool == TAG else SRC2
            return dict(status="ok", hits=[dict(hit, post_id=f"p{hit['ref']}", tool=tool, rank=1, round=n, call_id=cid)])

        async def structured_cont_fail(stage, data):
            if stage == "plan":
                return dict(action="search", hard=[], soft=[], queries=[dict(query="免烤箱 芝士蛋糕", tag_ids=[])])
            if stage == "check":
                return dict(action="answer", covered=["做法"], gap="", queries=[], conflict=False)
            if stage == "facts_v2":
                return dict(facts=[FACT1, FACT2], missing=[])
            if stage == "verify_v2":
                return dict(supported=[1, 2])
            if stage == "compose_continuation_v2":
                return dict(segments=[dict(text="无效引用 [99]", fact_ids=[2])])
            raise AssertionError(stage)

        # Case A: fallback merge of remaining verified fact passes re-check -> safe completion.
        client_a = SimpleNamespace(kind="live", model="mock", usage=[], structured=structured_cont_fail)
        flags = LatencyFlags(early_first_paragraph=True, parallel_check_facts=False, parallel_verify_compose=False)
        agent_a = Agent(corpus, SimpleNamespace(search=search), client_a, router, flags=flags)
        with patch("backend.app.agent.request_dates", return_value=DATES):
            ev_a = [e async for e in agent_a.events("不用烤箱怎么做芝士蛋糕？")]
        self.assertEqual(ev_a[-1]["event"], "done")
        self.assertTrue(ev_a[-1]["verification"]["fallback_continuation"])
        self.assertEqual(ev_a[-1]["answer"], "".join(e["text"] for e in ev_a if e["event"] == "answer_delta"))

        # Case B: fallback re-check fails -> emits error preserving emitted first paragraph, NEVER done!
        client_b = SimpleNamespace(kind="live", model="mock", usage=[], structured=structured_cont_fail)
        agent_b = Agent(corpus, SimpleNamespace(search=search), client_b, router, flags=flags)
        with (
            patch("backend.app.agent.request_dates", return_value=DATES),
            patch("backend.app.grounding.validate_continuation_segments", side_effect=ValueError("unsafe fallback")),
        ):
            ev_b = [e async for e in agent_b.events("不用烤箱怎么做芝士蛋糕？")]
        self.assertEqual(ev_b[-1]["event"], "error")
        self.assertFalse(any(e["event"] == "done" for e in ev_b))
        self.assertIn("免烤箱芝士蛋糕", ev_b[-1]["partial"])
        self.assertIn("[1]", ev_b[-1]["partial"])

    async def test_cancellation_cleans_speculative_tasks_and_concurrent_turns_isolated(self):
        corpus, router = _mock_corpus_and_router(("food",))
        spec_cancelled = asyncio.Event()

        def search(tool, req, limit, n, cid):
            return dict(status="ok", hits=[dict(SRC1, post_id="p1", tool=tool, rank=1, round=n, call_id=cid)])

        cancel_ev = asyncio.Event()

        async def structured_cancel(stage, data):
            if stage == "plan":
                return dict(action="search", hard=[], soft=[], queries=[dict(query="芝士蛋糕", tag_ids=[])])
            if stage == "facts_v2":
                try:
                    await asyncio.sleep(5)
                except asyncio.CancelledError:
                    spec_cancelled.set()
                    raise
            if stage == "check":
                await asyncio.sleep(0.02)
                cancel_ev.set()
                return dict(action="answer", covered=[], gap="", queries=[], conflict=False)
            raise AssertionError(stage)

        client = SimpleNamespace(kind="live", model="mock", usage=[], structured=structured_cancel)
        flags = LatencyFlags(parallel_check_facts=True, early_first_paragraph=False, parallel_verify_compose=False)
        agent = Agent(corpus, SimpleNamespace(search=search), client, router, flags=flags)
        with patch("backend.app.agent.request_dates", return_value=DATES):
            ev = [e async for e in agent.events("免烤箱芝士蛋糕", cancel_event=cancel_ev)]
        self.assertFalse(any(e["event"] == "done" for e in ev))
        await asyncio.wait_for(spec_cancelled.wait(), timeout=1.0)

        # Concurrent two turns on distinct requests stay strictly isolated (no cross-turn leakage).
        async def run_turn(tag_text, ref_src, fact):
            def s(tool, req, limit, n, cid):
                return dict(status="ok", hits=[dict(ref_src, post_id=f"p-{tag_text}", tool=tool, rank=1, round=n, call_id=cid)])

            async def st(stage, data):
                await asyncio.sleep(0.01)
                if stage == "plan":
                    return dict(action="search", hard=[], soft=[], queries=[dict(query=tag_text, tag_ids=[])])
                if stage == "check":
                    return dict(action="answer", covered=[], gap="", queries=[], conflict=False)
                if stage == "facts_v2":
                    return dict(facts=[fact], missing=[])
                if stage == "verify_v2":
                    return dict(supported=[1])
                raise AssertionError(stage)

            c = SimpleNamespace(kind="live", model="mock", usage=[], structured=st)
            ag = Agent(corpus, SimpleNamespace(search=s), c, router, flags=LatencyFlags())
            return [e async for e in ag.events(tag_text)]

        with patch("backend.app.agent.request_dates", return_value=DATES):
            e1, e2 = await asyncio.gather(
                run_turn("不用烤箱怎么做芝士蛋糕", SRC1, FACT1),
                run_turn("低糖慕斯芝士蛋糕酸奶版", dict(SRC2, ref=1), dict(FACT2, ref=1)),
            )
        self.assertNotEqual(e1[0]["request_id"], e2[0]["request_id"])
        self.assertTrue(all(e["request_id"] == e1[0]["request_id"] for e in e1))
        self.assertTrue(all(e["request_id"] == e2[0]["request_id"] for e in e2))
        self.assertIn("饼干碎", e1[-1]["answer"])
        self.assertNotIn("酸奶", e1[-1]["answer"])
        self.assertIn("酸奶", e2[-1]["answer"])
        self.assertNotIn("饼干碎", e2[-1]["answer"])

    def test_query_analysis_cache_reuses_within_request_with_identical_results(self):
        import numpy as np

        posts = {
            "p1": dict(post_id="p1", title="免烤箱芝士蛋糕", text="免烤箱芝士蛋糕冷藏4小时定型", tags=["烘焙"], published_at="2026-06-01", vertical="food"),
            "p2": dict(post_id="p2", title="酸奶芝士蛋糕", text="酸奶替代淡奶油冷藏4小时", tags=["烘焙"], published_at="2026-06-02", vertical="food"),
        }
        corpus = SimpleNamespace(posts=posts)
        labels = {"p1": ["leaf1"], "p2": ["leaf1"]}
        matrix = np.array([[1.0, 0.0], [0.8, 0.6]], dtype=np.float32)
        embedder = SimpleNamespace(encode_query=lambda q: np.array([1.0, 0.0], dtype=np.float32))
        router = SimpleNamespace(tree={"l3": {"leaf1": {"parent": "l2", "keywords": ["芝士"]}}})
        hs = HybridSearch(corpus, labels, matrix, embedder, router, {"p1": 1.0, "p2": 1.0}, 1.0)
        route = RouteResult(["food"], [0.9], ["leaf1"], [0.9], 0.9, False, 0.1, ["l2"])
        req_on = RoutedQuery("免烤箱芝士蛋糕", np.array([1.0, 0.0], dtype=np.float32), route)
        req_off = RoutedQuery("免烤箱芝士蛋糕", np.array([1.0, 0.0], dtype=np.float32), route)

        with patch("backend.app.hybrid.parse_salient_entities", wraps=parse_salient_entities) as spy:
            r_tag_on = hs.search(TAG, req_on, 3, 1, "r1-1", use_analysis_cache=True)
            r_com_on = hs.search(COMMUNITY, req_on, 3, 1, "r1-2", use_analysis_cache=True)
            self.assertEqual(spy.call_count, 1)

        r_tag_off = hs.search(TAG, req_off, 3, 1, "r1-1", use_analysis_cache=False)
        r_com_off = hs.search(COMMUNITY, req_off, 3, 1, "r1-2", use_analysis_cache=False)
        self.assertEqual(r_tag_on, r_tag_off)
        self.assertEqual(r_com_on, r_com_off)

    async def test_api_health_exposes_flags_and_spa_no_cache_header(self):
        import tempfile
        from pathlib import Path
        from backend.app.api import RuntimeState, create_app

        flags = LatencyFlags(parallel_check_facts=True, parallel_verify_compose=False, early_first_paragraph=True)
        state = RuntimeState(
            ready=True,
            status="ok",
            city="多垂类",
            snapshot=DATES["snapshot"],
            provider="offline",
            model="local-rules",
            mode="dual",
            counts={"community": 1, "curated": 1},
            message="",
            latency_flags=flags,
        )
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            (dist / "index.html").write_text("<html><body>ok</body></html>", encoding="utf-8")
            app = create_app(state_loader=lambda: state, static_dir=dist)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                health = (await client.get("/api/health")).json()
                self.assertEqual(health["latency_flags"], flags.as_dict())
                index_resp = await client.get("/")
                self.assertEqual(index_resp.status_code, 200)
                self.assertEqual(index_resp.headers.get("cache-control"), "no-cache")

    def test_p1_continuation_blocks_f1_counterexamples_swaps_units_polarity_and_omission(self):
        # F1 real verified facts from same source [1]: 200度25分钟 (lead), 冷藏4小时 (remaining)
        f1_src = dict(
            ref=1,
            title="芋泥巴斯克配方",
            published_at="2026-05-01",
            excerpt="正好是三个纸杯蛋糕的量，空气炸锅200度25分钟，烤完以后拿出晾凉，冰箱冷藏4个小时。",
        )
        lead_f = Fact(
            text="三个纸杯蛋糕量的芋泥巴斯克，空气炸锅用200度烤25分钟。",
            ref=1,
            quotes=["空气炸锅200度25分钟"],
        )
        rem_f = Fact(
            text="该芋泥巴斯克烤完晾凉后，放冰箱冷藏4个小时。",
            ref=1,
            quotes=["烤完以后拿出晾凉", "冰箱冷藏4个小时"],
        )
        idx1 = IndexedFact.from_fact(1, lead_f, f1_src, required=True)
        idx2 = IndexedFact.from_fact(2, rem_f, f1_src, required=True)
        cont_ctx = {
            **DATES,
            "allowed_refs": {1},
            "allowed_numbers": {"3", "200", "25", "4", "2026", "5", "05", "1", "01", "12", "26", "27", "9", "09", "03"},
            "fixed_prefix": f"{lead_f.text}[1]",
            "lead_indexed": idx1,
            "remaining_by_id": {2: idx2},
            "all_by_id": {1: idx1, 2: idx2},
            "query_entities": {"芋泥巴斯克"},
            "missing_numbers": set(),
            "global_date_nums": {"2026", "12", "26", "27", "9", "09", "3", "03"},
        }

        # Counterexample 1: reverses polarity ("不用冷藏") and drops 4小时
        with self.assertRaises(ValueError):
            ComposedContinuation.model_validate(
                {"segments": [{"text": "烤好后不用冷藏，直接食用即可。[1]", "fact_ids": [2]}]},
                context=cont_ctx,
            )
        # Counterexample 2: borrows 25 from lead fact and mismatches unit ("25小时")
        with self.assertRaises(ValueError):
            ComposedContinuation.model_validate(
                {"segments": [{"text": "烤好后放入冰箱冷藏25小时。[1]", "fact_ids": [2]}]},
                context=cont_ctx,
            )
        # Counterexample 3: keeps same ref [1] but omits 冷藏4小时
        with self.assertRaises(ValueError):
            ComposedContinuation.model_validate(
                {"segments": [{"text": "烤好后先晾凉再脱模口感更绵密。[1]", "fact_ids": [2]}]},
                context=cont_ctx,
            )
        # Counterexample 4: unit mismatch ("4分钟" instead of "4小时")
        with self.assertRaises(ValueError):
            ComposedContinuation.model_validate(
                {"segments": [{"text": "烤好后晾凉，放冰箱冷藏4分钟即可。[1]", "fact_ids": [2]}]},
                context=cont_ctx,
            )
        # Valid paraphrase ("晾凉后冷藏4小时") passes!
        ok = ComposedContinuation.model_validate(
            {"segments": [{"text": "烤好后先晾凉，再放冰箱冷藏4小时即可。[1]", "fact_ids": [2]}]},
            context=cont_ctx,
        )
        self.assertIn("冷藏4小时", ok.continuation)

        # Cross-product attribute swap (HC568 vs HC308) and conclusion reversal (不沾杯 -> 会沾杯)
        chair_src = dict(ref=1, title="餐椅对比", published_at="2026-05-01", excerpt="HC568严丝合缝清洁省心，HC308缝隙大晃动退掉了。")
        f_568 = Fact(text="HC568手动版垫子严丝合缝，清洁省心。", ref=1, quotes=["HC568严丝合缝清洁省心"])
        f_308 = Fact(text="HC308缝隙大且晃动厉害，帖主因此退掉了。", ref=1, quotes=["HC308缝隙大晃动退掉了"])
        i_568 = IndexedFact.from_fact(1, f_568, chair_src)
        i_308 = IndexedFact.from_fact(2, f_308, chair_src)
        chair_ctx = {
            **DATES,
            "allowed_refs": {1},
            "allowed_numbers": {"568", "308", "2026", "5", "05", "1", "01", "12", "26", "27", "9", "09", "3", "03"},
            "fixed_prefix": f"{f_568.text}[1]",
            "lead_indexed": i_568,
            "remaining_by_id": {2: i_308},
            "all_by_id": {1: i_568, 2: i_308},
            "query_entities": set(),
            "missing_numbers": set(),
            "global_date_nums": {"2026", "12", "26", "27", "9", "09", "3", "03"},
        }
        with self.assertRaises(ValueError):
            ComposedContinuation.model_validate(
                {"segments": [{"text": "HC568缝隙大且晃动厉害所以退掉了。[1]", "fact_ids": [2]}]},
                context=chair_ctx,
            )
        lip_src = dict(ref=1, title="唇釉", published_at="2026-05-01", excerpt="转雾后明度降低，作者自述不沾杯。")
        f_lip1 = Fact(text="这款唇釉转雾后明度会降低。", ref=1, quotes=["转雾后明度降低"])
        f_lip2 = Fact(text="作者自述这款唇釉不沾杯。", ref=1, quotes=["作者自述不沾杯"])
        il1 = IndexedFact.from_fact(1, f_lip1, lip_src)
        il2 = IndexedFact.from_fact(2, f_lip2, lip_src)
        lip_ctx = {
            **DATES,
            "allowed_refs": {1},
            "allowed_numbers": {"2026", "5", "05", "1", "01", "12", "26", "27", "9", "09", "3", "03"},
            "fixed_prefix": f"{f_lip1.text}[1]",
            "lead_indexed": il1,
            "remaining_by_id": {2: il2},
            "all_by_id": {1: il1, 2: il2},
            "query_entities": set(),
            "missing_numbers": set(),
            "global_date_nums": {"2026", "12", "26", "27", "9", "09", "3", "03"},
        }
        with self.assertRaises(ValueError):
            ComposedContinuation.model_validate(
                {"segments": [{"text": "实测这款唇釉会沾杯。[1]", "fact_ids": [2]}]},
                context=lip_ctx,
            )

    async def test_p1_bad_f1_continuation_never_emitted_and_falls_back_cleanly(self):
        corpus, router = _mock_corpus_and_router(("food",))
        f1_src = dict(
            ref=1,
            title="芋泥巴斯克配方",
            published_at="2026-05-01",
            excerpt="正好是三个纸杯蛋糕的量，空气炸锅200度25分钟，烤完以后拿出晾凉，冰箱冷藏4个小时。",
        )
        f1_a = dict(text="三个纸杯蛋糕量的芋泥巴斯克，空气炸锅用200度烤25分钟。", ref=1, quotes=["空气炸锅200度25分钟"])
        f1_b = dict(text="该芋泥巴斯克烤完晾凉后，放冰箱冷藏4个小时。", ref=1, quotes=["烤完以后拿出晾凉", "冰箱冷藏4个小时"])

        def search(tool, req, limit, n, cid):
            return dict(status="ok", hits=[dict(f1_src, post_id="p5072", tool=tool, rank=1, round=n, call_id=cid)])

        async def structured(stage, data):
            if stage == "plan":
                return dict(action="search", hard=[], soft=[], queries=[dict(query="芋泥巴斯克 空气炸锅", tag_ids=[])])
            if stage == "check":
                return dict(action="answer", covered=["温度", "冷藏"], gap="", queries=[], conflict=False)
            if stage == "facts_v2":
                return dict(facts=[f1_a, f1_b], missing=[])
            if stage == "verify_v2":
                return dict(supported=[1, 2])
            if stage == "compose_continuation_v2":
                if not data.get("retry"):
                    return dict(segments=[dict(text="烤好后不用冷藏，直接食用即可。[1]", fact_ids=[2])])
                return dict(segments=[dict(text="烤好后放入冰箱冷藏25小时。[1]", fact_ids=[2])])
            raise AssertionError(stage)

        client = SimpleNamespace(kind="live", model="mock", usage=[], structured=structured)
        flags = LatencyFlags(early_first_paragraph=True, parallel_check_facts=False, parallel_verify_compose=False)
        agent = Agent(corpus, SimpleNamespace(search=search), client, router, flags=flags)
        with patch("backend.app.agent.request_dates", return_value=DATES):
            events = [e async for e in agent.events("三个纸杯量的芋泥巴斯克，空气炸锅要几度几分钟，做完冷藏多久？")]

        deltas = [e["text"] for e in events if e["event"] == "answer_delta"]
        joined = "".join(deltas)
        self.assertNotIn("不用冷藏", joined)
        self.assertNotIn("25小时", joined)
        self.assertIn("冷藏4个小时", joined)
        self.assertEqual(events[-1]["event"], "done")
        self.assertEqual(events[-1]["answer"], joined)
        self.assertTrue(events[-1]["verification"]["fallback_continuation"])

    async def test_p1_p2_tightened_early_lead_and_focus_gap_recovery(self):
        # Simulate P2 with P1 context where initial extraction loses 摇动发声 via local rejection,
        # leaving only secondary fact "推倒纸杯建立空间感" + "撕掉发圈".
        p2_src = dict(
            ref=1,
            title="5月龄蒙氏玩具怎么买|直接抄作业",
            published_at="2026-05-01",
            excerpt=(
                "教具柜的格子以非“声光电”类的教具为主。原则二：帮宝宝发现“我能让事情发生”："
                "提供能产生明确因果反馈的教具（如摇动发声、推倒纸杯），让宝宝明白自己可以引发有趣反应。"
                "5月龄教具包括：推倒纸杯（建立空间感）、撕掉发圈+撕小球。"
            ),
        )
        p2_data = dict(
            profile="v2",
            original="同月龄还有什么能让他体会因果关系的游戏？不用电子玩具。",
            resolved_query="五个月宝宝还有什么能体会因果关系的游戏？不用电子玩具。",
            hard=["不用电子玩具"],
            sources=[p2_src],
            time_sensitive=False,
            first_round_gap="",
            conflict=False,
            failed_calls=[],
            **DATES,
        )

        # 1. Even with 0 rejections, a single secondary fact missing focus term "因果关系" must NOT trigger early lead!
        sec_fact = Fact(text="5月龄宝宝可玩推倒纸杯，帖主称这能帮助宝宝建立空间感。", ref=1, quotes=["推倒纸杯"])
        self.assertIsNone(select_early_lead([sec_fact], {1: p2_src}, p2_data, DATES, {1}, {"5"}))

        # 2. Multi-subquestion query with only 1 partial fact must NOT trigger single-fact fast path!
        f1_src = dict(ref=1, title="芋泥巴斯克", published_at="2026-05-01", excerpt="空气炸锅200度25分钟，冷藏4小时。")
        f1_partial = Fact(text="三个纸杯量的芋泥巴斯克，空气炸锅200度烤25分钟。", ref=1, quotes=["空气炸锅200度25分钟"])
        f1_q = dict(original="三个纸杯量的芋泥巴斯克，空气炸锅要几度几分钟，做完冷藏多久？", resolved_query="", hard=[])
        self.assertIsNone(select_early_lead([f1_partial], {1: f1_src}, f1_q, DATES, {1}, {"3", "200", "25"}))

        # 3. Full P2 recovery flow: local rejection disables early lead & triggers targeted focus recovery!
        facts_calls = 0

        async def structured_p2(stage, data):
            nonlocal facts_calls
            if stage == "facts_v2":
                facts_calls += 1
                if data.get("focus_recovery"):
                    return dict(
                        facts=[
                            dict(
                                text="5月龄宝宝体会因果关系可玩非“声光电”教具，如摇动发声和推倒纸杯，产生明确因果反馈。",
                                ref=1,
                                quotes=["以非“声光电”类的教具为主", "明确因果反馈的教具（如摇动发声、推倒纸杯）"],
                            )
                        ],
                        missing=[],
                    )
                return dict(
                    facts=[
                        dict(text="摇动发声让宝宝体会因果关系。", ref=1, quotes=["不存在的错误引文"]),
                        dict(text="5月龄宝宝可玩推倒纸杯，帖主称这能帮助宝宝建立空间感。", ref=1, quotes=["推倒纸杯"]),
                        dict(text="5月龄教具还包括撕掉发圈和撕小球。", ref=1, quotes=["撕掉发圈+撕小球"]),
                    ],
                    missing=[],
                )
            if stage == "verify_v2":
                return dict(supported=list(range(1, len(data["facts"]) + 1)))
            if stage == "compose_v2":
                return dict(
                    answer="五个月宝宝想体会因果关系且不用电子玩具，可以选择非“声光电”类的**摇动发声**和**推倒纸杯**，让宝宝通过动作获得明确因果反馈 [1]。"
                )
            raise AssertionError(stage)

        client = SimpleNamespace(model="mock", structured=structured_p2)
        flags = LatencyFlags(early_first_paragraph=True, parallel_verify_compose=False)
        blocks, audit = await verified_facts(client, p2_data, lambda: False, flags=flags, routed_l1=["parenting"])
        self.assertFalse(audit["early_first_paragraph"])
        self.assertEqual(audit["early_skip_reason"], "local_fact_rejected")
        self.assertTrue(audit["gap_recovery_attempted"])
        self.assertTrue(audit["gap_recovery_succeeded"])
        joined = "\n".join(blocks)
        self.assertIn("摇动发声", joined)
        self.assertIn("推倒纸杯", joined)
        self.assertNotIn("撕掉发圈", joined)

    async def test_p2_cancelled_cost_upper_bound_and_runtime_budget_controller(self):
        # 1. Verify billing states: cancel before send (0), dispatched cancel (max_tokens=2000),
        #    actual usage returned before cancel (counted once), and deduplication by call_id.
        recs = [
            {"call_id": "c-pre", "stage": "facts_v2", "dispatched": False, "status": "cancelled_before_send", "billing_state": "unbilled_cancelled", "max_tokens": 2000, "tokens": None},
            {"call_id": "c-mid", "stage": "facts_v2", "dispatched": True, "status": "cancelled", "billing_state": "pending_reconciliation", "max_tokens": 2000, "tokens": None, "estimated_prompt_tokens": 1500, "reserved_output_tokens": 2000},
            {"call_id": "c-act", "stage": "check", "dispatched": True, "status": "cancelled", "billing_state": "actual", "max_tokens": 2000, "tokens": {"prompt_tokens": 1000, "prompt_cache_hit_tokens": 500, "completion_tokens": 100}},
            # Duplicate call_id must NOT be double counted!
            {"call_id": "c-act", "stage": "check", "dispatched": True, "status": "cancelled", "billing_state": "actual", "max_tokens": 2000, "tokens": {"prompt_tokens": 1000, "prompt_cache_hit_tokens": 500, "completion_tokens": 100}},
        ]
        b = usage_cost_breakdown(recs)
        self.assertEqual(b["calls"], 3)
        self.assertEqual(b["unbilled_cancelled_calls"], 1)
        self.assertEqual(b["pending_reconciliation_calls"], 1)
        self.assertEqual(b["actual_calls"], 1)
        self.assertEqual(b["pending_output_tokens"], 2000)
        self.assertTrue(b["has_unreconciled_cost"])

        # 2. compare_arms MUST NOT mark budget passed when unreconciled pending cost exists!
        base_sum = summarize_arm_runs([
            {"id": "F1", "category": "normal", "terminal": "done", "kind": "answer", "answer": "ok",
             "total_ms": 1000, "first_answer_ms": 1000, "llm_wall_ms": 900, "early_first_paragraph": False,
             "timing": {}, "usage": [recs[2]]}
        ])
        cand_sum = summarize_arm_runs([
            {"id": "F1", "category": "normal", "terminal": "done", "kind": "answer", "answer": "ok",
             "total_ms": 800, "first_answer_ms": 500, "llm_wall_ms": 700, "early_first_paragraph": True,
             "timing": {}, "usage": [recs[1], recs[2]]}
        ])
        cmp = compare_arms(base_sum, cand_sum)
        self.assertFalse(cmp["within_15pct_cost_budget"])
        self.assertEqual(cmp["budget_status"], "pending_reconciliation")

        # 3. RuntimeBudgetController: insufficient baseline pauses speculation until calibrated;
        #    atomic reservation prevents two concurrent requests double-spending remaining headroom;
        #    actual settlement releases reservation; primary-only overspend raises alert without blocking primary.
        uncalibrated = RuntimeBudgetController(baseline_avg_cost=None, min_baseline_samples=2)
        ok_u, _, reason_u = uncalibrated.try_reserve_speculative("r1", 0.002)
        self.assertFalse(ok_u)
        self.assertEqual(reason_u, "insufficient_baseline")
        uncalibrated.finish_request("b1", [recs[2]], is_baseline_sample=True)
        uncalibrated.finish_request("b2", [recs[2]], is_baseline_sample=True)
        self.assertIsNotNone(uncalibrated.baseline_avg_cost)

        ctrl = RuntimeBudgetController(baseline_avg_cost=0.01, max_ratio=1.15)
        ctrl.begin_request("req-1")
        ctrl.begin_request("req-2")
        # Total budget across 2 active requests = 2 * 0.0115 = 0.023
        ok1, res1, _ = ctrl.try_reserve_speculative("req-1", 0.015)
        ok2, res2, reason2 = ctrl.try_reserve_speculative("req-2", 0.015)
        self.assertTrue(ok1)
        self.assertFalse(ok2)
        self.assertIsNone(res2)
        self.assertEqual(reason2, "budget_limit_exceeded")

        # Releasing reservation frees budget cleanly
        ctrl.release_reservation(res1)
        ok3, res3, _ = ctrl.try_reserve_speculative("req-2", 0.015)
        self.assertTrue(ok3)
        ctrl.release_reservation(res3)

        # Primary-only cost exceeding 1.15x raises primary_budget_alert without blocking primary
        heavy_primary = [{
            "call_id": "p-heavy",
            "stage": "plan",
            "speculative": False,
            "tokens": {"prompt_tokens": 10000, "prompt_cache_hit_tokens": 0, "completion_tokens": 2000},
        }]
        fin = ctrl.finish_request("req-1", heavy_primary)
        self.assertTrue(fin["primary_budget_alert"])
        self.assertEqual(ctrl.primary_budget_alerts, 1)

        # Verify Agent skips BOTH speculative points when budget exceeded while primary completes!
        corpus, router = _mock_corpus_and_router(("food",))
        tight_budget = RuntimeBudgetController(baseline_avg_cost=0.0001, max_ratio=1.15)
        spec_flags_seen = []

        def search(tool, req, limit, n, cid):
            return dict(status="ok", hits=[dict(SRC1, post_id="p1", tool=tool, rank=1, round=n, call_id=cid)])

        async def st(stage, data):
            spec_flags_seen.append(stage)
            if stage == "plan":
                return dict(action="search", hard=[], soft=[], queries=[dict(query="芝士蛋糕", tag_ids=[])])
            if stage == "check":
                return dict(action="answer", covered=[], gap="", queries=[], conflict=False)
            if stage == "facts_v2":
                return dict(facts=[FACT1], missing=[])
            if stage == "verify_v2":
                return dict(supported=[1])
            if stage == "compose_v2":
                return dict(answer="免烤箱芝士蛋糕冷藏4小时定型。[1]")
            raise AssertionError(stage)

        c = SimpleNamespace(kind="live", model="mock", usage=[], structured=st)
        ag = Agent(
            corpus,
            SimpleNamespace(search=search),
            c,
            router,
            flags=LatencyFlags(parallel_check_facts=True, parallel_verify_compose=True, early_first_paragraph=False),
            budget_controller=tight_budget,
        )
        with patch("backend.app.agent.request_dates", return_value=DATES):
            evs = [e async for e in ag.events("不用烤箱怎么做芝士蛋糕？")]
        self.assertEqual(evs[-1]["event"], "done")
        self.assertEqual(evs[-1]["timing"]["speculative_facts_status"], "skipped:budget_limit_exceeded")
        self.assertEqual(evs[-1]["timing"]["speculative_compose_status"], "skipped:budget_limit_exceeded")

    async def test_p2_deepseek_cancel_and_timeout_reserve_full_max_tokens(self):
        # 1. Timeout marks pending_reconciliation with full max_tokens=2000 (not 512), retry records actual once.
        attempts = 0

        def timeout_then_ok(req):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise httpx.ReadTimeout("slow upstream")
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": json.dumps({"action": "answer", "covered": [], "gap": "", "queries": []})}}],
                    "usage": {"prompt_tokens": 900, "prompt_cache_hit_tokens": 400, "completion_tokens": 80, "total_tokens": 980},
                },
            )

        client = DeepSeek(key="mock", transport=httpx.MockTransport(timeout_then_ok))
        try:
            with patch("backend.app.llm.asyncio.sleep", new_callable=AsyncMock):
                await client.structured("check", {"profile": "v2"})
            self.assertTrue(client.rate_limited)
            self.assertEqual(client.usage[0]["status"], "timeout")
            self.assertEqual(client.usage[0]["billing_state"], "pending_reconciliation")
            self.assertEqual(client.usage[0]["reserved_output_tokens"], 2000)
            self.assertEqual(client.usage[1]["billing_state"], "actual")
            self.assertNotIn("reserved_output_tokens", client.usage[1])
            bd = usage_cost_breakdown(client.usage)
            self.assertEqual(bd["actual_calls"], 1)
            self.assertEqual(bd["pending_reconciliation_calls"], 1)
            self.assertEqual(bd["pending_output_tokens"], 2000)
            self.assertEqual(bd["actual_output_tokens"], 80)
        finally:
            await client.close()

        # 2. Mid-flight task cancellation reserves full max_tokens=3000 for facts_v2.
        started_req = asyncio.Event()

        class SlowTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                started_req.set()
                await asyncio.sleep(5)
                raise AssertionError("unreachable")

        c_cancel = DeepSeek(key="mock", transport=SlowTransport())
        try:
            task = asyncio.create_task(c_cancel.structured("facts_v2", {"profile": "v2", "original": "测试"}))
            await asyncio.wait_for(started_req.wait(), timeout=1.0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            rec = c_cancel.usage[0]
            self.assertEqual(rec["status"], "cancelled")
            self.assertEqual(rec["billing_state"], "pending_reconciliation")
            self.assertEqual(rec["reserved_output_tokens"], 3000)
            self.assertGreater(rec["estimated_prompt_tokens"], 64)
        finally:
            await c_cancel.close()


if __name__ == "__main__":
    unittest.main()
