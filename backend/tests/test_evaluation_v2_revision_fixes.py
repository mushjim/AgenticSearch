"""Offline regression tests covering all 8 revision-plan fixes (P1-01..P2-05), TTFT, McNemar, and full AI review."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import httpx
import numpy as np

from backend.app.evaluation_v2.benchmark import (
    audit_benchmark_dir,
    create_synthetic_benchmark,
    freeze_benchmark_dir,
    run_benchmark_ai_audit,
)
from backend.app.evaluation_v2.contracts import (
    AdjudicationRecord,
    QuestionRecord,
    RubricRecord,
    RunManifest,
    ScoreRecord,
    TaskSpec,
    TrajectoryRecord,
    compute_eval_fingerprints,
    initial_score_fingerprint,
    load_eval_config,
    stable_review_id,
    trajectory_content_fingerprint,
    utc_now_iso,
)
from backend.app.evaluation_v2.journal import BudgetGuard, PerRequestBudgetHook, RunJournal
from backend.app.evaluation_v2.metrics import check_run_completeness, mcnemar_exact_p, summarize_arm_metrics
from backend.app.evaluation_v2.report import generate_evaluation_report
from backend.app.evaluation_v2.review import apply_adjudications, compute_review_status, plan_ai_review, run_ai_review
from backend.app.evaluation_v2.runner import MockV2Transport, execute_single_trajectory
from backend.app.evaluation_v2.schedule import build_schedule
from backend.app.evaluation_v2.scoring import compute_score_from_semantic, infer_failure_attribution
from backend.app.llm import BudgetExceededError, DeepSeek
from backend.app.router import RouteResult, RoutedQuery
from backend.app.store import Corpus, save


class EvaluationV2RevisionFixesTests(unittest.IsolatedAsyncioTestCase):
    def test_p1_01_stable_review_id_and_version_rejection(self):
        rid1 = stable_review_id("r1", "ablation", "B03", "C", 1)
        rid2 = stable_review_id("r1", "ablation", "B03", "C", 1)
        rid_other = stable_review_id("r1", "sampling", "F03", "C", 1)
        self.assertEqual(rid1, rid2)
        self.assertNotEqual(rid1, rid_other)
        self.assertTrue(rid1.startswith("rev-"))

        now = utc_now_iso()
        traj = TrajectoryRecord(
            run_id="r1", batch="ablation", task_id="B03", arm="C", sample_index=1, attempt=1,
            status="ok", as_of="2026-12-27", snapshot="2026-09-03", arm_mode="dual",
            allowed_tools=["tag_search", "community_search"], answer="原始回答 [1]", kind="answer",
            rounds=1, tool_calls=2, first_delta_ms=120, user_wait_ms=150, recorded_at=now,
        )
        sc = ScoreRecord(
            run_id="r1", batch="ablation", task_id="B03", arm="C", sample_index=1, attempt=1,
            rubric_version="rar-v2.0", judge_mode="mock", judge_model="deepseek-flash",
            status="ok", p0_status="pass",
            breakdown={"p1_tool_total": 10.0, "p1_search_total": 30.0, "p2_answer_total": 50.0},
            raw_score=90.0, final_score=90.0, original_verdict="pass", final_verdict="pass", recorded_at=now,
        )
        # Receipt with tampered content_fingerprint MUST be rejected
        stale_adj = AdjudicationRecord(
            record_id=rid1, review_id=rid1, run_id="r1", batch="ablation", task_id="B03", arm="C", sample_index=1,
            reviewer="ai:deepseek-flash", original_verdict="pass", original_final_score=90.0,
            adjudicated_verdict="fail", adjudicated_final_score=60.0, adjudicated_raw_score=60.0,
            adjudicated_p0_status="pass",
            adjudicated_breakdown={"p1_tool_total": 10.0, "p1_search_total": 20.0, "p2_answer_total": 30.0},
            reason="过期回执", source="random_spotcheck", decision_source="ai_arbitration",
            content_fingerprint="tampered-hash", initial_score_fingerprint=initial_score_fingerprint(sc),
            rubric_version="rar-v2.0", reviewed_at=now,
        )
        key = traj.task_key().key_tuple()
        eff, audit = apply_adjudications({key: sc}, [stale_adj], trajectories={key: traj})
        self.assertEqual(eff[key].final_verdict, "pass")
        self.assertEqual(audit["rejected_receipt_count"], 1)

    def test_p1_02_rejects_15_score_pass_and_enforces_single_scoring_entry(self):
        now = utc_now_iso()
        traj = TrajectoryRecord(
            run_id="r1", batch="ablation", task_id="B10", arm="D", sample_index=1, attempt=1,
            status="ok", as_of="2026-12-27", snapshot="2026-09-03", arm_mode="dual",
            allowed_tools=["tag_search", "community_search"],
            actual_evidence=[{"ref": 1, "post_id": "p1", "title": "t", "published_at": "2026-08-01", "excerpt": "abc"}],
            answer="回答 [1]", kind="answer", rounds=1, tool_calls=1, recorded_at=now,
        )
        sc = ScoreRecord(
            run_id="r1", batch="ablation", task_id="B10", arm="D", sample_index=1, attempt=1,
            rubric_version="rar-v2.0", judge_mode="mock", judge_model="deepseek-flash",
            status="ok", p0_status="needs_review",
            breakdown={"p1_tool_total": 10.0, "p1_search_total": 5.0, "p2_answer_total": 0.0},
            raw_score=15.0, final_score=15.0, original_verdict="needs_review", final_verdict="needs_review",
            recorded_at=now,
        )
        # Attempt to force pass with 15 score & unresolved P0 -> MUST be rejected!
        illegal_adj = AdjudicationRecord(
            record_id=stable_review_id(*traj.task_key().key_tuple()),
            review_id=stable_review_id(*traj.task_key().key_tuple()),
            run_id="r1", batch="ablation", task_id="B10", arm="D", sample_index=1,
            reviewer="ai:deepseek-flash", original_verdict="needs_review", original_final_score=15.0,
            adjudicated_verdict="pass", adjudicated_final_score=15.0, adjudicated_raw_score=15.0,
            adjudicated_p0_status="needs_review",
            adjudicated_breakdown=sc.breakdown,
            reason="非法绕过80分与P0门槛", source="dispute", decision_source="ai_arbitration",
            content_fingerprint=trajectory_content_fingerprint(traj),
            initial_score_fingerprint=initial_score_fingerprint(sc),
            rubric_version="rar-v2.0", reviewed_at=now,
        )
        key = traj.task_key().key_tuple()
        eff, audit = apply_adjudications({key: sc}, [illegal_adj], trajectories={key: traj})
        self.assertEqual(eff[key].final_verdict, "needs_review")
        self.assertEqual(audit["rejected_receipt_count"], 1)

        # Deterministic fake citation P0 fail cannot be overridden by AI passing P0
        fake_cite_traj = traj.model_copy(update={"answer": "伪造引用 [99]"})
        r = RubricRecord(
            task_id="B10", vertical="beauty", scenario="follow_up", origin="post_reverse",
            expected_behavior="准确引用", reference_ids=["p1"], rubric="必须有效引用",
        )
        res = compute_score_from_semantic(
            trajectory=fake_cite_traj,
            rubric=r,
            semantic_input={
                "p0_hard_constraints": "pass", "p0_reason": "AI误判通过",
                "query_relevance": 15, "demand_coverage": 10, "stop_timing": 5,
                "need_satisfaction": 20, "citation_support": 20, "actionability": 10,
                "clarity": 5, "timeliness": 5, "supported_citations": 0,
                "factual_without_citation": False, "needs_review": False, "rationale": "ok",
            },
        )
        self.assertEqual(res["p0_status"], "fail")
        self.assertEqual(res["verdict"], "fail")
        self.assertEqual(res["raw_score"], 95.0 if res["tool_eval"]["tool_total"] == 5 else 100.0)
        self.assertEqual(res["final_score"], 0.0)

    def test_p1_03_publish_blocks_when_dispute_missing_despite_60_random_reviews(self):
        cfg = load_eval_config()
        now = utc_now_iso()
        tasks = [TaskSpec(run_id="r", batch="ablation", task_id="P20", arm="A", sample_index=1, execution_order=1)]
        sc = ScoreRecord(
            run_id="r", batch="ablation", task_id="P20", arm="A", sample_index=1, attempt=1,
            rubric_version="rar-v2.0", judge_mode="mock", judge_model="deepseek-flash",
            status="ok", p0_status="pass", raw_score=90.0, final_score=90.0,
            original_verdict="pass", final_verdict="pass", recorded_at=now,
        )
        comp = check_run_completeness(
            tasks=tasks,
            scores={tasks[0].key_tuple(): sc},
            stability={"tier_counts": {"A": 1, "B": 0, "C": 0, "D": 0, "incomplete": 0}},
            review_audit={"random_spotcheck_reviewed": 60},
            review_status={
                "missing_dispute_ids": ["rev-deadbeef00000001"],
                "missing_random_ids": [],
                "valid_random_completed": 60,
                "unresolved_ids": [],
                "stale_or_invalid_receipts": {},
            },
            expected_ablation=1,
            expected_sampling=0,
            expected_questions=1,
            expected_random_spotcheck=60,
        )
        self.assertFalse(comp["publish_ready"])
        self.assertTrue(any("未核销的争议任务" in b for b in comp["blockers"]))

    async def test_p2_01_d_arm_single_query_prompt_and_plan_trace(self):
        cfg = load_eval_config()
        posts = {"p1": {"post_id": "p1", "vertical": "food", "title": "吐司配方", "published_at": "2026-08-01", "tags": [], "text": "250克高粉加15克黄油出厚膜后放。"}}
        tree = {"l1": {"food": {"name": "美食"}}, "l2": {"b": {"name": "烘焙", "parent": "food"}}, "l3": {"c": {"name": "面包", "parent": "b", "vertical": "food"}}}

        class MiniR:
            labels = {"p1": ["c"]}
            hybrid = None
            router = SimpleNamespace(
                tree=tree,
                prepare=lambda text, tags=(): RoutedQuery(text, np.zeros(4, np.float32), RouteResult(["food"], [1.0], ["c"], [1.0], 1.0, False, 1.0, ["b"]), None),
            )
            def search(self, tool, req, limit, rnd, cid, *, use_analysis_cache=True):
                return {"status": "ok", "fallback": False, "hits": [{"post_id": "p1", "title": "吐司配方", "published_at": "2026-08-01", "excerpt": posts["p1"]["text"], "tool": tool, "round": rnd, "call_id": cid, "rank": 1, "score": 0.9, "relevance": 0.9}]}

        corpus = SimpleNamespace(profile="v2", city="多垂类", verticals=["美食"], snapshot="2026-09-03", posts=posts, meta={"outputs_sha256": {}})
        q = QuestionRecord(task_id="F03", query="做450克吐司需要多少高筋粉，黄油何时放，揉面为什么要出厚膜？")
        r = RubricRecord(task_id="F03", vertical="food", scenario="multi_constraint", origin="post_reverse", expected_behavior="答出配方", reference_ids=["p1"], rubric="准确引用")
        recorded: list[dict] = []
        task_d = TaskSpec(run_id="r", batch="ablation", task_id="F03", arm="D", sample_index=1, execution_order=1)

        traj = await execute_single_trajectory(
            corpus=corpus, retriever=MiniR(), question=q, rubric=r, task=task_d, attempt=1, as_of="2026-12-27",
            config=cfg,
            client_factory=lambda t, temps: DeepSeek(
                key="k", model="deepseek-flash", transport=MockV2Transport(arm="D", recorded_requests=recorded),
                stage_temperatures=temps, network_retries=1,
            ),
        )
        self.assertEqual(traj.status, "ok")
        # System prompt for D-arm plan must be the dedicated single-query prompt!
        plan_req = next(req for req in recorded if req["stage"] == "plan")
        self.assertEqual(plan_req["user_data"]["max_queries_per_round"], 1)
        self.assertIn("query_plan_trace", traj.stage_timings)
        self.assertEqual(len(traj.stage_timings["query_plan_trace"][0]["executed_queries"]), 1)
        self.assertEqual(traj.stage_timings["query_plan_trace"][0]["dropped_queries"], [])

    def test_p2_02_t12_a_not_falsely_attributed_to_verify_false_drop(self):
        # T12/A counterexample: verify_v2 rejected a fact mentioning 元祖鲍鱼粥,
        # BUT the final answer ALREADY contains 元祖鲍鱼粥 -> MUST NOT attribute verify_false_drop!
        now = utc_now_iso()
        r = RubricRecord(
            task_id="T12", vertical="travel", scenario="follow_up", origin="post_reverse",
            expected_behavior="给出釜山Pass卡取卡、时间红线和美食",
            reference_ids=["p-busan"],
            evidence_spans=["金海机场过海关出站二号口取实体Pass卡"],
            required_facts=["Spaland营业至22:00但21:00后不让进", "元祖鲍鱼粥"],
            rubric="缺少Spaland时间红线扣分",
        )
        traj = TrajectoryRecord(
            run_id="r", batch="ablation", task_id="T12", arm="A", sample_index=1, attempt=1,
            status="ok", as_of="2026-12-27", snapshot="2026-09-03", arm_mode="community",
            allowed_tools=["community_search"],
            actual_evidence=[{"ref": 1, "post_id": "p-busan", "title": "釜山三天", "published_at": "2026-08-01", "excerpt": "金海机场过海关出站二号口取实体Pass卡，海云台推荐元祖鲍鱼粥。"}],
            answer="可以在海云台吃元祖鲍鱼粥。[1]", kind="answer", rounds=1, tool_calls=1,
            eval_diagnostics={
                "rejected_facts": [{"draft_id": 2, "ref": 1, "stage": "semantic", "text": "海云台美食推荐元祖鲍鱼粥", "reason": "verify_v2_rejected"}],
                "accepted_facts": [{"fact_id": 1, "ref": 1, "text": "海云台可以吃元祖鲍鱼粥"}],
            },
            recorded_at=now,
        )
        attr = infer_failure_attribution(
            trajectory=traj,
            rubric=r,
            tool_eval={"single_query_ok": True, "max_two_rounds": True},
            cite_stats={"no_fake_citation": True, "out_of_curated_refs": []},
            breakdown={"query_relevance": 15, "stop_timing": 5, "need_satisfaction": 10, "citation_support": 20},
            verdict="fail",
            rationale="缺少Spaland与乐天世界时间红线",
        )
        self.assertIsNotNone(attr)
        self.assertNotEqual(attr.primary_reason, "verify_false_drop")

    async def test_p2_03_per_request_budget_hook_blocks_long_prompt_and_retries(self):
        # Remaining budget 0.011 CNY: a single call + retry exceeding 0.011 MUST be blocked BEFORE dispatch!
        guard = BudgetGuard(budget_limit_cny=0.011, pricing={"cache_hit_per_1m": 0.2, "cache_miss_per_1m": 2.0, "output_per_1m": 3.0})
        hook = PerRequestBudgetHook(guard)
        dispatched_calls = 0

        class CountingTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                nonlocal dispatched_calls
                dispatched_calls += 1
                return httpx.Response(
                    200,
                    json={
                        "model": "deepseek-flash",
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": '{"ok": true}'}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 3000, "prompt_cache_hit_tokens": 0, "completion_tokens": 500, "total_tokens": 3500},
                    },
                    request=request,
                )

        # Long payload (est_prompt > 3000 + max_out 2000 -> worst-case > 0.012 > 0.011) MUST block before 1st send!
        client = DeepSeek(key="k", transport=CountingTransport(), request_budget_hook=hook, network_retries=1)
        try:
            with self.assertRaises(BudgetExceededError):
                await client.structured("judge_v2", {"blob": "很长的测试文本" * 800})
        finally:
            await client.close()
        self.assertEqual(dispatched_calls, 0)

        # Unknown usage (missing usage field) locks reservation and pauses next dispatch
        guard2 = BudgetGuard(budget_limit_cny=1.0, pricing={"cache_hit_per_1m": 0.2, "cache_miss_per_1m": 2.0, "output_per_1m": 3.0})
        hook2 = PerRequestBudgetHook(guard2)
        client2 = DeepSeek(
            key="k",
            transport=MockV2Transport(behavior_overrides={"missing_usage": True}),
            request_budget_hook=hook2,
            network_retries=1,
        )
        try:
            await client2.structured("judge_v2", {"query": "hi"})
            self.assertEqual(guard2.unknown_cost_calls, 1)
            self.assertGreater(guard2.unknown_reserved_cny, 0.0)
            with self.assertRaises(BudgetExceededError):
                await client2.structured("judge_v2", {"query": "second"})
        finally:
            await client2.close()

    def test_p2_04_resume_rejects_duplicate_or_missing_task_set_tampering(self):
        cfg = load_eval_config()
        with tempfile.TemporaryDirectory() as tmp:
            bench_dir = Path(tmp) / "syn4"
            bm, qs, _ = create_synthetic_benchmark(bench_dir, count=4)
            tasks = build_schedule("r-p204", [q.task_id for q in qs], batches=("ablation",))
            fp = compute_eval_fingerprints(
                corpus_meta={"outputs_sha256": {"community_pool.jsonl": "x"}},
                benchmark_manifest=bm,
                config=cfg,
            )
            manifest = RunManifest(
                run_id="r-p204", mode="offline", is_simulated=True, profile="v2",
                benchmark_version=bm.version, snapshot="2026-09-03", as_of="2026-12-27",
                answer_model="deepseek-flash", judge_model="deepseek-flash", rubric_version="rar-v2.0",
                batches=["ablation"], arms=cfg["arms"],
                temperatures={"ablation": cfg["batches"]["ablation"]["temperatures"]},
                retrieval_budget=cfg["retrieval_budget"], order_seed=20261226,
                fingerprints=fp, pricing=cfg["runtime"]["pricing_cny_per_1m"],
                budget_limit_cny=1.0, latency_flags=cfg["runtime"]["latency_flags"],
                created_at=utc_now_iso(),
            )
            j = RunJournal(Path(tmp) / "run_p204")
            j.initialize_new(manifest, tasks)

            # Tamper tasks.jsonl: replace last task with a duplicate of first task (same line count!)
            tampered = [tasks[0], *tasks[1:-1], tasks[0]]
            save(j.tasks_path, [t.model_dump() for t in tampered], lines=True)
            with self.assertRaises(ValueError):
                j.verify_for_resume(
                    expected_fingerprints=fp,
                    expected_mode="offline",
                    expected_task_ids=[q.task_id for q in qs],
                    config=cfg,
                    new_budget_limit_cny=5.0,
                )
            # Budget MUST NOT have been mutated when validation failed!
            self.assertEqual(j.load_manifest().budget_limit_cny, 1.0)

    def test_mcnemar_exact_p_and_ttft_metrics(self):
        # Verify exact match with Section 2.2 of v2-evaluation-revision-plan.md
        self.assertEqual(mcnemar_exact_p(8, 7), 1.0)
        self.assertEqual(mcnemar_exact_p(4, 0), 0.125)
        self.assertEqual(mcnemar_exact_p(5, 0), 0.0625)
        self.assertEqual(mcnemar_exact_p(7, 1), 0.0703)
        self.assertEqual(mcnemar_exact_p(3, 0), 0.25)

        now = utc_now_iso()
        tasks = [
            TaskSpec(run_id="r", batch="ablation", task_id=f"T{i}", arm="C", sample_index=1, execution_order=i)
            for i in (1, 2, 3)
        ]
        trajs = {
            t.key_tuple(): TrajectoryRecord(
                run_id="r", batch="ablation", task_id=t.task_id, arm="C", sample_index=1, attempt=1,
                status="ok", as_of="2026-12-27", snapshot="2026-09-03", arm_mode="dual",
                allowed_tools=["tag_search", "community_search"], answer="ok", kind="answer",
                rounds=1, tool_calls=2, first_delta_ms=100 * idx, user_wait_ms=200 * idx, recorded_at=now,
            )
            for idx, t in enumerate(tasks, 1)
        }
        scores = {
            t.key_tuple(): ScoreRecord(
                run_id="r", batch="ablation", task_id=t.task_id, arm="C", sample_index=1, attempt=1,
                rubric_version="rar-v2.0", judge_mode="mock", judge_model="deepseek-flash",
                status="ok", p0_status="pass", raw_score=90.0, final_score=90.0,
                original_verdict="pass", final_verdict="pass", recorded_at=now,
            )
            for t in tasks
        }
        m = summarize_arm_metrics(tasks=tasks, trajectories=trajs, scores=scores)
        self.assertEqual(m["avg_ttft_ms"], 200.0)
        self.assertEqual(m["p50_ttft_ms"], 200.0)
        self.assertEqual(m["avg_user_wait_ms"], 400.0)

    async def test_ai_blind_review_agreement_arbitration_and_unresolved(self):
        cfg = load_eval_config()
        now = utc_now_iso()
        with tempfile.TemporaryDirectory() as tmp:
            bench_dir = Path(tmp) / "syn2"
            bm, qs, rs_list = create_synthetic_benchmark(bench_dir, count=2)
            rubrics = {r.task_id: r for r in rs_list}
            q_by_id = {q.task_id: q for q in qs}
            tasks = build_schedule("r-rev", [q.task_id for q in qs], batches=("ablation",), ablation_arms=("C",))
            fp = compute_eval_fingerprints(corpus_meta={"outputs_sha256": {}}, benchmark_manifest=bm, config=cfg)
            manifest = RunManifest(
                run_id="r-rev", mode="offline", is_simulated=True, profile="v2",
                benchmark_version=bm.version, snapshot="2026-09-03", as_of="2026-12-27",
                answer_model="deepseek-flash", judge_model="deepseek-flash", rubric_version="rar-v2.0",
                batches=["ablation"], arms=cfg["arms"],
                temperatures={"ablation": cfg["batches"]["ablation"]["temperatures"]},
                retrieval_budget=cfg["retrieval_budget"], order_seed=20261226,
                fingerprints=fp, pricing=cfg["runtime"]["pricing_cny_per_1m"],
                latency_flags=cfg["runtime"]["latency_flags"], created_at=utc_now_iso(),
            )
            j = RunJournal(Path(tmp) / "run_rev")
            j.initialize_new(manifest, tasks)
            for idx, t in enumerate(tasks):
                traj = TrajectoryRecord(
                    run_id=t.run_id, batch=t.batch, task_id=t.task_id, arm=t.arm, sample_index=1, attempt=1,
                    status="ok", as_of="2026-12-27", snapshot="2026-09-03", arm_mode="dual",
                    allowed_tools=["tag_search", "community_search"],
                    actual_evidence=[{"ref": 1, "post_id": "p1", "title": "t", "published_at": "2026-08-01", "excerpt": "文本"}],
                    answer="回答 [1]", kind="answer", rounds=1, tool_calls=1, first_delta_ms=80, user_wait_ms=100, recorded_at=now,
                )
                j.append_trajectory(traj)
                sc = ScoreRecord(
                    run_id=t.run_id, batch=t.batch, task_id=t.task_id, arm=t.arm, sample_index=1, attempt=1,
                    rubric_version="rar-v2.0", judge_mode="mock", judge_model="deepseek-flash",
                    status="ok", p0_status=("needs_review" if idx == 0 else "pass"),
                    breakdown={"p1_tool_total": 10.0, "p1_search_total": 30.0, "p2_answer_total": 50.0},
                    raw_score=90.0, final_score=90.0,
                    original_verdict=("needs_review" if idx == 0 else "pass"),
                    final_verdict=("needs_review" if idx == 0 else "pass"),
                    recorded_at=now,
                )
                j.append_score(sc)

            # Task 0 is needs_review -> triggers blind review + arbitration -> resolved to pass!
            # Task 1 is pass -> blind review agrees -> ai_agreement without arbitration!
            res = await run_ai_review(
                journal=j, questions=q_by_id, rubrics=rubrics, config=cfg, mode="offline", seed=20261226
            )
            self.assertEqual(res["blind_executed"], 2)
            self.assertEqual(res["arbitrations_executed"], 1)
            self.assertEqual(res["agreements"], 1)
            self.assertTrue(res["review_status"]["all_disputes_closed"])

            # Re-running is idempotent: 0 new calls!
            res2 = await run_ai_review(
                journal=j, questions=q_by_id, rubrics=rubrics, config=cfg, mode="offline", seed=20261226
            )
            self.assertEqual(res2["blind_executed"], 0)
            self.assertEqual(res2["skipped_existing"], 2)


if __name__ == "__main__":
    unittest.main()
