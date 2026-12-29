"""CLI entry point: python -m backend.app.evaluation_v2 <validate|offline|benchmark|run|review|report>."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Sequence

from ..retrieval import Retriever
from ..store import Corpus, load_v2_bundle, save
from .benchmark import (
    audit_benchmark_dir,
    create_synthetic_benchmark,
    freeze_benchmark_dir,
    load_historical_exclusions,
    run_benchmark_ai_audit,
)
from .contracts import (
    BatchName,
    EVAL_CONFIG_PATH,
    EVAL_RUNS_ROOT,
    load_benchmark_dataset,
    load_eval_config,
)
from .journal import RunJournal, estimate_batch_cost_range
from .report import generate_evaluation_report
from .review import compute_review_status, export_review_csv, plan_ai_review, run_ai_review
from .runner import run_evaluation_batches
from .schedule import build_schedule, validate_schedule


def _parse_batches(raw: str) -> tuple[BatchName, ...]:
    items = [p.strip() for p in raw.split(",") if p.strip()]
    valid: list[BatchName] = []
    for item in items:
        if item not in ("ablation", "sampling"):
            raise ValueError(f"无效批次名：{item}（仅支持 ablation、sampling）")
        if item not in valid:
            valid.append(item)  # type: ignore[arg-type]
    if not valid:
        raise ValueError("至少需要指定一个批次（ablation 或 sampling）。")
    return tuple(valid)


def _cmd_validate(args: argparse.Namespace) -> int:
    cfg = load_eval_config(Path(args.config))
    out: dict = {
        "config": str(args.config),
        "profile": cfg["profile"],
        "rubric_version": cfg["rubric_version"],
        "strong_retest_enabled": bool(cfg["strong_retest"]["enabled"]),
    }

    if args.benchmark_dir:
        corpus = Corpus(profile="v2") if args.check_corpus else None
        manifest, questions, _ = load_benchmark_dataset(
            Path(args.benchmark_dir),
            require_full_100=args.require_full_100,
            require_frozen=args.require_frozen,
            corpus_posts=corpus.posts if corpus is not None else None,
            config=cfg,
        )
        schedule = build_schedule(
            "validate-dryrun",
            [q.task_id for q in questions],
            batches=("ablation", "sampling"),
            ablation_arms=tuple(cfg["batches"]["ablation"]["arms"]),
            sampling_arm=cfg["batches"]["sampling"]["arms"][0],
            samples_per_task=int(cfg["batches"]["sampling"]["samples_per_task"]),
            order_seed=int(cfg["runtime"]["order_seed"]),
        )
        sched_stats = validate_schedule(schedule)
        out["benchmark"] = {
            "version": manifest.version,
            "frozen": manifest.frozen,
            "is_synthetic": manifest.is_synthetic,
            "audit_schema_version": manifest.audit_schema_version,
            "total_questions": len(questions),
            "schedule": sched_stats,
        }

    if args.run_dir:
        journal = RunJournal(Path(args.run_dir))
        manifest = journal.load_manifest()
        tasks = journal.load_tasks()
        sched_stats = validate_schedule(tasks)
        trajs = journal.latest_trajectories()
        scores = journal.latest_scores()
        out["run"] = {
            "run_id": manifest.run_id,
            "mode": manifest.mode,
            "is_simulated": manifest.is_simulated,
            "as_of": manifest.as_of,
            "snapshot": manifest.snapshot,
            "schedule": sched_stats,
            "recorded_trajectories": len(trajs),
            "recorded_scores": len(scores),
        }

    if args.estimate_cost:
        out["cost_estimate"] = estimate_batch_cost_range(
            ablation_tasks=int(cfg["quotas"]["total_questions"]) * len(cfg["batches"]["ablation"]["arms"]),
            sampling_tasks=int(cfg["quotas"]["total_questions"]) * int(cfg["batches"]["sampling"]["samples_per_task"]),
            pricing=cfg["runtime"]["pricing_cny_per_1m"],
        )

    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_benchmark(args: argparse.Namespace) -> int:
    cfg = load_eval_config(Path(args.config))
    if args.action == "exclusions":
        items = load_historical_exclusions()
        out_path = Path(args.output)
        save(out_path, items, lines=True)
        print(json.dumps({"output": str(out_path), "count": len(items)}, ensure_ascii=False, indent=2))
        return 0

    corpus = Corpus(profile="v2")
    if args.action == "synthetic":
        manifest, questions, _ = create_synthetic_benchmark(
            Path(args.output_dir),
            corpus=corpus,
            count=int(args.count),
            version=args.version,
        )
        print(
            json.dumps(
                {
                    "output_dir": str(args.output_dir),
                    "version": manifest.version,
                    "total_questions": len(questions),
                    "is_synthetic": manifest.is_synthetic,
                    "frozen": manifest.frozen,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.action == "audit":
        res = audit_benchmark_dir(
            Path(args.benchmark_dir),
            corpus,
            require_full_100=bool(args.require_full_100),
            config=cfg,
            write_outputs=True,
            seed=int(args.seed),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["audit_passed"] else 1

    if args.action == "ai-audit":
        mode = "live" if args.live else "offline"
        res = asyncio.run(
            run_benchmark_ai_audit(
                benchmark_dir=Path(args.benchmark_dir),
                corpus=corpus,
                config=cfg,
                mode=mode,
                seed=int(args.seed),
                budget_limit_cny=args.budget_limit_cny,
            )
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.action == "freeze":
        manifest = freeze_benchmark_dir(
            Path(args.benchmark_dir),
            corpus,
            version=args.version,
            notes=args.notes or "",
            seed=int(args.seed),
            config=cfg,
        )
        print(json.dumps(manifest.model_dump(), ensure_ascii=False, indent=2))
        return 0

    raise ValueError(f"未知 benchmark 子命令：{args.action}")


def _cmd_offline(args: argparse.Namespace) -> int:
    cfg = load_eval_config(Path(args.config))
    corpus = Corpus(profile="v2")
    retriever = Retriever(corpus, **load_v2_bundle(corpus=corpus))

    run_dir = Path(args.run_dir) if args.run_dir else (EVAL_RUNS_ROOT / f"offline-{args.run_id}")
    if args.benchmark_dir:
        bench_dir = Path(args.benchmark_dir)
        manifest, questions, rubrics = load_benchmark_dataset(
            bench_dir,
            require_full_100=False,
            require_frozen=False,
            corpus_posts=corpus.posts,
            config=cfg,
        )
    else:
        bench_dir = run_dir.parent / f"_synthetic_bench_{args.run_id}"
        manifest, questions, rubric_list = create_synthetic_benchmark(
            bench_dir,
            corpus=corpus,
            count=int(args.synthetic_count),
            version=f"synthetic-{args.run_id}",
        )
        rubrics = {r.task_id: r for r in rubric_list}

    batches = _parse_batches(args.batches)
    result = asyncio.run(
        run_evaluation_batches(
            run_dir=run_dir,
            run_id=args.run_id,
            corpus=corpus,
            retriever=retriever,
            benchmark_manifest=manifest,
            questions=questions,
            rubrics=rubrics,
            config=cfg,
            mode="offline",
            batches=batches,
            as_of=args.as_of,
            budget_limit_cny=args.budget_limit_cny,
            resume=bool(args.resume),
            mock_overrides={"simulate_arm_differences": True, "simulate_sampling_variance": True},
        )
    )

    journal = RunJournal(run_dir)
    q_by_id = {q.task_id: q for q in questions}
    review_info = export_review_csv(
        journal=journal,
        questions=q_by_id,
        rubrics=rubrics,
        seed=int(cfg["review"]["default_seed"]),
        config=cfg,
    )
    report_info = generate_evaluation_report(
        journal=journal,
        questions=questions,
        rubrics=rubrics,
        config=cfg,
        benchmark_manifest=manifest,
    )
    print(
        json.dumps(
            {
                "run": result,
                "review": review_info,
                "report": {
                    "report_md": report_info["report_md"],
                    "summary_csv": report_info["summary_csv"],
                    "paired_csv": report_info["paired_csv"],
                    "stability_csv": report_info["stability_csv"],
                    "failures_csv": report_info["failures_csv"],
                    "publish_ready": report_info["publish_ready"],
                    "avg_ttft_ms_by_arm": {
                        arm: report_info["ablation"][arm]["overall"]["avg_ttft_ms"]
                        for arm in ("A", "B", "C", "D")
                    },
                },
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    cfg = load_eval_config(Path(args.config))
    mode = "live" if args.live else "offline"
    if mode == "live" and args.budget_limit_cny is None:
        raise ValueError("正式在线运行必须显式传入 --budget-limit-cny（CNY 上限）。")
    if args.strong_retest:
        raise ValueError("首轮评测未开放强模型复测接口；请在首轮完成后另行授权配置。")

    corpus = Corpus(profile="v2")
    retriever = Retriever(corpus, **load_v2_bundle(corpus=corpus))
    bench_dir = Path(args.benchmark_dir)
    manifest, questions, rubrics = load_benchmark_dataset(
        bench_dir,
        require_full_100=(mode == "live"),
        require_frozen=(mode == "live"),
        corpus_posts=corpus.posts,
        config=cfg,
    )
    run_dir = Path(args.run_dir) if args.run_dir else (EVAL_RUNS_ROOT / args.run_id)
    batches = _parse_batches(args.batches)
    sched_batches = _parse_batches(args.schedule_batches) if args.schedule_batches else (
        ("ablation", "sampling") if mode == "live" else batches
    )

    result = asyncio.run(
        run_evaluation_batches(
            run_dir=run_dir,
            run_id=args.run_id,
            corpus=corpus,
            retriever=retriever,
            benchmark_manifest=manifest,
            questions=questions,
            rubrics=rubrics,
            config=cfg,
            mode=mode,
            batches=batches,
            schedule_batches=sched_batches,
            as_of=args.as_of,
            budget_limit_cny=args.budget_limit_cny,
            resume=bool(args.resume),
            concurrency=int(args.concurrency),
            progress_every=int(args.progress_every),
            enable_strong_retest=bool(args.strong_retest),
        )
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _cmd_review(args: argparse.Namespace) -> int:
    cfg = load_eval_config(Path(args.config))
    journal = RunJournal(Path(args.run_dir))
    _, questions, rubrics = load_benchmark_dataset(
        Path(args.benchmark_dir),
        require_full_100=False,
        require_frozen=False,
        config=cfg,
    )
    q_by_id = {q.task_id: q for q in questions}

    if args.action == "plan":
        res = plan_ai_review(
            journal=journal,
            rubrics=rubrics,
            seed=int(args.seed),
            config=cfg,
            write_plan=not bool(args.dry_run),
        )
        print(
            json.dumps(
                {k: v for k, v in res.items() if k != "items"},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.action == "status":
        res = compute_review_status(
            journal=journal,
            rubrics=rubrics,
            seed=int(args.seed),
            config=cfg,
            write_status=not bool(args.dry_run),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.action == "run":
        mode = "live" if args.live else "offline"
        corpus = Corpus(profile="v2")
        bundle = load_v2_bundle(corpus=corpus)
        res = asyncio.run(
            run_ai_review(
                journal=journal,
                questions=q_by_id,
                rubrics=rubrics,
                corpus_posts=corpus.posts,
                curated_ids=set(bundle["labels"].keys()),
                valid_l3_leaves=set(bundle["router"].tree["l3"].keys()),
                config=cfg,
                mode=mode,
                seed=int(args.seed),
                budget_limit_cny=args.budget_limit_cny,
            )
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.action == "export":
        res = export_review_csv(
            journal=journal,
            questions=q_by_id,
            rubrics=rubrics,
            seed=int(args.seed),
            config=cfg,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    raise ValueError(f"未知 review 子命令：{args.action}")


def _cmd_report(args: argparse.Namespace) -> int:
    cfg = load_eval_config(Path(args.config))
    journal = RunJournal(Path(args.run_dir))
    bm, questions, rubrics = load_benchmark_dataset(
        Path(args.benchmark_dir),
        require_full_100=False,
        require_frozen=False,
        config=cfg,
    )
    out_dir = Path(args.output_dir) if args.output_dir else None
    res = generate_evaluation_report(
        journal=journal,
        questions=questions,
        rubrics=rubrics,
        config=cfg,
        benchmark_manifest=bm,
        output_dir=out_dir,
        review_seed=int(args.seed),
    )
    print(
        json.dumps(
            {
                "report_md": res["report_md"],
                "summary_csv": res["summary_csv"],
                "paired_csv": res["paired_csv"],
                "stability_csv": res["stability_csv"],
                "failures_csv": res["failures_csv"],
                "strong_retest_queue": res["strong_retest_queue"],
                "publish_ready": res["publish_ready"],
                "avg_ttft_ms_by_arm": {
                    arm: res["ablation"][arm]["overall"]["avg_ttft_ms"]
                    for arm in ("A", "B", "C", "D")
                },
                "completeness": res["completeness"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.app.evaluation_v2",
        description="Agentic Search V2 正式问答评测工具（全 AI 审核与复审，默认离线，只读校验/规划/状态/重算零外部请求）。",
    )
    parser.add_argument("--config", default=str(EVAL_CONFIG_PATH), help="评测配置文件路径")
    sub = parser.add_subparsers(dest="command", required=True)

    # validate
    p_val = sub.add_parser("validate", help="只读校验配置、题库、运行目录或估算费用（零模型请求）")
    p_val.add_argument("--benchmark-dir", help="待校验题库目录")
    p_val.add_argument("--run-dir", help="待校验运行目录")
    p_val.add_argument("--require-full-100", action="store_true", help="强制检查 100 题四领域配额")
    p_val.add_argument("--require-frozen", action="store_true", help="强制检查题库已冻结且非合成")
    p_val.add_argument("--check-corpus", action="store_true", help="校验参考帖是否存在于 V2 语料中")
    p_val.add_argument("--estimate-cost", action="store_true", help="输出 400+800 轨迹费用区间估算")
    p_val.set_defaults(func=_cmd_validate)

    # offline
    p_off = sub.add_parser("offline", help="运行完全离线模拟批次并生成模拟报告（零模型请求）")
    p_off.add_argument("--run-id", default="smoke", help="离线运行 ID")
    p_off.add_argument("--run-dir", help="自定义离线输出目录")
    p_off.add_argument("--benchmark-dir", help="可选：使用指定题库目录；省略时生成合成题集")
    p_off.add_argument("--synthetic-count", type=int, default=8, help="合成题集题量（支持 1..100）")
    p_off.add_argument("--batches", default="ablation,sampling", help="运行批次：ablation,sampling")
    p_off.add_argument("--as-of", default="2026-12-26", help="固定评测日期 YYYY-MM-DD")
    p_off.add_argument("--budget-limit-cny", type=float, default=None, help="可选：模拟费用上限")
    p_off.add_argument("--resume", action="store_true", help="从已有离线目录断点续跑")
    p_off.set_defaults(func=_cmd_offline)

    # benchmark
    p_bench = sub.add_parser("benchmark", help="正式题库排重、程序审核、AI 初审/复审与日志派生冻结")
    p_bench.add_argument("action", choices=("audit", "ai-audit", "freeze", "exclusions", "synthetic"))
    p_bench.add_argument("--benchmark-dir", help="题库目录（audit / ai-audit / freeze）")
    p_bench.add_argument("--output-dir", help="输出目录（synthetic）")
    p_bench.add_argument("--output", default="exclusions.jsonl", help="历史题排重输出文件（exclusions）")
    p_bench.add_argument("--version", default="v2-qa-100-v1", help="题库版本号")
    p_bench.add_argument("--count", type=int, default=100, help="合成题数量")
    p_bench.add_argument("--seed", type=int, default=20261226, help="20 题分层抽查种子")
    p_bench.add_argument("--require-full-100", action="store_true", help="审核时校验完整 100 题配额")
    p_bench.add_argument("--live", action="store_true", help="显式启用在线题库 AI 审核（需预算上限）")
    p_bench.add_argument("--budget-limit-cny", type=float, default=None, help="在线 AI 审核预算上限（CNY）")
    p_bench.add_argument("--notes", default="", help="冻结备注")
    p_bench.set_defaults(func=_cmd_benchmark)

    # run
    p_run = sub.add_parser("run", help="执行评测批次（默认离线；在线须显式传 --live 与 --budget-limit-cny）")
    p_run.add_argument("--run-id", required=True, help="唯一批次运行 ID")
    p_run.add_argument("--run-dir", help="自定义运行目录")
    p_run.add_argument("--benchmark-dir", required=True, help="题库目录（在线运行须为已冻结正式 100 题）")
    p_run.add_argument("--batches", default="ablation", help="执行批次：ablation 或 sampling 或 ablation,sampling")
    p_run.add_argument("--schedule-batches", default=None, help="新建 run 时写入 tasks.jsonl 的计划批次（live 默认 ablation,sampling）")
    p_run.add_argument("--as-of", default=None, help="固定评测日期 YYYY-MM-DD（续跑沿用原日期）")
    p_run.add_argument("--live", action="store_true", help="显式启用在线模型请求（需授权与预算上限）")
    p_run.add_argument("--budget-limit-cny", type=float, default=None, help="硬费用上限（CNY）")
    p_run.add_argument("--concurrency", type=int, default=1, help="并发执行任务数（默认 1，在线推荐 4）")
    p_run.add_argument("--progress-every", type=int, default=10, help="每完成 N 条输出一次进度（0 关闭）")
    p_run.add_argument("--resume", action="store_true", help="显式断点续跑原批次")
    p_run.add_argument("--strong-retest", action="store_true", help="预留强模型复测开关（首轮默认关闭）")
    p_run.set_defaults(func=_cmd_run)

    # review (all-AI blind review & arbitration + read-only CSV viewer)
    p_rev = sub.add_parser("review", help="全 AI 盲审复评队列规划、执行、状态核查与只读查看表导出")
    p_rev.add_argument("action", choices=("plan", "run", "status", "export"))
    p_rev.add_argument("--run-dir", required=True, help="目标运行目录")
    p_rev.add_argument("--benchmark-dir", required=True, help="题库目录")
    p_rev.add_argument("--seed", type=int, default=20261226, help="分层随机抽查种子")
    p_rev.add_argument("--dry-run", action="store_true", help="只读预览，不写入 review_plan.jsonl / review_status.json")
    p_rev.add_argument("--live", action="store_true", help="显式启用在线 AI 复审与仲裁（需预算上限）")
    p_rev.add_argument("--budget-limit-cny", type=float, default=None, help="AI 复审与仲裁硬费用上限（CNY）")
    p_rev.set_defaults(func=_cmd_review)

    # report
    p_rep = sub.add_parser("report", help="从本地记录与有效 AI 终判重建全部报表与 Markdown 报告（零模型请求）")
    p_rep.add_argument("--run-dir", required=True, help="目标运行目录")
    p_rep.add_argument("--benchmark-dir", required=True, help="题库目录")
    p_rep.add_argument("--output-dir", default=None, help="可选：输出到独立版本目录（不覆盖原报告）")
    p_rep.add_argument("--seed", type=int, default=20261226, help="分层随机抽查种子")
    p_rep.set_defaults(func=_cmd_report)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
