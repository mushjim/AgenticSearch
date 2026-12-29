"""Offline tests for Stage 3, Stage 4 & Stage 7: RaR scoring, pass@k, stability tiers, review, and full 1,200-slot report."""
from __future__ import annotations

import asyncio
import csv
import io
import json
from pathlib import Path
import tempfile
import unittest

from backend.app.evaluation_v2.__main__ import main as eval_v2_main
from backend.app.evaluation_v2.benchmark import create_synthetic_benchmark
from backend.app.evaluation_v2.contracts import (
    AdjudicationRecord,
    FailureAttribution,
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
from backend.app.evaluation_v2.journal import RunJournal
from backend.app.evaluation_v2.metrics import (
    classify_stability_tier,
    compute_paired_comparisons,
    mcnemar_exact_p,
    pass_at_k,
    summarize_ablation,
    summarize_sampling_stability,
)
from backend.app.evaluation_v2.report import generate_evaluation_report
from backend.app.evaluation_v2.review import apply_adjudications, export_review_csv, plan_ai_review, run_ai_review
from backend.app.evaluation_v2.schedule import build_schedule
from backend.app.evaluation_v2.scoring import (
    analyze_citations_v2,
    assert_judge_payload_blinded,
    build_blinded_judge_payload_v2,
    decide_verdict_v2,
    detect_batch_inconsistency_disputes,
    infer_failure_attribution,
)


class EvaluationV2ScoringAndMetricsTests(unittest.TestCase):
    def test_rar_verdict_boundaries_and_p0_zeroing(self):
        # Pure 79 / 80 threshold
        self.assertEqual(
            decide_verdict_v2(
                run_status="ok", judge_status="ok", no_fake_citation=True, max_two_rounds=True,
                curated_only_ok=True, p0_hard_constraints="pass", judge_needs_review=False, raw_score=79.0
            ),
            ("pass", "fail", 79.0),
        )
        self.assertEqual(
            decide_verdict_v2(
                run_status="ok", judge_status="ok", no_fake_citation=True, max_two_rounds=True,
                curated_only_ok=True, p0_hard_constraints="pass", judge_needs_review=False, raw_score=80.0
            ),
            ("pass", "pass", 80.0),
        )
        # Discrete 77.5 vs 80.0
        self.assertEqual(
            decide_verdict_v2(
                run_status="ok", judge_status="ok", no_fake_citation=True, max_two_rounds=True,
                curated_only_ok=True, p0_hard_constraints="pass", judge_needs_review=False, raw_score=77.5
            ),
            ("pass", "fail", 77.5),
        )
        # 95 raw score with P0 failure -> final_score zeroed to 0.0, verdict=fail
        self.assertEqual(
            decide_verdict_v2(
                run_status="ok", judge_status="ok", no_fake_citation=True, max_two_rounds=True,
                curated_only_ok=True, p0_hard_constraints="fail", judge_needs_review=False, raw_score=95.0
            ),
            ("fail", "fail", 0.0),
        )
        # Fake citation triggers P0 fail even when judge passed
        self.assertEqual(
            decide_verdict_v2(
                run_status="ok", judge_status="ok", no_fake_citation=False, max_two_rounds=True,
                curated_only_ok=True, p0_hard_constraints="pass", judge_needs_review=False, raw_score=95.0
            ),
            ("fail", "fail", 0.0),
        )
        # needs_review stays needs_review (not fail)
        self.assertEqual(
            decide_verdict_v2(
                run_status="ok", judge_status="ok", no_fake_citation=True, max_two_rounds=True,
                curated_only_ok=True, p0_hard_constraints="needs_review", judge_needs_review=False, raw_score=85.0
            ),
            ("needs_review", "needs_review", 85.0),
        )
        # Error stays error
        self.assertEqual(
            decide_verdict_v2(
                run_status="infra_error", judge_status="ok", no_fake_citation=True, max_two_rounds=True,
                curated_only_ok=True, p0_hard_constraints="pass", judge_needs_review=False, raw_score=None
            ),
            ("error", "error", None),
        )

    def test_pass_at_k_and_stability_tier_boundaries(self):
        # 0/8
        self.assertEqual([pass_at_k(8, 0, k) for k in (1, 2, 4, 8)], [0.0, 0.0, 0.0, 0.0])
        # 1/8
        self.assertEqual([round(pass_at_k(8, 1, k), 4) for k in (1, 2, 4, 8)], [0.125, 0.25, 0.5, 1.0])
        # 7/8
        self.assertEqual([round(pass_at_k(8, 7, k), 4) for k in (1, 2, 4, 8)], [0.875, 1.0, 1.0, 1.0])
        # 8/8
        self.assertEqual([pass_at_k(8, 8, k) for k in (1, 2, 4, 8)], [1.0, 1.0, 1.0, 1.0])

        # Stability tier boundaries
        self.assertEqual(classify_stability_tier(0, 8), "D")
        self.assertEqual(classify_stability_tier(1, 8), "C")
        self.assertEqual(classify_stability_tier(3, 8), "C")
        self.assertEqual(classify_stability_tier(4, 8), "B")
        self.assertEqual(classify_stability_tier(6, 8), "B")
        self.assertEqual(classify_stability_tier(7, 8), "A")
        self.assertEqual(classify_stability_tier(8, 8), "A")
        # Incomplete (< 8 valid samples) NEVER pretends 7 is 8
        self.assertEqual(classify_stability_tier(7, 7), "incomplete")
        self.assertEqual(classify_stability_tier(0, 7), "incomplete")

    def test_blind_judge_payload_and_failure_attribution_verify_drop(self):
        q = QuestionRecord(task_id="T1", query="芋泥巴斯克价格是多少？")
        r = RubricRecord(
            task_id="T1", vertical="food", scenario="multi_constraint", origin="post_reverse",
            expected_behavior="说明售价38元", reference_ids=["p1"], rubric="写出38元并引用",
        )
        traj = TrajectoryRecord(
            run_id="run1", batch="sampling", task_id="T1", arm="C", sample_index=1, attempt=1,
            status="ok", as_of="2026-12-26", snapshot="2026-09-03", arm_mode="dual",
            allowed_tools=["tag_search", "community_search"],
            events=[{"event": "tool_start", "round": 1, "call_id": "r1-1", "tool": "tag_search", "query": "芋泥巴斯克 价格", "tag_ids": []}],
            actual_evidence=[{"ref": 1, "post_id": "p1", "title": "甜品测评", "published_at": "2026-08-01", "excerpt": "芋泥巴斯克38元一个"}],
            answer="未能确认价格。", kind="answer", rounds=1, tool_calls=1,
            pre_merge_candidates=1, deduped_evidence_count=1,
            eval_diagnostics={
                "rejected_facts": [{"draft_id": 1, "ref": 1, "stage": "semantic", "text": "芋泥巴斯克售价38元", "reason": "verify_v2_rejected"}],
                "accepted_facts": [],
            },
            recorded_at=utc_now_iso(),
        )
        cite = analyze_citations_v2(traj.answer, traj.actual_evidence)
        payload = build_blinded_judge_payload_v2(
            question=q,
            rubric=r,
            trajectory=traj,
            cite_stats=cite,
            corpus_posts={"p1": {"title": "甜品测评", "published_at": "2026-08-01", "text": "芋泥巴斯克38元一个"}},
        )
        assert_judge_payload_blinded(payload)
        self.assertNotIn("arm", payload)
        self.assertNotIn("sample_index", payload)
        self.assertEqual(len(payload["reference_evidence"]), 1)
        self.assertNotIn("ref", payload["reference_evidence"][0])

        # Verify false drop attribution
        attr = infer_failure_attribution(
            trajectory=traj,
            rubric=r,
            tool_eval={"single_query_ok": True, "max_two_rounds": True},
            cite_stats=cite,
            breakdown={"query_relevance": 15, "stop_timing": 5, "need_satisfaction": 0, "citation_support": 0},
            verdict="fail",
        )
        self.assertIsNotNone(attr)
        self.assertEqual(attr.primary_reason, "verify_false_drop")

    def test_full_1200_slot_synthetic_report_adjudication_and_zero_citation_na(self):
        cfg = load_eval_config()
        with tempfile.TemporaryDirectory() as tmp:
            bench_dir = Path(tmp) / "syn100"
            bm, questions, rubrics_list = create_synthetic_benchmark(bench_dir, count=100)
            rubrics = {r.task_id: r for r in rubrics_list}
            tasks = build_schedule("sim-1200", [q.task_id for q in questions], batches=("ablation", "sampling"))
            self.assertEqual(len(tasks), 1200)

            fp = compute_eval_fingerprints(
                corpus_meta={"outputs_sha256": {"community_pool.jsonl": "syn-sha"}},
                benchmark_manifest=bm,
                config=cfg,
            )
            manifest = RunManifest(
                run_id="sim-1200",
                mode="offline",
                is_simulated=True,
                profile="v2",
                benchmark_version=bm.version,
                snapshot=bm.snapshot,
                as_of="2026-12-26",
                answer_model="deepseek-flash",
                judge_model="deepseek-flash",
                rubric_version="rar-v2.0",
                batches=["ablation", "sampling"],
                arms=cfg["arms"],
                temperatures={
                    "ablation": cfg["batches"]["ablation"]["temperatures"],
                    "sampling": cfg["batches"]["sampling"]["temperatures"],
                },
                retrieval_budget=cfg["retrieval_budget"],
                order_seed=20261226,
                fingerprints=fp,
                pricing=cfg["runtime"]["pricing_cny_per_1m"],
                latency_flags=cfg["runtime"]["latency_flags"],
                created_at=utc_now_iso(),
            )
            run_dir = Path(tmp) / "run_sim_1200"
            journal = RunJournal(run_dir)
            journal.initialize_new(manifest, tasks)

            # Populate all 1,200 slots deterministically with:
            # - Arm A: zero citations on all records (tests "不适用" denominator handling)
            # - One needs_review dispute on first sampling question (sample 8)
            # - Controlled pass counts on sampling questions to hit A, B, C, D tiers
            now = utc_now_iso()
            q_index = {q.task_id: idx for idx, q in enumerate(questions)}

            for t in tasks:
                qi = q_index[t.task_id]
                if t.batch == "ablation":
                    if t.arm == "A":
                        verdict = "pass" if qi % 2 == 0 else "fail"
                        cites = {"total_occurrences": 0, "valid_occurrences": 0, "supported_occurrences": 0, "invalid_occurrences": 0, "factual_without_citation": False}
                    elif t.arm == "B":
                        verdict = "pass" if qi % 3 != 0 else "fail"
                        cites = {"total_occurrences": 1, "valid_occurrences": 1, "supported_occurrences": 1, "invalid_occurrences": 0, "factual_without_citation": False}
                    elif t.arm == "C":
                        verdict = "pass" if qi < 80 else "fail"
                        cites = {"total_occurrences": 2, "valid_occurrences": 2, "supported_occurrences": 2, "invalid_occurrences": 0, "factual_without_citation": False}
                    else:
                        verdict = "pass" if qi < 65 else "fail"
                        cites = {"total_occurrences": 1, "valid_occurrences": 1, "supported_occurrences": 1, "invalid_occurrences": 0, "factual_without_citation": False}
                else:
                    # Sampling batch: qi 0..39 -> 8/8 (A), 40..69 -> 5/8 (B), 70..89 -> 2/8 (C), 90..99 -> 0/8 (D)
                    # Put a needs_review on qi=0 sample 8 to test incomplete -> adjudication -> complete transition!
                    if qi == 0 and t.sample_index == 8:
                        verdict = "needs_review"
                    elif qi < 40:
                        verdict = "pass"
                    elif qi < 70:
                        verdict = "pass" if t.sample_index <= 5 else "fail"
                    elif qi < 90:
                        verdict = "pass" if t.sample_index <= 2 else "fail"
                    else:
                        verdict = "fail"
                    cites = {"total_occurrences": 1, "valid_occurrences": 1, "supported_occurrences": 1 if verdict == "pass" else 0, "invalid_occurrences": 0, "factual_without_citation": False}

                traj = TrajectoryRecord(
                    run_id=t.run_id, batch=t.batch, task_id=t.task_id, arm=t.arm, sample_index=t.sample_index,
                    attempt=1, status="ok", as_of="2026-12-26", snapshot=bm.snapshot,
                    arm_mode=cfg["arms"][t.arm]["mode"], allowed_tools=cfg["arms"][t.arm]["allowed_tools"],
                    actual_evidence=[], answer=f"模拟回答-{t.batch}-{t.arm}-s{t.sample_index}-{verdict}",
                    kind="answer", rounds=1, tool_calls=1,
                    pre_merge_candidates=2, deduped_evidence_count=1, user_wait_ms=100, first_delta_ms=42, recorded_at=now,
                )
                journal.append_trajectory(traj)
                raw_score = 90.0 if verdict == "pass" else (85.0 if verdict == "needs_review" else 65.0)
                score = ScoreRecord(
                    run_id=t.run_id, batch=t.batch, task_id=t.task_id, arm=t.arm, sample_index=t.sample_index,
                    attempt=1, rubric_version="rar-v2.0", judge_mode="mock", judge_model="deepseek-flash",
                    status="ok", p0_status="needs_review" if verdict == "needs_review" else "pass",
                    breakdown={"p1_tool_total": 10.0, "p1_search_total": 30.0, "p2_answer_total": raw_score - 40.0},
                    raw_score=raw_score, final_score=raw_score,
                    original_verdict=verdict, final_verdict=verdict,  # type: ignore[arg-type]
                    dispute_reasons=["裁判无法确定裁决(needs_review)"] if verdict == "needs_review" else [],
                    citations=cites, rationale="模拟评分", judge_elapsed_ms=20, user_wait_ms=100,
                    total_elapsed_ms=120,
                    failure_attribution=(FailureAttribution(primary_reason="unattributed", evidence="模拟失败") if verdict == "fail" else None),
                    recorded_at=now,
                )
                journal.append_score(score)

            # Before adjudication: qi=0 has 7/8 valid + 1 needs_review -> incomplete!
            rep_before = generate_evaluation_report(journal=journal, questions=questions, rubrics=rubrics, config=cfg)
            self.assertFalse(rep_before["publish_ready"])
            self.assertEqual(rep_before["stability"]["tier_counts"]["incomplete"], 1)
            self.assertEqual(rep_before["stability"]["complete_questions"], 99)
            # Arm A zero-citation rate must be None ("不适用" in summary.csv & report.md), and TTFT populated
            self.assertIsNone(rep_before["ablation"]["A"]["overall"]["citations"]["valid_rate"])
            self.assertEqual(rep_before["ablation"]["A"]["overall"]["avg_ttft_ms"], 42.0)
            report_text = Path(rep_before["report_md"]).read_text(encoding="utf-8")
            self.assertIn("离线模拟数据报告", report_text)
            self.assertIn("不适用", report_text)
            self.assertIn("平均 TTFT(ms)", report_text)

            # Plan AI review -> 1 dispute + 60 random (5x4 ablation + 10x4 sampling) = 61 items with stable IDs
            plan_res = plan_ai_review(journal=journal, rubrics=rubrics, seed=20261226, config=cfg, write_plan=True)
            self.assertEqual(plan_res["dispute_count"], 1)
            self.assertEqual(plan_res["random_spotcheck_count"], 60)
            self.assertEqual(plan_res["total_planned"], 61)

            # Export read-only CSV view with stable review_id
            exp = export_review_csv(
                journal=journal,
                questions={q.task_id: q for q in questions},
                rubrics=rubrics,
                seed=20261226,
                config=cfg,
            )
            self.assertTrue(exp["read_only"])
            self.assertEqual(exp["exported_rows"], 61)

            # Write version-valid AI adjudications matching all 61 planned items
            trajs = journal.latest_trajectories()
            scores_map = journal.latest_scores()
            for item in plan_res["items"]:
                key = item.task_key_tuple()
                sc = scores_map[key]
                traj = trajs[key]
                if item.source == "dispute":
                    adj_v = "pass"
                    adj_score = 90.0
                    bd = {"p1_tool_total": 10.0, "p1_search_total": 30.0, "p2_answer_total": 50.0}
                    dec_src = "ai_arbitration"
                else:
                    adj_v = sc.original_verdict
                    adj_score = sc.final_score
                    bd = sc.breakdown
                    dec_src = "ai_agreement"
                journal.append_adjudication(
                    AdjudicationRecord(
                        record_id=item.review_id,
                        review_id=item.review_id,
                        run_id=item.run_id,
                        batch=item.batch,
                        task_id=item.task_id,
                        arm=item.arm,
                        sample_index=item.sample_index,
                        reviewer="ai:deepseek-flash",
                        original_verdict=sc.original_verdict,
                        original_final_score=sc.final_score,
                        original_breakdown=sc.breakdown,
                        adjudicated_verdict=adj_v,  # type: ignore[arg-type]
                        adjudicated_final_score=adj_score,
                        adjudicated_raw_score=adj_score,
                        adjudicated_p0_status="pass",
                        adjudicated_breakdown=bd,
                        reason="AI 盲审与仲裁校验通过",
                        source=item.source,
                        decision_source=dec_src,  # type: ignore[arg-type]
                        content_fingerprint=trajectory_content_fingerprint(traj),
                        initial_score_fingerprint=initial_score_fingerprint(sc),
                        benchmark_version=bm.version,
                        rubric_version=sc.rubric_version,
                        review_prompt_version=item.review_prompt_version,
                        referenced_review_ids=["revreq-sim"],
                        reviewed_at=utc_now_iso(),
                    )
                )

            # Recompute report from raw scores + version-valid AI adjudications -> 100/100 complete & publish_ready!
            rep_after = generate_evaluation_report(journal=journal, questions=questions, rubrics=rubrics, config=cfg)
            self.assertTrue(rep_after["publish_ready"], rep_after["completeness"])
            self.assertEqual(rep_after["stability"]["complete_questions"], 100)
            self.assertEqual(rep_after["stability"]["tier_counts"], {"A": 40, "B": 30, "C": 20, "D": 10, "incomplete": 0})
            self.assertEqual(rep_after["review_audit"]["random_spotcheck_agreement_rate"], 1.0)
            self.assertEqual(rep_after["review_audit"]["dispute_override_rate"], 1.0)

            # Original scores.jsonl remains untouched (non-destructive)
            raw_q0_s8 = journal.latest_scores("sampling")[("sim-1200", "sampling", questions[0].task_id, "C", 8)]
            self.assertEqual(raw_q0_s8.original_verdict, "needs_review")

            # CLI validate, review status & report commands run read-only with zero network calls
            rc_val = eval_v2_main(["validate", "--run-dir", str(run_dir), "--estimate-cost"])
            self.assertEqual(rc_val, 0)
            rc_st = eval_v2_main(["review", "status", "--run-dir", str(run_dir), "--benchmark-dir", str(bench_dir)])
            self.assertEqual(rc_st, 0)
            rc_rep = eval_v2_main(["report", "--run-dir", str(run_dir), "--benchmark-dir", str(bench_dir)])
            self.assertEqual(rc_rep, 0)

    def test_batch_inconsistency_dispute_detection(self):
        now = utc_now_iso()
        ev = [{"ref": 1, "post_id": "p1", "title": "标题", "published_at": "2026-08-01", "excerpt": "内容"}]
        t1 = TrajectoryRecord(
            run_id="r", batch="sampling", task_id="T1", arm="C", sample_index=1, attempt=1,
            status="ok", as_of="2026-12-26", snapshot="2026-09-03", arm_mode="dual",
            allowed_tools=["tag_search", "community_search"], actual_evidence=ev, answer="完全一致的回答。[1]",
            kind="answer", rounds=1, tool_calls=1, recorded_at=now,
        )
        t2 = t1.model_copy(update={"sample_index": 2})
        s1 = ScoreRecord(
            run_id="r", batch="sampling", task_id="T1", arm="C", sample_index=1, attempt=1,
            rubric_version="rar-v2.0", judge_mode="mock", judge_model="deepseek-flash",
            status="ok", p0_status="pass", raw_score=90.0, final_score=90.0,
            original_verdict="pass", final_verdict="pass", recorded_at=now,
        )
        s2 = s1.model_copy(update={"sample_index": 2, "raw_score": 70.0, "final_score": 70.0, "original_verdict": "fail", "final_verdict": "fail"})
        extra = detect_batch_inconsistency_disputes(
            {t1.task_key().key_tuple(): t1, t2.task_key().key_tuple(): t2},
            {s1.task_key().key_tuple(): s1, s2.task_key().key_tuple(): s2},
        )
        self.assertEqual(len(extra), 2)


if __name__ == "__main__":
    unittest.main()
