"""Statistical aggregation: ablation summary, paired bootstrap, pass@k, 4-tier stability, citations, failures."""
from __future__ import annotations

import math
import random
from typing import Any, Mapping, Sequence

from .contracts import (
    ARM_ORDER,
    FAILURE_REASON_ORDER,
    SCENARIO_ORDER,
    VERTICAL_ORDER,
    QuestionRecord,
    RubricRecord,
    ScoreRecord,
    TaskSpec,
    TrajectoryRecord,
    load_eval_config,
)


def pass_at_k(n: int, c: int, k: int) -> float:
    """Unbiased pass@k estimator: 1 - C(n - c, k) / C(n, k)."""
    if n < 1 or k < 1 or k > n:
        raise ValueError(f"pass@k 参数非法：n={n}, c={c}, k={k}")
    if c < 0 or c > n:
        raise ValueError(f"通过次数 c 超出范围：n={n}, c={c}")
    if c == 0:
        return 0.0
    if n - c < k:
        return 1.0
    return 1.0 - (math.comb(n - c, k) / math.comb(n, k))


def classify_stability_tier(passes: int, valid_samples: int, expected_samples: int = 8) -> str:
    """Classify 8-sample stability into A (7-8), B (4-6), C (1-3), D (0), or incomplete."""
    if valid_samples < expected_samples:
        return "incomplete"
    if passes >= 7:
        return "A"
    if passes >= 4:
        return "B"
    if passes >= 1:
        return "C"
    return "D"


def mcnemar_exact_p(wins: int, losses: int) -> float:
    """Exact two-sided binomial McNemar p-value on discordant pairs (wins vs losses)."""
    n_disc = int(wins) + int(losses)
    if n_disc <= 0:
        return 1.0
    m = min(int(wins), int(losses))
    tail = sum(math.comb(n_disc, i) for i in range(0, m + 1))
    return round(min(1.0, (2.0 * tail) / (2**n_disc)), 4)


def _mean_or_none(values: Sequence[float | int]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 4)


def _percentile_or_none(values: Sequence[float | int], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    idx = (len(ordered) - 1) * q
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return round(ordered[lo], 2)
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo), 2)


def _summarize_citation_bucket(scores: Sequence[ScoreRecord]) -> dict[str, Any]:
    total_occ = 0
    valid_occ = 0
    supported_occ = 0
    invalid_occ = 0
    factual_no_cite = 0
    for sc in scores:
        if sc.status != "ok" or not sc.citations:
            continue
        c = sc.citations
        total_occ += int(c.get("total_occurrences") or 0)
        valid_occ += int(c.get("valid_occurrences") or 0)
        supported_occ += int(c.get("supported_occurrences") or 0)
        invalid_occ += int(c.get("invalid_occurrences") or 0)
        if c.get("factual_without_citation"):
            factual_no_cite += 1
    return {
        "total_occurrences": total_occ,
        "valid_occurrences": valid_occ,
        "supported_occurrences": supported_occ,
        "invalid_occurrences": invalid_occ,
        "valid_rate": round(valid_occ / total_occ, 4) if total_occ > 0 else None,
        "supported_rate": round(supported_occ / total_occ, 4) if total_occ > 0 else None,
        "supported_among_valid_rate": round(supported_occ / valid_occ, 4) if valid_occ > 0 else None,
        "factual_without_citation_answers": factual_no_cite,
    }


def summarize_arm_metrics(
    *,
    tasks: Sequence[TaskSpec],
    trajectories: Mapping[tuple[str, str, str, str, int], TrajectoryRecord],
    scores: Mapping[tuple[str, str, str, str, int], ScoreRecord],
) -> dict[str, Any]:
    """Compute metrics for a slice of scheduled tasks."""
    scheduled = len(tasks)
    missing = 0
    pass_cnt = 0
    fail_cnt = 0
    needs_review_cnt = 0
    unresolved_cnt = 0
    error_cnt = 0
    p0_fail_cnt = 0

    raw_scores: list[float] = []
    final_scores: list[float] = []
    p1_tools: list[float] = []
    p1_searches: list[float] = []
    p2_answers: list[float] = []
    rounds_list: list[int] = []
    tool_calls_list: list[int] = []
    pre_merge_list: list[int] = []
    deduped_list: list[int] = []
    ttft_list: list[int] = []
    user_wait_list: list[int] = []
    judge_ms_list: list[int] = []
    total_ms_list: list[int] = []
    scored_objs: list[ScoreRecord] = []

    for task in tasks:
        key = task.key_tuple()
        sc = scores.get(key)
        traj = trajectories.get(key)
        if sc is None:
            missing += 1
            continue
        scored_objs.append(sc)
        if sc.final_verdict == "pass":
            pass_cnt += 1
        elif sc.final_verdict == "fail":
            fail_cnt += 1
        elif sc.final_verdict == "needs_review":
            needs_review_cnt += 1
        elif sc.final_verdict == "unresolved":
            unresolved_cnt += 1
        else:
            error_cnt += 1

        if sc.p0_status == "fail":
            p0_fail_cnt += 1

        if sc.status == "ok":
            if sc.raw_score is not None:
                raw_scores.append(float(sc.raw_score))
            if sc.final_score is not None:
                final_scores.append(float(sc.final_score))
            if sc.breakdown:
                p1_tools.append(float(sc.breakdown.get("p1_tool_total", 0.0)))
                p1_searches.append(float(sc.breakdown.get("p1_search_total", 0.0)))
                p2_answers.append(float(sc.breakdown.get("p2_answer_total", 0.0)))
            judge_ms_list.append(int(sc.judge_elapsed_ms))
            total_ms_list.append(int(sc.total_elapsed_ms))

        if traj is not None and traj.status == "ok":
            rounds_list.append(int(traj.rounds))
            tool_calls_list.append(int(traj.tool_calls))
            pre_merge_list.append(int(traj.pre_merge_candidates))
            deduped_list.append(int(traj.deduped_evidence_count))
            user_wait_list.append(int(traj.user_wait_ms))
            ttft_val = traj.first_delta_ms
            if ttft_val is None and isinstance(traj.stage_timings, dict):
                ttft_val = traj.stage_timings.get("first_answer_ms")
            if isinstance(ttft_val, (int, float)):
                ttft_list.append(int(ttft_val))

    decided = pass_cnt + fail_cnt
    evaluated_ok = decided + needs_review_cnt + unresolved_cnt
    return {
        "scheduled": scheduled,
        "missing": missing,
        "decided": decided,
        "pass_count": pass_cnt,
        "fail_count": fail_cnt,
        "needs_review_count": needs_review_cnt,
        "unresolved_count": unresolved_cnt,
        "error_count": error_cnt,
        "pass_rate": round(pass_cnt / decided, 4) if decided > 0 else None,
        "p0_fail_count": p0_fail_cnt,
        "p0_violation_rate": round(p0_fail_cnt / evaluated_ok, 4) if evaluated_ok > 0 else None,
        "avg_raw_score": _mean_or_none(raw_scores),
        "avg_final_score": _mean_or_none(final_scores),
        "avg_p1_tool": _mean_or_none(p1_tools),
        "avg_p1_search": _mean_or_none(p1_searches),
        "avg_p2_answer": _mean_or_none(p2_answers),
        "avg_rounds": _mean_or_none(rounds_list),
        "avg_tool_calls": _mean_or_none(tool_calls_list),
        "avg_pre_merge_candidates": _mean_or_none(pre_merge_list),
        "avg_deduped_evidence": _mean_or_none(deduped_list),
        "ttft_count": len(ttft_list),
        "avg_ttft_ms": _mean_or_none(ttft_list),
        "p50_ttft_ms": _percentile_or_none(ttft_list, 0.50),
        "p95_ttft_ms": _percentile_or_none(ttft_list, 0.95),
        "avg_user_wait_ms": _mean_or_none(user_wait_list),
        "avg_judge_elapsed_ms": _mean_or_none(judge_ms_list),
        "avg_total_elapsed_ms": _mean_or_none(total_ms_list),
        "citations": _summarize_citation_bucket(scored_objs),
    }


def summarize_ablation(
    *,
    tasks: Sequence[TaskSpec],
    trajectories: Mapping[tuple[str, str, str, str, int], TrajectoryRecord],
    scores: Mapping[tuple[str, str, str, str, int], ScoreRecord],
    rubrics: Mapping[str, RubricRecord],
) -> dict[str, Any]:
    ablation_tasks = [t for t in tasks if t.batch == "ablation"]
    by_arm: dict[str, Any] = {}
    for arm in ARM_ORDER:
        arm_tasks = [t for t in ablation_tasks if t.arm == arm]
        by_vertical = {
            v: summarize_arm_metrics(
                tasks=[t for t in arm_tasks if rubrics[t.task_id].vertical == v],
                trajectories=trajectories,
                scores=scores,
            )
            for v in VERTICAL_ORDER
        }
        by_scenario = {
            s: summarize_arm_metrics(
                tasks=[t for t in arm_tasks if rubrics[t.task_id].scenario == s],
                trajectories=trajectories,
                scores=scores,
            )
            for s in SCENARIO_ORDER
        }
        by_arm[arm] = {
            "overall": summarize_arm_metrics(tasks=arm_tasks, trajectories=trajectories, scores=scores),
            "by_vertical": by_vertical,
            "by_scenario": by_scenario,
        }
    return by_arm


def _paired_slice(
    *,
    task_ids: Sequence[str],
    ablation_scores_by_task_arm: Mapping[tuple[str, str], ScoreRecord],
    target_arm: str,
    control_arm: str,
    bootstrap_iterations: int,
    bootstrap_seed: int,
) -> dict[str, Any]:
    pairs: list[tuple[ScoreRecord, ScoreRecord]] = []
    unpaired = 0
    for tid in task_ids:
        sc_t = ablation_scores_by_task_arm.get((tid, target_arm))
        sc_c = ablation_scores_by_task_arm.get((tid, control_arm))
        if (
            sc_t is not None
            and sc_c is not None
            and sc_t.final_verdict in ("pass", "fail")
            and sc_c.final_verdict in ("pass", "fail")
        ):
            pairs.append((sc_t, sc_c))
        else:
            unpaired += 1

    n = len(pairs)
    if n == 0:
        return {
            "comparison": f"{target_arm}-{control_arm}",
            "paired_n": 0,
            "unpaired_n": unpaired,
            "target_pass_rate": None,
            "control_pass_rate": None,
            "diff_pp": None,
            "ci95_low_pp": None,
            "ci95_high_pp": None,
            "mcnemar_p_two_sided": None,
            "wins": 0,
            "ties": 0,
            "losses": 0,
            "tie_both_pass": 0,
            "tie_both_fail": 0,
            "tie_score_diff_mean": None,
        }

    wins = ties = losses = tie_both_pass = tie_both_fail = 0
    diffs_binary: list[int] = []
    tie_score_diffs: list[float] = []
    t_passes = 0
    c_passes = 0

    for sc_t, sc_c in pairs:
        tp = 1 if sc_t.final_verdict == "pass" else 0
        cp = 1 if sc_c.final_verdict == "pass" else 0
        t_passes += tp
        c_passes += cp
        diffs_binary.append(tp - cp)
        if tp == 1 and cp == 0:
            wins += 1
        elif tp == 0 and cp == 1:
            losses += 1
        else:
            ties += 1
            if tp == 1:
                tie_both_pass += 1
            else:
                tie_both_fail += 1
            if sc_t.final_score is not None and sc_c.final_score is not None:
                tie_score_diffs.append(float(sc_t.final_score) - float(sc_c.final_score))

    diff_pp = round((t_passes / n - c_passes / n) * 100.0, 2)

    rng = random.Random(bootstrap_seed)
    boot_diffs: list[float] = []
    if bootstrap_iterations > 0:
        for _ in range(bootstrap_iterations):
            sample_sum = sum(diffs_binary[rng.randrange(n)] for _ in range(n))
            boot_diffs.append((sample_sum / n) * 100.0)
        boot_diffs.sort()
        lo_idx = max(0, int(0.025 * len(boot_diffs)))
        hi_idx = min(len(boot_diffs) - 1, int(0.975 * len(boot_diffs)))
        ci_low = round(boot_diffs[lo_idx], 2)
        ci_high = round(boot_diffs[hi_idx], 2)
    else:
        ci_low = ci_high = diff_pp

    return {
        "comparison": f"{target_arm}-{control_arm}",
        "paired_n": n,
        "unpaired_n": unpaired,
        "target_pass_rate": round(t_passes / n, 4),
        "control_pass_rate": round(c_passes / n, 4),
        "diff_pp": diff_pp,
        "ci95_low_pp": ci_low,
        "ci95_high_pp": ci_high,
        "mcnemar_p_two_sided": mcnemar_exact_p(wins, losses),
        "wins": wins,
        "ties": ties,
        "losses": losses,
        "tie_both_pass": tie_both_pass,
        "tie_both_fail": tie_both_fail,
        "tie_score_diff_mean": _mean_or_none(tie_score_diffs),
    }


def compute_paired_comparisons(
    *,
    question_ids: Sequence[str],
    scores: Mapping[tuple[str, str, str, str, int], ScoreRecord],
    rubrics: Mapping[str, RubricRecord],
    bootstrap_iterations: int = 2000,
    bootstrap_seed: int = 20261226,
) -> list[dict[str, Any]]:
    """Compute paired C-A, C-B, C-D comparisons overall, by vertical, and by scenario."""
    by_task_arm: dict[tuple[str, str], ScoreRecord] = {}
    for sc in scores.values():
        if sc.batch == "ablation":
            by_task_arm[(sc.task_id, sc.arm)] = sc

    rows: list[dict[str, Any]] = []
    for control in ("A", "B", "D"):
        overall = _paired_slice(
            task_ids=question_ids,
            ablation_scores_by_task_arm=by_task_arm,
            target_arm="C",
            control_arm=control,
            bootstrap_iterations=bootstrap_iterations,
            bootstrap_seed=bootstrap_seed + ord(control),
        )
        rows.append({"scope": "overall", "group": "all", **overall})

        for v in VERTICAL_ORDER:
            v_ids = [tid for tid in question_ids if rubrics[tid].vertical == v]
            res = _paired_slice(
                task_ids=v_ids,
                ablation_scores_by_task_arm=by_task_arm,
                target_arm="C",
                control_arm=control,
                bootstrap_iterations=bootstrap_iterations,
                bootstrap_seed=bootstrap_seed + ord(control) + hash(v) % 997,
            )
            rows.append({"scope": "vertical", "group": v, **res})

        for s in SCENARIO_ORDER:
            s_ids = [tid for tid in question_ids if rubrics[tid].scenario == s]
            res = _paired_slice(
                task_ids=s_ids,
                ablation_scores_by_task_arm=by_task_arm,
                target_arm="C",
                control_arm=control,
                bootstrap_iterations=bootstrap_iterations,
                bootstrap_seed=bootstrap_seed + ord(control) + hash(s) % 997,
            )
            rows.append({"scope": "scenario", "group": s, **res})

    return rows


def summarize_sampling_stability(
    *,
    question_ids: Sequence[str],
    tasks: Sequence[TaskSpec],
    trajectories: Mapping[tuple[str, str, str, str, int], TrajectoryRecord],
    scores: Mapping[tuple[str, str, str, str, int], ScoreRecord],
    rubrics: Mapping[str, RubricRecord],
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute per-question 8-sample pass@1/2/4/8, 4-tier stability, and macro averages."""
    cfg = config or load_eval_config()
    expected_k_values = list(cfg["scoring"].get("pass_k_values", [1, 2, 4, 8]))
    expected_samples = int(cfg["batches"]["sampling"].get("samples_per_task", 8))

    sampling_tasks_by_q: dict[str, list[TaskSpec]] = {tid: [] for tid in question_ids}
    for t in tasks:
        if t.batch == "sampling" and t.task_id in sampling_tasks_by_q:
            sampling_tasks_by_q[t.task_id].append(t)

    per_question: list[dict[str, Any]] = []
    tier_counts = {"A": 0, "B": 0, "C": 0, "D": 0, "incomplete": 0}
    pass_k_buckets: dict[int, list[float]] = {k: [] for k in expected_k_values}
    sampling_scores_all: list[ScoreRecord] = []
    strong_retest_queue: list[dict[str, Any]] = []

    for tid in question_ids:
        q_tasks = sorted(sampling_tasks_by_q.get(tid, []), key=lambda x: x.sample_index)
        verdicts: list[str] = []
        traj_indices: list[str] = []
        fail_reasons: list[str] = []
        pass_cnt = fail_cnt = needs_review_cnt = error_cnt = missing_cnt = 0
        has_unattributed = False

        for s_idx in range(1, expected_samples + 1):
            t_match = next((t for t in q_tasks if t.sample_index == s_idx), None)
            if t_match is None:
                missing_cnt += 1
                verdicts.append("missing")
                continue
            key = t_match.key_tuple()
            sc = scores.get(key)
            if sc is None:
                missing_cnt += 1
                verdicts.append("missing")
                continue
            sampling_scores_all.append(sc)
            traj_indices.append(t_match.key_str())
            v = sc.final_verdict
            verdicts.append(v)
            if v == "pass":
                pass_cnt += 1
            elif v == "fail":
                fail_cnt += 1
                reason = sc.failure_attribution.primary_reason if sc.failure_attribution else "unattributed"
                fail_reasons.append(reason)
                if reason == "unattributed":
                    has_unattributed = True
            elif v in ("needs_review", "unresolved"):
                needs_review_cnt += 1
            else:
                error_cnt += 1

        valid_samples = pass_cnt + fail_cnt
        tier = classify_stability_tier(pass_cnt, valid_samples, expected_samples=expected_samples)
        tier_counts[tier] += 1

        pk: dict[str, float | None] = {}
        if valid_samples == expected_samples:
            for k in expected_k_values:
                val = round(pass_at_k(expected_samples, pass_cnt, k), 6)
                pk[f"pass@{k}"] = val
                pass_k_buckets[k].append(val)
        else:
            for k in expected_k_values:
                pk[f"pass@{k}"] = None

        r = rubrics[tid]
        retest_candidate = tier in ("C", "D") or has_unattributed
        if retest_candidate:
            strong_retest_queue.append(
                {
                    "task_id": tid,
                    "vertical": r.vertical,
                    "scenario": r.scenario,
                    "stability_tier": tier,
                    "pass_count": pass_cnt,
                    "valid_samples": valid_samples,
                    "has_unattributed_failure": has_unattributed,
                    "rubric_version": str(cfg.get("rubric_version", "rar-v2.0")),
                    "retrieval_budget": dict(cfg["retrieval_budget"]),
                    "trajectory_keys": traj_indices,
                }
            )

        per_question.append(
            {
                "task_id": tid,
                "vertical": r.vertical,
                "scenario": r.scenario,
                "expected_samples": expected_samples,
                "valid_samples": valid_samples,
                "pass_count": pass_cnt,
                "fail_count": fail_cnt,
                "needs_review_count": needs_review_cnt,
                "error_count": error_cnt,
                "missing_count": missing_cnt,
                "verdicts": verdicts,
                "stability_tier": tier,
                **pk,
                "failure_reasons": fail_reasons,
                "trajectory_indices": traj_indices,
                "strong_retest_candidate": retest_candidate,
            }
        )

    complete_questions = sum(tier_counts[t] for t in ("A", "B", "C", "D"))
    macro_pass_k = {
        f"pass@{k}": (round(sum(vals) / len(vals), 4) if vals else None)
        for k, vals in pass_k_buckets.items()
    }
    sampling_tasks = [t for t in tasks if t.batch == "sampling"]
    overall_sampling = summarize_arm_metrics(
        tasks=sampling_tasks,
        trajectories=trajectories,
        scores=scores,
    )

    return {
        "total_questions": len(question_ids),
        "complete_questions": complete_questions,
        "incomplete_questions": tier_counts["incomplete"],
        "tier_counts": tier_counts,
        "macro_pass_k": macro_pass_k,
        "overall": overall_sampling,
        "per_question": per_question,
        "strong_retest_queue": strong_retest_queue,
    }


def summarize_failures(
    *,
    scores: Mapping[tuple[str, str, str, str, int], ScoreRecord],
    rubrics: Mapping[str, RubricRecord],
) -> dict[str, Any]:
    """Summarize failure attribution strictly by failed trajectories (not by question)."""
    records: list[dict[str, Any]] = []
    by_batch_primary: dict[str, dict[str, int]] = {
        "ablation": {r: 0 for r in FAILURE_REASON_ORDER},
        "sampling": {r: 0 for r in FAILURE_REASON_ORDER},
    }
    total_primary = {r: 0 for r in FAILURE_REASON_ORDER}
    total_secondary = {r: 0 for r in FAILURE_REASON_ORDER}

    for sc in sorted(scores.values(), key=lambda x: (x.batch, x.task_id, x.arm, x.sample_index)):
        if sc.final_verdict != "fail":
            continue
        attr = sc.failure_attribution
        primary = attr.primary_reason if attr else "unattributed"
        secondary = attr.secondary_reason if attr else None
        evidence = attr.evidence if attr else "依据不足，保留待归因"
        stage = attr.first_divergence_stage if attr else ""

        by_batch_primary[sc.batch][primary] += 1
        total_primary[primary] += 1
        if secondary:
            total_secondary[secondary] += 1

        r = rubrics[sc.task_id]
        records.append(
            {
                "batch": sc.batch,
                "task_id": sc.task_id,
                "vertical": r.vertical,
                "scenario": r.scenario,
                "arm": sc.arm,
                "sample_index": sc.sample_index,
                "p0_status": sc.p0_status,
                "raw_score": sc.raw_score,
                "final_score": sc.final_score,
                "primary_reason": primary,
                "secondary_reason": secondary or "",
                "first_divergence_stage": stage,
                "evidence": evidence,
            }
        )

    return {
        "failed_trajectory_count": len(records),
        "primary_counts": total_primary,
        "by_batch_primary_counts": by_batch_primary,
        "secondary_counts": total_secondary,
        "records": records,
    }


def check_run_completeness(
    *,
    tasks: Sequence[TaskSpec],
    scores: Mapping[tuple[str, str, str, str, int], ScoreRecord],
    stability: Mapping[str, Any],
    review_audit: Mapping[str, Any],
    review_status: Mapping[str, Any] | None = None,
    expected_task_keys: set[tuple[str, str, str, str, int]] | None = None,
    expected_ablation: int = 400,
    expected_sampling: int = 800,
    expected_questions: int = 100,
    expected_random_spotcheck: int = 60,
    benchmark_audit_ready: bool | None = None,
) -> dict[str, Any]:
    """Verify strict per-item publish readiness (P1-03 & P2-04).

    Never allows a publish pass if any required dispute or random AI review receipt is missing,
    stale, unresolved, or if the task set deviates from the reconstructed expected schedule.
    """
    ablation_tasks = [t for t in tasks if t.batch == "ablation"]
    sampling_tasks = [t for t in tasks if t.batch == "sampling"]
    actual_keys = [t.key_tuple() for t in tasks]
    duplicate_task_count = len(actual_keys) - len(set(actual_keys))

    missing_keys = [t.key_str() for t in tasks if t.key_tuple() not in scores]
    unresolved_review_keys = [
        t.key_str()
        for t in tasks
        if t.key_tuple() in scores and scores[t.key_tuple()].final_verdict in ("needs_review", "unresolved")
    ]
    error_keys = [
        t.key_str()
        for t in tasks
        if t.key_tuple() in scores and scores[t.key_tuple()].final_verdict == "error"
    ]

    ablation_decided = sum(
        1
        for t in ablation_tasks
        if t.key_tuple() in scores and scores[t.key_tuple()].final_verdict in ("pass", "fail")
    )
    sampling_decided = sum(
        1
        for t in sampling_tasks
        if t.key_tuple() in scores and scores[t.key_tuple()].final_verdict in ("pass", "fail")
    )
    tier_sum = sum(stability["tier_counts"][t] for t in ("A", "B", "C", "D"))

    blockers: list[str] = []
    if duplicate_task_count > 0:
        blockers.append(f"任务清单存在重复键（{duplicate_task_count} 条）")
    if expected_task_keys is not None and set(actual_keys) != expected_task_keys:
        blockers.append(
            f"任务集合与冻结题库预期集合不一致（缺失 {len(expected_task_keys - set(actual_keys))}，多余 {len(set(actual_keys) - expected_task_keys)}）"
        )
    if benchmark_audit_ready is False:
        blockers.append("题库尚未通过新版 AI 审核日志冻结校验")
    if ablation_decided != expected_ablation:
        blockers.append(f"消融有效终判不足（{ablation_decided}/{expected_ablation}）")
    if sampling_decided != expected_sampling:
        blockers.append(f"采样有效终判不足（{sampling_decided}/{expected_sampling}）")
    if tier_sum != expected_questions:
        blockers.append(f"四级稳定性完整题数不足（{tier_sum}/{expected_questions}）")
    if unresolved_review_keys:
        blockers.append(f"仍有未决/待复核记录（{len(unresolved_review_keys)} 条）")
    if error_keys:
        blockers.append(f"仍有运行/评分异常记录（{len(error_keys)} 条）")

    missing_dispute_ids: list[str] = []
    missing_random_ids: list[str] = []
    stale_receipts: dict[str, Any] = {}
    if review_status is not None:
        missing_dispute_ids = list(review_status.get("missing_dispute_ids") or [])
        missing_random_ids = list(review_status.get("missing_random_ids") or [])
        stale_receipts = dict(review_status.get("stale_or_invalid_receipts") or {})
        if missing_dispute_ids:
            blockers.append(f"存在未核销的争议任务（{len(missing_dispute_ids)} 条：{missing_dispute_ids[:5]}）")
        if missing_random_ids or int(review_status.get("valid_random_completed") or 0) < expected_random_spotcheck:
            blockers.append(
                f"额外随机 AI 复审未满 {expected_random_spotcheck} 条（有效完成 {review_status.get('valid_random_completed', 0)} 条）"
            )
        if review_status.get("unresolved_ids"):
            blockers.append(f"AI 仲裁仍有未决任务（{len(review_status['unresolved_ids'])} 条）")
        if stale_receipts:
            blockers.append(f"存在陈旧或非法复审回执（{len(stale_receipts)} 条）")
    else:
        random_reviewed = int(review_audit.get("random_spotcheck_reviewed") or 0)
        if random_reviewed < expected_random_spotcheck:
            blockers.append(f"额外随机 AI 复审未满 {expected_random_spotcheck} 条（当前 {random_reviewed} 条）")

    return {
        "publish_ready": len(blockers) == 0,
        "blockers": blockers,
        "ablation_decided": ablation_decided,
        "expected_ablation": expected_ablation,
        "sampling_decided": sampling_decided,
        "expected_sampling": expected_sampling,
        "complete_stability_questions": tier_sum,
        "expected_questions": expected_questions,
        "missing_count": len(missing_keys),
        "missing_keys_preview": missing_keys[:20],
        "unresolved_review_count": len(unresolved_review_keys),
        "unresolved_review_keys_preview": unresolved_review_keys[:20],
        "error_count": len(error_keys),
        "error_keys_preview": error_keys[:20],
        "missing_dispute_ids": missing_dispute_ids[:20],
        "missing_random_ids": missing_random_ids[:20],
        "stale_receipt_count": len(stale_receipts),
    }
