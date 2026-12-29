"""Offline retrieval invariance replay and paired V2 latency/cost benchmark harness.

Default mode (`replay`) runs strictly offline against the pinned V2 corpus and read-only
historical traces without making any live API calls or mutating historical directories.
Live paired A/B testing requires an explicit `--live` flag and writes to a fresh directory.
"""
import argparse
import asyncio
from datetime import datetime
import json
import math
from pathlib import Path
import random
import statistics
import time

from backend.app.agent import Agent
from backend.app.latency import (
    LatencyFlags,
    RuntimeBudgetController,
    llm_wall_clock_ms,
    usage_cost_breakdown,
)
from backend.app.llm import DeepSeek
from backend.app.retrieval import COMMUNITY, MODES, Retriever, TAG, merge
from backend.app.schemas import CONFIG, ROOT
from backend.app.store import Corpus, load_v2_bundle, save

HISTORICAL_RUN = ROOT / "runs/v2/live-verified-20261226"
CASES_PATH = ROOT / "runs/v2/live-audit-20261226/cases.json"


def _percentiles(values: list[float]) -> dict:
    if not values:
        return {"count": 0, "mean": None, "median": None, "p95": None, "max": None}
    ordered = sorted(values)
    p95_idx = min(len(ordered) - 1, math.ceil(len(ordered) * 0.95) - 1)
    return {
        "count": len(ordered),
        "mean": round(statistics.fmean(ordered), 2),
        "median": round(statistics.median(ordered), 2),
        "p95": round(ordered[p95_idx], 2),
        "max": round(ordered[-1], 2),
    }


def _case_category(case: dict) -> str:
    cid = case["id"]
    if cid in ("F7", "T7", "B7", "P7"):
        return "negative_missing"
    if cid in ("F8", "T8", "B8", "P8"):
        return "realtime"
    if case.get("previous"):
        return "follow_up"
    if cid.startswith("X"):
        return "multi_topic"
    return "normal"


def replay_fixed_queries(trace_dir: Path = HISTORICAL_RUN / "traces", cases_path: Path = CASES_PATH) -> dict:
    """Verify 100% retrieval invariance (order, excerpts, refs) with query analysis cache OFF vs ON."""
    corpus = Corpus(profile="v2")
    bundle = load_v2_bundle(corpus=corpus)
    retriever = Retriever(corpus, **bundle)
    cases = json.loads(cases_path.read_text("utf-8"))

    # Warm up ONNX / jieba once outside timing loop.
    warm_req = retriever.router.prepare("热身查询")
    retriever.search(COMMUNITY, warm_req, CONFIG["per_call"], 1, "warm", use_analysis_cache=False)

    target_hits = 0
    target_total = 0
    neg_false_hits = 0
    neg_total = 0
    mismatches = []
    off_ms = []
    on_ms = []

    for case in cases:
        trace_path = trace_dir / f"{case['id']}.json"
        if not trace_path.exists():
            continue
        trace = json.loads(trace_path.read_text("utf-8"))
        events = trace.get("events", [])
        rounds: dict[int, list[str]] = {}
        for ev in events:
            if ev.get("event") == "tool_start":
                r = int(ev.get("round", 1))
                q = ev.get("query", "")
                if q and q not in rounds.setdefault(r, []):
                    rounds[r].append(q)

        outputs_by_mode = {}
        for use_cache in (False, True):
            t0 = time.perf_counter()
            sources = []
            for round_no in sorted(rounds):
                round_results = []
                for idx, q_text in enumerate(rounds[round_no], 1):
                    rq = retriever.router.prepare(q_text)
                    if use_cache:
                        retriever.hybrid.prepare_request(rq, gated=True)
                    for tool in MODES["dual"]:
                        res = retriever.search(
                            tool, rq, CONFIG["per_call"], round_no, f"r{round_no}-{idx}",
                            use_analysis_cache=use_cache,
                        )
                        round_results.append(res)
                merge(sources, round_results, CONFIG["round_caps"][min(round_no, 2) - 1])
            elapsed = (time.perf_counter() - t0) * 1000.0
            (on_ms if use_cache else off_ms).append(elapsed)
            outputs_by_mode[use_cache] = [
                (s["ref"], s["post_id"], s["title"], s["published_at"], s["excerpt"])
                for s in sources
            ]

        if outputs_by_mode[False] != outputs_by_mode[True]:
            mismatches.append({"id": case["id"], "off": outputs_by_mode[False], "on": outputs_by_mode[True]})

        found_records = {
            corpus.posts[item[1]]["source_record"]
            for item in outputs_by_mode[True]
            if item[1] in corpus.posts
        }
        expected = set(case.get("records") or [])
        if expected:
            target_total += len(expected)
            target_hits += len(expected & found_records)
        elif case["id"] in ("F7", "T7", "B7", "P7"):
            neg_total += 1
            if found_records:
                neg_false_hits += 1

    return {
        "cases_replayed": len(off_ms),
        "target_hits": target_hits,
        "target_total": target_total,
        "negative_false_recall": neg_false_hits,
        "negative_total": neg_total,
        "exact_invariance": len(mismatches) == 0,
        "mismatches": mismatches,
        "cache_off_ms": _percentiles(off_ms),
        "cache_on_ms": _percentiles(on_ms),
    }


def summarize_arm_runs(records: list[dict], *, pricing: dict | None = None) -> dict:
    """Summarize latency, first-paragraph coverage, failures, and cost across submitted runs."""
    submitted = len(records)
    errors = [r for r in records if r["terminal"] != "done"]
    done_rows = [r for r in records if r["terminal"] == "done"]
    answered = [r for r in done_rows if r.get("kind") == "answer" and (r.get("answer") or "").strip()]
    early = [r for r in answered if r.get("early_first_paragraph")]

    all_usage = [u for r in records for u in (r.get("usage") or [])]
    cost = usage_cost_breakdown(all_usage, pricing=pricing)
    avg_cost = round(cost["total_cost_upper_bound"] / submitted, 8) if submitted else 0.0
    avg_actual_cost = round(cost["actual_cost"] / submitted, 8) if submitted else 0.0
    avg_pending_cost = round(cost["pending_reconciliation_cost"] / submitted, 8) if submitted else 0.0

    skip_reasons: dict[str, int] = {}
    gap_recovery_attempted = 0
    gap_recovery_succeeded = 0
    for r in done_rows:
        t = r.get("timing") or {}
        if not r.get("early_first_paragraph"):
            reason = t.get("early_skip_reason") or "none"
            skip_reasons[reason] = skip_reasons.get(reason, 0) + 1
        if t.get("gap_recovery_attempted"):
            gap_recovery_attempted += 1
        if t.get("gap_recovery_succeeded"):
            gap_recovery_succeeded += 1

    by_category: dict[str, dict] = {}
    for cat in sorted({r["category"] for r in records}):
        sub = [r for r in records if r["category"] == cat]
        sub_ans = [r for r in sub if r["terminal"] == "done" and r.get("kind") == "answer"]
        by_category[cat] = {
            "count": len(sub),
            "failure_rate": round(sum(r["terminal"] != "done" for r in sub) / len(sub), 4),
            "total_ms": _percentiles([r["total_ms"] for r in sub]),
            "first_answer_ms": _percentiles([r["first_answer_ms"] for r in sub_ans if r["first_answer_ms"] is not None]),
        }

    return {
        "submitted": submitted,
        "failure_count": len(errors),
        "failure_rate": round(len(errors) / submitted, 4) if submitted else 0.0,
        "total_ms": _percentiles([r["total_ms"] for r in records]),
        "llm_wall_ms": _percentiles([r["llm_wall_ms"] for r in records]),
        "answered_count": len(answered),
        "early_first_paragraph_count": len(early),
        "early_first_paragraph_coverage": round(len(early) / len(answered), 4) if answered else 0.0,
        "early_skip_reasons": skip_reasons,
        "gap_recovery_attempted": gap_recovery_attempted,
        "gap_recovery_succeeded": gap_recovery_succeeded,
        "first_answer_all_answered_ms": _percentiles(
            [r["first_answer_ms"] for r in answered if r["first_answer_ms"] is not None]
        ),
        "first_answer_early_subset_ms": _percentiles(
            [r["first_answer_ms"] for r in early if r["first_answer_ms"] is not None]
        ),
        "cost": {
            **cost,
            "avg_cost_per_submitted_query": avg_cost,
            "avg_actual_cost_per_submitted_query": avg_actual_cost,
            "avg_pending_cost_per_submitted_query": avg_pending_cost,
        },
        "by_category": by_category,
    }


def compare_arms(baseline_summary: dict, candidate_summary: dict) -> dict:
    base_cost = baseline_summary["cost"]["avg_cost_per_submitted_query"]
    cand_cost = candidate_summary["cost"]["avg_cost_per_submitted_query"]
    cand_actual = candidate_summary["cost"]["avg_actual_cost_per_submitted_query"]
    cost_delta_pct = ((cand_cost - base_cost) / base_cost * 100.0) if base_cost > 0 else 0.0
    actual_cost_delta_pct = ((cand_actual - base_cost) / base_cost * 100.0) if base_cost > 0 else 0.0
    base_mean = baseline_summary["total_ms"]["mean"] or 0.0
    cand_mean = candidate_summary["total_ms"]["mean"] or 0.0
    unreconciled = bool(
        baseline_summary["cost"].get("has_unreconciled_cost")
        or candidate_summary["cost"].get("has_unreconciled_cost")
    )
    unbounded = bool(
        baseline_summary["cost"].get("unbounded_unknown_calls")
        or candidate_summary["cost"].get("unbounded_unknown_calls")
    )
    if unbounded or unreconciled:
        budget_status = "pending_reconciliation"
        within_budget = False
    elif cost_delta_pct <= 15.0:
        budget_status = "passed"
        within_budget = True
    else:
        budget_status = "exceeded"
        within_budget = False
    return {
        "total_mean_delta_ms": round(cand_mean - base_mean, 2),
        "cost_delta_pct": round(cost_delta_pct, 2),
        "actual_cost_delta_pct": round(actual_cost_delta_pct, 2),
        "has_unreconciled_cost": unreconciled,
        "budget_status": budget_status,
        "within_15pct_cost_budget": within_budget,
    }


async def run_paired_live(
    *,
    out_dir: Path,
    candidate_flags: LatencyFlags,
    repeats: int = 3,
    case_ids: set[str] | None = None,
    seed: int = 42,
) -> dict:
    """Alternately run baseline and candidate arms on the same frozen corpus and cases."""
    corpus = Corpus(profile="v2")
    bundle = load_v2_bundle(corpus=corpus)
    retriever = Retriever(corpus, **bundle)
    cases = json.loads(CASES_PATH.read_text("utf-8"))
    if case_ids:
        cases = [c for c in cases if c["id"] in case_ids]

    baseline_flags = LatencyFlags.baseline()
    arms = {"baseline": baseline_flags, "candidate": candidate_flags}
    probe_model = DeepSeek.configured(shared_pool=False).model
    cand_budget = RuntimeBudgetController.for_model(probe_model, candidate_flags)
    records: dict[str, list[dict]] = {"baseline": [], "candidate": []}
    cold_starts: dict[str, dict] = {}
    out_dir.mkdir(parents=True, exist_ok=True)

    async def execute_one(arm: str, case: dict, repeat_idx: int, prev_context: dict | None):
        flags = arms[arm]
        client = DeepSeek.configured(shared_pool=flags.shared_http_pool)
        agent = Agent(
            corpus,
            retriever,
            client,
            flags=flags,
            budget_controller=cand_budget if arm == "candidate" else None,
        )
        events = []
        t0 = time.perf_counter()
        first_delta_ms = None
        try:
            async for ev in agent.events(case["query"], mode="dual", context=prev_context):
                events.append(ev)
                if ev.get("event") == "answer_delta" and first_delta_ms is None and ev.get("text", "").strip():
                    first_delta_ms = int((time.perf_counter() - t0) * 1000)
        finally:
            await client.close()
        total_ms = int((time.perf_counter() - t0) * 1000)
        terminal = events[-1] if events else {"event": "error"}
        usage = terminal.get("usage") or client.usage
        timing = terminal.get("timing") or {}
        row = {
            "arm": arm,
            "repeat": repeat_idx,
            "id": case["id"],
            "category": _case_category(case),
            "query": case["query"],
            "terminal": terminal.get("event", "error"),
            "kind": terminal.get("kind"),
            "answer": terminal.get("answer", ""),
            "rounds": terminal.get("rounds", 0),
            "total_ms": total_ms,
            "first_answer_ms": timing.get("first_answer_ms", first_delta_ms),
            "llm_wall_ms": llm_wall_clock_ms(usage),
            "early_first_paragraph": bool(timing.get("early_first_paragraph")),
            "timing": timing,
            "verification": terminal.get("verification"),
            "usage": usage,
            "events": events,
        }
        return row

    try:
        # Separate cold-start probe for each arm before timed paired repeats.
        for arm in ("baseline", "candidate"):
            cold_starts[arm] = await execute_one(arm, cases[0], 0, None)

        for rep in range(1, repeats + 1):
            arm_order = ("baseline", "candidate") if rep % 2 == 1 else ("candidate", "baseline")
            prev_by_arm: dict[str, dict[str, dict]] = {"baseline": {}, "candidate": {}}
            for case in cases:
                for arm in arm_order:
                    prev_ctx = None
                    if case.get("previous") and case["previous"] in prev_by_arm[arm]:
                        prev_row = prev_by_arm[arm][case["previous"]]
                        plan_ev = next((e for e in prev_row["events"] if e.get("event") == "plan"), {})
                        resolved = plan_ev.get("resolved_query") or prev_row["query"]
                        summary = f"补全问题：{resolved}"
                        prev_ctx = {
                            "recent": [{"question": prev_row["query"], "summary": summary[:300]}],
                            "pending_clarification": None,
                        }
                    row = await execute_one(arm, case, rep, prev_ctx)
                    prev_by_arm[arm][case["id"]] = row
                    records[arm].append(row)
                    print(
                        f"[rep={rep} {arm} {case['id']}] {row['terminal']}/{row['kind']} "
                        f"total={row['total_ms']}ms first={row['first_answer_ms']}ms "
                        f"early={row['early_first_paragraph']} calls={len(row['usage'])}",
                        flush=True,
                    )
    finally:
        await DeepSeek.close_shared_pools()

    baseline_summary = summarize_arm_runs(records["baseline"])
    candidate_summary = summarize_arm_runs(records["candidate"])
    comparison = compare_arms(baseline_summary, candidate_summary)

    # Build blinded side-by-side review file for unbiased quality evaluation.
    rng = random.Random(seed)
    blinded = []
    for case in cases:
        b_row = next((r for r in records["baseline"] if r["id"] == case["id"] and r["repeat"] == 1), None)
        c_row = next((r for r in records["candidate"] if r["id"] == case["id"] and r["repeat"] == 1), None)
        if b_row and c_row:
            flip = rng.choice([True, False])
            blinded.append({
                "id": case["id"],
                "query": case["query"],
                "rubric": case["rubric"],
                "option_A": c_row["answer"] if flip else b_row["answer"],
                "option_B": b_row["answer"] if flip else c_row["answer"],
                "_key": {"A": "candidate" if flip else "baseline", "B": "baseline" if flip else "candidate"},
            })

    summary = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "repeats": repeats,
        "cases": len(cases),
        "baseline_flags": baseline_flags.as_dict(),
        "candidate_flags": candidate_flags.as_dict(),
        "cold_start_ms": {k: v["total_ms"] for k, v in cold_starts.items()},
        "baseline": baseline_summary,
        "candidate": candidate_summary,
        "comparison": comparison,
    }
    save(out_dir / "summary.json", summary)
    save(out_dir / "blinded_review.json", blinded)
    for arm in ("baseline", "candidate"):
        save(out_dir / f"{arm}_runs.jsonl", records[arm], lines=True)
    return summary


def main():
    parser = argparse.ArgumentParser(description="V2 latency replay and paired benchmark harness")
    parser.add_argument("--mode", choices=("replay", "live-paired"), default="replay")
    parser.add_argument("--live", action="store_true", help="Explicitly authorize paid live API calls")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--cases", type=str, default="", help="Comma-separated case IDs subset (e.g. F1,B4,X4)")
    parser.add_argument("--out", type=str, default="")
    parser.add_argument("--no-http-pool", action="store_true")
    parser.add_argument("--no-analysis-cache", action="store_true")
    parser.add_argument("--no-parallel-check-facts", action="store_true")
    parser.add_argument("--no-parallel-verify-compose", action="store_true")
    parser.add_argument("--no-early-lead", action="store_true")
    args = parser.parse_args()

    if args.mode == "replay":
        report = replay_fixed_queries()
        print(json.dumps(report, ensure_ascii=False, indent=2))
        if not report["exact_invariance"]:
            raise SystemExit(1)
        return

    if not args.live:
        raise SystemExit("Paid live paired benchmark requires explicit --live flag.")

    flags = LatencyFlags(
        shared_http_pool=not args.no_http_pool,
        query_analysis_cache=not args.no_analysis_cache,
        parallel_check_facts=not args.no_parallel_check_facts,
        parallel_verify_compose=not args.no_parallel_verify_compose,
        early_first_paragraph=not args.no_early_lead,
    )
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = Path(args.out) if args.out else (ROOT / "runs/v2" / f"latency-eval-{stamp}")
    case_ids = {s.strip() for s in args.cases.split(",") if s.strip()} if args.cases else None
    summary = asyncio.run(run_paired_live(out_dir=out_dir, candidate_flags=flags, repeats=args.repeats, case_ids=case_ids))
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
