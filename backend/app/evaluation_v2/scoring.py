"""RaR three-tier ten-dimension V2 scoring, blind judge payload, dispute & failure attribution."""
from __future__ import annotations

import json
import re
import time
from typing import Any, Mapping, Sequence

from ..agent import check_refs
from ..grounding import canonical, compact, numbers
from ..llm import ModelError, validated
from ..retrieval import norm, tokens
from ..schemas import JudgeScore
from .contracts import (
    FailureAttribution,
    QuestionRecord,
    RubricRecord,
    ScoreRecord,
    TrajectoryRecord,
    load_eval_config,
    utc_now_iso,
)

FORBIDDEN_BLIND_JUDGE_KEYS = frozenset(
    {
        "arm",
        "arm_mode",
        "allowed_tools",
        "max_queries_per_round",
        "answer_model",
        "model",
        "run_id",
        "batch",
        "sample_index",
        "budget",
        "budget_limit_cny",
        "temperatures",
    }
)


def check_tools_and_budget(
    *,
    trajectory: TrajectoryRecord,
    rubric: RubricRecord,
    curated_ids: set[str] | None = None,
    valid_l3_leaves: set[str] | None = None,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministic Python P1 Tool Calling (10 pts) + P0 structural & arm policy checks."""
    cfg = config or load_eval_config()
    arm_cfg = cfg["arms"][trajectory.arm]
    budget = cfg["retrieval_budget"]

    max_rounds = int(budget["max_rounds"])
    max_calls_per_round = int(budget["max_tool_calls_per_round"])
    per_call_hits = int(budget["per_call_hits"])
    round_caps = list(budget["round_caps"])
    excerpt_chars = int(budget["excerpt_chars"])
    allowed_tools = set(arm_cfg["allowed_tools"])
    max_queries_per_round = arm_cfg.get("max_queries_per_round")
    curated_only = bool(arm_cfg.get("curated_only_evidence"))

    events = trajectory.events
    starts = [e for e in events if e.get("event") == "tool_start"]
    ends = [e for e in events if e.get("event") == "tool_end"]
    rounds = trajectory.rounds

    params_ok = True
    consistency_ok = True
    curated_only_ok = True
    single_query_ok = True
    notes: list[str] = []

    if rounds > max_rounds:
        params_ok = False
        notes.append(f"检索轮次超过上限 ({rounds} > {max_rounds})")

    per_round_calls: dict[int, int] = {}
    per_round_queries: dict[int, set[str]] = {}
    for ev in starts:
        r = int(ev.get("round", 0))
        per_round_calls[r] = per_round_calls.get(r, 0) + 1
        tool = ev.get("tool")
        if tool not in allowed_tools:
            params_ok = False
            notes.append(f"组别 {trajectory.arm} 调用了白名单外工具：{tool}")
        q = str(ev.get("query") or "").strip()
        if not 1 <= len(q) <= 500:
            params_ok = False
            notes.append(f"检索词长度异常 ({ev.get('call_id')})")
        q_key = re.sub(r"[\W_]", "", norm(q))
        if q_key:
            per_round_queries.setdefault(r, set()).add(q_key)
        tags = ev.get("tag_ids") or []
        if len(tags) > 3 or len(set(tags)) != len(tags):
            params_ok = False
            notes.append(f"叶标签数量或唯一性非法 ({ev.get('call_id')})")
        elif valid_l3_leaves is not None and valid_l3_leaves and not set(tags) <= valid_l3_leaves:
            params_ok = False
            notes.append(f"存在无效 V2 叶标签 ({ev.get('call_id')}): {sorted(set(tags) - valid_l3_leaves)}")

    if any(cnt > max_calls_per_round for cnt in per_round_calls.values()):
        params_ok = False
        notes.append(f"单轮工具调用超过 {max_calls_per_round} 次上限")

    if max_queries_per_round is not None:
        for r, qset in per_round_queries.items():
            if len(qset) > int(max_queries_per_round):
                params_ok = False
                single_query_ok = False
                notes.append(f"组别 {trajectory.arm} 第 {r} 轮子查询数超过单查询上限 ({len(qset)} > {max_queries_per_round})")

    for ev in ends:
        hits = ev.get("hits") or []
        if len(hits) > per_call_hits:
            consistency_ok = False
            notes.append(f"单次调用返回超过 {per_call_hits} 篇 ({ev.get('call_id')}: {len(hits)})")
        if curated_only and curated_ids is not None:
            for h in hits:
                pid = h.get("post_id")
                if pid and pid not in curated_ids:
                    curated_only_ok = False
                    consistency_ok = False
                    notes.append(f"B 组工具返回了非精选库帖子：{pid}")

    start_ids = [e.get("call_id") for e in starts]
    end_ids = [e.get("call_id") for e in ends]
    if len(set(start_ids)) != len(start_ids) or sorted(start_ids) != sorted(end_ids):
        consistency_ok = False
        notes.append("tool_start 与 tool_end 的 call_id 不一致")

    evidence = trajectory.actual_evidence
    post_ids = [s.get("post_id") for s in evidence]
    if len(set(post_ids)) != len(post_ids):
        consistency_ok = False
        notes.append("证据未按 post_id 去重")

    cap = round_caps[min(max(rounds, 1), len(round_caps)) - 1] if rounds > 0 else 0
    if rounds > 0 and len(evidence) > cap:
        consistency_ok = False
        notes.append(f"证据篇数超过预算 ({len(evidence)} > {cap})")
    if any(len(str(s.get("excerpt") or "")) > excerpt_chars for s in evidence):
        consistency_ok = False
        notes.append(f"存在超过 {excerpt_chars} 字的摘录")

    if curated_only and curated_ids is not None:
        non_curated = [str(s.get("post_id")) for s in evidence if s.get("post_id") not in curated_ids]
        if non_curated:
            curated_only_ok = False
            consistency_ok = False
            notes.append(f"B 组可见证据包含非精选库帖子：{non_curated}")

    r1_keys = per_round_queries.get(1, set())
    r2_keys = per_round_queries.get(2, set())
    if r1_keys.intersection(r2_keys):
        consistency_ok = False
        notes.append("第 2 轮重复执行了第 1 轮检索词")

    if rubric.allow_no_search and rounds == 0 and not starts and not evidence:
        params_ok = True
        consistency_ok = True
        curated_only_ok = True
        single_query_ok = True

    tool_params = 5 if params_ok else 0
    tool_consistency = 5 if consistency_ok else 0
    return {
        "tool_params": tool_params,
        "tool_consistency": tool_consistency,
        "tool_total": tool_params + tool_consistency,
        "max_two_rounds": rounds <= max_rounds,
        "curated_only_ok": curated_only_ok,
        "single_query_ok": single_query_ok,
        "notes": notes,
    }


def analyze_citations_v2(
    answer: str,
    evidence: list[dict[str, Any]],
    *,
    curated_only: bool = False,
    curated_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Count citation occurrences (not deduplicated) and verify curated-pool boundaries for arm B."""
    by_ref = {str(s["ref"]): s for s in evidence if "ref" in s}
    raw_refs = re.findall(r"\[([^\[\]\n]+)\]", answer or "")

    valid_occurrences: list[int] = []
    invalid_occurrences: list[str] = []
    out_of_curated_refs: list[str] = []

    for r in raw_refs:
        if r in by_ref:
            src = by_ref[r]
            if curated_only and curated_ids is not None and src.get("post_id") not in curated_ids:
                invalid_occurrences.append(r)
                out_of_curated_refs.append(f"{r}:{src.get('post_id')}")
            else:
                valid_occurrences.append(int(r))
        else:
            invalid_occurrences.append(r)

    ref_summary = check_refs(answer or "", evidence)
    return {
        "total_occurrences": len(raw_refs),
        "valid_occurrences": len(valid_occurrences),
        "invalid_occurrences": len(invalid_occurrences),
        "valid_unique": sorted(set(valid_occurrences)),
        "invalid_list": invalid_occurrences,
        "out_of_curated_refs": out_of_curated_refs,
        "no_fake_citation": len(invalid_occurrences) == 0,
        "missing_citation": ref_summary["missing"],
    }


def build_blinded_judge_payload_v2(
    *,
    question: QuestionRecord,
    rubric: RubricRecord,
    trajectory: TrajectoryRecord,
    cite_stats: Mapping[str, Any],
    corpus_posts: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build group-, model-, budget-, and sample-blinded judge input with separated reference posts."""
    queries_by_round: dict[str, list[str]] = {}
    for ev in trajectory.events:
        if ev.get("event") == "tool_start":
            r = str(int(ev.get("round", 1)))
            q = str(ev.get("query") or "")
            if q and q not in queries_by_round.setdefault(r, []):
                queries_by_round[r].append(q)

    visible_evidence = [
        {
            "ref": item["ref"],
            "title": item.get("title") or "无标题",
            "published_at": item.get("published_at") or "日期未知",
            "excerpt": item.get("excerpt") or "",
        }
        for item in trajectory.actual_evidence
    ]

    # Reference posts are provided separately with NO ref integers so judge never mistakes them
    # for evidence actually retrieved by the answering model.
    reference_evidence: list[dict[str, Any]] = []
    if corpus_posts is not None:
        for pid in rubric.reference_ids:
            post = corpus_posts.get(pid)
            if post:
                reference_evidence.append(
                    {
                        "title": post.get("title") or "无标题",
                        "published_at": post.get("published_at") or "日期未知",
                        "excerpt": str(post.get("text") or "")[:500],
                    }
                )

    check_events = [
        {
            "action": ev.get("action"),
            "gap": ev.get("gap", ""),
            "conflict": bool(ev.get("conflict", False)),
        }
        for ev in trajectory.events
        if ev.get("event") == "check"
    ]

    payload: dict[str, Any] = {
        "query": question.query,
        "as_of": trajectory.as_of,
        "snapshot": trajectory.snapshot,
        "vertical": rubric.vertical,
        "scenario": rubric.scenario,
        "hard_constraints": list(rubric.hard_constraints),
        "soft_preferences": list(rubric.soft_preferences),
        "expected_behavior": rubric.expected_behavior,
        "rubric": rubric.rubric,
        "required_facts": list(rubric.required_facts),
        "acceptable_alternatives": list(rubric.acceptable_alternatives),
        "evidence_spans": list(rubric.evidence_spans),
        "allow_no_search": rubric.allow_no_search,
        "allow_no_citation": rubric.allow_no_citation,
        "missing_facts_notes": rubric.missing_facts_notes,
        "clarification_impact": rubric.clarification_impact,
        "rounds": trajectory.rounds,
        "queries_by_round": queries_by_round,
        "check_decisions": check_events,
        "answer_kind": trajectory.kind,
        "valid_citation_occurrences": int(cite_stats["valid_occurrences"]),
        "evidence": visible_evidence,
        "reference_evidence": reference_evidence,
        "answer": trajectory.answer,
    }
    if question.context is not None:
        payload["context"] = question.context.model_dump()
    assert_judge_payload_blinded(payload)
    return payload


def assert_judge_payload_blinded(payload: Mapping[str, Any]) -> None:
    """Verify no arm label, tool library name, model name, budget, or sample index leaks to judge."""
    leaked_keys = sorted(set(payload.keys()).intersection(FORBIDDEN_BLIND_JUDGE_KEYS))
    if leaked_keys:
        raise ValueError(f"盲评输入包含禁止字段：{leaked_keys}")
    serialized = json.dumps(payload, ensure_ascii=False)
    for forbidden_tok in ("community_search", "tag_search", "deepseek-flash", "sample_index"):
        if forbidden_tok in serialized:
            raise ValueError(f"盲评输入泄露了内部标识：{forbidden_tok}")


def decide_verdict_v2(
    *,
    run_status: str,
    judge_status: str,
    no_fake_citation: bool,
    max_two_rounds: bool,
    curated_only_ok: bool,
    p0_hard_constraints: str,
    judge_needs_review: bool,
    raw_score: float | None,
    pass_threshold: float = 80.0,
) -> tuple[str, str, float | None]:
    """Pure RaR verdict decision function.

    Returns (p0_status, final_verdict, final_score).
    - Explicit P0 failure zeroes final_score (0.0) while preserving raw_score and breakdown.
    - Passing requires P0 pass AND raw_score >= 80.0.
    - Unresolvable uncertainty goes to needs_review (never conflated with honest refusal).
    """
    if run_status != "ok" or judge_status != "ok" or raw_score is None:
        return "error", "error", None

    if not no_fake_citation or not max_two_rounds or not curated_only_ok or p0_hard_constraints == "fail":
        return "fail", "fail", 0.0

    if p0_hard_constraints == "needs_review" or judge_needs_review:
        return "needs_review", "needs_review", round(float(raw_score), 2)

    score = round(float(raw_score), 2)
    if score >= pass_threshold:
        return "pass", "pass", score
    return "pass", "fail", score


def detect_record_disputes(
    *,
    p0_status: str,
    original_verdict: str,
    tool_eval: Mapping[str, Any],
    cite_stats: Mapping[str, Any],
    judged: JudgeScore,
    rubric: RubricRecord,
) -> list[str]:
    """Identify record-level disputes (judge unable to decide, or program vs judge contradiction)."""
    reasons: list[str] = []
    if original_verdict == "needs_review" or p0_status == "needs_review":
        reasons.append("裁判无法确定裁决(needs_review)")

    program_p0_fail = (
        not cite_stats["no_fake_citation"]
        or not tool_eval["max_two_rounds"]
        or not tool_eval["curated_only_ok"]
    )
    if program_p0_fail and judged.p0_hard_constraints == "pass":
        reasons.append("程序P0拦截与裁判P0通过矛盾")
    if not cite_stats["no_fake_citation"] and float(judged.citation_support) >= 20.0:
        reasons.append("存在无效/越界引用但裁判给引用支撑满分")
    if judged.supported_citations > int(cite_stats["valid_occurrences"]):
        reasons.append("裁判支撑引用次数超过有效引用出现总数")
    if judged.factual_without_citation and rubric.allow_no_citation and float(judged.citation_support) >= 20.0:
        reasons.append("裁判标记无引用事实主张却给引用满分")
    return reasons


def detect_batch_inconsistency_disputes(
    trajectories: Mapping[tuple[str, str, str, str, int], TrajectoryRecord],
    scores: Mapping[tuple[str, str, str, str, int], ScoreRecord],
) -> dict[tuple[str, str, str, str, int], list[str]]:
    """Flag records sharing identical evidence & normalized answer for the same task with opposite verdicts.

    Separates identical search-process contradictions from differing search-process cases (where P1 search
    scores can legitimately differ even when final answers match).
    """
    groups: dict[
        tuple[str, tuple[str, ...], str],
        list[tuple[tuple[str, str, str, str, int], str, tuple[int, tuple[str, ...]]]],
    ] = {}
    for key, score in scores.items():
        if score.status != "ok" or score.original_verdict not in ("pass", "fail"):
            continue
        traj = trajectories.get(key)
        if traj is None or traj.status != "ok":
            continue
        ev_sig = tuple(sorted(str(s.get("post_id") or "") for s in traj.actual_evidence))
        ans_sig = norm(traj.answer)
        q_sig = tuple(
            sorted(
                norm(str(e.get("query") or ""))
                for e in traj.events
                if e.get("event") == "tool_start" and e.get("query")
            )
        )
        search_sig = (int(traj.rounds), q_sig)
        groups.setdefault((score.task_id, ev_sig, ans_sig), []).append((key, score.original_verdict, search_sig))

    extra_disputes: dict[tuple[str, str, str, str, int], list[str]] = {}
    for items in groups.values():
        verdicts = {v for _, v, _ in items}
        if len(verdicts) > 1:
            search_sigs = {s for _, _, s in items}
            msg = (
                "相同依据、回答与检索过程却判定相反"
                if len(search_sigs) == 1
                else "相同依据与回答但判定相反（检索过程不同，需核查P1差异）"
            )
            for key, _, _ in items:
                extra_disputes.setdefault(key, []).append(msg)
    return extra_disputes


def _fact_covered_in_text(fact_text: str, target_text: str) -> bool:
    """Check whether a rejected fact's key entities/numbers are already covered in the final answer."""
    if not fact_text or not target_text:
        return False
    c_fact = compact(fact_text)
    c_target = compact(target_text)
    if len(c_fact) >= 6 and c_fact in c_target:
        return True
    fact_nums = numbers(fact_text)
    target_nums = numbers(target_text)
    fact_terms = [t for t in tokens(fact_text) if len(t) >= 2]
    if not fact_terms and not fact_nums:
        return False
    num_ok = not fact_nums or (fact_nums <= target_nums)
    if not fact_terms:
        return num_ok
    matched_terms = sum(1 for t in set(fact_terms) if t in canonical(target_text))
    overlap_ratio = matched_terms / max(1, len(set(fact_terms)))
    return bool(num_ok and overlap_ratio >= 0.5)


def _evidence_contains_rubric_spans(rubric: RubricRecord, actual_evidence: list[dict[str, Any]]) -> bool:
    """Verify whether retrieved excerpts actually contain rubric evidence spans or key required facts."""
    if not actual_evidence:
        return False
    ex_blob = compact(" ".join(f"{s.get('title', '')} {s.get('excerpt', '')}" for s in actual_evidence))
    if rubric.evidence_spans:
        hits = sum(1 for sp in rubric.evidence_spans if len(compact(sp)) >= 4 and compact(sp) in ex_blob)
        if hits > 0:
            return True
    if rubric.required_facts:
        for rf in rubric.required_facts:
            if _fact_covered_in_text(rf, ex_blob):
                return True
    return False


def infer_failure_attribution(
    *,
    trajectory: TrajectoryRecord,
    rubric: RubricRecord,
    tool_eval: Mapping[str, Any],
    cite_stats: Mapping[str, Any],
    breakdown: Mapping[str, Any] | None,
    verdict: str,
    rationale: str = "",
) -> FailureAttribution | None:
    """Assign conservative evidence-backed primary failure reason in plan order, or unattributed (P2-02)."""
    if verdict != "fail":
        return None
    if trajectory.status != "ok":
        return FailureAttribution(
            primary_reason="unattributed",
            evidence=f"运行异常：{trajectory.status} ({trajectory.error_message or '未知'})",
            first_divergence_stage="runtime",
        )

    bd = breakdown or {}
    retrieved_ids = {str(s.get("post_id")) for s in trajectory.actual_evidence if s.get("post_id")}
    ref_ids = set(rubric.reference_ids) | set(rubric.alternative_reference_ids)
    diag = trajectory.eval_diagnostics or {}
    rejected_facts = diag.get("rejected_facts") or []
    accepted_facts = diag.get("accepted_facts") or []

    # 1. Query decomposition
    if not tool_eval.get("single_query_ok", True) or (
        trajectory.rounds > 0 and float(bd.get("query_relevance", 15)) == 0.0
    ):
        return FailureAttribution(
            primary_reason="query_decomposition",
            evidence="首轮或补查查询相关性为 0 或违背查询拆解约束",
            first_divergence_stage="plan",
        )

    # 2. Retrieval miss
    if ref_ids and not retrieved_ids.intersection(ref_ids) and not rubric.allow_no_search:
        return FailureAttribution(
            primary_reason="retrieval_miss",
            evidence=f"可见证据未命中任何参考帖（参考帖={sorted(ref_ids)}，实际命中={sorted(retrieved_ids)[:4]}）",
            first_divergence_stage="retrieve",
        )

    # 3. Follow-up or stop timing
    if float(bd.get("stop_timing", 5)) == 0.0 or not tool_eval.get("max_two_rounds", True):
        return FailureAttribution(
            primary_reason="followup_or_stop_timing",
            evidence="补查或停止时机得分为 0 或超出两轮检索上限",
            first_divergence_stage="check",
        )

    # 4. Verify false drop (P2-02): must prove fact came from a retrieved ref post, was rejected at verify_v2,
    # AND is genuinely absent from the final answer (not covered via paraphrase/other fact like T12/A!).
    ref_post_refs = {
        int(s["ref"])
        for s in trajectory.actual_evidence
        if s.get("post_id") in ref_ids and "ref" in s
    }
    truly_missing_dropped = [
        item
        for item in rejected_facts
        if item.get("stage") == "semantic"
        and (not ref_post_refs or item.get("ref") in ref_post_refs)
        and not _fact_covered_in_text(str(item.get("text") or ""), trajectory.answer)
    ]
    if truly_missing_dropped and float(bd.get("need_satisfaction", 20)) < 20.0:
        sample = truly_missing_dropped[0]
        sample_txt = str(sample.get("text") or "")[:60]
        # Require either no accepted facts or alignment with rubric required_facts / judge rationale
        rubric_blob = " ".join(rubric.required_facts) + " " + rubric.rubric + " " + rationale
        if not accepted_facts or _fact_covered_in_text(sample_txt, rubric_blob):
            return FailureAttribution(
                primary_reason="verify_false_drop",
                evidence=f"事实核验误删有效证据事实且最终回答未覆盖：{sample_txt}",
                first_divergence_stage="verify_v2",
            )

    # 5. Citation error
    if (
        not cite_stats.get("no_fake_citation", True)
        or bool(cite_stats.get("out_of_curated_refs"))
        or (float(bd.get("citation_support", 20)) == 0.0 and bool(trajectory.actual_evidence))
    ):
        return FailureAttribution(
            primary_reason="citation_error",
            evidence=f"无效/越界引用={cite_stats.get('invalid_list')}，引用支撑分={bd.get('citation_support')}",
            first_divergence_stage="compose_v2",
        )

    # 6. Comprehension or compose (P2-02): require evidence that rubric spans/facts were actually present
    # in the retrieved excerpts (ruling out excerpt truncation or missing secondary posts!).
    if (
        ref_ids
        and retrieved_ids.intersection(ref_ids)
        and accepted_facts
        and _evidence_contains_rubric_spans(rubric, trajectory.actual_evidence)
    ):
        missing_refs = sorted(set(rubric.reference_ids) - retrieved_ids)
        if rubric.scenario == "conflict" and missing_refs:
            return FailureAttribution(
                primary_reason="retrieval_miss",
                evidence=f"冲突题仅召回单侧证据，缺失对立参考帖：{missing_refs}",
                first_divergence_stage="retrieve",
            )
        return FailureAttribution(
            primary_reason="comprehension_or_compose",
            evidence="可见摘录已包含题目关键证据片段且存在核验通过事实，但最终回答仍未满足细则或违反硬约束",
            first_divergence_stage="compose_v2",
        )

    return FailureAttribution(
        primary_reason="unattributed",
        evidence="现有轨迹证据不足以唯一确定失败环节（可能为摘录截断、次要帖未召回或复合因素），保留待归因",
        first_divergence_stage="",
    )


def compute_score_from_semantic(
    *,
    trajectory: TrajectoryRecord,
    rubric: RubricRecord,
    semantic_input: JudgeScore | Mapping[str, Any],
    curated_ids: set[str] | None = None,
    valid_l3_leaves: set[str] | None = None,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Single canonical RaR scoring entry shared by initial judge, AI blind review, and AI arbitration (P1-02).

    Re-runs all deterministic Python tool/budget/citation checks so deterministic P0 failures can never
    be overridden by any LLM judge or reviewer.
    """
    cfg = config or load_eval_config()
    arm_cfg = cfg["arms"][trajectory.arm]
    pass_threshold = float(cfg["scoring"]["pass_threshold"])

    judged = (
        semantic_input
        if isinstance(semantic_input, JudgeScore)
        else JudgeScore.model_validate(semantic_input)
    )
    tool_eval = check_tools_and_budget(
        trajectory=trajectory,
        rubric=rubric,
        curated_ids=curated_ids,
        valid_l3_leaves=valid_l3_leaves,
        config=cfg,
    )
    cite_stats = analyze_citations_v2(
        trajectory.answer,
        trajectory.actual_evidence,
        curated_only=bool(arm_cfg.get("curated_only_evidence")),
        curated_ids=curated_ids,
    )

    supported_bounded = min(int(judged.supported_citations), int(cite_stats["valid_occurrences"]))
    p1_tool = float(tool_eval["tool_total"])
    p1_search = float(judged.query_relevance + judged.demand_coverage + judged.stop_timing)
    p2_answer = float(
        judged.need_satisfaction
        + judged.citation_support
        + judged.actionability
        + judged.clarity
        + judged.timeliness
    )
    raw_score = round(p1_tool + p1_search + p2_answer, 2)

    p0_status, verdict, final_score = decide_verdict_v2(
        run_status="ok" if trajectory.status == "ok" else trajectory.status,
        judge_status="ok",
        no_fake_citation=bool(cite_stats["no_fake_citation"]),
        max_two_rounds=bool(tool_eval["max_two_rounds"]),
        curated_only_ok=bool(tool_eval["curated_only_ok"]),
        p0_hard_constraints=judged.p0_hard_constraints,
        judge_needs_review=judged.needs_review,
        raw_score=raw_score,
        pass_threshold=pass_threshold,
    )
    disputes = detect_record_disputes(
        p0_status=p0_status,
        original_verdict=verdict,
        tool_eval=tool_eval,
        cite_stats=cite_stats,
        judged=judged,
        rubric=rubric,
    )
    breakdown = {
        "p1_tool_total": p1_tool,
        "tool_params": tool_eval["tool_params"],
        "tool_consistency": tool_eval["tool_consistency"],
        "tool_notes": list(tool_eval["notes"]),
        "p1_search_total": p1_search,
        "query_relevance": float(judged.query_relevance),
        "demand_coverage": float(judged.demand_coverage),
        "stop_timing": float(judged.stop_timing),
        "p2_answer_total": p2_answer,
        "need_satisfaction": float(judged.need_satisfaction),
        "citation_support": float(judged.citation_support),
        "actionability": float(judged.actionability),
        "clarity": float(judged.clarity),
        "timeliness": float(judged.timeliness),
    }
    citations_out = {
        **cite_stats,
        "supported_occurrences": supported_bounded,
        "factual_without_citation": bool(judged.factual_without_citation),
    }
    attribution = infer_failure_attribution(
        trajectory=trajectory,
        rubric=rubric,
        tool_eval=tool_eval,
        cite_stats=cite_stats,
        breakdown=breakdown,
        verdict=verdict,
        rationale=judged.rationale,
    )
    return {
        "judged": judged,
        "tool_eval": tool_eval,
        "p0_status": p0_status,
        "p0_details": {
            "no_fake_citation": bool(cite_stats["no_fake_citation"]),
            "max_two_rounds": bool(tool_eval["max_two_rounds"]),
            "curated_only_ok": bool(tool_eval["curated_only_ok"]),
            "hard_constraints": judged.p0_hard_constraints,
            "reason": judged.p0_reason,
        },
        "breakdown": breakdown,
        "raw_score": raw_score,
        "final_score": final_score,
        "verdict": verdict,
        "disputes": disputes,
        "citations": citations_out,
        "failure_attribution": attribution,
    }


async def evaluate_trajectory(
    *,
    question: QuestionRecord,
    rubric: RubricRecord,
    trajectory: TrajectoryRecord,
    judge_client,
    corpus_posts: Mapping[str, Mapping[str, Any]] | None = None,
    curated_ids: set[str] | None = None,
    valid_l3_leaves: set[str] | None = None,
    config: Mapping[str, Any] | None = None,
    attempt: int = 1,
    judge_mode: str = "mock",
    judge_model: str = "deepseek-flash",
) -> ScoreRecord:
    """Run deterministic Python checks + blind LLM judge for one trajectory."""
    cfg = config or load_eval_config()
    arm_cfg = cfg["arms"][trajectory.arm]
    rubric_version = str(cfg.get("rubric_version", "rar-v2.0"))
    pass_threshold = float(cfg["scoring"]["pass_threshold"])
    now = utc_now_iso()

    if trajectory.status != "ok":
        return ScoreRecord(
            run_id=trajectory.run_id,
            batch=trajectory.batch,
            task_id=trajectory.task_id,
            arm=trajectory.arm,
            sample_index=trajectory.sample_index,
            attempt=attempt,
            rubric_version=rubric_version,
            judge_mode=judge_mode,  # type: ignore[arg-type]
            judge_model=judge_model,
            status="run_error",
            p0_status="error",
            p0_details={"run_status": trajectory.status, "error": trajectory.error_message},
            breakdown=None,
            raw_score=None,
            final_score=None,
            original_verdict="error",
            final_verdict="error",
            dispute_reasons=[],
            citations=None,
            rationale=f"答题阶段失败：{trajectory.error_message or trajectory.status}",
            judge_usage=[],
            judge_elapsed_ms=0,
            user_wait_ms=trajectory.user_wait_ms,
            total_elapsed_ms=trajectory.user_wait_ms,
            failure_attribution=FailureAttribution(
                primary_reason="unattributed",
                evidence=f"答题运行异常：{trajectory.status}",
                first_divergence_stage="runtime",
            ),
            adjudication_history=[],
            reviewed_at=None,
            recorded_at=now,
        )

    tool_eval = check_tools_and_budget(
        trajectory=trajectory,
        rubric=rubric,
        curated_ids=curated_ids,
        valid_l3_leaves=valid_l3_leaves,
        config=cfg,
    )
    cite_stats = analyze_citations_v2(
        trajectory.answer,
        trajectory.actual_evidence,
        curated_only=bool(arm_cfg.get("curated_only_evidence")),
        curated_ids=curated_ids,
    )
    payload = build_blinded_judge_payload_v2(
        question=question,
        rubric=rubric,
        trajectory=trajectory,
        cite_stats=cite_stats,
        corpus_posts=corpus_posts,
    )

    usage_before = len(judge_client.usage) if judge_client is not None else 0
    t_judge = time.monotonic()
    try:
        judged = await validated(judge_client, "judge_v2", payload, JudgeScore, max_attempts=3)
        judge_elapsed_ms = int((time.monotonic() - t_judge) * 1000)
        judge_usage = list(judge_client.usage[usage_before:])
    except (ModelError, Exception) as exc:
        judge_elapsed_ms = int((time.monotonic() - t_judge) * 1000)
        judge_usage = list(judge_client.usage[usage_before:]) if judge_client is not None else []
        return ScoreRecord(
            run_id=trajectory.run_id,
            batch=trajectory.batch,
            task_id=trajectory.task_id,
            arm=trajectory.arm,
            sample_index=trajectory.sample_index,
            attempt=attempt,
            rubric_version=rubric_version,
            judge_mode=judge_mode,  # type: ignore[arg-type]
            judge_model=judge_model,
            status="score_error",
            p0_status="error",
            p0_details={"judge_error": str(exc)},
            breakdown=None,
            raw_score=None,
            final_score=None,
            original_verdict="error",
            final_verdict="error",
            dispute_reasons=[],
            citations=cite_stats,
            rationale=f"裁判评分失败：{exc}",
            judge_usage=judge_usage,
            judge_elapsed_ms=judge_elapsed_ms,
            user_wait_ms=trajectory.user_wait_ms,
            total_elapsed_ms=trajectory.user_wait_ms + judge_elapsed_ms,
            failure_attribution=None,
            adjudication_history=[],
            reviewed_at=None,
            recorded_at=now,
        )

    computed = compute_score_from_semantic(
        trajectory=trajectory,
        rubric=rubric,
        semantic_input=judged,
        curated_ids=curated_ids,
        valid_l3_leaves=valid_l3_leaves,
        config=cfg,
    )

    return ScoreRecord(
        run_id=trajectory.run_id,
        batch=trajectory.batch,
        task_id=trajectory.task_id,
        arm=trajectory.arm,
        sample_index=trajectory.sample_index,
        attempt=attempt,
        rubric_version=rubric_version,
        judge_mode=judge_mode,  # type: ignore[arg-type]
        judge_model=judge_model,
        status="ok",
        p0_status=computed["p0_status"],  # type: ignore[arg-type]
        p0_details=computed["p0_details"],
        breakdown=computed["breakdown"],
        raw_score=computed["raw_score"],
        final_score=computed["final_score"],
        original_verdict=computed["verdict"],  # type: ignore[arg-type]
        final_verdict=computed["verdict"],  # type: ignore[arg-type]
        dispute_reasons=computed["disputes"],
        citations=computed["citations"],
        rationale=judged.rationale,
        judge_usage=judge_usage,
        judge_elapsed_ms=judge_elapsed_ms,
        user_wait_ms=trajectory.user_wait_ms,
        total_elapsed_ms=trajectory.user_wait_ms + judge_elapsed_ms,
        failure_attribution=computed["failure_attribution"],
        adjudication_history=[],
        reviewed_at=None,
        recorded_at=now,
    )
