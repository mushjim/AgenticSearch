"""Reproducible CSV tables and Markdown report builder for V2 formal evaluation (with TTFT, McNemar, strict P1-03 gate)."""
from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any, Mapping

from ..store import save
from .contracts import (
    ARM_ORDER,
    BenchmarkManifest,
    FAILURE_REASON_LABELS,
    FAILURE_REASON_ORDER,
    QuestionRecord,
    RubricRecord,
    load_eval_config,
)
from .journal import RunJournal, summarize_usage_ledger
from .metrics import (
    check_run_completeness,
    compute_paired_comparisons,
    summarize_ablation,
    summarize_failures,
    summarize_sampling_stability,
)
from .review import apply_adjudications, compute_review_status
from .schedule import build_schedule


def _write_csv_bom(path: Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> None:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\ufeff" + buf.getvalue(), encoding="utf-8", newline="")


def _fmt_pct(val: float | None) -> str:
    if val is None:
        return "不适用"
    return f"{val * 100:.2f}%"


def _fmt_num(val: float | int | None, digits: int = 2) -> str:
    if val is None:
        return "不适用"
    return f"{val:.{digits}f}"


def generate_evaluation_report(
    *,
    journal: RunJournal,
    questions: list[QuestionRecord],
    rubrics: Mapping[str, RubricRecord],
    config: Mapping[str, Any] | None = None,
    benchmark_manifest: BenchmarkManifest | None = None,
    output_dir: Path | None = None,
    review_seed: int = 20261226,
) -> dict[str, Any]:
    """Rebuild all CSV tables, strong_retest_queue.json, and report.md strictly from saved records."""
    cfg = config or load_eval_config()
    manifest = journal.load_manifest()
    tasks = journal.load_tasks()
    trajectories = journal.latest_trajectories()
    raw_scores = journal.latest_scores()
    adjudications = journal.load_adjudications()
    usage_entries = journal.load_usage()
    target_dir = Path(output_dir) if output_dir else journal.run_dir
    target_dir.mkdir(parents=True, exist_ok=True)

    review_status = compute_review_status(
        journal=journal,
        rubrics=rubrics,
        seed=review_seed,
        config=cfg,
        write_status=(output_dir is None),
    )
    effective_scores, review_audit = apply_adjudications(
        raw_scores,
        adjudications,
        trajectories=trajectories,
        benchmark_version=manifest.benchmark_version,
    )
    question_ids = [q.task_id for q in questions]

    # Reconstruct expected complete task key set from benchmark questions + config (P2-04)
    expected_tasks = build_schedule(
        run_id=manifest.run_id,
        task_ids=question_ids,
        batches=("ablation", "sampling"),
        ablation_arms=tuple(cfg["batches"]["ablation"]["arms"]),
        sampling_arm=cfg["batches"]["sampling"]["arms"][0],
        samples_per_task=int(cfg["batches"]["sampling"]["samples_per_task"]),
        order_seed=manifest.order_seed,
    )
    expected_task_keys = {t.key_tuple() for t in expected_tasks}
    expected_ablation = len(question_ids) * len(cfg["batches"]["ablation"]["arms"])
    expected_sampling = len(question_ids) * int(cfg["batches"]["sampling"]["samples_per_task"])

    ablation_summary = summarize_ablation(
        tasks=tasks,
        trajectories=trajectories,
        scores=effective_scores,
        rubrics=rubrics,
    )
    paired_rows = compute_paired_comparisons(
        question_ids=question_ids,
        scores=effective_scores,
        rubrics=rubrics,
        bootstrap_iterations=int(cfg["runtime"].get("bootstrap_iterations", 2000)),
        bootstrap_seed=int(cfg["runtime"].get("bootstrap_seed", 20261226)),
    )
    stability = summarize_sampling_stability(
        question_ids=question_ids,
        tasks=tasks,
        trajectories=trajectories,
        scores=effective_scores,
        rubrics=rubrics,
        config=cfg,
    )
    failures = summarize_failures(scores=effective_scores, rubrics=rubrics)
    usage_summary = summarize_usage_ledger(usage_entries)

    benchmark_audit_ready: bool | None = None
    if benchmark_manifest is not None and not manifest.is_simulated:
        benchmark_audit_ready = bool(
            benchmark_manifest.frozen
            and not benchmark_manifest.is_synthetic
            and benchmark_manifest.audit_schema_version == "ai-audit-v2"
            and benchmark_manifest.ai_initial_audit_count >= len(question_ids)
            and benchmark_manifest.ai_spotcheck_count >= 20
        )

    completeness = check_run_completeness(
        tasks=tasks,
        scores=effective_scores,
        stability=stability,
        review_audit=review_audit,
        review_status=review_status,
        expected_task_keys=expected_task_keys,
        expected_ablation=expected_ablation,
        expected_sampling=expected_sampling,
        expected_questions=len(question_ids),
        expected_random_spotcheck=int(cfg["review"].get("random_sample_total", 60)),
        benchmark_audit_ready=benchmark_audit_ready,
    )

    # 1. Write summary.csv (includes avg_ttft_ms / p50_ttft_ms / p95_ttft_ms)
    summary_rows: list[dict[str, Any]] = []
    for arm in ARM_ORDER:
        ov = ablation_summary[arm]["overall"]
        c = ov["citations"]
        summary_rows.append(
            {
                "batch": "ablation",
                "arm": arm,
                "label": cfg["arms"][arm]["label"],
                "scheduled": ov["scheduled"],
                "decided": ov["decided"],
                "pass_count": ov["pass_count"],
                "fail_count": ov["fail_count"],
                "needs_review_count": ov["needs_review_count"],
                "unresolved_count": ov["unresolved_count"],
                "error_count": ov["error_count"],
                "missing": ov["missing"],
                "pass_rate": ov["pass_rate"],
                "p0_violation_rate": ov["p0_violation_rate"],
                "avg_raw_score": ov["avg_raw_score"],
                "avg_final_score": ov["avg_final_score"],
                "avg_p1_tool": ov["avg_p1_tool"],
                "avg_p1_search": ov["avg_p1_search"],
                "avg_p2_answer": ov["avg_p2_answer"],
                "avg_rounds": ov["avg_rounds"],
                "avg_tool_calls": ov["avg_tool_calls"],
                "avg_pre_merge_candidates": ov["avg_pre_merge_candidates"],
                "avg_deduped_evidence": ov["avg_deduped_evidence"],
                "avg_ttft_ms": ov["avg_ttft_ms"],
                "p50_ttft_ms": ov["p50_ttft_ms"],
                "p95_ttft_ms": ov["p95_ttft_ms"],
                "avg_user_wait_ms": ov["avg_user_wait_ms"],
                "avg_judge_elapsed_ms": ov["avg_judge_elapsed_ms"],
                "avg_total_elapsed_ms": ov["avg_total_elapsed_ms"],
                "citation_total_occurrences": c["total_occurrences"],
                "citation_valid_rate": "不适用" if c["valid_rate"] is None else c["valid_rate"],
                "citation_supported_rate": "不适用" if c["supported_rate"] is None else c["supported_rate"],
                "factual_without_citation_answers": c["factual_without_citation_answers"],
            }
        )
    samp_ov = stability["overall"]
    samp_c = samp_ov["citations"]
    summary_rows.append(
        {
            "batch": "sampling",
            "arm": "C",
            "label": "C 独立重复采样 (x8)",
            "scheduled": samp_ov["scheduled"],
            "decided": samp_ov["decided"],
            "pass_count": samp_ov["pass_count"],
            "fail_count": samp_ov["fail_count"],
            "needs_review_count": samp_ov["needs_review_count"],
            "unresolved_count": samp_ov["unresolved_count"],
            "error_count": samp_ov["error_count"],
            "missing": samp_ov["missing"],
            "pass_rate": samp_ov["pass_rate"],
            "p0_violation_rate": samp_ov["p0_violation_rate"],
            "avg_raw_score": samp_ov["avg_raw_score"],
            "avg_final_score": samp_ov["avg_final_score"],
            "avg_p1_tool": samp_ov["avg_p1_tool"],
            "avg_p1_search": samp_ov["avg_p1_search"],
            "avg_p2_answer": samp_ov["avg_p2_answer"],
            "avg_rounds": samp_ov["avg_rounds"],
            "avg_tool_calls": samp_ov["avg_tool_calls"],
            "avg_pre_merge_candidates": samp_ov["avg_pre_merge_candidates"],
            "avg_deduped_evidence": samp_ov["avg_deduped_evidence"],
            "avg_ttft_ms": samp_ov["avg_ttft_ms"],
            "p50_ttft_ms": samp_ov["p50_ttft_ms"],
            "p95_ttft_ms": samp_ov["p95_ttft_ms"],
            "avg_user_wait_ms": samp_ov["avg_user_wait_ms"],
            "avg_judge_elapsed_ms": samp_ov["avg_judge_elapsed_ms"],
            "avg_total_elapsed_ms": samp_ov["avg_total_elapsed_ms"],
            "citation_total_occurrences": samp_c["total_occurrences"],
            "citation_valid_rate": "不适用" if samp_c["valid_rate"] is None else samp_c["valid_rate"],
            "citation_supported_rate": "不适用" if samp_c["supported_rate"] is None else samp_c["supported_rate"],
            "factual_without_citation_answers": samp_c["factual_without_citation_answers"],
        }
    )
    _write_csv_bom(target_dir / "summary.csv", list(summary_rows[0].keys()), summary_rows)

    # 2. Write paired.csv (includes exact two-sided McNemar p-value)
    if paired_rows:
        _write_csv_bom(target_dir / "paired.csv", list(paired_rows[0].keys()), paired_rows)

    # 3. Write stability.csv
    stability_csv_rows = [
        {
            "task_id": row["task_id"],
            "vertical": row["vertical"],
            "scenario": row["scenario"],
            "valid_samples": row["valid_samples"],
            "pass_count": row["pass_count"],
            "fail_count": row["fail_count"],
            "needs_review_count": row["needs_review_count"],
            "error_count": row["error_count"],
            "missing_count": row["missing_count"],
            "verdicts": "|".join(row["verdicts"]),
            "stability_tier": row["stability_tier"],
            "pass@1": "" if row.get("pass@1") is None else row["pass@1"],
            "pass@2": "" if row.get("pass@2") is None else row["pass@2"],
            "pass@4": "" if row.get("pass@4") is None else row["pass@4"],
            "pass@8": "" if row.get("pass@8") is None else row["pass@8"],
            "failure_reasons": ";".join(row["failure_reasons"]),
            "trajectory_indices": ";".join(row["trajectory_indices"]),
            "strong_retest_candidate": row["strong_retest_candidate"],
        }
        for row in stability["per_question"]
    ]
    if stability_csv_rows:
        _write_csv_bom(target_dir / "stability.csv", list(stability_csv_rows[0].keys()), stability_csv_rows)

    # 4. Write failures.csv
    failure_fields = [
        "batch",
        "task_id",
        "vertical",
        "scenario",
        "arm",
        "sample_index",
        "p0_status",
        "raw_score",
        "final_score",
        "primary_reason",
        "secondary_reason",
        "first_divergence_stage",
        "evidence",
    ]
    _write_csv_bom(target_dir / "failures.csv", failure_fields, failures["records"])

    # 5. Write reserved strong_retest_queue.json
    save(
        target_dir / "strong_retest_queue.json",
        {
            "run_id": manifest.run_id,
            "strong_retest_enabled": manifest.strong_retest_enabled,
            "note": "首轮不调用强模型。此清单仅预留低通过率或待归因题目的题号、预算、细则版本与轨迹索引。",
            "candidates": stability["strong_retest_queue"],
        },
    )

    # 6. Render report.md
    lines: list[str] = [
        f"# Agentic Search V2 问答评测报告（{manifest.run_id}）",
        "",
    ]
    if manifest.is_simulated:
        lines.extend(
            [
                "> [!WARNING]",
                "> **离线模拟数据报告**：本批次使用本地模拟响应生成，未发起任何外部模型 API 请求。",
                "> 仅用于验证评测流程、评分规则、统计口径与断点恢复正确性，**不可作为真实模型效果证据**。",
                "",
            ]
        )
    if not completeness["publish_ready"]:
        lines.extend(
            [
                "> [!IMPORTANT]",
                "> **暂定统计（未满足正式发布条件）**：",
                *[f"> - {b}" for b in completeness["blockers"]],
                f"> - 缺失任务：{completeness['missing_count']} 条；未决/待复核：{completeness['unresolved_review_count']} 条；异常：{completeness['error_count']} 条；未核销争议：{len(completeness['missing_dispute_ids'])} 条。",
                "",
            ]
        )

    early_flag = bool(manifest.latency_flags.get("early_first_paragraph", False))
    ttft_note = (
        "当前批次启用了提前首段输出（`early_first_paragraph=true`），平均 TTFT 表示请求开始到首个已核验正式段落发出的耗时。"
        if early_flag
        else "当前批次关闭了提前首段输出（`early_first_paragraph=false`）且 `compose_v2` 为非流式结构化成文，因此平均 TTFT（请求开始至首个非空 `answer_delta`）与完整答题等待时间（用户等待）基本一致。"
    )

    lines.extend(
        [
            "## 1. 运行配置与复现材料",
            "",
            f"- 批次 ID：`{manifest.run_id}`（模式：`{manifest.mode}`，profile：`{manifest.profile}`）",
            f"- 题库版本：`{manifest.benchmark_version}`（共 {len(questions)} 题）",
            f"- 评测日期（as_of）：`{manifest.as_of}`；语料快照日期（snapshot）：`{manifest.snapshot}`",
            f"- 答题模型：`{manifest.answer_model}`；盲评裁判/复审模型：`{manifest.judge_model}`；评分细则版本：`{manifest.rubric_version}`",
            f"- 检索预算：最多 {manifest.retrieval_budget['max_rounds']} 轮，每轮最多 {manifest.retrieval_budget['max_tool_calls_per_round']} 次调用，每次最多 {manifest.retrieval_budget['per_call_hits']} 篇，去重上限 {manifest.retrieval_budget['round_caps']}，摘录最长 {manifest.retrieval_budget['excerpt_chars']} 字",
            f"- 温度设置：消融批次全阶段 0；采样批次 `plan/check/compose_v2=0.7`、`facts_v2=0.3`、`verify_v2/judge_v2/review_blind_v2/arbitrate_v2=0`",
            f"- 配置指纹：`{manifest.fingerprints.get('config_sha256', '')[:16]}`；代码指纹：`{manifest.fingerprints.get('code_sha256', '')[:16]}`",
            "",
            "## 2. 消融主表（A / B / C / D）",
            "",
            f"各组在同一套题上各运行一次（温度均为 0）。分别报告**平均 TTFT（首段/首字响应）**、完整答题等待耗时与含裁判总耗时。{ttft_note}",
            "",
            "| 组别 | 有效终判/计划 | 通过数 | 通过率 | P0 违规率 | P1 工具 | P1 检索 | P2 回答 | 终判均分 | 平均轮数 | 平均 TTFT(ms) | 完整答题等待(ms) | 含裁判总耗时(ms) |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for arm in ARM_ORDER:
        ov = ablation_summary[arm]["overall"]
        lines.append(
            f"| {cfg['arms'][arm]['label']} | {ov['decided']}/{ov['scheduled']} | {ov['pass_count']} | "
            f"{_fmt_pct(ov['pass_rate'])} | {_fmt_pct(ov['p0_violation_rate'])} | "
            f"{_fmt_num(ov['avg_p1_tool'])} | {_fmt_num(ov['avg_p1_search'])} | {_fmt_num(ov['avg_p2_answer'])} | "
            f"{_fmt_num(ov['avg_final_score'])} | {_fmt_num(ov['avg_rounds'])} | "
            f"{_fmt_num(ov['avg_ttft_ms'], 1)} | {_fmt_num(ov['avg_user_wait_ms'], 1)} | {_fmt_num(ov['avg_total_elapsed_ms'], 1)} |"
        )

    lines.extend(
        [
            "",
            "## 3. 同题配对比较（C−A、C−B、C−D）",
            "",
            "按相同题号仅纳入双方均有二元终判的配对样本，报告通过率差（百分点 pp）、按题号配对重采样 95% 区间、胜/平/负及**双侧精确 McNemar 检验 p 值**（未做多重比较校正；分领域与分场景拆分属探索性分析，详见同目录 `paired.csv`）。",
            "",
            "| 对比 | 有效配对 | C 通过率 | 对照通过率 | 通过率差 (pp) | 95% CI (pp) | 胜 / 平 / 负 | McNemar 双侧 p | 同结果分数差 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for row in [r for r in paired_rows if r["scope"] == "overall"]:
        diff_str = "不适用" if row["diff_pp"] is None else f"{row['diff_pp']:+.2f}"
        ci_str = (
            "不适用"
            if row["ci95_low_pp"] is None
            else f"[{row['ci95_low_pp']:+.2f}, {row['ci95_high_pp']:+.2f}]"
        )
        p_str = "不适用" if row.get("mcnemar_p_two_sided") is None else f"{row['mcnemar_p_two_sided']:.4f}"
        lines.append(
            f"| {row['comparison']} | {row['paired_n']} | {_fmt_pct(row['target_pass_rate'])} | "
            f"{_fmt_pct(row['control_pass_rate'])} | {diff_str} | {ci_str} | "
            f"{row['wins']} / {row['ties']} / {row['losses']} | {p_str} | {_fmt_num(row['tie_score_diff_mean'])} |"
        )

    lines.extend(
        [
            "",
            "## 4. 引用明细（按出现次数统计）",
            "",
            "无引用出现时比例标为「不适用」。",
            "",
            "| 批次/组别 | 引用出现总数 | 有效引用占比（对应检索证据） | 实际支撑主张引用占比 | 有事实主张却无引用答卷数 |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for arm in ARM_ORDER:
        c = ablation_summary[arm]["overall"]["citations"]
        lines.append(
            f"| ablation / {arm} | {c['total_occurrences']} | {_fmt_pct(c['valid_rate'])} | "
            f"{_fmt_pct(c['supported_rate'])} | {c['factual_without_citation_answers']} |"
        )
    lines.append(
        f"| sampling / C (x8) | {samp_c['total_occurrences']} | {_fmt_pct(samp_c['valid_rate'])} | "
        f"{_fmt_pct(samp_c['supported_rate'])} | {samp_c['factual_without_citation_answers']} |"
    )

    mpk = stability["macro_pass_k"]
    tc = stability["tier_counts"]
    lines.extend(
        [
            "",
            "## 5. 重复采样稳定性与 pass@k（C 组每题 8 次独立采样）",
            "",
            f"完整 8/8 终判题数：**{stability['complete_questions']} / {stability['total_questions']}**（未完成 {tc['incomplete']} 题，未完成题不计入分级与 pass@k 分子分母）。采样组平均 TTFT：{_fmt_num(samp_ov['avg_ttft_ms'], 1)} ms。",
            "",
            "| pass@1 | pass@2 | pass@4 | pass@8 | A 稳定通过 (7–8) | B 表现波动 (4–6) | C 偶尔成功 (1–3) | D 本批未通过 (0) | 未完成 |",
            "|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
            f"| {_fmt_pct(mpk.get('pass@1'))} | {_fmt_pct(mpk.get('pass@2'))} | "
            f"{_fmt_pct(mpk.get('pass@4'))} | {_fmt_pct(mpk.get('pass@8'))} | "
            f"{tc['A']} | {tc['B']} | {tc['C']} | {tc['D']} | {tc['incomplete']} |",
            "",
            "逐题 8 次终判、pass@k、等级与轨迹索引见同目录 `stability.csv`；预留强模型复测队列见 `strong_retest_queue.json`（首轮未调用强模型）。",
            "",
            "## 6. 失败归因分布（按失败轨迹统计）",
            "",
            f"失败轨迹总数：{failures['failed_trajectory_count']} 条。逐条记录见同目录 `failures.csv`。",
            "",
            "| 失败主因 | 消融批次 | 采样批次 | 合计 |",
            "|---|---:|---:|---:|",
        ]
    )
    for reason in FAILURE_REASON_ORDER:
        lines.append(
            f"| {FAILURE_REASON_LABELS[reason]} (`{reason}`) | "
            f"{failures['by_batch_primary_counts']['ablation'][reason]} | "
            f"{failures['by_batch_primary_counts']['sampling'][reason]} | "
            f"{failures['primary_counts'][reason]} |"
        )

    ai_review_cost = (
        float((usage_summary["by_account"].get("ai_review") or {}).get("known_cost_cny") or 0.0)
        + float((usage_summary["by_account"].get("ai_arbitration") or {}).get("known_cost_cny") or 0.0)
    )
    lines.extend(
        [
            "",
            "## 7. 全 AI 盲审复评与仲裁统计",
            "",
            f"- 应审任务总数：{review_status['required_total']} 条（争议 {review_status['required_disputes']} 条 + 随机抽查 {review_status['required_random_spotcheck']} 条）；版本有效闭环：{review_status['valid_completed_total']} 条",
            f"- 额外随机 AI 复审已完成：{review_audit['random_spotcheck_reviewed']} 条，与初评一致率：{_fmt_pct(review_audit['random_spotcheck_agreement_rate'])}（**注意**：属同模型分阶段盲评稳定性，不可解释为真实人工准确率）",
            f"- 争议项已有效裁决：{review_audit['dispute_reviewed']} 条，改判率：{_fmt_pct(review_audit['dispute_override_rate'])}",
            f"- 触发 AI 仲裁：{review_audit['arbitration_count']} 条（仲裁率：{_fmt_pct(review_audit['arbitration_rate'])}）；仲裁后仍未决（`unresolved`）：{review_audit['unresolved_count']} 条；拒绝陈旧/非法回执：{review_audit['rejected_receipt_count']} 条",
            f"- AI 复审与仲裁增量费用：**{ai_review_cost:.6f} CNY**",
            "",
            "## 8. 费用与 Token 分账汇总",
            "",
            f"- 已知费用合计：**{usage_summary['known_cost_cny']:.6f} CNY**（按配置单价折算，未核对服务商账单）；计费未知调用数：{usage_summary['unknown_cost_calls']}（未知用量保持未知，未猜测补齐）",
            f"- Token 合计：缓存命中输入 {usage_summary['cache_hit_tokens']} / 未命中输入 {usage_summary['cache_miss_tokens']} / 输出 {usage_summary['output_tokens']}",
            "",
            "| 账目类别 | 调用数 | 未知计费数 | 缓存命中输入 | 未命中输入 | 输出 Token | 已知费用 (CNY) |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for acct, info in sorted(usage_summary["by_account"].items()):
        lines.append(
            f"| {acct} | {info['calls']} | {info['unknown_cost_calls']} | "
            f"{info['cache_hit_tokens']} | {info['cache_miss_tokens']} | "
            f"{info['output_tokens']} | {info['known_cost_cny']:.6f} |"
        )

    lines.extend(
        [
            "",
            "## 9. 方法差异与局限说明",
            "",
            "- **同模型分阶段盲评局限**：答题、初评、复审与仲裁均采用同一模型族（DeepSeek Flash），虽通过独立请求、独立提示词与盲评载荷隔离，但仍共享模型偏好，不得称作独立专家或人工验证。",
            "- **B 组路由口径**：B 组沿用 V2 全库近邻辅助路由，仅允许调用精选检索且严格限制可见证据与引用属于精选库；该组衡量的是限制证据来源后的效果，不能据此推断脱离社区库后精选系统的独立表现。",
            "- **与 Final 的差异**：本轮仅对齐 Final 第 3 章的评测框架。四个垂类（美食、旅游、美妆、育儿）、模型、动态示例、单次计时及归因方法均与 Final 存在差异；C 与 D 比较的是每轮能否并行拆解，未单独验证动态示例收益。**不得将本报告通过率直接与 Final 的 58% 做排名比较。**",
            "- **强模型复测暂缓**：首轮不调用强模型，无法区分模型能力上限与检索/语料/评分问题的失败样本保留为「待归因」，不填报 Final 中依赖强模型复测的两类归因数量。",
            "",
        ]
    )

    report_path = target_dir / "report.md"
    report_path.write_text("\n".join(lines), encoding="utf-8")

    return {
        "report_md": str(report_path),
        "summary_csv": str(target_dir / "summary.csv"),
        "paired_csv": str(target_dir / "paired.csv"),
        "stability_csv": str(target_dir / "stability.csv"),
        "failures_csv": str(target_dir / "failures.csv"),
        "strong_retest_queue": str(target_dir / "strong_retest_queue.json"),
        "publish_ready": completeness["publish_ready"],
        "completeness": completeness,
        "ablation": ablation_summary,
        "paired": paired_rows,
        "stability": stability,
        "failures": failures,
        "review_status": review_status,
        "review_audit": review_audit,
        "usage": usage_summary,
    }
