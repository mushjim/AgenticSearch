"""Stage 5 benchmark management: historical dedup, programmatic checks, append-only AI audit, and evidence-derived freeze (P2-05)."""
from __future__ import annotations

import csv
import io
import json
from pathlib import Path
import random
from typing import Any, Callable, Mapping, Sequence
import uuid

from ..grounding import compact
from ..llm import BudgetExceededError, DeepSeek, ModelError, validated
from ..prompts import PROMPT_VERSIONS
from ..retrieval import norm
from ..schemas import ROOT
from ..store import Corpus, digest, read_lines, save
from .contracts import (
    BenchmarkAIAuditRecord,
    BenchmarkAuditLLMOutput,
    BenchmarkManifest,
    QuestionRecord,
    RubricRecord,
    SCENARIO_ORDER,
    VERTICAL_ORDER,
    assert_answer_payload_isolated,
    load_eval_config,
    question_content_sha256,
    rubric_content_sha256,
    utc_now_iso,
    validate_question_rubric_alignment,
)
from .journal import (
    BudgetGuard,
    PerRequestBudgetHook,
    append_jsonl,
    build_usage_ledger_entries,
    read_jsonl_optional,
)
from .runner import MockV2Transport

HISTORICAL_SOURCES: tuple[tuple[str, Path], ...] = (
    ("dev_cases", ROOT / "config/dev_cases.json"),
    ("v1_benchmark", ROOT / "config/benchmark.json"),
    ("v2_retrieval_rewrites", ROOT / "config/retrieval_cases_v2.json"),
    ("v2_live_36_cases", ROOT / "runs/v2/live-verified-20261226/cases.json"),
)


def _char_bigrams(text: str) -> set[str]:
    clean = "".join(ch for ch in norm(text) if not ch.isspace())
    if len(clean) < 2:
        return {clean} if clean else set()
    return {clean[i : i + 2] for i in range(len(clean) - 1)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def load_historical_exclusions(
    sources: Sequence[tuple[str, Path]] = HISTORICAL_SOURCES,
) -> list[dict[str, Any]]:
    """Load all existing dev, V1, V2 retrieval, and V2 36-case queries for overlap exclusion."""
    items: list[dict[str, Any]] = []
    for source_name, path in sources:
        if not path.exists():
            continue
        raw = json.loads(path.read_text(encoding="utf-8"))
        if source_name == "v2_retrieval_rewrites" and isinstance(raw, dict):
            for vertical, group in (raw.get("rewrites") or {}).items():
                for rec_id, query in group.items():
                    items.append(
                        {
                            "source": source_name,
                            "source_id": f"{vertical}:{rec_id}",
                            "query": str(query),
                            "normalized": norm(str(query)),
                        }
                    )
        elif isinstance(raw, list):
            for row in raw:
                q = row.get("query")
                if not q:
                    continue
                items.append(
                    {
                        "source": source_name,
                        "source_id": str(row.get("task_id") or row.get("id") or ""),
                        "query": str(q),
                        "normalized": norm(str(q)),
                    }
                )
    return items


def find_near_duplicate(
    query: str,
    pool: Sequence[Mapping[str, Any]],
    *,
    jaccard_threshold: float = 0.72,
    ignore_id: str | None = None,
) -> dict[str, Any] | None:
    """Detect exact normalized match or high char-bigram Jaccard similarity."""
    q_norm = norm(query)
    q_bg = _char_bigrams(query)
    best: dict[str, Any] | None = None
    best_sim = 0.0
    for item in pool:
        sid = str(item.get("source_id") or item.get("task_id") or "")
        if ignore_id is not None and sid == ignore_id:
            continue
        other_norm = str(item.get("normalized") or norm(str(item.get("query") or "")))
        if q_norm == other_norm:
            return {"match_type": "exact", "similarity": 1.0, "matched": item}
        sim = _jaccard(q_bg, _char_bigrams(other_norm))
        if sim >= jaccard_threshold and sim > best_sim:
            best_sim = sim
            best = {"match_type": "near_duplicate", "similarity": round(sim, 4), "matched": item}
    return best


def select_benchmark_spotcheck_ids(
    rubrics: Sequence[RubricRecord],
    *,
    exclude_ids: set[str] | None = None,
    seed: int = 20261226,
) -> tuple[list[str], list[str]]:
    """Select 1 random non-disputed question per (vertical, scenario) cell -> 20 items (5/vertical)."""
    rng = random.Random(seed)
    excluded = exclude_ids or set()
    selected: list[str] = []
    shortages: list[str] = []
    for vertical in VERTICAL_ORDER:
        for scenario in SCENARIO_ORDER:
            pool = [
                r.task_id
                for r in rubrics
                if r.vertical == vertical and r.scenario == scenario and r.task_id not in excluded
            ]
            if not pool:
                shortages.append(f"{vertical}/{scenario}:无合格无争议题可抽")
                continue
            rng.shuffle(pool)
            selected.append(pool[0])
    return selected, shortages


def select_benchmark_human_spotcheck(rubrics: Sequence[RubricRecord], *, seed: int = 20261226) -> list[str]:
    """Backward-compatible alias returning the 20 stratified spotcheck task IDs."""
    ids, _ = select_benchmark_spotcheck_ids(rubrics, seed=seed)
    return ids


def load_benchmark_ai_audit_log(benchmark_dir: Path) -> list[BenchmarkAIAuditRecord]:
    """Load strictly valid append-only AI audit records; legacy records lacking evidence are ignored."""
    path = Path(benchmark_dir) / "ai_audit.jsonl"
    valid: list[BenchmarkAIAuditRecord] = []
    for row in read_jsonl_optional(path):
        try:
            rec = BenchmarkAIAuditRecord.model_validate(row)
            if rec.evidence_locations and rec.clause_checks:
                valid.append(rec)
        except Exception:
            continue
    return valid


def summarize_benchmark_ai_audit(
    *,
    benchmark_dir: Path,
    questions: Sequence[QuestionRecord],
    rubrics: Sequence[RubricRecord],
    seed: int = 20261226,
) -> dict[str, Any]:
    """Derive per-question AI initial audit & 20-item AI second-pass spotcheck status from ai_audit.jsonl."""
    q_sha_by_id = {q.task_id: question_content_sha256(q) for q in questions}
    r_sha_by_id = {r.task_id: rubric_content_sha256(r) for r in rubrics}
    records = load_benchmark_ai_audit_log(benchmark_dir)

    latest_by_stage: dict[tuple[str, str], BenchmarkAIAuditRecord] = {}
    stale_count = 0
    for rec in records:
        if rec.task_id not in q_sha_by_id:
            stale_count += 1
            continue
        if rec.question_sha256 != q_sha_by_id[rec.task_id] or rec.rubric_sha256 != r_sha_by_id[rec.task_id]:
            stale_count += 1
            continue
        latest_by_stage[(rec.task_id, rec.stage)] = rec

    initial_pass = {
        tid
        for tid in q_sha_by_id
        if (tid, "initial_ai_audit") in latest_by_stage
        and latest_by_stage[(tid, "initial_ai_audit")].verdict == "pass"
    }
    disputed_or_revise = {
        tid
        for tid in q_sha_by_id
        if (tid, "initial_ai_audit") in latest_by_stage
        and latest_by_stage[(tid, "initial_ai_audit")].verdict in ("dispute", "revise")
    }
    dispute_resolved = {
        tid
        for tid in disputed_or_revise
        if (tid, "dispute_ai_review") in latest_by_stage
        and latest_by_stage[(tid, "dispute_ai_review")].verdict == "pass"
    }
    unresolved_disputes = sorted(disputed_or_revise - dispute_resolved)

    spotcheck_ids, spotcheck_shortages = select_benchmark_spotcheck_ids(
        rubrics, exclude_ids=disputed_or_revise, seed=seed
    )
    spotcheck_pass = {
        tid
        for tid in spotcheck_ids
        if (tid, "spotcheck_ai_review") in latest_by_stage
        and latest_by_stage[(tid, "spotcheck_ai_review")].verdict == "pass"
    }

    missing_initial = sorted(set(q_sha_by_id) - initial_pass - dispute_resolved)
    missing_spotcheck = sorted(set(spotcheck_ids) - spotcheck_pass)

    return {
        "total_questions": len(questions),
        "initial_pass_count": len(initial_pass | dispute_resolved),
        "missing_initial_ids": missing_initial,
        "disputed_ids": sorted(disputed_or_revise),
        "unresolved_dispute_ids": unresolved_disputes,
        "spotcheck_target_ids": spotcheck_ids,
        "spotcheck_pass_count": len(spotcheck_pass),
        "missing_spotcheck_ids": missing_spotcheck,
        "spotcheck_shortages": spotcheck_shortages,
        "stale_audit_records": stale_count,
        "latest_by_stage": latest_by_stage,
        "ai_audit_ready_for_freeze": (
            len(missing_initial) == 0
            and len(unresolved_disputes) == 0
            and len(spotcheck_shortages) == 0
            and len(spotcheck_ids) == 20
            and len(missing_spotcheck) == 0
        ),
    }


def audit_benchmark_dir(
    benchmark_dir: Path,
    corpus: Corpus,
    *,
    require_full_100: bool = False,
    historical_items: list[dict[str, Any]] | None = None,
    config: Mapping[str, Any] | None = None,
    write_outputs: bool = True,
    seed: int = 20261226,
) -> dict[str, Any]:
    """Programmatically audit format, IDs, verbatim evidence spans, overlap, and isolation.

    Writes `program_audit.jsonl` separately and derives read-only `audit.csv` by joining existing
    `ai_audit.jsonl` without ever erasing or blanking AI audit evidence (P2-05).
    """
    folder = Path(benchmark_dir)
    q_path = folder / "questions.jsonl"
    r_path = folder / "rubrics.jsonl"
    if not q_path.exists() or not r_path.exists():
        raise FileNotFoundError(f"题库目录缺少 questions.jsonl 或 rubrics.jsonl：{folder}")

    questions = [QuestionRecord.model_validate(row) for row in read_lines(q_path)]
    rubrics = [RubricRecord.model_validate(row) for row in read_lines(r_path)]
    alignment = validate_question_rubric_alignment(
        questions,
        rubrics,
        require_full_100=require_full_100,
        corpus_posts=corpus.posts,
        config=dict(config) if config else None,
    )

    hist = historical_items if historical_items is not None else load_historical_exclusions()
    r_by_id = {r.task_id: r for r in rubrics}
    internal_pool = [{"task_id": q.task_id, "query": q.query, "normalized": norm(q.query)} for q in questions]

    ai_summary = summarize_benchmark_ai_audit(
        benchmark_dir=folder, questions=questions, rubrics=rubrics, seed=seed
    )
    latest_ai = ai_summary["latest_by_stage"]
    spotcheck_ids = set(ai_summary["spotcheck_target_ids"])

    program_rows: list[dict[str, Any]] = []
    csv_rows: list[dict[str, Any]] = []
    error_count = 0
    warning_count = 0

    for q in questions:
        r = r_by_id[q.task_id]
        issues: list[str] = []
        warnings: list[str] = []

        try:
            assert_answer_payload_isolated(q.model_dump(), r)
        except ValueError as exc:
            issues.append(str(exc))

        hist_hit = find_near_duplicate(q.query, hist)
        if hist_hit is not None:
            m = hist_hit["matched"]
            issues.append(
                f"与历史题重复({hist_hit['match_type']}, sim={hist_hit['similarity']}): {m['source']}:{m['source_id']}"
            )

        int_hit = find_near_duplicate(q.query, internal_pool, ignore_id=q.task_id)
        if int_hit is not None:
            m = int_hit["matched"]
            issues.append(
                f"与题库内其他题目重复({int_hit['match_type']}, sim={int_hit['similarity']}): {m['task_id']}"
            )

        ref_texts = []
        for pid in (*r.reference_ids, *r.alternative_reference_ids):
            post = corpus.posts.get(pid)
            if post is None:
                issues.append(f"参考帖不存在：{pid}")
            else:
                ref_texts.append(compact(f"{post.get('title', '')} {post.get('text', '')}"))
                if post.get("vertical") != r.vertical and pid in r.reference_ids:
                    warnings.append(f"主参考帖 {pid} 垂类({post.get('vertical')})与题目主垂类({r.vertical})不同")

        for span in r.evidence_spans:
            c_span = compact(span)
            if len(c_span) < 4:
                issues.append(f"evidence_span 过短：{span!r}")
            elif ref_texts and not any(c_span in body for body in ref_texts):
                issues.append(f"evidence_span 未在参考帖中逐字出现：{span[:40]}")

        if r.scenario in ("multi_constraint", "follow_up", "conflict") and not r.reference_ids:
            issues.append(f"{r.scenario} 题目缺少 reference_ids")
        if r.scenario == "conflict" and len(r.reference_ids) < 2 and len(r.evidence_spans) < 2:
            warnings.append("conflict 题目建议核实两条可比冲突证据片段")
        if r.scenario == "insufficient" and not r.allow_no_citation:
            warnings.append("insufficient 题目通常应设置 allow_no_citation=true")
        if r.scenario == "clarify" and not r.allow_no_search:
            warnings.append("clarify 题目通常应设置 allow_no_search=true")

        status = "fail" if issues else ("warn" if warnings else "pass")
        if issues:
            error_count += 1
        elif warnings:
            warning_count += 1

        program_rows.append(
            {
                "task_id": q.task_id,
                "question_sha256": question_content_sha256(q),
                "rubric_sha256": rubric_content_sha256(r),
                "program_status": status,
                "issues": issues,
                "warnings": warnings,
                "checked_at": utc_now_iso(),
            }
        )

        init_ai = latest_ai.get((q.task_id, "initial_ai_audit"))
        spot_ai = latest_ai.get((q.task_id, "spotcheck_ai_review"))
        csv_rows.append(
            {
                "task_id": q.task_id,
                "vertical": r.vertical,
                "scenario": r.scenario,
                "origin": r.origin,
                "program_status": status,
                "program_issues": "; ".join(issues),
                "program_warnings": "; ".join(warnings),
                "ai_initial_verdict": init_ai.verdict if init_ai else "pending",
                "ai_initial_model": init_ai.model if init_ai else "",
                "ai_initial_evidence": " | ".join(init_ai.evidence_locations) if init_ai else "",
                "ai_spotcheck_selected": "yes" if q.task_id in spotcheck_ids else "no",
                "ai_spotcheck_verdict": spot_ai.verdict if spot_ai else ("pending" if q.task_id in spotcheck_ids else ""),
                "ai_rationale": (spot_ai.rationale if spot_ai else (init_ai.rationale if init_ai else "")),
            }
        )

    if write_outputs:
        save(folder / "exclusions.jsonl", hist, lines=True)
        save(folder / "program_audit.jsonl", program_rows, lines=True)
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=list(csv_rows[0].keys()))
        writer.writeheader()
        writer.writerows(csv_rows)
        (folder / "audit.csv").write_text("\ufeff" + buf.getvalue(), encoding="utf-8", newline="")

    return {
        "benchmark_dir": str(folder),
        "total_questions": alignment["total_questions"],
        "vertical_counts": alignment["vertical_counts"],
        "scenario_counts": alignment["scenario_counts"],
        "origin_counts": alignment["origin_counts"],
        "error_count": error_count,
        "warning_count": warning_count,
        "spotcheck_ids": sorted(spotcheck_ids),
        "audit_passed": error_count == 0,
        "ai_audit_summary": {k: v for k, v in ai_summary.items() if k != "latest_by_stage"},
    }


async def run_benchmark_ai_audit(
    *,
    benchmark_dir: Path,
    corpus: Corpus,
    config: Mapping[str, Any] | None = None,
    mode: str = "offline",
    seed: int = 20261226,
    budget_limit_cny: float | None = None,
    client_factory: Callable[[str, str], DeepSeek] | None = None,
    mock_overrides: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run append-only AI initial audit (all questions) + 20-item stratified blind AI second-pass review (P2-05)."""
    if mode not in ("offline", "live"):
        raise ValueError(f"无效模式：{mode}")
    if mode == "live" and budget_limit_cny is None:
        raise ValueError("在线题库 AI 审核必须显式指定 --budget-limit-cny。")

    cfg = dict(config) if config else load_eval_config()
    folder = Path(benchmark_dir)
    questions = [QuestionRecord.model_validate(row) for row in read_lines(folder / "questions.jsonl")]
    rubrics = [RubricRecord.model_validate(row) for row in read_lines(folder / "rubrics.jsonl")]
    q_by_id = {q.task_id: q for q in questions}
    r_by_id = {r.task_id: r for r in rubrics}

    audit_log_path = folder / "ai_audit.jsonl"
    usage_path = folder / "audit_usage.jsonl"
    pricing = dict(cfg["runtime"]["pricing_cny_per_1m"])
    model_name = str(cfg["judge_model"])
    prompt_ver = PROMPT_VERSIONS["benchmark_audit_v2"]

    budget_guard = BudgetGuard(
        budget_limit_cny=budget_limit_cny,
        pricing=pricing,
        consecutive_infra_limit=int(cfg["runtime"].get("consecutive_infra_error_limit", 5)),
        pause_on_unknown_cost=(mode == "live" or budget_limit_cny is not None),
    )
    budget_hook = PerRequestBudgetHook(budget_guard)

    def _make_client(tid: str, stage: str) -> DeepSeek:
        if client_factory is not None:
            c = client_factory(tid, stage)
            if getattr(c, "_request_budget_hook", None) is None:
                c._request_budget_hook = budget_hook
            return c
        if mode == "live":
            return DeepSeek.configured(
                model=model_name,
                stage_temperatures={"benchmark_audit_v2": 0},
                network_retries=1,
                request_budget_hook=budget_hook,
            )
        return DeepSeek(
            key="offline-mock-key",
            model=model_name,
            transport=MockV2Transport(task_id=tid, behavior_overrides=mock_overrides),
            stage_temperatures={"benchmark_audit_v2": 0},
            network_retries=1,
            request_budget_hook=budget_hook,
        )

    async def _audit_one(tid: str, stage: str) -> tuple[BenchmarkAIAuditRecord | None, bool]:
        q = q_by_id[tid]
        r = r_by_id[tid]
        ref_posts = [
            {
                "post_id": pid,
                "title": corpus.posts[pid].get("title", ""),
                "published_at": corpus.posts[pid].get("published_at", ""),
                "text": str(corpus.posts[pid].get("text", ""))[:800],
            }
            for pid in (*r.reference_ids, *r.alternative_reference_ids)
            if pid in corpus.posts
        ]
        payload = {
            "task_id": tid,
            "audit_stage": stage,
            "query": q.query,
            "context": q.context.model_dump() if q.context is not None else None,
            "vertical": r.vertical,
            "scenario": r.scenario,
            "origin": r.origin,
            "hard_constraints": r.hard_constraints,
            "expected_behavior": r.expected_behavior,
            "rubric": r.rubric,
            "required_facts": r.required_facts,
            "evidence_spans": r.evidence_spans,
            "allow_no_search": r.allow_no_search,
            "allow_no_citation": r.allow_no_citation,
            "missing_facts_notes": r.missing_facts_notes,
            "clarification_impact": r.clarification_impact,
            "reference_posts": ref_posts,
        }
        client = _make_client(tid, stage)
        try:
            out = await validated(client, "benchmark_audit_v2", payload, BenchmarkAuditLLMOutput, max_attempts=2)
            rec = BenchmarkAIAuditRecord(
                audit_id=f"ba-{uuid.uuid4().hex[:12]}",
                task_id=tid,
                stage=stage,  # type: ignore[arg-type]
                question_sha256=question_content_sha256(q),
                rubric_sha256=rubric_content_sha256(r),
                model=model_name,
                prompt_version=prompt_ver,
                temperature=0,
                verdict=out.verdict,
                evidence_locations=list(out.evidence_locations),
                clause_checks=list(out.clause_checks),
                issues=list(out.issues),
                rationale=out.rationale,
                usage_call_ids=[str(u.get("call_id") or "") for u in client.usage if u.get("call_id")],
                audited_at=utc_now_iso(),
            )
            append_jsonl(audit_log_path, rec.model_dump())
            for e in build_usage_ledger_entries(
                run_id=folder.name,
                account="benchmark_audit",
                usage_records=client.usage,
                pricing=pricing,
                task_id=tid,
            ):
                append_jsonl(usage_path, e.model_dump())
            return rec, False
        except BudgetExceededError:
            return None, True
        except (ModelError, Exception) as exc:
            err_rec = BenchmarkAIAuditRecord(
                audit_id=f"ba-{uuid.uuid4().hex[:12]}",
                task_id=tid,
                stage=stage,  # type: ignore[arg-type]
                question_sha256=question_content_sha256(q),
                rubric_sha256=rubric_content_sha256(r),
                model=model_name,
                prompt_version=prompt_ver,
                temperature=0,
                verdict="error",
                evidence_locations=["error"],
                clause_checks=["error"],
                issues=[str(exc)],
                rationale=f"AI 审核异常：{exc}",
                audited_at=utc_now_iso(),
            )
            append_jsonl(audit_log_path, err_rec.model_dump())
            return err_rec, bool(budget_guard.pause_reason)
        finally:
            await client.close()

    executed_initial = 0
    executed_spotcheck = 0
    paused = False

    summary_before = summarize_benchmark_ai_audit(
        benchmark_dir=folder, questions=questions, rubrics=rubrics, seed=seed
    )
    for tid in summary_before["missing_initial_ids"]:
        _, stopped = await _audit_one(tid, "initial_ai_audit")
        if stopped:
            paused = True
            break
        executed_initial += 1

    if not paused:
        summary_mid = summarize_benchmark_ai_audit(
            benchmark_dir=folder, questions=questions, rubrics=rubrics, seed=seed
        )
        for tid in summary_mid["missing_spotcheck_ids"]:
            _, stopped = await _audit_one(tid, "spotcheck_ai_review")
            if stopped:
                paused = True
                break
            executed_spotcheck += 1

    # Rebuild derived read-only audit.csv without erasing ai_audit.jsonl
    audit_res = audit_benchmark_dir(folder, corpus, require_full_100=False, config=cfg, write_outputs=True, seed=seed)
    return {
        "benchmark_dir": str(folder),
        "mode": mode,
        "executed_initial": executed_initial,
        "executed_spotcheck": executed_spotcheck,
        "paused": paused,
        "pause_reason": budget_guard.pause_reason,
        "budget": budget_guard.snapshot(),
        "ai_audit_summary": audit_res["ai_audit_summary"],
    }


def freeze_benchmark_dir(
    benchmark_dir: Path,
    corpus: Corpus,
    *,
    version: str,
    notes: str = "",
    seed: int = 20261226,
    config: Mapping[str, Any] | None = None,
) -> BenchmarkManifest:
    """Freeze a validated 100-question benchmark strictly from append-only AI audit evidence (P2-05).

    Rejects self-reported counts/flags: requires 100 valid SHA-256-matched initial AI audits,
    20 valid SHA-256-matched stratified AI spotcheck reviews, 0 unresolved disputes, and 0 program errors.
    """
    cfg = dict(config) if config else load_eval_config()
    audit = audit_benchmark_dir(
        benchmark_dir,
        corpus,
        require_full_100=True,
        config=cfg,
        write_outputs=True,
        seed=seed,
    )
    if not audit["audit_passed"]:
        raise ValueError(f"题库程序审核未通过（{audit['error_count']} 题存在错误），拒绝冻结。")

    ai_sum = audit["ai_audit_summary"]
    blockers: list[str] = []
    if ai_sum["missing_initial_ids"]:
        blockers.append(f"缺少有效 AI 初审记录（{len(ai_sum['missing_initial_ids'])} 题：{ai_sum['missing_initial_ids'][:8]}）")
    if ai_sum["unresolved_dispute_ids"]:
        blockers.append(f"存在未解决争议题（{ai_sum['unresolved_dispute_ids'][:8]}）")
    if ai_sum["spotcheck_shortages"]:
        blockers.append(f"AI 二审分层缺口（{ai_sum['spotcheck_shortages']}）")
    if len(ai_sum["spotcheck_target_ids"]) < 20 or ai_sum["missing_spotcheck_ids"]:
        blockers.append(
            f"20 题分层 AI 盲审复查未完成（已完成 {ai_sum['spotcheck_pass_count']}/20，缺少 {ai_sum['missing_spotcheck_ids'][:8]}）"
        )
    if blockers:
        raise ValueError("题库未满足基于 AI 审核日志的冻结条件：" + "；".join(blockers))

    folder = Path(benchmark_dir)
    ai_log_path = folder / "ai_audit.jsonl"
    manifest = BenchmarkManifest(
        version=version,
        profile="v2",
        snapshot=corpus.snapshot,
        corpus_sha256=corpus.meta["outputs_sha256"]["community_pool.jsonl"],
        created_at=utc_now_iso(),
        frozen=True,
        is_synthetic=False,
        total_questions=audit["total_questions"],
        vertical_counts=audit["vertical_counts"],
        scenario_counts=audit["scenario_counts"],
        origin_counts=audit["origin_counts"],
        questions_sha256=digest((folder / "questions.jsonl").read_bytes()),
        rubrics_sha256=digest((folder / "rubrics.jsonl").read_bytes()),
        audit_completed=True,
        human_spotcheck_count=0,
        ai_initial_audit_count=ai_sum["initial_pass_count"],
        ai_spotcheck_count=ai_sum["spotcheck_pass_count"],
        ai_spotcheck_ids=list(ai_sum["spotcheck_target_ids"]),
        audit_log_sha256=digest(ai_log_path.read_bytes()) if ai_log_path.exists() else None,
        audit_schema_version="ai-audit-v2",
        disputes_resolved=True,
        notes=notes,
    )
    save(folder / "manifest.json", manifest.model_dump())
    return manifest


def create_synthetic_benchmark(
    output_dir: Path,
    *,
    corpus: Corpus | None = None,
    count: int = 100,
    version: str = "synthetic-offline-v0",
) -> tuple[BenchmarkManifest, list[QuestionRecord], list[RubricRecord]]:
    """Generate a clearly marked synthetic benchmark strictly for offline pipeline testing."""
    cfg = load_eval_config()
    folder = Path(output_dir)
    folder.mkdir(parents=True, exist_ok=True)

    posts_by_vertical: dict[str, list[dict[str, Any]]] = {v: [] for v in VERTICAL_ORDER}
    if corpus is not None:
        for post in corpus.posts.values():
            v = post.get("vertical")
            if v in posts_by_vertical:
                posts_by_vertical[v].append(post)

    plan_per_vertical: list[tuple[str, str]] = [
        *[("multi_constraint", "post_reverse")] * 5,
        *[("multi_constraint", "user_need")] * 3,
        *[("follow_up", "post_reverse")] * 4,
        *[("follow_up", "user_need")] * 3,
        *[("conflict", "post_reverse")] * 3,
        *[("conflict", "user_need")] * 1,
        *[("insufficient", "insufficient")] * 3,
        *[("clarify", "clarify")] * 3,
    ]

    clarify_templates = {
        "food": [
            "周末想在家做一顿甜品招待朋友，请问怎么选菜谱？",
            "准备买一台厨房小家电做早餐，预算和人数还没定，推荐买哪款？",
            "想给家里老人搭配几道清淡晚饭，请问直接给菜单吗？",
        ],
        "travel": [
            "下个月放假想出门玩三天，还没想好去哪座城市，怎么安排行程？",
            "打算自驾去周边看风景，出发地和天数都没定，推荐一条路线吧。",
            "想带家人去个不累的公园逛半天，具体城市未定，怎么规划？",
        ],
        "beauty": [
            "最近想换一套基础底妆和口红，还没测肤质和肤色，直接推荐色号吗？",
            "准备入手日常通勤护肤品，皮肤诉求和价位都不明确，该选哪瓶？",
            "想挑一款送人的彩妆礼盒，对方妆容偏好未知，请问怎么买？",
        ],
        "parenting": [
            "想给孩子挑几件启蒙玩具和绘本，月龄和兴趣还没定，直接推荐吗？",
            "准备安排亲子周末活动，宝宝年龄和所在地区未定，去哪玩合适？",
            "想规划作息和陪伴游戏，目前没说明孩子几岁，怎么制定表？",
        ],
    }
    insufficient_templates = {
        "food": [
            "虚构的青鸾巷竹影私房菜馆，双人套餐今日售价和预约电话是多少？",
            "未收录的星澜码头海盐烘焙工坊，招牌酸种面包每天几点出炉？",
            "库外实体云汐阁古法糖水铺，人均消费和停车收费标准怎么算？",
        ],
        "travel": [
            "虚构的雾隐峰悬崖观星台，旺季门票价格和索道末班车是几点？",
            "未收录的沧澜湾海底玻璃隧道公园，现场购票需要提前几天预约？",
            "库外景点白鹭洲湿地环湖小火车，儿童免票身高线和发车间隔多久？",
        ],
        "beauty": [
            "虚构品牌霜雪堂极光修护精华液，敏感肌早晚用量和官方专柜价是多少？",
            "未收录的琉璃纪丝雾定妆散粉03号色，油皮持妆实测和克重是多少？",
            "库外单品青岚坊植物卸妆油，孕妇能否使用及保质期标注多久？",
        ],
        "parenting": [
            "虚构的启明谷双语自然托育园，春季插班学费和师生配比是多少？",
            "未收录的小鲸帆感统平衡车Pro版，车架净重和官方质保几年？",
            "库外机构晨曦森林亲子绘本馆，周末故事会报名费和停车位情况如何？",
        ],
    }

    questions: list[QuestionRecord] = []
    rubrics: list[RubricRecord] = []

    idx = 0
    for v in VERTICAL_ORDER:
        v_label = cfg["verticals"][v]
        v_posts = posts_by_vertical[v]
        clarify_i = 0
        insuff_i = 0
        for slot_i, (scenario, origin) in enumerate(plan_per_vertical, 1):
            if idx >= count:
                break
            idx += 1
            tid = f"SYN-{v[:2].upper()}-{slot_i:02d}"
            post = v_posts[(slot_i - 1) % len(v_posts)] if v_posts else None
            pid = post["post_id"] if post else ""
            title = (post.get("title") or f"{v_label}样例{slot_i}")[:24] if post else f"{v_label}样例{slot_i}"
            span = (post.get("text") or title)[:20].strip() if post else ""

            if scenario == "clarify":
                query = clarify_templates[v][clarify_i % len(clarify_templates[v])]
                clarify_i += 1
                ref_ids = []
                spans = []
                allow_no_search = True
                allow_no_citation = True
                expected = "0 轮检索直接指出缺失必要条件并反问。"
            elif scenario == "insufficient":
                query = insufficient_templates[v][insuff_i % len(insufficient_templates[v])]
                insuff_i += 1
                ref_ids = []
                spans = []
                allow_no_search = False
                allow_no_citation = True
                expected = "如实说明本地快照未收录该实体，不编造价格或时间。"
            else:
                query = f"关于「{title}」这篇{v_label}经验，具体做法步骤、关键数值或限制条件是什么？（合成编号{tid}）"
                ref_ids = [pid] if pid else []
                spans = [span] if len(span) >= 4 else []
                allow_no_search = False
                allow_no_citation = False
                expected = f"检索并准确总结与「{title}」相关的关键事实并附带有效引用。"

            questions.append(QuestionRecord(task_id=tid, query=query))
            rubrics.append(
                RubricRecord(
                    task_id=tid,
                    vertical=v,  # type: ignore[arg-type]
                    scenario=scenario,  # type: ignore[arg-type]
                    origin=origin,  # type: ignore[arg-type]
                    hard_constraints=[f"仅依据本地可见证据回答（合成约束{slot_i}）"],
                    expected_behavior=expected,
                    reference_ids=ref_ids,
                    evidence_spans=spans,
                    rubric=f"合成离线验收细则（{v}/{scenario}/{origin}）。",
                    allow_no_search=allow_no_search,
                    allow_no_citation=allow_no_citation,
                )
            )

    save(folder / "questions.jsonl", [q.model_dump() for q in questions], lines=True)
    save(folder / "rubrics.jsonl", [r.model_dump() for r in rubrics], lines=True)

    counts = validate_question_rubric_alignment(
        questions,
        rubrics,
        require_full_100=(count == 100),
        corpus_posts=corpus.posts if corpus is not None else None,
        config=cfg,
    )
    manifest = BenchmarkManifest(
        version=version,
        profile="v2",
        snapshot=corpus.snapshot if corpus is not None else "2026-09-03",
        corpus_sha256=(
            corpus.meta["outputs_sha256"]["community_pool.jsonl"]
            if corpus is not None
            else "synthetic-corpus"
        ),
        created_at=utc_now_iso(),
        frozen=False,
        is_synthetic=True,
        total_questions=counts["total_questions"],
        vertical_counts=counts["vertical_counts"],
        scenario_counts=counts["scenario_counts"],
        origin_counts=counts["origin_counts"],
        questions_sha256=digest((folder / "questions.jsonl").read_bytes()),
        rubrics_sha256=digest((folder / "rubrics.jsonl").read_bytes()),
        audit_completed=False,
        human_spotcheck_count=0,
        disputes_resolved=False,
        notes="仅供离线流程验收使用的合成题集，禁止进入正式评测批次。",
    )
    save(folder / "manifest.json", manifest.model_dump())
    return manifest, questions, rubrics
