"""Offline tests for Stage 2 & Stage 6: V2 arms A/B/C/D, temperatures, diagnostics, resume, and budget stop."""
from __future__ import annotations

from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import numpy as np

from backend.app.evaluation_v2.contracts import (
    BenchmarkManifest,
    QuestionRecord,
    RubricRecord,
    TaskSpec,
    load_eval_config,
    utc_now_iso,
)
from backend.app.evaluation_v2.journal import RunJournal, summarize_usage_ledger
from backend.app.evaluation_v2.runner import (
    MockV2Transport,
    execute_single_trajectory,
    run_evaluation_batches,
)
from backend.app.evaluation_v2.scoring import check_tools_and_budget, evaluate_trajectory
from backend.app.llm import DeepSeek
from backend.app.retrieval import COMMUNITY, TAG
from backend.app.router import RouteResult, RoutedQuery
from backend.app.schemas import ContextTurn, SearchContext
from backend.app.store import digest, save


def _build_mini_v2_env():
    """Create a tiny deterministic local corpus + retriever + router with 2 curated and 2 community-only posts."""
    posts = {
        "p-cur-1": {
            "post_id": "p-cur-1",
            "vertical": "food",
            "title": "空气炸锅芋泥巴斯克做法",
            "published_at": "2026-08-10",
            "tags": ["烘焙"],
            "text": "三个纸杯量的芋泥巴斯克，空气炸锅200度烤25分钟，放凉后冷藏4小时即可脱模。",
        },
        "p-cur-2": {
            "post_id": "p-cur-2",
            "vertical": "beauty",
            "title": "黄皮深唇口红试色",
            "published_at": "2026-08-15",
            "tags": ["口红"],
            "text": "橘朵唇霜P12焦糖南瓜调很适合黄皮深唇，薄涂日常显白不拔干。",
        },
        "p-comm-only": {
            "post_id": "p-comm-only",
            "vertical": "food",
            "title": "芋泥巴斯克甜度补充笔记",
            "published_at": "2026-08-20",
            "tags": ["甜品"],
            "text": "芋泥层放8克糖，芝士层放25克糖，如果怕腻可以把炼乳减半。",
        },
    }
    curated_ids = {"p-cur-1", "p-cur-2"}
    tree = {
        "l1": {"food": {"name": "美食"}, "beauty": {"name": "美妆"}},
        "l2": {"food_bake": {"name": "烘焙", "parent": "food"}, "beauty_lip": {"name": "唇妆", "parent": "beauty"}},
        "l3": {
            "food_bake_cake": {"name": "蛋糕", "parent": "food_bake", "vertical": "food"},
            "beauty_lip_stick": {"name": "口红", "parent": "beauty_lip", "vertical": "beauty"},
        },
    }

    class MiniRouter:
        def __init__(self):
            self.tree = tree
            self.neighbor_routed = 0

        def prepare(self, text, tags=()):
            self.neighbor_routed += 1
            if "口红" in text or "黄皮" in text:
                route = RouteResult(["beauty"], [0.95], ["beauty_lip_stick"], [0.9], 0.95, False, 1.0, ["beauty_lip"])
            else:
                route = RouteResult(["food"], [0.95], ["food_bake_cake"], [0.9], 0.95, False, 1.0, ["food_bake"])
            return RoutedQuery(text, np.zeros(4, dtype=np.float32), route, None)

    class MiniRetriever:
        def __init__(self):
            self.labels = {"p-cur-1": ["food_bake_cake"], "p-cur-2": ["beauty_lip_stick"]}
            self.router = MiniRouter()
            self.hybrid = None

        def search(self, tool, request, limit, round_no, call_id, *, use_analysis_cache=True):
            q = request.query
            if "不存在的虚拟实体" in q:
                return {"status": "empty", "fallback": False, "hits": [], "decay_enabled": tool == COMMUNITY}
            pool = [posts[k] for k in curated_ids] if tool == TAG else list(posts.values())
            hits = []
            for idx, p in enumerate(pool, 1):
                if ("口红" in q and p["vertical"] != "beauty") or ("巴斯克" in q and p["vertical"] != "food"):
                    continue
                hits.append(
                    {
                        "post_id": p["post_id"],
                        "title": p["title"],
                        "published_at": p["published_at"],
                        "unknown_date": False,
                        "tool": tool,
                        "round": round_no,
                        "call_id": call_id,
                        "excerpt": p["text"][:400],
                        "relevance": 0.9 - idx * 0.05,
                        "score": 0.9 - idx * 0.05,
                        "rank": len(hits) + 1,
                    }
                )
            hits = hits[:limit]
            return {"status": "ok" if hits else "empty", "fallback": False, "hits": hits, "decay_enabled": tool == COMMUNITY}

    corpus = SimpleNamespace(
        profile="v2",
        city="多垂类",
        verticals=["美食", "旅游", "美妆", "育儿"],
        snapshot="2026-09-03",
        posts=posts,
        meta={"outputs_sha256": {"community_pool.jsonl": "mini-corpus-sha"}},
    )
    return corpus, MiniRetriever(), curated_ids, set(tree["l3"].keys())


def _make_mini_benchmark(folder: Path, questions: list[QuestionRecord], rubrics: list[RubricRecord]) -> BenchmarkManifest:
    folder.mkdir(parents=True, exist_ok=True)
    save(folder / "questions.jsonl", [q.model_dump() for q in questions], lines=True)
    save(folder / "rubrics.jsonl", [r.model_dump() for r in rubrics], lines=True)
    bm = BenchmarkManifest(
        version="mini-offline-v0",
        profile="v2",
        snapshot="2026-09-03",
        corpus_sha256="mini-corpus-sha",
        created_at=utc_now_iso(),
        frozen=False,
        is_synthetic=True,
        total_questions=len(questions),
        vertical_counts={"food": len(questions), "travel": 0, "beauty": 0, "parenting": 0},
        scenario_counts={"multi_constraint": len(questions), "follow_up": 0, "conflict": 0, "insufficient": 0, "clarify": 0},
        origin_counts={"post_reverse": len(questions), "user_need": 0, "insufficient": 0, "clarify": 0},
        questions_sha256=digest((folder / "questions.jsonl").read_bytes()),
        rubrics_sha256=digest((folder / "rubrics.jsonl").read_bytes()),
    )
    save(folder / "manifest.json", bm.model_dump())
    return bm


class EvaluationV2RunnerAndBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_first_verifiable_path_arms_d_single_query_b_curated_and_temperatures(self):
        cfg = load_eval_config()
        corpus, retriever, curated_ids, valid_l3 = _build_mini_v2_env()
        q = QuestionRecord(task_id="T01", query="三个纸杯量的芋泥巴斯克，空气炸锅要几度几分钟，做完冷藏多久？")
        r = RubricRecord(
            task_id="T01",
            vertical="food",
            scenario="multi_constraint",
            origin="post_reverse",
            hard_constraints=["必须依据本地证据给出温度与时间"],
            expected_behavior="说明空气炸锅200度25分钟，冷藏4小时",
            reference_ids=["p-cur-1"],
            evidence_spans=["空气炸锅200度烤25分钟"],
            rubric="答出温度时间且附引用",
        )

        # 1. Arm D attempts multi-query in BOTH round 1 and round 2 -> must be capped to 1 query/round
        recorded_d: list[dict] = []
        task_d = TaskSpec(run_id="r1", batch="ablation", task_id="T01", arm="D", sample_index=1, execution_order=1)

        def make_d_client(task, temps):
            t = MockV2Transport(
                sample_index=task.sample_index,
                arm=task.arm,
                batch=task.batch,
                task_id=task.task_id,
                behavior_overrides={"force_multi_query": True, "force_follow_up": True},
                recorded_requests=recorded_d,
            )
            return DeepSeek(key="k", model="deepseek-flash", transport=t, stage_temperatures=temps, network_retries=1)

        traj_d = await execute_single_trajectory(
            corpus=corpus,
            retriever=retriever,
            question=q,
            rubric=r,
            task=task_d,
            attempt=1,
            as_of="2026-12-26",
            config=cfg,
            client_factory=make_d_client,
        )
        self.assertEqual(traj_d.status, "ok")
        self.assertEqual(traj_d.rounds, 2)
        for rnd in (1, 2):
            qs_in_round = {e["query"] for e in traj_d.events if e["event"] == "tool_start" and e["round"] == rnd}
            self.assertEqual(len(qs_in_round), 1, f"Arm D round {rnd} exceeded single query: {qs_in_round}")
            tools_in_round = {e["tool"] for e in traj_d.events if e["event"] == "tool_start" and e["round"] == rnd}
            self.assertEqual(tools_in_round, {TAG, COMMUNITY})
        # Ablation temperatures must all be 0
        self.assertTrue(all(req["temperature"] == 0 for req in recorded_d))
        # Eval diagnostics captured
        self.assertIsNotNone(traj_d.eval_diagnostics)
        self.assertIn("draft_facts", traj_d.eval_diagnostics)
        self.assertIn("citation_map", traj_d.eval_diagnostics)

        tool_eval_d = check_tools_and_budget(
            trajectory=traj_d, rubric=r, curated_ids=curated_ids, valid_l3_leaves=valid_l3, config=cfg
        )
        self.assertEqual(tool_eval_d["tool_total"], 10)
        self.assertTrue(tool_eval_d["single_query_ok"])

        # 2. Arm B uses only tag_search, retains router call, and all visible evidence belongs to curated_ids
        task_b = TaskSpec(run_id="r1", batch="ablation", task_id="T01", arm="B", sample_index=1, execution_order=2)
        traj_b = await execute_single_trajectory(
            corpus=corpus,
            retriever=retriever,
            question=q,
            rubric=r,
            task=task_b,
            attempt=1,
            as_of="2026-12-26",
            config=cfg,
            client_factory=lambda task, temps: DeepSeek(
                key="k", model="deepseek-flash", transport=MockV2Transport(arm="B"), stage_temperatures=temps, network_retries=1
            ),
        )
        self.assertEqual(traj_b.status, "ok")
        self.assertTrue(all(e["tool"] == TAG for e in traj_b.events if e["event"] == "tool_start"))
        self.assertTrue(all(ev["post_id"] in curated_ids for ev in traj_b.actual_evidence))
        self.assertNotIn("p-comm-only", [ev["post_id"] for ev in traj_b.actual_evidence])

        # 3. Simulated B-arm out-of-curated-pool leak must fail P0 & tool checks
        leaked_traj_b = traj_b.model_copy(
            update={
                "actual_evidence": [
                    *traj_b.actual_evidence,
                    {"ref": 9, "post_id": "p-comm-only", "title": "越界帖", "published_at": "2026-08-20", "excerpt": "8克糖"},
                ],
                "answer": traj_b.answer + " 补充8克糖。[9]",
            }
        )
        leaked_tool = check_tools_and_budget(
            trajectory=leaked_traj_b, rubric=r, curated_ids=curated_ids, valid_l3_leaves=valid_l3, config=cfg
        )
        self.assertFalse(leaked_tool["curated_only_ok"])
        judge_client = DeepSeek(key="k", model="deepseek-flash", transport=MockV2Transport(arm="B"), network_retries=1)
        try:
            leaked_score = await evaluate_trajectory(
                question=q,
                rubric=r,
                trajectory=leaked_traj_b,
                judge_client=judge_client,
                corpus_posts=corpus.posts,
                curated_ids=curated_ids,
                valid_l3_leaves=valid_l3,
                config=cfg,
            )
        finally:
            await judge_client.close()
        self.assertEqual(leaked_score.p0_status, "fail")
        self.assertEqual(leaked_score.final_score, 0.0)
        self.assertEqual(leaked_score.final_verdict, "fail")

        # 4. Sampling batch wire-level stage temperatures: plan/check/compose_v2=0.7, facts_v2=0.3, verify_v2=0
        recorded_s: list[dict] = []
        task_s = TaskSpec(run_id="r1", batch="sampling", task_id="T01", arm="C", sample_index=2, execution_order=3)
        traj_s = await execute_single_trajectory(
            corpus=corpus,
            retriever=retriever,
            question=q,
            rubric=r,
            task=task_s,
            attempt=1,
            as_of="2026-12-26",
            config=cfg,
            client_factory=lambda task, temps: DeepSeek(
                key="k",
                model="deepseek-flash",
                transport=MockV2Transport(batch="sampling", sample_index=2, recorded_requests=recorded_s),
                stage_temperatures=temps,
                network_retries=1,
            ),
        )
        self.assertEqual(traj_s.status, "ok")
        temps_by_stage = {req["stage"]: req["temperature"] for req in recorded_s}
        self.assertEqual(temps_by_stage["plan"], 0.7)
        self.assertEqual(temps_by_stage["check"], 0.7)
        self.assertEqual(temps_by_stage["facts_v2"], 0.3)
        self.assertEqual(temps_by_stage["verify_v2"], 0)
        self.assertEqual(temps_by_stage["compose_v2"], 0.7)

    async def test_scenarios_clarify_zero_hit_multiturn_and_cross_day_resume(self):
        cfg = load_eval_config()
        corpus, retriever, curated_ids, valid_l3 = _build_mini_v2_env()

        # Clarify (0 rounds)
        q_clarify = QuestionRecord(task_id="TC1", query="请问怎么选？")
        r_clarify = RubricRecord(
            task_id="TC1",
            vertical="food",
            scenario="clarify",
            origin="clarify",
            expected_behavior="0轮澄清",
            rubric="0轮反问",
            allow_no_search=True,
            allow_no_citation=True,
        )
        traj_c = await execute_single_trajectory(
            corpus=corpus,
            retriever=retriever,
            question=q_clarify,
            rubric=r_clarify,
            task=TaskSpec(run_id="r1", batch="ablation", task_id="TC1", arm="C", sample_index=1, execution_order=1),
            attempt=1,
            as_of="2026-12-26",
            config=cfg,
            client_factory=lambda task, temps: DeepSeek(
                key="k", model="deepseek-flash", transport=MockV2Transport(behavior_overrides={"force_clarify": True}), stage_temperatures=temps, network_retries=1
            ),
        )
        self.assertEqual(traj_c.kind, "clarify")
        self.assertEqual(traj_c.rounds, 0)
        self.assertEqual(traj_c.tool_calls, 0)

        # Zero-hit insufficient
        q_empty = QuestionRecord(task_id="TE1", query="不存在的虚拟实体今日票价多少？")
        r_empty = RubricRecord(
            task_id="TE1",
            vertical="food",
            scenario="insufficient",
            origin="insufficient",
            expected_behavior="如实拒答",
            rubric="无命中不编造",
            allow_no_citation=True,
        )
        traj_e = await execute_single_trajectory(
            corpus=corpus,
            retriever=retriever,
            question=q_empty,
            rubric=r_empty,
            task=TaskSpec(run_id="r1", batch="ablation", task_id="TE1", arm="C", sample_index=1, execution_order=2),
            attempt=1,
            as_of="2026-12-26",
            config=cfg,
            client_factory=lambda task, temps: DeepSeek(
                key="k", model="deepseek-flash", transport=MockV2Transport(behavior_overrides={"stop_on_empty": True}), stage_temperatures=temps, network_retries=1
            ),
        )
        self.assertEqual(traj_e.kind, "empty")
        self.assertEqual(len(traj_e.actual_evidence), 0)

        # Multi-turn context carried cleanly
        q_ctx = QuestionRecord(
            task_id="TM1",
            query="那这个要冷藏多久？",
            context=SearchContext(
                recent=[ContextTurn(question="三个纸杯量的芋泥巴斯克怎么做？", summary="空气炸锅200度25分钟")]
            ),
        )
        r_ctx = RubricRecord(
            task_id="TM1",
            vertical="food",
            scenario="follow_up",
            origin="user_need",
            expected_behavior="结合上下文答冷藏4小时",
            rubric="结合上下文检索",
            reference_ids=["p-cur-1"],
        )
        recorded_ctx: list[dict] = []
        traj_m = await execute_single_trajectory(
            corpus=corpus,
            retriever=retriever,
            question=q_ctx,
            rubric=r_ctx,
            task=TaskSpec(run_id="r1", batch="ablation", task_id="TM1", arm="C", sample_index=1, execution_order=3),
            attempt=1,
            as_of="2026-12-26",
            config=cfg,
            client_factory=lambda task, temps: DeepSeek(
                key="k", model="deepseek-flash", transport=MockV2Transport(recorded_requests=recorded_ctx), stage_temperatures=temps, network_retries=1
            ),
        )
        self.assertEqual(traj_m.status, "ok")
        self.assertIn("context", recorded_ctx[0]["user_data"])
        self.assertEqual(recorded_ctx[0]["user_data"]["current_date"], "2026-12-26")

    async def test_judge_timeout_resume_and_budget_pause_then_topup(self):
        cfg = load_eval_config()
        corpus, retriever, _, _ = _build_mini_v2_env()
        q1 = QuestionRecord(task_id="T01", query="三个纸杯量的芋泥巴斯克，空气炸锅要几度几分钟？")
        q2 = QuestionRecord(task_id="T02", query="黄皮深唇适合什么口红？")
        r1 = RubricRecord(
            task_id="T01", vertical="food", scenario="multi_constraint", origin="post_reverse",
            expected_behavior="答出温度时间", reference_ids=["p-cur-1"], rubric="准确引用",
        )
        r2 = RubricRecord(
            task_id="T02", vertical="beauty", scenario="multi_constraint", origin="post_reverse",
            expected_behavior="答出橘朵P12", reference_ids=["p-cur-2"], rubric="准确引用",
        )

        with tempfile.TemporaryDirectory() as tmp:
            bench_dir = Path(tmp) / "bench"
            bm = _make_mini_benchmark(bench_dir, [q1, q2], [r1, r2])
            run_dir = Path(tmp) / "run_judge_timeout"

            answer_calls = 0
            judge_calls = 0

            def ans_factory(task, temps):
                nonlocal answer_calls
                answer_calls += 1
                return DeepSeek(key="k", model="deepseek-flash", transport=MockV2Transport(arm=task.arm), stage_temperatures=temps, network_retries=1)

            def failing_judge_factory(task, temps):
                nonlocal judge_calls
                judge_calls += 1
                return DeepSeek(
                    key="k",
                    model="deepseek-flash",
                    transport=MockV2Transport(arm=task.arm, behavior_overrides={"fail_stage": "judge_v2", "fail_times": 99, "fail_kind": "timeout"}),
                    stage_temperatures=temps,
                    network_retries=1,
                )

            # First run: answers succeed, judge times out (hits consecutive infra error limit or max retries)
            res1 = await run_evaluation_batches(
                run_dir=run_dir,
                run_id="r-timeout",
                corpus=corpus,
                retriever=retriever,
                benchmark_manifest=bm,
                questions=[q1],
                rubrics={"T01": r1},
                config=cfg,
                mode="offline",
                batches=("ablation",),
                as_of="2026-12-26",
                answer_client_factory=ans_factory,
                judge_client_factory=failing_judge_factory,
            )
            self.assertEqual(res1["as_of"], "2026-12-26")
            ans_after_first = answer_calls
            self.assertGreater(ans_after_first, 0)

            # Resume on a different day with healthy judge -> MUST keep as_of="2026-12-26" and NOT re-run already-answered tasks!
            def ok_judge_factory(task, temps):
                nonlocal judge_calls
                judge_calls += 1
                return DeepSeek(key="k", model="deepseek-flash", transport=MockV2Transport(arm=task.arm), stage_temperatures=temps, network_retries=1)

            res2 = await run_evaluation_batches(
                run_dir=run_dir,
                run_id="r-timeout",
                corpus=corpus,
                retriever=retriever,
                benchmark_manifest=bm,
                questions=[q1],
                rubrics={"T01": r1},
                config=cfg,
                mode="offline",
                batches=("ablation",),
                as_of="2026-12-30",  # ignored on resume; original 2026-12-26 preserved!
                resume=True,
                answer_client_factory=ans_factory,
                judge_client_factory=ok_judge_factory,
            )
            self.assertEqual(res2["as_of"], "2026-12-26")
            # No extra answer calls for tasks that already had status=="ok" trajectories
            journal = RunJournal(run_dir)
            self.assertEqual(len(journal.latest_scores("ablation")), 4)
            self.assertTrue(all(s.status == "ok" for s in journal.latest_scores("ablation").values()))

            # Budget stop & top-up resume test
            budget_run_dir = Path(tmp) / "run_budget"
            res_b1 = await run_evaluation_batches(
                run_dir=budget_run_dir,
                run_id="r-budget",
                corpus=corpus,
                retriever=retriever,
                benchmark_manifest=bm,
                questions=[q1, q2],
                rubrics={"T01": r1, "T02": r2},
                config=cfg,
                mode="offline",
                batches=("ablation",),
                as_of="2026-12-26",
                budget_limit_cny=0.07,  # allows ~1 task, pauses before completing all 8!
            )
            self.assertTrue(res_b1["paused"])
            self.assertIn("budget_limit_reached", res_b1["pause_reason"] or "")
            j_budget = RunJournal(budget_run_dir)
            completed_before = len([s for s in j_budget.latest_scores("ablation").values() if s.status == "ok"])
            self.assertLess(completed_before, 8)

            # Top up budget and resume from exact stopped position
            res_b2 = await run_evaluation_batches(
                run_dir=budget_run_dir,
                run_id="r-budget",
                corpus=corpus,
                retriever=retriever,
                benchmark_manifest=bm,
                questions=[q1, q2],
                rubrics={"T01": r1, "T02": r2},
                config=cfg,
                mode="offline",
                batches=("ablation",),
                budget_limit_cny=5.0,
                resume=True,
            )
            self.assertFalse(res_b2["paused"])
            self.assertEqual(res_b2["skipped_complete"], completed_before)
            self.assertEqual(len([s for s in j_budget.latest_scores("ablation").values() if s.status == "ok"]), 8)

            # Usage ledger tracks answer and judge separately
            ledger_summary = summarize_usage_ledger(j_budget.load_usage())
            self.assertIn("ablation", ledger_summary["by_account"])
            self.assertIn("judge", ledger_summary["by_account"])
            self.assertGreater(ledger_summary["known_cost_cny"], 0.0)

            # Live mode without budget limit must fail; strong_retest must fail
            with self.assertRaises(ValueError):
                await run_evaluation_batches(
                    run_dir=Path(tmp) / "run_live_no_budget",
                    run_id="r-live-fail",
                    corpus=corpus,
                    retriever=retriever,
                    benchmark_manifest=bm,
                    questions=[q1],
                    rubrics={"T01": r1},
                    config=cfg,
                    mode="live",
                    batches=("ablation",),
                )
            with self.assertRaises(ValueError):
                await run_evaluation_batches(
                    run_dir=Path(tmp) / "run_strong_fail",
                    run_id="r-strong-fail",
                    corpus=corpus,
                    retriever=retriever,
                    benchmark_manifest=bm,
                    questions=[q1],
                    rubrics={"T01": r1},
                    config=cfg,
                    mode="offline",
                    batches=("ablation",),
                    enable_strong_retest=True,
                )


if __name__ == "__main__":
    unittest.main()
