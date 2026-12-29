"""Part 4 evaluation, rubric threshold, blinded judge, and resume tests."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from backend.app.eval import (
    BENCHMARK_PATH,
    GROUP_ORDER,
    SCENARIOS,
    build_blinded_judge_payload,
    decide_verdict,
    evaluate_score,
    load_benchmark,
    recompute_summary,
    run_batch,
    score_tool_calling,
)
from backend.app.llm import DeepSeek
from backend.app.offline import Offline
from backend.app.schemas import TestCase
from backend.app.store import Corpus, curate, read_lines, save


class EvalTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.corpus = Corpus()
        cls.folder = tempfile.TemporaryDirectory()
        cls.stub = patch("backend.app.store.RUNS", Path(cls.folder.name))
        cls.stub.start()
        cls.addClassCleanup(cls.folder.cleanup)
        cls.addClassCleanup(cls.stub.stop)
        asyncio.run(curate(cls.corpus, Offline()))

    def test_benchmark_invariants(self):
        cases = load_benchmark(BENCHMARK_PATH, corpus=self.corpus)
        self.assertEqual(len(cases), 20)
        self.assertEqual(len({c.task_id for c in cases}), 20)
        for scenario in SCENARIOS:
            self.assertEqual(sum(1 for c in cases if c.scenario == scenario), 4)
        combos = {(c.task_id, m) for c in cases for m in GROUP_ORDER}
        self.assertEqual(len(combos), 60)

    def test_pass_fail_thresholds_and_p0_gate(self):
        # 79 points + P0 pass -> FAIL
        p0, verdict = decide_verdict(
            run_status="ok",
            judge_status="ok",
            no_fake_citation=True,
            max_two_rounds=True,
            p0_hard_constraints="pass",
            judge_needs_review=False,
            total_score=79.0,
        )
        self.assertEqual((p0, verdict), ("pass", "fail"))

        # 80 points + P0 pass -> PASS
        p0, verdict = decide_verdict(
            run_status="ok",
            judge_status="ok",
            no_fake_citation=True,
            max_two_rounds=True,
            p0_hard_constraints="pass",
            judge_needs_review=False,
            total_score=80.0,
        )
        self.assertEqual((p0, verdict), ("pass", "pass"))

        # 95 points + fake citation -> FAIL even with high score
        p0, verdict = decide_verdict(
            run_status="ok",
            judge_status="ok",
            no_fake_citation=False,
            max_two_rounds=True,
            p0_hard_constraints="pass",
            judge_needs_review=False,
            total_score=95.0,
        )
        self.assertEqual((p0, verdict), ("fail", "fail"))

        # 95 points + violated hard constraint -> FAIL
        p0, verdict = decide_verdict(
            run_status="ok",
            judge_status="ok",
            no_fake_citation=True,
            max_two_rounds=True,
            p0_hard_constraints="fail",
            judge_needs_review=False,
            total_score=95.0,
        )
        self.assertEqual((p0, verdict), ("fail", "fail"))

        # needs_review is never promoted to pass
        p0, verdict = decide_verdict(
            run_status="ok",
            judge_status="ok",
            no_fake_citation=True,
            max_two_rounds=True,
            p0_hard_constraints="needs_review",
            judge_needs_review=True,
            total_score=85.0,
        )
        self.assertEqual((p0, verdict), ("needs_review", "needs_review"))

    def test_tool_calling_checks_reject_third_round_and_duplicate_query(self):
        case = load_benchmark(BENCHMARK_PATH, corpus=self.corpus)[0]
        bad_events = [
            {"event": "tool_start", "round": 1, "call_id": "r1-1", "tool": "community_search", "query": "房山 大西沟", "tag_ids": []},
            {"event": "tool_end", "round": 1, "call_id": "r1-1", "tool": "community_search", "status": "ok", "hits": []},
            {"event": "tool_start", "round": 2, "call_id": "r2-1", "tool": "community_search", "query": "房山 大西沟！", "tag_ids": []},
            {"event": "tool_end", "round": 2, "call_id": "r2-1", "tool": "community_search", "status": "ok", "hits": []},
            {"event": "done", "rounds": 3},
        ]
        res = score_tool_calling(bad_events, "community", [], case)
        self.assertFalse(res["max_two_rounds"])
        self.assertEqual(res["tool_params"], 0)
        self.assertEqual(res["tool_consistency"], 0)

    async def test_blinded_live_judge_retry_and_error_isolation(self):
        case = TestCase(
            task_id="TX1",
            scenario="multi_constraint",
            query="房山大西沟徒步免费吗？",
            hard_constraints=["不超过5公里"],
            expected_behavior="说明免费但全程8公里。",
            rubric_notes="测试盲审",
            reference_ids=[],
        )
        record = {
            "run_id": "TX1-dual-a1-abcd",
            "task_id": "TX1",
            "scenario": "multi_constraint",
            "mode": "dual",
            "status": "ok",
            "kind": "answer",
            "events": [
                {"event": "tool_start", "round": 1, "call_id": "r1-1", "tool": "tag_search", "query": "房山 大西沟", "tag_ids": ["walking"]},
                {"event": "tool_end", "round": 1, "call_id": "r1-1", "tool": "tag_search", "status": "ok", "hits": []},
                {"event": "done", "rounds": 1},
            ],
            "evidence": [
                {"ref": 1, "post_id": "xhs:1", "title": "大西沟", "published_at": "2026-08-25", "excerpt": "徒步免费，经典小环线全程8km左右。"}
            ],
            "answer": "徒步免费，但全程约8公里超出5公里限制 [1]。",
            "metrics": {"rounds": 1},
        }

        payload = build_blinded_judge_payload(case, record)
        payload_text = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("dual", payload_text)
        self.assertNotIn("tag_search", payload_text)
        self.assertNotIn("community_search", payload_text)

        # Retry once on invalid JSON, succeed on attempt 2
        attempts = {"n": 0}

        def respond(req):
            attempts["n"] += 1
            body = json.loads(req.content)
            self.assertNotIn("tag_search", body["messages"][1]["content"])
            if attempts["n"] == 1:
                bad = {"p0_hard_constraints": "invalid_value"}
                return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(bad)}}]})
            good = {
                "p0_hard_constraints": "pass",
                "p0_reason": "核对了8公里事实",
                "query_relevance": 15,
                "demand_coverage": 10,
                "stop_timing": 5,
                "need_satisfaction": 20,
                "citation_support": 20,
                "actionability": 10,
                "clarity": 5,
                "timeliness": 5,
                "supported_citations": 1,
                "factual_without_citation": False,
                "needs_review": False,
                "rationale": "准确引用并指出超距。",
            }
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(good)}}]})

        judge = DeepSeek(key="dev-only", transport=httpx.MockTransport(respond))
        self.addAsyncCleanup(judge.close)
        with patch("backend.app.llm.asyncio.sleep", new_callable=AsyncMock):
            scored = await evaluate_score(case, record, judge)
        self.assertEqual(attempts["n"], 2)
        self.assertEqual(scored["verdict"], "pass")
        self.assertEqual(scored["total_score"], 100.0)

        # Fake citation [99] fails P0 even when judge returns 100
        record_fake = {**record, "answer": "徒步免费 [1][99]"}
        attempts["n"] = 1  # return valid JSON immediately
        scored_fake = await evaluate_score(case, record_fake, judge)
        self.assertEqual(scored_fake["p0_status"], "fail")
        self.assertEqual(scored_fake["verdict"], "fail")

        # Invalid JSON twice records score_error
        always_bad = DeepSeek(
            key="dev-only",
            transport=httpx.MockTransport(
                lambda r: httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})
            ),
        )
        self.addAsyncCleanup(always_bad.close)
        scored_err = await evaluate_score(case, record, always_bad)
        self.assertEqual(scored_err["status"], "score_error")
        self.assertEqual(scored_err["verdict"], "error")

    async def test_checkpoint_resume_retries_only_errors_and_preserves_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            # Pre-seed T01 community as ok and T01 tag as error
            seed = [
                {
                    "run_id": "T01-community-a1-seedok",
                    "task_id": "T01",
                    "scenario": "multi_constraint",
                    "mode": "community",
                    "query": "seed",
                    "execution_order": 1,
                    "attempt": 1,
                    "status": "ok",
                    "events": [{"event": "done", "rounds": 1}],
                    "first_round_plan": None,
                    "evidence": [],
                    "answer": "已保留的旧结果",
                    "kind": "empty",
                    "metrics": {
                        "rounds": 1,
                        "tool_calls": 0,
                        "evidence_count": 0,
                        "elapsed_ms": 5,
                        "first_delta_ms": 2,
                        "model_calls": 0,
                        "usage": [],
                        "cache_hit_tokens": 0,
                    },
                    "error": None,
                },
                {
                    "run_id": "T01-tag-a1-seederr",
                    "task_id": "T01",
                    "scenario": "multi_constraint",
                    "mode": "tag",
                    "query": "seed",
                    "execution_order": 2,
                    "attempt": 1,
                    "status": "error",
                    "events": [],
                    "first_round_plan": None,
                    "evidence": [],
                    "answer": "",
                    "kind": "error",
                    "metrics": {
                        "rounds": 0,
                        "tool_calls": 0,
                        "evidence_count": 0,
                        "elapsed_ms": 1,
                        "first_delta_ms": None,
                        "model_calls": 0,
                        "usage": [],
                        "cache_hit_tokens": 0,
                    },
                    "error": "simulated crash",
                },
            ]
            save(out / "answers.jsonl", seed, lines=True)

            res = await run_batch(live=False, output_dir=out, limit=1, corpus=self.corpus)
            rows = read_lines(out / "answers.jsonl")
            # 2 seeded + 1 retried (T01 tag attempt 2) + 1 new (T01 dual attempt 1) = 4 lines
            self.assertEqual(len(rows), 4)
            comm_rows = [r for r in rows if r["mode"] == "community"]
            self.assertEqual(len(comm_rows), 1)
            self.assertEqual(comm_rows[0]["run_id"], "T01-community-a1-seedok")
            tag_rows = [r for r in rows if r["mode"] == "tag"]
            self.assertEqual([r["attempt"] for r in tag_rows], [1, 2])
            self.assertEqual(tag_rows[-1]["status"], "ok")

            # Verify conservation in recomputed summary
            for row in res["summary"]:
                self.assertEqual(
                    row["pass"] + row["fail"] + row["needs_review"] + row["error"] + row["missing"],
                    row["total"],
                )
