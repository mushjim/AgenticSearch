"""Offline tests for Stage 1 & Stage 5: contracts, 1,200-slot schedule, isolation, and benchmark audit/freeze."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import unittest

from backend.app.evaluation_v2.benchmark import (
    audit_benchmark_dir,
    create_synthetic_benchmark,
    find_near_duplicate,
    freeze_benchmark_dir,
    load_historical_exclusions,
    run_benchmark_ai_audit,
    select_benchmark_human_spotcheck,
)
from backend.app.evaluation_v2.contracts import (
    QuestionRecord,
    RubricRecord,
    RunManifest,
    assert_answer_payload_isolated,
    compute_eval_fingerprints,
    load_benchmark_dataset,
    load_eval_config,
    utc_now_iso,
    validate_question_rubric_alignment,
)
from backend.app.evaluation_v2.journal import RunJournal
from backend.app.evaluation_v2.schedule import build_schedule, validate_schedule
from backend.app.store import Corpus, digest, save


class EvaluationV2ContractsAndScheduleTests(unittest.TestCase):
    def test_synthetic_100_quotas_and_1200_unique_schedule(self):
        cfg = load_eval_config()
        with tempfile.TemporaryDirectory() as tmp:
            bench_dir = Path(tmp) / "syn100"
            manifest, questions, rubrics = create_synthetic_benchmark(bench_dir, count=100)
            self.assertEqual(manifest.total_questions, 100)
            self.assertTrue(manifest.is_synthetic)
            self.assertFalse(manifest.frozen)
            self.assertEqual(manifest.vertical_counts, {"food": 25, "travel": 25, "beauty": 25, "parenting": 25})
            self.assertEqual(
                manifest.scenario_counts,
                {"multi_constraint": 32, "follow_up": 28, "conflict": 16, "insufficient": 12, "clarify": 12},
            )
            self.assertEqual(
                manifest.origin_counts,
                {"post_reverse": 48, "user_need": 28, "insufficient": 12, "clarify": 12},
            )

            # Synthetic dataset must be rejected when require_frozen=True
            with self.assertRaises(ValueError):
                load_benchmark_dataset(bench_dir, require_full_100=True, require_frozen=True)

            tasks = build_schedule(
                "run-test",
                [q.task_id for q in questions],
                batches=("ablation", "sampling"),
                order_seed=20261226,
            )
            stats = validate_schedule(tasks, expected_ablation=400, expected_sampling=800)
            self.assertEqual(stats["total"], 1200)

            # Verify ablation C sample 1 and sampling C sample 1 are distinct keys
            first_tid = questions[0].task_id
            ab_c1 = [t for t in tasks if t.batch == "ablation" and t.task_id == first_tid and t.arm == "C" and t.sample_index == 1]
            sa_c1 = [t for t in tasks if t.batch == "sampling" and t.task_id == first_tid and t.arm == "C" and t.sample_index == 1]
            self.assertEqual(len(ab_c1), 1)
            self.assertEqual(len(sa_c1), 1)
            self.assertNotEqual(ab_c1[0].key_tuple(), sa_c1[0].key_tuple())

            # Verify ablation arm order rotates across consecutive questions
            q0_arms = [t.arm for t in tasks if t.batch == "ablation" and t.task_id == questions[0].task_id]
            q1_arms = [t.arm for t in tasks if t.batch == "ablation" and t.task_id == questions[1].task_id]
            self.assertNotEqual(q0_arms, q1_arms)
            self.assertEqual(set(q0_arms), {"A", "B", "C", "D"})

            # Spotcheck selects 1 per (vertical, scenario) = 20 questions
            spot = select_benchmark_human_spotcheck(rubrics)
            self.assertEqual(len(spot), 20)
            self.assertEqual(len(set(spot)), 20)

    def test_rejects_duplicate_ids_mismatch_wrong_profile_dir_conflict_and_fingerprint_drift(self):
        q1 = QuestionRecord(task_id="Q1", query="请问怎么选美食？")
        q1_dup = QuestionRecord(task_id="Q1", query="请问怎么选旅游？")
        r1 = RubricRecord(
            task_id="Q1",
            vertical="food",
            scenario="clarify",
            origin="clarify",
            expected_behavior="反问澄清",
            rubric="0轮澄清",
            allow_no_search=True,
            allow_no_citation=True,
        )
        r2 = RubricRecord(
            task_id="Q2",
            vertical="food",
            scenario="clarify",
            origin="clarify",
            expected_behavior="反问澄清",
            rubric="0轮澄清",
            allow_no_search=True,
            allow_no_citation=True,
        )
        with self.assertRaises(ValueError):
            validate_question_rubric_alignment([q1, q1_dup], [r1])
        with self.assertRaises(ValueError):
            validate_question_rubric_alignment([q1], [r1, r2])

        # Answer isolation guard rejects private fields and reference IDs
        with self.assertRaises(ValueError):
            assert_answer_payload_isolated({"query": "你好", "rubric": "私有规则"}, r1)
        r_with_ref = r1.model_copy(
            update={"scenario": "multi_constraint", "origin": "post_reverse", "reference_ids": ["post-999"]}
        )
        with self.assertRaises(ValueError):
            assert_answer_payload_isolated({"query": "请查 post-999"}, r_with_ref)

        # Wrong profile config rejected
        with tempfile.TemporaryDirectory() as tmp:
            bad_cfg = Path(tmp) / "bad_cfg.json"
            bad_cfg.write_text(json.dumps({"profile": "v1"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_eval_config(bad_cfg)

            # Directory conflict and fingerprint drift rejected on RunJournal
            cfg = load_eval_config()
            bench_dir = Path(tmp) / "syn4"
            bm, qs, _ = create_synthetic_benchmark(bench_dir, count=4)
            tasks = build_schedule("r1", [q.task_id for q in qs], batches=("ablation",))
            fp = compute_eval_fingerprints(
                corpus_meta={"outputs_sha256": {"community_pool.jsonl": "abc"}},
                benchmark_manifest=bm,
                config=cfg,
            )
            manifest = RunManifest(
                run_id="r1",
                mode="offline",
                is_simulated=True,
                profile="v2",
                benchmark_version=bm.version,
                snapshot="2026-09-03",
                as_of="2026-12-26",
                answer_model="deepseek-flash",
                judge_model="deepseek-flash",
                rubric_version="rar-v2.0",
                batches=["ablation"],
                arms=cfg["arms"],
                temperatures={"ablation": cfg["batches"]["ablation"]["temperatures"]},
                retrieval_budget=cfg["retrieval_budget"],
                order_seed=20261226,
                fingerprints=fp,
                pricing=cfg["runtime"]["pricing_cny_per_1m"],
                latency_flags=cfg["runtime"]["latency_flags"],
                created_at=utc_now_iso(),
            )
            run_dir = Path(tmp) / "run_r1"
            journal = RunJournal(run_dir)
            journal.initialize_new(manifest, tasks)

            # Re-initializing into existing run dir must fail
            with self.assertRaises(FileExistsError):
                journal.initialize_new(manifest, tasks)

            # Resuming with altered fingerprint must fail
            altered_fp = {**fp, "config_sha256": "deadbeef"}
            with self.assertRaises(ValueError):
                journal.verify_for_resume(expected_fingerprints=altered_fp, expected_mode="offline")

            # Resuming with wrong profile must fail
            with self.assertRaises(ValueError):
                journal.verify_for_resume(expected_fingerprints=fp, expected_mode="offline", expected_profile="v1")

    def test_historical_overlap_audit_and_freeze_gates(self):
        hist = load_historical_exclusions()
        self.assertGreater(len(hist), 50)
        # Exact match against a known V2 36-case query
        hit = find_near_duplicate("三个纸杯量的芋泥巴斯克，空气炸锅要几度几分钟，做完冷藏多久？", hist)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["match_type"], "exact")

        corpus = Corpus(profile="v2")
        with tempfile.TemporaryDirectory() as tmp:
            bench_dir = Path(tmp) / "formal100"
            _, questions, rubrics = create_synthetic_benchmark(bench_dir, corpus=corpus, count=100)
            audit = audit_benchmark_dir(bench_dir, corpus, require_full_100=True, write_outputs=True)
            self.assertTrue(audit["audit_passed"], audit)
            self.assertEqual(len(audit["spotcheck_ids"]), 20)
            self.assertTrue((bench_dir / "audit.csv").exists())
            self.assertTrue((bench_dir / "exclusions.jsonl").exists())

            # Freeze fails before append-only AI initial audit + 20-item AI spotcheck exist (P2-05)
            with self.assertRaises(ValueError):
                freeze_benchmark_dir(bench_dir, corpus, version="v2-test-freeze")

            # Run offline AI initial audit (100) + stratified 20-item AI blind spotcheck
            ai_res = asyncio.run(run_benchmark_ai_audit(benchmark_dir=bench_dir, corpus=corpus, mode="offline"))
            self.assertEqual(ai_res["executed_initial"], 100)
            self.assertEqual(ai_res["executed_spotcheck"], 20)
            self.assertTrue(ai_res["ai_audit_summary"]["ai_audit_ready_for_freeze"])

            # Re-running programmatic audit must NOT erase ai_audit.jsonl evidence
            audit_again = audit_benchmark_dir(bench_dir, corpus, require_full_100=True, write_outputs=True)
            self.assertTrue(audit_again["ai_audit_summary"]["ai_audit_ready_for_freeze"])

            # Freeze succeeds strictly from verified AI audit log
            frozen_manifest = freeze_benchmark_dir(bench_dir, corpus, version="v2-test-freeze")
            self.assertTrue(frozen_manifest.frozen)
            self.assertFalse(frozen_manifest.is_synthetic)
            self.assertEqual(frozen_manifest.audit_schema_version, "ai-audit-v2")
            self.assertEqual(frozen_manifest.ai_initial_audit_count, 100)
            self.assertEqual(frozen_manifest.ai_spotcheck_count, 20)
            loaded_m, loaded_q, _ = load_benchmark_dataset(
                bench_dir, require_full_100=True, require_frozen=True, corpus_posts=corpus.posts
            )
            self.assertEqual(loaded_m.version, "v2-test-freeze")
            self.assertEqual(len(loaded_q), 100)


if __name__ == "__main__":
    unittest.main()
