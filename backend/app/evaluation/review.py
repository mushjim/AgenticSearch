"""Full AI blind review, arbitration, stable review IDs, version validation, and read-only CSV view."""
from __future__ import annotations

import csv
import io
import json
from pathlib import Path
import random
from typing import Any, Callable, Mapping
import uuid

from ..llm import BudgetExceededError, DeepSeek, ModelError, validated
from ..prompts import PROMPT_VERSIONS
from ..schemas import JudgeScore
from ..store import save
from .contracts import (
    ARM_ORDER,
    AIReviewRecord,
    AdjudicationRecord,
    QuestionRecord,
    ReviewPlanItem,
    RubricRecord,
    ScoreRecord,
    TrajectoryRecord,
    initial_score_fingerprint,
    load_eval_config,
    stable_review_id,
    trajectory_content_fingerprint,
    utc_now_iso,
)
from .journal import (
    BudgetGuard,
    PerRequestBudgetHook,
    RunJournal,
    build_usage_ledger_entries,
)
from .runner import MockV2Transport
from .scoring import (
    analyze_citations_v2,
    assert_judge_payload_blinded,
    build_blinded_judge_payload_v2,
    compute_score_from_semantic,
    detect_batch_inconsistency_disputes,
)

REVIEW_VIEW_CSV_FIELDS = [
    "review_id",
    "review_source",
    "stratum",
    "dispute_reasons",
    "vertical",
    "scenario",
    "query",
    "context_summary",
    "hard_constraints",
    "expected_behavior",
    "rubric",
    "rounds",
    "evidence_locator",
    "answer",
    "content_fingerprint",
    "initial_score_fingerprint",
    "ai_review_status",
    "effective_verdict",
    "effective_final_score",
]


def _record_level_disputes_from_initial(sc: ScoreRecord) -> list[str]:
    reasons = list(sc.dispute_reasons)
    if sc.original_verdict == "needs_review" and not any("needs_review" in r for r in reasons):
        reasons.append("裁判无法确定裁决(needs_review)")
    if sc.status == "ok":
        if sc.p0_status == "fail" and sc.final_score not in (None, 0.0):
            reasons.append("P0失败但终判分未归零")
        if sc.original_verdict == "pass" and (sc.p0_status != "pass" or (sc.final_score or 0.0) < 80.0):
            reasons.append("初判通过但未满足P0通过且>=80分门槛")
        if sc.original_verdict == "fail" and sc.p0_status == "pass" and sc.final_score is not None and sc.final_score >= 80.0:
            reasons.append("初判失败但P0通过且总分>=80")
    return list(dict.fromkeys(reasons))


def select_review_records(
    *,
    trajectories: Mapping[tuple[str, str, str, str, int], TrajectoryRecord],
    scores: Mapping[tuple[str, str, str, str, int], ScoreRecord],
    rubrics: Mapping[str, RubricRecord],
    seed: int = 20261226,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Reconstruct required AI review set strictly from immutable initial scores & trajectories.

    - All disputed records (needs_review, program-vs-judge contradiction, same-evidence opposite verdict,
      P0/score inconsistency).
    - Stratified 60 non-disputed records (5/arm in ablation + 10/vertical in sampling), with same-batch
      backfill and exact shortage reporting, deduplicated by 5-field primary key.
    """
    cfg = config or load_eval_config()
    rev_cfg = cfg["review"]
    ablation_per_arm = int(rev_cfg.get("ablation_sample_per_arm", 5))
    sampling_per_vertical = int(rev_cfg.get("sampling_sample_per_vertical", 10))

    inconsistency = detect_batch_inconsistency_disputes(trajectories, scores)
    disputes: dict[tuple[str, str, str, str, int], list[str]] = {}

    for key, sc in scores.items():
        reasons = _record_level_disputes_from_initial(sc)
        for extra in inconsistency.get(key, []):
            if extra not in reasons:
                reasons.append(extra)
        if reasons:
            disputes[key] = reasons

    rng = random.Random(seed)
    selected_random: dict[tuple[str, str, str, str, int], str] = {}
    shortage_notes: list[str] = []

    # 1. Ablation batch: 5 per arm from non-disputed ok records
    ablation_eligible = [
        key
        for key, sc in sorted(scores.items())
        if sc.batch == "ablation" and sc.status == "ok" and key not in disputes
    ]
    ablation_picked: set[tuple[str, str, str, str, int]] = set()
    ablation_deficit = 0
    for arm in ARM_ORDER:
        pool = [k for k in ablation_eligible if scores[k].arm == arm and k not in ablation_picked]
        rng.shuffle(pool)
        take = pool[:ablation_per_arm]
        for k in take:
            ablation_picked.add(k)
            selected_random[k] = f"random_ablation_{arm}"
        if len(take) < ablation_per_arm:
            short = ablation_per_arm - len(take)
            ablation_deficit += short
            shortage_notes.append(f"ablation 组 {arm} 无争议可抽样本不足（需 {ablation_per_arm}，实有 {len(take)}）")

    if ablation_deficit > 0:
        backfill_pool = [k for k in ablation_eligible if k not in ablation_picked]
        rng.shuffle(backfill_pool)
        for k in backfill_pool[:ablation_deficit]:
            ablation_picked.add(k)
            selected_random[k] = "random_ablation_backfill"

    # 2. Sampling batch: 10 per vertical from non-disputed ok records
    sampling_eligible = [
        key
        for key, sc in sorted(scores.items())
        if sc.batch == "sampling" and sc.status == "ok" and key not in disputes
    ]
    sampling_picked: set[tuple[str, str, str, str, int]] = set()
    sampling_deficit = 0
    for vertical in ("food", "travel", "beauty", "parenting"):
        pool = [
            k
            for k in sampling_eligible
            if rubrics[scores[k].task_id].vertical == vertical and k not in sampling_picked
        ]
        rng.shuffle(pool)
        take = pool[:sampling_per_vertical]
        for k in take:
            sampling_picked.add(k)
            selected_random[k] = f"random_sampling_{vertical}"
        if len(take) < sampling_per_vertical:
            short = sampling_per_vertical - len(take)
            sampling_deficit += short
            shortage_notes.append(
                f"sampling 领域 {vertical} 无争议可抽样本不足（需 {sampling_per_vertical}，实有 {len(take)}）"
            )

    if sampling_deficit > 0:
        backfill_pool = [k for k in sampling_eligible if k not in sampling_picked]
        rng.shuffle(backfill_pool)
        for k in backfill_pool[:sampling_deficit]:
            sampling_picked.add(k)
            selected_random[k] = "random_sampling_backfill"

    ordered_items: list[dict[str, Any]] = []
    for key in sorted(disputes.keys()):
        ordered_items.append(
            {
                "key": key,
                "review_id": stable_review_id(*key),
                "source": "dispute",
                "dispute_reasons": disputes[key],
                "stratum": "dispute",
            }
        )
    for key in sorted(selected_random.keys()):
        ordered_items.append(
            {
                "key": key,
                "review_id": stable_review_id(*key),
                "source": "random_spotcheck",
                "dispute_reasons": [],
                "stratum": selected_random[key],
            }
        )

    return {
        "seed": seed,
        "dispute_count": len(disputes),
        "random_spotcheck_count": len(selected_random),
        "shortage_notes": shortage_notes,
        "items": ordered_items,
    }


def plan_ai_review(
    *,
    journal: RunJournal,
    rubrics: Mapping[str, RubricRecord],
    seed: int = 20261226,
    config: Mapping[str, Any] | None = None,
    write_plan: bool = True,
) -> dict[str, Any]:
    """Build and freeze a versioned AI review queue using stable 5-field review_ids (P1-01)."""
    cfg = config or load_eval_config()
    manifest = journal.load_manifest()
    trajectories = journal.latest_trajectories()
    scores = journal.latest_scores()
    selection = select_review_records(
        trajectories=trajectories,
        scores=scores,
        rubrics=rubrics,
        seed=seed,
        config=cfg,
    )

    prompt_ver = f"blind:{PROMPT_VERSIONS['review_blind_v2']}+arb:{PROMPT_VERSIONS['arbitrate_v2']}"
    existing_plan = journal.load_review_plan()
    existing_sigs = {
        (
            p.review_id,
            p.content_fingerprint,
            p.initial_score_fingerprint,
            p.rubric_version,
            p.review_prompt_version,
            p.source,
        )
        for p in existing_plan
    }

    plan_version = f"plan-{utc_now_iso().replace(':', '').replace('-', '')}"
    now = utc_now_iso()
    plan_items: list[ReviewPlanItem] = []
    new_items: list[ReviewPlanItem] = []

    for item in selection["items"]:
        key = item["key"]
        sc = scores[key]
        traj = trajectories.get(key)
        if traj is None or traj.status != "ok" or sc.status != "ok":
            continue
        rid = stable_review_id(*key)
        c_fp = trajectory_content_fingerprint(traj)
        s_fp = initial_score_fingerprint(sc)
        plan_item = ReviewPlanItem(
            review_id=rid,
            plan_version=plan_version,
            run_id=sc.run_id,
            batch=sc.batch,
            task_id=sc.task_id,
            arm=sc.arm,
            sample_index=sc.sample_index,
            content_fingerprint=c_fp,
            initial_score_fingerprint=s_fp,
            benchmark_version=manifest.benchmark_version,
            rubric_version=sc.rubric_version,
            review_prompt_version=prompt_ver,
            source=item["source"],
            dispute_reasons=list(item["dispute_reasons"]),
            stratum=item["stratum"],
            seed=seed,
            created_at=now,
        )
        plan_items.append(plan_item)
        sig = (rid, c_fp, s_fp, sc.rubric_version, prompt_ver, item["source"])
        if sig not in existing_sigs:
            new_items.append(plan_item)

    if write_plan and new_items:
        journal.append_review_plan_items(new_items)

    return {
        "plan_version": plan_version,
        "review_plan_path": str(journal.review_plan_path),
        "seed": seed,
        "review_prompt_version": prompt_ver,
        "total_planned": len(plan_items),
        "newly_appended": len(new_items),
        "dispute_count": sum(1 for x in plan_items if x.source == "dispute"),
        "random_spotcheck_count": sum(1 for x in plan_items if x.source == "random_spotcheck"),
        "shortage_notes": selection["shortage_notes"],
        "items": plan_items,
    }


def build_arbitration_payload_v2(
    *,
    question: QuestionRecord,
    rubric: RubricRecord,
    trajectory: TrajectoryRecord,
    cite_stats: Mapping[str, Any],
    initial_score: ScoreRecord,
    blind_review: AIReviewRecord,
    corpus_posts: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build anonymized arbitration input showing Side A vs Side B conflicting dimensions & rationales.

    Hides arm, model, total score, sample_index, and which side was initial vs blind review.
    """
    base = build_blinded_judge_payload_v2(
        question=question,
        rubric=rubric,
        trajectory=trajectory,
        cite_stats=cite_stats,
        corpus_posts=corpus_posts,
    )
    dims = (
        "query_relevance",
        "demand_coverage",
        "stop_timing",
        "need_satisfaction",
        "citation_support",
        "actionability",
        "clarity",
        "timeliness",
    )
    bd_init = initial_score.breakdown or {}
    bd_rev = blind_review.recomputed_breakdown or {}

    side_init = {
        "p0_hard_constraints": (initial_score.p0_details or {}).get("hard_constraints", initial_score.p0_status),
        "verdict_class": initial_score.original_verdict,
        "dim_scores": {d: bd_init.get(d) for d in dims},
        "rationale": initial_score.rationale,
    }
    side_rev = {
        "p0_hard_constraints": (blind_review.recomputed_p0_details or {}).get(
            "hard_constraints", blind_review.recomputed_p0_status
        ),
        "verdict_class": blind_review.recomputed_verdict,
        "dim_scores": {d: bd_rev.get(d) for d in dims},
        "rationale": blind_review.rationale,
    }

    # Deterministically anonymize ordering so arbitrator cannot infer which side is initial vs review
    flip = int(stable_review_id(*trajectory.task_key().key_tuple())[-1], 16) % 2 == 1
    side_a, side_b = (side_rev, side_init) if flip else (side_init, side_rev)
    disagreed_dims = [d for d in dims if side_a["dim_scores"].get(d) != side_b["dim_scores"].get(d)]

    payload = {
        **base,
        "arbitration_context": {
            "disagreed_dimensions": disagreed_dims,
            "reviewer_alpha": side_a,
            "reviewer_beta": side_b,
        },
    }
    assert_judge_payload_blinded(payload)
    return payload


def _is_valid_ai_adjudication_for_task(
    adj: AdjudicationRecord,
    *,
    traj: TrajectoryRecord | None,
    initial_score: ScoreRecord | None,
    benchmark_version: str | None = None,
) -> tuple[bool, str | None]:
    """Verify an AdjudicationRecord is a version-matched, score-consistent AI receipt (P1-01 + P1-02)."""
    if adj.decision_source == "legacy_manual":
        return False, "legacy_manual_not_accepted"
    if traj is None or initial_score is None:
        return False, "missing_base_record"
    expected_rid = stable_review_id(*traj.task_key().key_tuple())
    if adj.review_id != expected_rid:
        return False, "review_id_mismatch"
    if adj.content_fingerprint != trajectory_content_fingerprint(traj):
        return False, "content_fingerprint_mismatch"
    if adj.initial_score_fingerprint != initial_score_fingerprint(initial_score):
        return False, "initial_score_fingerprint_mismatch"
    if adj.rubric_version != initial_score.rubric_version:
        return False, "rubric_version_mismatch"
    if benchmark_version is not None and adj.benchmark_version and adj.benchmark_version != benchmark_version:
        return False, "benchmark_version_mismatch"

    if adj.decision_source == "ai_unresolved":
        return False, "unresolved_by_ai"

    # P1-02 invariant check: never allow a verdict bypassing P0 or >= 80 gate or missing breakdown!
    if adj.adjudicated_verdict not in ("pass", "fail"):
        return False, f"non_binary_verdict:{adj.adjudicated_verdict}"
    if adj.adjudicated_breakdown is None or adj.adjudicated_final_score is None:
        return False, "missing_effective_breakdown_or_score"
    if adj.adjudicated_p0_status == "fail":
        if adj.adjudicated_final_score != 0.0 or adj.adjudicated_verdict != "fail":
            return False, "p0_fail_must_zero_score_and_fail"
    elif adj.adjudicated_p0_status == "pass":
        expected_v = "pass" if float(adj.adjudicated_final_score) >= 80.0 else "fail"
        if adj.adjudicated_verdict != expected_v:
            return False, f"threshold_mismatch:score={adj.adjudicated_final_score},verdict={adj.adjudicated_verdict}"
    else:
        return False, f"invalid_p0_status:{adj.adjudicated_p0_status}"

    return True, None


async def run_ai_review(
    *,
    journal: RunJournal,
    questions: Mapping[str, QuestionRecord],
    rubrics: Mapping[str, RubricRecord],
    corpus_posts: Mapping[str, Mapping[str, Any]] | None = None,
    curated_ids: set[str] | None = None,
    valid_l3_leaves: set[str] | None = None,
    config: Mapping[str, Any] | None = None,
    mode: str = "offline",
    seed: int = 20261226,
    budget_limit_cny: float | None = None,
    client_factory: Callable[[ReviewPlanItem, str], DeepSeek] | None = None,
    mock_overrides: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute blinded AI review (and AI arbitration on disagreement/needs_review) with per-request budget guard.

    Each item gets at most 1 blind review and 1 arbitration; unresolvable cases become `unresolved`.
    Already-valid version-matched items are skipped idempotently without duplicate API calls or billing.
    """
    if mode not in ("offline", "live"):
        raise ValueError(f"无效的审核运行模式：{mode}")
    if mode == "live" and budget_limit_cny is None:
        raise ValueError("在线 AI 复审必须显式指定 --budget-limit-cny 费用上限。")

    cfg = config or load_eval_config()
    manifest = journal.load_manifest()
    plan_res = plan_ai_review(journal=journal, rubrics=rubrics, seed=seed, config=cfg, write_plan=True)
    plan_items: list[ReviewPlanItem] = plan_res["items"]

    trajectories = journal.latest_trajectories()
    scores = journal.latest_scores()
    existing_adjs = journal.load_adjudications()
    valid_adj_by_key: dict[tuple[str, str, str, str, int], AdjudicationRecord] = {}
    for adj in existing_adjs:
        key = (adj.run_id, adj.batch, adj.task_id, adj.arm, adj.sample_index)
        ok, _ = _is_valid_ai_adjudication_for_task(
            adj,
            traj=trajectories.get(key),
            initial_score=scores.get(key),
            benchmark_version=manifest.benchmark_version,
        )
        if ok:
            valid_adj_by_key[key] = adj

    pricing = dict(manifest.pricing)
    eff_limit = budget_limit_cny if budget_limit_cny is not None else manifest.budget_limit_cny
    budget_guard = BudgetGuard(
        budget_limit_cny=eff_limit,
        pricing=pricing,
        existing_entries=journal.load_usage(),
        existing_dispatch_events=journal.load_dispatch_events(),
        consecutive_infra_limit=int(cfg["runtime"].get("consecutive_infra_error_limit", 5)),
        pause_on_unknown_cost=(mode == "live" or eff_limit is not None),
    )
    budget_hook = PerRequestBudgetHook(budget_guard, journal=journal)

    def _default_factory(item: ReviewPlanItem, stage: str) -> DeepSeek:
        temps = {"review_blind_v2": 0, "arbitrate_v2": 0}
        if mode == "live":
            return DeepSeek.configured(
                shared_pool=bool(manifest.latency_flags.get("shared_http_pool", True)),
                model=manifest.judge_model,
                stage_temperatures=temps,
                network_retries=1,
                request_budget_hook=budget_hook,
            )
        transport = MockV2Transport(
            sample_index=item.sample_index,
            arm=item.arm,
            batch=item.batch,
            task_id=item.task_id,
            behavior_overrides=mock_overrides,
        )
        return DeepSeek(
            key="offline-mock-key",
            model=manifest.judge_model,
            transport=transport,
            stage_temperatures=temps,
            network_retries=1,
            request_budget_hook=budget_hook,
        )

    def _make_client(item: ReviewPlanItem, stage: str) -> DeepSeek:
        client = client_factory(item, stage) if client_factory else _default_factory(item, stage)
        if getattr(client, "_request_budget_hook", None) is None:
            client._request_budget_hook = budget_hook
        return client

    skipped_existing = 0
    blind_executed = 0
    arbitrations_executed = 0
    agreements = 0
    unresolved_count = 0
    errors = 0
    paused = False
    pause_reason: str | None = None

    try:
        for item in plan_items:
            key = item.task_key_tuple()
            if key in valid_adj_by_key:
                skipped_existing += 1
                continue

            ok_b, stop_r = budget_guard.can_dispatch(0.0)
            if not ok_b:
                paused = True
                pause_reason = stop_r
                break

            traj = trajectories[key]
            init_sc = scores[key]
            q = questions[item.task_id]
            r = rubrics[item.task_id]
            arm_cfg = cfg["arms"][traj.arm]
            cite_stats = analyze_citations_v2(
                traj.answer,
                traj.actual_evidence,
                curated_only=bool(arm_cfg.get("curated_only_evidence")),
                curated_ids=curated_ids,
            )

            # 1. Blind AI review (fresh independent request, temp=0, no initial verdict/score)
            blind_payload = build_blinded_judge_payload_v2(
                question=q,
                rubric=r,
                trajectory=traj,
                cite_stats=cite_stats,
                corpus_posts=corpus_posts,
            )
            client = _make_client(item, "blind_review")
            req_id = f"revreq-{uuid.uuid4().hex[:12]}"
            try:
                judged_rev = await validated(client, "review_blind_v2", blind_payload, JudgeScore, max_attempts=3)
                computed_rev = compute_score_from_semantic(
                    trajectory=traj,
                    rubric=r,
                    semantic_input=judged_rev,
                    curated_ids=curated_ids,
                    valid_l3_leaves=valid_l3_leaves,
                    config=cfg,
                )
                rev_rec = AIReviewRecord(
                    review_request_id=req_id,
                    review_id=item.review_id,
                    run_id=item.run_id,
                    batch=item.batch,
                    task_id=item.task_id,
                    arm=item.arm,
                    sample_index=item.sample_index,
                    stage="blind_review",
                    content_fingerprint=item.content_fingerprint,
                    initial_score_fingerprint=item.initial_score_fingerprint,
                    benchmark_version=item.benchmark_version,
                    rubric_version=item.rubric_version,
                    prompt_version=PROMPT_VERSIONS["review_blind_v2"],
                    model=manifest.judge_model,
                    temperature=0,
                    attempt=1,
                    status="ok" if computed_rev["verdict"] in ("pass", "fail") else "unresolved",
                    semantic_scores=judged_rev.model_dump(),
                    recomputed_p0_status=computed_rev["p0_status"],  # type: ignore[arg-type]
                    recomputed_p0_details=computed_rev["p0_details"],
                    recomputed_breakdown=computed_rev["breakdown"],
                    recomputed_raw_score=computed_rev["raw_score"],
                    recomputed_final_score=computed_rev["final_score"],
                    recomputed_verdict=computed_rev["verdict"],  # type: ignore[arg-type]
                    recomputed_citations=computed_rev["citations"],
                    evidence_citations=[str(x) for x in (cite_stats.get("valid_unique") or [])],
                    rationale=judged_rev.rationale,
                    unresolved_reason=(judged_rev.p0_reason if computed_rev["verdict"] == "needs_review" else ""),
                    usage_call_ids=[str(u.get("call_id") or "") for u in client.usage if u.get("call_id")],
                    recorded_at=utc_now_iso(),
                )
                journal.append_ai_review(rev_rec)
                entries = build_usage_ledger_entries(
                    run_id=manifest.run_id,
                    account="ai_review",
                    usage_records=client.usage,
                    pricing=pricing,
                    batch=item.batch,
                    task_id=item.task_id,
                    arm=item.arm,
                    sample_index=item.sample_index,
                    attempt=1,
                )
                journal.append_usage_entries(entries)
                blind_executed += 1
            except BudgetExceededError as exc:
                entries = build_usage_ledger_entries(
                    run_id=manifest.run_id,
                    account="ai_review",
                    usage_records=client.usage,
                    pricing=pricing,
                    batch=item.batch,
                    task_id=item.task_id,
                    arm=item.arm,
                    sample_index=item.sample_index,
                    attempt=1,
                )
                if entries:
                    journal.append_usage_entries(entries)
                paused = True
                pause_reason = budget_guard.pause_reason or str(exc)
                break
            except (ModelError, Exception) as exc:
                entries = build_usage_ledger_entries(
                    run_id=manifest.run_id,
                    account="ai_review",
                    usage_records=client.usage,
                    pricing=pricing,
                    batch=item.batch,
                    task_id=item.task_id,
                    arm=item.arm,
                    sample_index=item.sample_index,
                    attempt=1,
                )
                if entries:
                    journal.append_usage_entries(entries)
                err_rec = AIReviewRecord(
                    review_request_id=req_id,
                    review_id=item.review_id,
                    run_id=item.run_id,
                    batch=item.batch,
                    task_id=item.task_id,
                    arm=item.arm,
                    sample_index=item.sample_index,
                    stage="blind_review",
                    content_fingerprint=item.content_fingerprint,
                    initial_score_fingerprint=item.initial_score_fingerprint,
                    benchmark_version=item.benchmark_version,
                    rubric_version=item.rubric_version,
                    prompt_version=PROMPT_VERSIONS["review_blind_v2"],
                    model=manifest.judge_model,
                    temperature=0,
                    attempt=1,
                    status="error",
                    recomputed_p0_status="error",
                    recomputed_verdict="error",
                    rationale=f"AI 盲审失败：{exc}",
                    usage_call_ids=[str(u.get("call_id") or "") for u in client.usage if u.get("call_id")],
                    recorded_at=utc_now_iso(),
                )
                journal.append_ai_review(err_rec)
                errors += 1
                if budget_guard.pause_reason:
                    paused = True
                    pause_reason = budget_guard.pause_reason
                    break
                continue
            finally:
                await client.close()

            # 2. Check agreement vs need for arbitration (Section 3.3)
            both_binary = init_sc.original_verdict in ("pass", "fail") and rev_rec.recomputed_verdict in ("pass", "fail")
            verdict_match = init_sc.original_verdict == rev_rec.recomputed_verdict
            p0_match = init_sc.p0_status == rev_rec.recomputed_p0_status
            has_factual_dispute = bool(item.dispute_reasons) and any(
                "矛盾" in d or "相反" in d for d in item.dispute_reasons
            )

            if both_binary and verdict_match and p0_match and not has_factual_dispute:
                delta = (
                    round(float(rev_rec.recomputed_final_score) - float(init_sc.final_score), 2)
                    if (rev_rec.recomputed_final_score is not None and init_sc.final_score is not None)
                    else None
                )
                adj = AdjudicationRecord(
                    record_id=item.review_id,
                    review_id=item.review_id,
                    run_id=item.run_id,
                    batch=item.batch,
                    task_id=item.task_id,
                    arm=item.arm,
                    sample_index=item.sample_index,
                    reviewer=f"ai:{manifest.judge_model}",
                    original_verdict=init_sc.original_verdict,
                    original_final_score=init_sc.final_score,
                    original_breakdown=init_sc.breakdown,
                    adjudicated_verdict=init_sc.original_verdict,
                    adjudicated_final_score=init_sc.final_score,
                    adjudicated_raw_score=init_sc.raw_score,
                    adjudicated_p0_status=init_sc.p0_status,
                    adjudicated_p0_details=init_sc.p0_details,
                    adjudicated_breakdown=init_sc.breakdown,
                    adjudicated_citations=init_sc.citations,
                    failure_primary_reason=(
                        init_sc.failure_attribution.primary_reason if init_sc.failure_attribution else None
                    ),
                    failure_evidence=(init_sc.failure_attribution.evidence if init_sc.failure_attribution else ""),
                    failure_secondary_reason=(
                        init_sc.failure_attribution.secondary_reason if init_sc.failure_attribution else None
                    ),
                    reason=f"盲审复评与初评在P0与二元结论上一致，保留原分（复评分差={delta}）。{rev_rec.rationale[:160]}",
                    source=item.source,
                    decision_source="ai_agreement",
                    content_fingerprint=item.content_fingerprint,
                    initial_score_fingerprint=item.initial_score_fingerprint,
                    benchmark_version=item.benchmark_version,
                    rubric_version=item.rubric_version,
                    review_prompt_version=item.review_prompt_version,
                    referenced_review_ids=[rev_rec.review_request_id],
                    score_delta=delta,
                    reviewed_at=utc_now_iso(),
                )
                journal.append_adjudication(adj)
                valid_adj_by_key[key] = adj
                agreements += 1
                continue

            # 3. Independent AI Arbitration (disagreement, needs_review, or factual dispute)
            arb_payload = build_arbitration_payload_v2(
                question=q,
                rubric=r,
                trajectory=traj,
                cite_stats=cite_stats,
                initial_score=init_sc,
                blind_review=rev_rec,
                corpus_posts=corpus_posts,
            )
            arb_client = _make_client(item, "arbitration")
            arb_req_id = f"arbreq-{uuid.uuid4().hex[:12]}"
            try:
                judged_arb = await validated(arb_client, "arbitrate_v2", arb_payload, JudgeScore, max_attempts=3)
                computed_arb = compute_score_from_semantic(
                    trajectory=traj,
                    rubric=r,
                    semantic_input=judged_arb,
                    curated_ids=curated_ids,
                    valid_l3_leaves=valid_l3_leaves,
                    config=cfg,
                )
                arb_status = "ok" if computed_arb["verdict"] in ("pass", "fail") else "unresolved"
                arb_rec = AIReviewRecord(
                    review_request_id=arb_req_id,
                    review_id=item.review_id,
                    run_id=item.run_id,
                    batch=item.batch,
                    task_id=item.task_id,
                    arm=item.arm,
                    sample_index=item.sample_index,
                    stage="arbitration",
                    content_fingerprint=item.content_fingerprint,
                    initial_score_fingerprint=item.initial_score_fingerprint,
                    benchmark_version=item.benchmark_version,
                    rubric_version=item.rubric_version,
                    prompt_version=PROMPT_VERSIONS["arbitrate_v2"],
                    model=manifest.judge_model,
                    temperature=0,
                    attempt=1,
                    status=arb_status,  # type: ignore[arg-type]
                    semantic_scores=judged_arb.model_dump(),
                    recomputed_p0_status=computed_arb["p0_status"],  # type: ignore[arg-type]
                    recomputed_p0_details=computed_arb["p0_details"],
                    recomputed_breakdown=computed_arb["breakdown"],
                    recomputed_raw_score=computed_arb["raw_score"],
                    recomputed_final_score=computed_arb["final_score"],
                    recomputed_verdict=("unresolved" if arb_status == "unresolved" else computed_arb["verdict"]),  # type: ignore[arg-type]
                    recomputed_citations=computed_arb["citations"],
                    evidence_citations=[str(x) for x in (cite_stats.get("valid_unique") or [])],
                    rationale=judged_arb.rationale,
                    unresolved_reason=(judged_arb.p0_reason if arb_status == "unresolved" else ""),
                    usage_call_ids=[str(u.get("call_id") or "") for u in arb_client.usage if u.get("call_id")],
                    recorded_at=utc_now_iso(),
                )
                journal.append_ai_review(arb_rec)
                entries = build_usage_ledger_entries(
                    run_id=manifest.run_id,
                    account="ai_arbitration",
                    usage_records=arb_client.usage,
                    pricing=pricing,
                    batch=item.batch,
                    task_id=item.task_id,
                    arm=item.arm,
                    sample_index=item.sample_index,
                    attempt=1,
                )
                journal.append_usage_entries(entries)
                arbitrations_executed += 1

                if arb_status == "ok":
                    attr = computed_arb["failure_attribution"]
                    delta = (
                        round(float(computed_arb["final_score"]) - float(init_sc.final_score), 2)
                        if (computed_arb["final_score"] is not None and init_sc.final_score is not None)
                        else None
                    )
                    adj = AdjudicationRecord(
                        record_id=item.review_id,
                        review_id=item.review_id,
                        run_id=item.run_id,
                        batch=item.batch,
                        task_id=item.task_id,
                        arm=item.arm,
                        sample_index=item.sample_index,
                        reviewer=f"ai-arbitrator:{manifest.judge_model}",
                        original_verdict=init_sc.original_verdict,
                        original_final_score=init_sc.final_score,
                        original_breakdown=init_sc.breakdown,
                        adjudicated_verdict=computed_arb["verdict"],  # type: ignore[arg-type]
                        adjudicated_final_score=computed_arb["final_score"],
                        adjudicated_raw_score=computed_arb["raw_score"],
                        adjudicated_p0_status=computed_arb["p0_status"],  # type: ignore[arg-type]
                        adjudicated_p0_details=computed_arb["p0_details"],
                        adjudicated_breakdown=computed_arb["breakdown"],
                        adjudicated_citations=computed_arb["citations"],
                        failure_primary_reason=(attr.primary_reason if attr else None),
                        failure_evidence=(attr.evidence if attr else ""),
                        failure_secondary_reason=(attr.secondary_reason if attr else None),
                        reason=f"AI 盲审仲裁重算终判：{judged_arb.rationale[:200]}",
                        source=item.source,
                        decision_source="ai_arbitration",
                        content_fingerprint=item.content_fingerprint,
                        initial_score_fingerprint=item.initial_score_fingerprint,
                        benchmark_version=item.benchmark_version,
                        rubric_version=item.rubric_version,
                        review_prompt_version=item.review_prompt_version,
                        referenced_review_ids=[rev_rec.review_request_id, arb_rec.review_request_id],
                        score_delta=delta,
                        reviewed_at=utc_now_iso(),
                    )
                    journal.append_adjudication(adj)
                    valid_adj_by_key[key] = adj
                else:
                    adj = AdjudicationRecord(
                        record_id=item.review_id,
                        review_id=item.review_id,
                        run_id=item.run_id,
                        batch=item.batch,
                        task_id=item.task_id,
                        arm=item.arm,
                        sample_index=item.sample_index,
                        reviewer=f"ai-arbitrator:{manifest.judge_model}",
                        original_verdict=init_sc.original_verdict,
                        original_final_score=init_sc.final_score,
                        original_breakdown=init_sc.breakdown,
                        adjudicated_verdict="unresolved",
                        adjudicated_final_score=computed_arb["final_score"],
                        adjudicated_raw_score=computed_arb["raw_score"],
                        adjudicated_p0_status="unresolved",
                        adjudicated_p0_details=computed_arb["p0_details"],
                        adjudicated_breakdown=computed_arb["breakdown"],
                        adjudicated_citations=computed_arb["citations"],
                        reason=f"仲裁阶段证据仍不足以裁决，标记 unresolved：{judged_arb.rationale[:200]}",
                        source=item.source,
                        decision_source="ai_unresolved",
                        content_fingerprint=item.content_fingerprint,
                        initial_score_fingerprint=item.initial_score_fingerprint,
                        benchmark_version=item.benchmark_version,
                        rubric_version=item.rubric_version,
                        review_prompt_version=item.review_prompt_version,
                        referenced_review_ids=[rev_rec.review_request_id, arb_rec.review_request_id],
                        reviewed_at=utc_now_iso(),
                    )
                    journal.append_adjudication(adj)
                    unresolved_count += 1
            except BudgetExceededError as exc:
                entries = build_usage_ledger_entries(
                    run_id=manifest.run_id,
                    account="ai_arbitration",
                    usage_records=arb_client.usage,
                    pricing=pricing,
                    batch=item.batch,
                    task_id=item.task_id,
                    arm=item.arm,
                    sample_index=item.sample_index,
                    attempt=1,
                )
                if entries:
                    journal.append_usage_entries(entries)
                paused = True
                pause_reason = budget_guard.pause_reason or str(exc)
                break
            except (ModelError, Exception) as exc:
                entries = build_usage_ledger_entries(
                    run_id=manifest.run_id,
                    account="ai_arbitration",
                    usage_records=arb_client.usage,
                    pricing=pricing,
                    batch=item.batch,
                    task_id=item.task_id,
                    arm=item.arm,
                    sample_index=item.sample_index,
                    attempt=1,
                )
                if entries:
                    journal.append_usage_entries(entries)
                errors += 1
                if budget_guard.pause_reason:
                    paused = True
                    pause_reason = budget_guard.pause_reason
                    break
            finally:
                await arb_client.close()
    finally:
        if mode == "live":
            await DeepSeek.close_shared_pools()

    status_obj = compute_review_status(
        journal=journal,
        rubrics=rubrics,
        seed=seed,
        config=cfg,
        write_status=True,
    )
    return {
        "mode": mode,
        "skipped_existing": skipped_existing,
        "blind_executed": blind_executed,
        "arbitrations_executed": arbitrations_executed,
        "agreements": agreements,
        "unresolved_count": unresolved_count,
        "errors": errors,
        "paused": paused,
        "pause_reason": pause_reason,
        "budget": budget_guard.snapshot(),
        "review_status": status_obj,
    }


def compute_review_status(
    *,
    journal: RunJournal,
    rubrics: Mapping[str, RubricRecord],
    seed: int = 20261226,
    config: Mapping[str, Any] | None = None,
    write_status: bool = True,
) -> dict[str, Any]:
    """Compute exact per-item review closure against immutable initial scores (P1-03)."""
    cfg = config or load_eval_config()
    manifest = journal.load_manifest()
    trajectories = journal.latest_trajectories()
    scores = journal.latest_scores()
    adjudications = journal.load_adjudications()

    selection = select_review_records(
        trajectories=trajectories,
        scores=scores,
        rubrics=rubrics,
        seed=seed,
        config=cfg,
    )
    required_disputes = {it["key"]: it for it in selection["items"] if it["source"] == "dispute"}
    required_random = {it["key"]: it for it in selection["items"] if it["source"] == "random_spotcheck"}
    required_all = {it["key"]: it for it in selection["items"]}

    latest_adj_by_key: dict[tuple[str, str, str, str, int], AdjudicationRecord] = {}
    stale_or_invalid: dict[str, str] = {}
    for adj in adjudications:
        key = (adj.run_id, adj.batch, adj.task_id, adj.arm, adj.sample_index)
        latest_adj_by_key[key] = adj

    valid_keys: set[tuple[str, str, str, str, int]] = set()
    unresolved_keys: list[str] = []
    for key, adj in latest_adj_by_key.items():
        ok, reason = _is_valid_ai_adjudication_for_task(
            adj,
            traj=trajectories.get(key),
            initial_score=scores.get(key),
            benchmark_version=manifest.benchmark_version,
        )
        if ok:
            valid_keys.add(key)
        else:
            rid = stable_review_id(*key)
            if reason == "unresolved_by_ai":
                unresolved_keys.append(rid)
            else:
                stale_or_invalid[rid] = reason or "invalid"

    missing_disputes = [stable_review_id(*k) for k in sorted(required_disputes) if k not in valid_keys]
    missing_random = [stable_review_id(*k) for k in sorted(required_random) if k not in valid_keys]
    expected_random_target = int(cfg["review"].get("random_sample_total", 60))

    status = {
        "run_id": manifest.run_id,
        "seed": seed,
        "required_total": len(required_all),
        "required_disputes": len(required_disputes),
        "required_random_spotcheck": len(required_random),
        "expected_random_target": expected_random_target,
        "valid_completed_total": sum(1 for k in required_all if k in valid_keys),
        "valid_disputes_completed": sum(1 for k in required_disputes if k in valid_keys),
        "valid_random_completed": sum(1 for k in required_random if k in valid_keys),
        "missing_dispute_ids": missing_disputes,
        "missing_random_ids": missing_random,
        "unresolved_ids": sorted(set(unresolved_keys)),
        "stale_or_invalid_receipts": stale_or_invalid,
        "shortage_notes": selection["shortage_notes"],
        "all_disputes_closed": len(missing_disputes) == 0,
        "random_quota_met": (
            len(missing_random) == 0 and len(required_random) >= expected_random_target
        ),
        "review_closure_ready": (
            len(missing_disputes) == 0
            and len(missing_random) == 0
            and len(required_random) >= expected_random_target
            and len(unresolved_keys) == 0
        ),
    }
    if write_status:
        save(journal.review_status_path, status)
    return status


def apply_adjudications(
    scores: Mapping[tuple[str, str, str, str, int], ScoreRecord],
    adjudications: list[AdjudicationRecord],
    *,
    trajectories: Mapping[tuple[str, str, str, str, int], TrajectoryRecord] | None = None,
    benchmark_version: str | None = None,
) -> tuple[dict[tuple[str, str, str, str, int], ScoreRecord], dict[str, Any]]:
    """Reconstruct effective ScoreRecords strictly from immutable originals + version-valid AI adjudications.

    - Never mutates original_verdict; preserves full change history.
    - Rejects stale/mismatched/legacy-manual receipts and never mixes new verdicts with old breakdowns (P1-02).
    """
    effective: dict[tuple[str, str, str, str, int], ScoreRecord] = {
        k: sc.model_copy(deep=True) for k, sc in scores.items()
    }

    applied_by_key: dict[tuple[str, str, str, str, int], AdjudicationRecord] = {}
    rejected_receipts: list[dict[str, Any]] = []
    unresolved_keys: set[tuple[str, str, str, str, int]] = set()

    for adj in adjudications:
        key = (adj.run_id, adj.batch, adj.task_id, adj.arm, adj.sample_index)
        if key not in effective:
            rejected_receipts.append({"record_id": adj.record_id, "reason": "unknown_task_key"})
            continue
        base_sc = scores[key]
        traj = trajectories.get(key) if trajectories is not None else None
        if trajectories is not None:
            ok, reason = _is_valid_ai_adjudication_for_task(
                adj, traj=traj, initial_score=base_sc, benchmark_version=benchmark_version
            )
        else:
            # Strict check even when caller didn't pass trajectories: reject legacy_manual & illegal P0/score
            ok = adj.decision_source in ("ai_agreement", "ai_arbitration") and adj.adjudicated_verdict in ("pass", "fail")
            reason = None if ok else ("unresolved_by_ai" if adj.decision_source == "ai_unresolved" else "invalid_or_legacy_receipt")

        cur = effective[key]
        if reason == "unresolved_by_ai":
            unresolved_keys.add(key)
            history = [
                *cur.adjudication_history,
                {
                    "previous_verdict": cur.final_verdict,
                    "adjudicated_verdict": "unresolved",
                    "decision_source": "ai_unresolved",
                    "reviewer": adj.reviewer,
                    "reason": adj.reason,
                    "reviewed_at": adj.reviewed_at,
                },
            ]
            effective[key] = cur.model_copy(
                update={
                    "p0_status": "unresolved",
                    "final_verdict": "unresolved",
                    "adjudication_history": history,
                    "reviewed_at": adj.reviewed_at,
                }
            )
            continue

        if not ok:
            rejected_receipts.append({"record_id": adj.record_id, "reason": reason})
            continue

        unresolved_keys.discard(key)
        prev_snapshot = {
            "previous_verdict": cur.final_verdict,
            "previous_final_score": cur.final_score,
            "previous_p0_status": cur.p0_status,
            "adjudicated_verdict": adj.adjudicated_verdict,
            "adjudicated_final_score": adj.adjudicated_final_score,
            "decision_source": adj.decision_source,
            "referenced_review_ids": list(adj.referenced_review_ids),
            "reviewer": adj.reviewer,
            "reason": adj.reason,
            "source": adj.source,
            "reviewed_at": adj.reviewed_at,
        }
        history = [*cur.adjudication_history, prev_snapshot]

        from .contracts import FailureAttribution

        new_attr = cur.failure_attribution
        if adj.adjudicated_verdict == "pass":
            new_attr = None
        elif adj.failure_primary_reason is not None:
            new_attr = FailureAttribution(
                primary_reason=adj.failure_primary_reason,
                evidence=adj.failure_evidence or adj.reason,
                secondary_reason=adj.failure_secondary_reason,
                first_divergence_stage=(cur.failure_attribution.first_divergence_stage if cur.failure_attribution else ""),
            )

        effective[key] = cur.model_copy(
            update={
                "p0_status": adj.adjudicated_p0_status or cur.p0_status,
                "p0_details": adj.adjudicated_p0_details if adj.adjudicated_p0_details is not None else cur.p0_details,
                "breakdown": adj.adjudicated_breakdown if adj.adjudicated_breakdown is not None else cur.breakdown,
                "raw_score": adj.adjudicated_raw_score if adj.adjudicated_raw_score is not None else cur.raw_score,
                "final_score": adj.adjudicated_final_score,
                "final_verdict": adj.adjudicated_verdict,
                "citations": adj.adjudicated_citations if adj.adjudicated_citations is not None else cur.citations,
                "failure_attribution": new_attr,
                "adjudication_history": history,
                "reviewed_at": adj.reviewed_at,
            }
        )
        applied_by_key[key] = adj

    spotcheck_total = 0
    spotcheck_agreed = 0
    dispute_total = 0
    dispute_overridden = 0
    arbitration_total = 0

    for key, adj in applied_by_key.items():
        orig_v = effective[key].original_verdict
        final_v = adj.adjudicated_verdict
        if adj.decision_source == "ai_arbitration":
            arbitration_total += 1
        if adj.source == "random_spotcheck":
            spotcheck_total += 1
            if orig_v == final_v:
                spotcheck_agreed += 1
        elif adj.source == "dispute":
            dispute_total += 1
            if orig_v != final_v:
                dispute_overridden += 1

    total_applied = len(applied_by_key)
    audit_summary = {
        "total_adjudicated_tasks": total_applied,
        "random_spotcheck_reviewed": spotcheck_total,
        "random_spotcheck_agreed": spotcheck_agreed,
        "random_spotcheck_agreement_rate": (
            round(spotcheck_agreed / spotcheck_total, 4) if spotcheck_total > 0 else None
        ),
        "dispute_reviewed": dispute_total,
        "dispute_overridden": dispute_overridden,
        "dispute_override_rate": (
            round(dispute_overridden / dispute_total, 4) if dispute_total > 0 else None
        ),
        "arbitration_count": arbitration_total,
        "arbitration_rate": round(arbitration_total / total_applied, 4) if total_applied > 0 else None,
        "unresolved_count": len(unresolved_keys),
        "rejected_receipt_count": len(rejected_receipts),
        "rejected_receipts_preview": rejected_receipts[:10],
        "same_model_note": "随机复审一致率反映同模型分阶段盲评稳定性，不可解释为真实人工准确率。",
    }
    return effective, audit_summary


def _format_evidence_locator(trajectory: TrajectoryRecord | None) -> str:
    if trajectory is None or not trajectory.actual_evidence:
        return "(无可见证据)"
    parts = []
    for item in trajectory.actual_evidence:
        excerpt = str(item.get("excerpt") or "").replace("\n", " ")[:120]
        parts.append(
            f"[{item.get('ref')}] post_id={item.get('post_id')} ({item.get('published_at') or '日期未知'}) "
            f"{item.get('title') or ''}: {excerpt}"
        )
    return " | ".join(parts)


def export_review_csv(
    *,
    journal: RunJournal,
    questions: Mapping[str, QuestionRecord],
    rubrics: Mapping[str, RubricRecord],
    seed: int = 20261226,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Export read-only inspection view CSV using stable 5-field review_ids (never used for verdict import)."""
    plan_res = plan_ai_review(journal=journal, rubrics=rubrics, seed=seed, config=config, write_plan=False)
    trajectories = journal.latest_trajectories()
    scores = journal.latest_scores()
    effective, _ = apply_adjudications(scores, journal.load_adjudications(), trajectories=trajectories)

    rows: list[dict[str, Any]] = []
    for item in plan_res["items"]:
        key = item.task_key_tuple()
        traj = trajectories.get(key)
        eff = effective.get(key)
        q = questions[item.task_id]
        r = rubrics[item.task_id]
        ctx_summary = json.dumps(q.context.model_dump(), ensure_ascii=False) if q.context is not None else ""
        rows.append(
            {
                "review_id": item.review_id,
                "review_source": item.source,
                "stratum": item.stratum,
                "dispute_reasons": "; ".join(item.dispute_reasons),
                "vertical": r.vertical,
                "scenario": r.scenario,
                "query": q.query,
                "context_summary": ctx_summary,
                "hard_constraints": "; ".join(r.hard_constraints),
                "expected_behavior": r.expected_behavior,
                "rubric": r.rubric,
                "rounds": traj.rounds if traj else 0,
                "evidence_locator": _format_evidence_locator(traj),
                "answer": traj.answer if traj else "",
                "content_fingerprint": item.content_fingerprint,
                "initial_score_fingerprint": item.initial_score_fingerprint,
                "ai_review_status": "adjudicated" if (eff and eff.reviewed_at) else "pending",
                "effective_verdict": eff.final_verdict if eff else "",
                "effective_final_score": "" if (eff is None or eff.final_score is None) else eff.final_score,
            }
        )

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=REVIEW_VIEW_CSV_FIELDS)
    writer.writeheader()
    writer.writerows(rows)
    journal.review_csv_path.parent.mkdir(parents=True, exist_ok=True)
    journal.review_csv_path.write_text("\ufeff" + buf.getvalue(), encoding="utf-8", newline="")
    return {
        "review_csv": str(journal.review_csv_path),
        "read_only": True,
        "exported_rows": len(rows),
        "dispute_count": plan_res["dispute_count"],
        "random_spotcheck_count": plan_res["random_spotcheck_count"],
        "shortage_notes": plan_res["shortage_notes"],
    }
