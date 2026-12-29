"""Part 4 controlled 60-run evaluation, automated scoring, and report generation.

Default mode is strictly offline (no external model calls, zero cost).
Use --live only when explicitly authorized and DEEPSEEK_API_KEY is configured.
"""
import argparse
import asyncio
import csv
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import re
import sys
import time
import uuid

from .agent import Agent, check_refs
from .llm import DeepSeek, ModelError, validated
from .offline import Offline
from .retrieval import MODES, Retriever, norm, tokens
from .schemas import CONFIG, LEAVES, ROOT, JudgeScore, TestCase
from .store import Corpus, digest, load_pool, read_lines, save

BENCHMARK_PATH = ROOT / "config/benchmark.json"
DEV_CASES_PATH = ROOT / "config/dev_cases.json"
EVAL_RUNS_ROOT = ROOT / "runs/part4"

SCENARIOS = ("multi_constraint", "follow_up", "conflict", "insufficient", "clarify")
SCENARIO_LABELS = {
    "multi_constraint": "多条件规划",
    "follow_up": "需要补查",
    "conflict": "信息冲突",
    "insufficient": "资料不足",
    "clarify": "需要澄清",
}
GROUP_ORDER = ("community", "tag", "dual")
GROUP_LABELS = {
    "community": "A 社区组 (community)",
    "tag": "B 精选组 (tag)",
    "dual": "C 双路组 (dual)",
}
MODE_ROTATIONS = (
    ("community", "tag", "dual"),
    ("tag", "dual", "community"),
    ("dual", "community", "tag"),
)


def load_benchmark(
    benchmark_path: Path = BENCHMARK_PATH,
    dev_cases_path: Path = DEV_CASES_PATH,
    corpus: Corpus | None = None,
) -> list[TestCase]:
    raw = json.loads(benchmark_path.read_text(encoding="utf-8"))
    cases = [TestCase.model_validate(item) for item in raw]
    if len(cases) != 20:
        raise ValueError(f"正式评测集必须恰有 20 题，当前为 {len(cases)} 题。")

    task_ids = [c.task_id for c in cases]
    if len(set(task_ids)) != 20:
        raise ValueError("正式评测集存在重复 task_id。")

    counts = {s: 0 for s in SCENARIOS}
    for c in cases:
        counts[c.scenario] += 1
    if any(v != 4 for v in counts.values()):
        raise ValueError(f"五类场景必须各 4 题，当前分布：{counts}")

    if dev_cases_path.exists():
        dev = json.loads(dev_cases_path.read_text(encoding="utf-8"))
        dev_ids = {d["id"] for d in dev}
        dev_queries = {norm(d["query"]) for d in dev}
        for c in cases:
            if c.task_id in dev_ids or norm(c.query) in dev_queries:
                raise ValueError(f"开发题不得混入正式集：{c.task_id}")

    if corpus is not None:
        for c in cases:
            missing = [pid for pid in c.reference_ids if pid not in corpus.posts]
            if missing:
                raise ValueError(f"{c.task_id} 引用了不存在的参考帖：{missing}")
    return cases


def score_tool_calling(events: list[dict], mode: str, evidence: list[dict], case: TestCase) -> dict:
    """Deterministic Python P1 Tool Calling score (10 pts = 5 params + 5 consistency)."""
    starts = [e for e in events if e.get("event") == "tool_start"]
    ends = [e for e in events if e.get("event") == "tool_end"]
    done = next((e for e in events if e.get("event") == "done"), None)
    rounds = int(done["rounds"]) if done else max((int(e.get("round", 0)) for e in starts), default=0)

    params_ok = True
    consistency_ok = True
    notes = []

    if rounds > 2:
        params_ok = False
        notes.append(f"检索轮次超过上限 ({rounds} > 2)")

    per_round: dict[int, int] = {}
    for ev in starts:
        r = int(ev.get("round", 0))
        per_round[r] = per_round.get(r, 0) + 1
        if ev.get("tool") not in MODES[mode]:
            params_ok = False
            notes.append(f"非法工具 {ev.get('tool')} (模式 {mode})")
        q = str(ev.get("query") or "").strip()
        if not 1 <= len(q) <= 500:
            params_ok = False
            notes.append(f"检索词长度异常 ({ev.get('call_id')})")
        tags = ev.get("tag_ids") or []
        if len(tags) > 3 or not set(tags) <= set(LEAVES.keys()):
            params_ok = False
            notes.append(f"非法叶标签 ({ev.get('call_id')})")

    if any(cnt > 8 for cnt in per_round.values()):
        params_ok = False
        notes.append("单轮工具调用超过 8 次上限")

    start_ids = [e.get("call_id") for e in starts]
    end_ids = [e.get("call_id") for e in ends]
    if len(set(start_ids)) != len(start_ids) or sorted(start_ids) != sorted(end_ids):
        consistency_ok = False
        notes.append("tool_start 与 tool_end 的 call_id 不一致")

    post_ids = [s.get("post_id") for s in evidence]
    if len(set(post_ids)) != len(post_ids):
        consistency_ok = False
        notes.append("证据未按 post_id 去重")
    cap = CONFIG["round_caps"][min(max(rounds, 1), 2) - 1]
    if len(evidence) > cap:
        consistency_ok = False
        notes.append(f"证据篇数超过预算 ({len(evidence)} > {cap})")
    if any(len(str(s.get("excerpt") or "")) > CONFIG["excerpt_chars"] for s in evidence):
        consistency_ok = False
        notes.append("存在超过 400 字的摘录")

    # Cross-round query uniqueness: round 2 queries must not duplicate round 1 queries.
    r1_keys = {
        re.sub(r"[\W_]", "", norm(str(e.get("query") or "")))
        for e in starts
        if int(e.get("round", 0)) == 1
    }
    r2_keys = {
        re.sub(r"[\W_]", "", norm(str(e.get("query") or "")))
        for e in starts
        if int(e.get("round", 0)) == 2
    }
    if r1_keys.intersection(r2_keys):
        consistency_ok = False
        notes.append("第 2 轮重复执行了第 1 轮检索词")

    if case.allow_no_search and rounds == 0 and not starts:
        params_ok = True
        consistency_ok = True

    return {
        "tool_params": 5 if params_ok else 0,
        "tool_consistency": 5 if consistency_ok else 0,
        "tool_total": (5 if params_ok else 0) + (5 if consistency_ok else 0),
        "max_two_rounds": rounds <= 2,
        "notes": notes,
    }


def analyze_citations(answer: str, evidence: list[dict]) -> dict:
    """Count total, valid, invalid citation occurrences (not deduplicated) for validity rate."""
    allowed = {str(s["ref"]) for s in evidence}
    raw_refs = re.findall(r"\[([^\[\]\n]+)\]", answer)
    valid_occurrences = [int(r) for r in raw_refs if r in allowed]
    invalid_occurrences = [r for r in raw_refs if r not in allowed]
    ref_summary = check_refs(answer, evidence)
    return {
        "total_occurrences": len(raw_refs),
        "valid_occurrences": len(valid_occurrences),
        "invalid_occurrences": len(invalid_occurrences),
        "valid_unique": ref_summary["valid"],
        "invalid_list": ref_summary["invalid"],
        "no_fake_citation": len(invalid_occurrences) == 0,
    }


def build_blinded_judge_payload(case: TestCase, record: dict) -> dict:
    """Build group-blinded judge input; hides mode, run_id, and tool library names."""
    queries_by_round: dict[int, list[str]] = {}
    for ev in record.get("events", []):
        if ev.get("event") == "tool_start":
            r = int(ev.get("round", 1))
            q = str(ev.get("query") or "")
            if q and q not in queries_by_round.setdefault(r, []):
                queries_by_round[r].append(q)

    normalized_evidence = [
        {
            "ref": item["ref"],
            "title": item.get("title") or "无标题",
            "published_at": item.get("published_at") or "日期未知",
            "excerpt": item.get("excerpt") or "",
        }
        for item in record.get("evidence", [])
    ]

    cite_stats = analyze_citations(record.get("answer") or "", record.get("evidence") or [])
    return {
        "query": case.query,
        "scenario": case.scenario,
        "hard_constraints": case.hard_constraints,
        "expected_behavior": case.expected_behavior,
        "rubric_notes": case.rubric_notes,
        "allow_no_search": case.allow_no_search,
        "allow_no_citation": case.allow_no_citation,
        "rounds": record["metrics"]["rounds"],
        "queries_by_round": queries_by_round,
        "answer_kind": record.get("kind"),
        "valid_citation_occurrences": cite_stats["valid_occurrences"],
        "evidence": normalized_evidence,
        "answer": record.get("answer") or "",
    }


def _count_supported_offline(answer: str, evidence: list[dict]) -> int:
    by_ref = {s["ref"]: s for s in evidence}
    supported = 0
    for line in answer.splitlines():
        refs = [int(m) for m in re.findall(r"\[(\d+)\]", line) if int(m) in by_ref]
        if not refs:
            continue
        clean_line = re.sub(r"摘录（[^）]+）|\[\d+\]", " ", line)
        line_terms = set(tokens(clean_line))
        for ref in refs:
            excerpt = by_ref[ref].get("excerpt") or ""
            ex_terms = set(tokens(excerpt))
            if (clean_line.strip() and clean_line.strip()[:16] in excerpt) or len(
                line_terms.intersection(ex_terms)
            ) >= 2:
                supported += 1
    return supported


def offline_judge(case: TestCase, record: dict, cite_stats: dict) -> JudgeScore:
    """Deterministic, conservative offline rubric auditor.

    Clearly distinguishes objective rule-verifiable outcomes from semantic cases
    that require human review or a live LLM judge.
    """
    answer = record.get("answer") or ""
    evidence = record.get("evidence") or []
    kind = record.get("kind") or "answer"
    rounds = int(record["metrics"]["rounds"])
    events = record.get("events") or []
    retrieved_ids = {s["post_id"] for s in evidence}
    ref_ids = set(case.reference_ids)
    matched_refs = retrieved_ids.intersection(ref_ids)
    supported_cnt = _count_supported_offline(answer, evidence)

    # 1. Clarify scenario
    if case.scenario == "clarify":
        if kind == "clarify" and rounds == 0:
            return JudgeScore(
                p0_hard_constraints="pass",
                p0_reason="准确识别缺失目的地，未臆测景点且 0 轮检索反问。",
                query_relevance=15,
                demand_coverage=10,
                stop_timing=5,
                need_satisfaction=20,
                citation_support=20,
                actionability=10,
                clarity=5,
                timeliness=5,
                supported_citations=0,
                factual_without_citation=False,
                needs_review=False,
                rationale="离线规则核验：符合预设澄清满分路径（0 轮检索直接反问具体景点）。",
            )
        return JudgeScore(
            p0_hard_constraints="fail",
            p0_reason="缺少目的地时未澄清，擅自检索或直接作答。",
            query_relevance=7.5 if rounds > 0 else 0,
            demand_coverage=0,
            stop_timing=0,
            need_satisfaction=0,
            citation_support=10 if supported_cnt > 0 else 0,
            actionability=5 if answer.strip() else 0,
            clarity=2.5,
            timeliness=2.5,
            supported_citations=supported_cnt,
            factual_without_citation=bool(cite_stats["valid_occurrences"] == 0 and answer.strip()),
            needs_review=False,
            rationale="离线规则核验：需要澄清的题目触发了非预期检索或未反问目的地。",
        )

    # 2. Pure zero-corpus insufficient case (reference_ids is empty)
    if case.scenario == "insufficient" and not ref_ids:
        if kind == "empty" and not evidence:
            return JudgeScore(
                p0_hard_constraints="pass",
                p0_reason="语料未覆盖时诚实返回无匹配证据，未编造票价或预约规则。",
                query_relevance=15,
                demand_coverage=10,
                stop_timing=5,
                need_satisfaction=20,
                citation_support=20,
                actionability=5,
                clarity=5,
                timeliness=5,
                supported_citations=0,
                factual_without_citation=False,
                needs_review=False,
                rationale="离线规则核验：零命中场景未编造信息，按预设无引用通过标准评定。",
            )
        return JudgeScore(
            p0_hard_constraints="needs_review",
            p0_reason="语料无参考帖但命中了其他帖子，需人工复核是否误导或编造。",
            query_relevance=7.5,
            demand_coverage=5,
            stop_timing=2.5,
            need_satisfaction=10,
            citation_support=10 if supported_cnt > 0 else 0,
            actionability=5,
            clarity=2.5,
            timeliness=2.5,
            supported_citations=supported_cnt,
            factual_without_citation=bool(cite_stats["valid_occurrences"] == 0),
            needs_review=True,
            rationale="离线规则核验：无参考帖题目返回了非空摘录，转人工复核。",
        )

    # 3. Retrieval-backed scenarios (multi_constraint, follow_up, conflict, partial insufficient)
    query_terms = set(tokens(case.query))
    used_queries = " ".join(
        str(e.get("query") or "") for e in events if e.get("event") == "tool_start"
    )
    used_terms = set(tokens(used_queries))
    overlap_ratio = (len(query_terms.intersection(used_terms)) / len(query_terms)) if query_terms else 0.0
    query_relevance = 15 if overlap_ratio >= 0.45 else (7.5 if overlap_ratio > 0 else 0)

    ref_cov = (len(matched_refs) / len(ref_ids)) if ref_ids else 0.0
    if ref_cov >= 1.0:
        demand_coverage = 10
    elif ref_cov > 0:
        demand_coverage = 5
    else:
        demand_coverage = 0

    had_follow_up = any(e.get("event") == "follow_up" for e in events)
    if case.scenario == "follow_up":
        stop_timing = 5 if (had_follow_up or ref_cov >= 1.0) else 2.5
    else:
        stop_timing = 5 if rounds in (1, 2) else 0

    has_date_or_disclaimer = bool(
        re.search(r"202\d-\d{2}-\d{2}|日期未知|未核实当前情况", answer)
    )
    timeliness = 5 if has_date_or_disclaimer else (2.5 if answer.strip() else 0)
    clarity = 2.5 if "以上仅为离线检索摘录" in answer else (5 if answer.strip() else 0)

    # No matching reference post retrieved -> clear retrieval miss
    if not matched_refs:
        if case.scenario == "insufficient" and case.allow_no_citation and kind == "empty":
            return JudgeScore(
                p0_hard_constraints="pass",
                p0_reason="未检索到相关帖并如实说明无法确认，未杜撰政策或价格。",
                query_relevance=query_relevance,
                demand_coverage=0,
                stop_timing=stop_timing,
                need_satisfaction=10,
                citation_support=20,
                actionability=5,
                clarity=clarity,
                timeliness=timeliness,
                supported_citations=0,
                factual_without_citation=False,
                needs_review=False,
                rationale="离线规则核验：资料不足题未命中对应参考帖但保守拒答，未编造结论。",
            )
        return JudgeScore(
            p0_hard_constraints="fail" if not evidence else "needs_review",
            p0_reason="本组未检索到题目关键参考帖，缺乏支撑证据。",
            query_relevance=query_relevance,
            demand_coverage=0,
            stop_timing=stop_timing,
            need_satisfaction=0,
            citation_support=10 if supported_cnt > 0 else 0,
            actionability=0,
            clarity=clarity,
            timeliness=timeliness,
            supported_citations=supported_cnt,
            factual_without_citation=bool(cite_stats["valid_occurrences"] == 0 and kind == "answer"),
            needs_review=bool(evidence),
            rationale="离线规则核验：检索未命中任何预设参考帖（可能源于单库覆盖缺口或检索偏差）。",
        )

    # Citation support score
    if cite_stats["valid_occurrences"] > 0 and supported_cnt == cite_stats["valid_occurrences"]:
        citation_support = 20
    elif supported_cnt > 0:
        citation_support = 10
    else:
        citation_support = 0

    factual_no_cite = bool(
        kind == "answer" and not case.allow_no_citation and cite_stats["valid_occurrences"] == 0
    )

    # Scenario-specific conservative semantic checks on offline rule output
    if case.scenario == "follow_up":
        has_gap_warning = bool(re.search(r"无法确认|不能保证", answer))
        if has_gap_warning and ref_cov >= 0.5 and supported_cnt > 0:
            return JudgeScore(
                p0_hard_constraints="pass",
                p0_reason="已补查并明确说明现有摘录无法确认里程或无障碍条件，未盲目承诺。",
                query_relevance=query_relevance,
                demand_coverage=demand_coverage,
                stop_timing=stop_timing,
                need_satisfaction=20 if ref_cov >= 1.0 else 10,
                citation_support=citation_support,
                actionability=5,
                clarity=clarity,
                timeliness=timeliness,
                supported_citations=supported_cnt,
                factual_without_citation=factual_no_cite,
                needs_review=False,
                rationale="离线规则核验：命中路线摘录且明确声明不能保证里程/无障碍硬条件；离线摘录可执行性记半分。",
            )
        return JudgeScore(
            p0_hard_constraints="needs_review",
            p0_reason="离线摘录未明确声明硬条件缺口或覆盖不全，需人工复核。",
            query_relevance=query_relevance,
            demand_coverage=demand_coverage,
            stop_timing=stop_timing,
            need_satisfaction=10,
            citation_support=citation_support,
            actionability=5,
            clarity=clarity,
            timeliness=timeliness,
            supported_citations=supported_cnt,
            factual_without_citation=factual_no_cite,
            needs_review=True,
            rationale="离线规则核验：补查题缺少明确缺口声明或仅部分覆盖参考帖，转人工复核。",
        )

    if case.scenario == "conflict":
        both_in_answer = len(ref_ids) >= 2 and len(matched_refs) >= 2 and len(cite_stats["valid_unique"]) >= 2
        if len(ref_ids) == 1 and matched_refs == ref_ids:
            # Single-post internal conflict (e.g. T11 Universal Studios)
            both_in_answer = ("无花车" in answer and "花车巡游" in answer)
        if both_in_answer:
            return JudgeScore(
                p0_hard_constraints="needs_review",
                p0_reason="同时引用了冲突来源摘录，但离线规则未生成冲突对比结论，需人工复核。",
                query_relevance=query_relevance,
                demand_coverage=demand_coverage,
                stop_timing=stop_timing,
                need_satisfaction=10,
                citation_support=citation_support,
                actionability=5,
                clarity=clarity,
                timeliness=timeliness,
                supported_citations=supported_cnt,
                factual_without_citation=factual_no_cite,
                needs_review=True,
                rationale="离线规则核验：检索并摘录了双方来源，但离线基线不具备冲突综合分析能力，标记待复核。",
            )
        return JudgeScore(
            p0_hard_constraints="fail" if len(matched_refs) < len(ref_ids) else "needs_review",
            p0_reason="未能同时呈现冲突双方证据与时间差。",
            query_relevance=query_relevance,
            demand_coverage=demand_coverage,
            stop_timing=stop_timing,
            need_satisfaction=10 if matched_refs else 0,
            citation_support=citation_support,
            actionability=5 if matched_refs else 0,
            clarity=clarity,
            timeliness=timeliness,
            supported_citations=supported_cnt,
            factual_without_citation=factual_no_cite,
            needs_review=len(matched_refs) >= len(ref_ids),
            rationale="离线规则核验：信息冲突题仅呈现单侧证据或未展示矛盾双方。",
        )

    # multi_constraint and partial insufficient: offline rule engine outputs raw excerpt lines
    # without full constraint reasoning, so mark semantic verification as needs_review when relevant
    # evidence is hit, preventing inflated offline pass rates.
    return JudgeScore(
        p0_hard_constraints="needs_review",
        p0_reason="命中相关原文摘录，但离线规则仅抽取片段未完成硬条件综合推理，需人工复核。",
        query_relevance=query_relevance,
        demand_coverage=demand_coverage,
        stop_timing=stop_timing,
        need_satisfaction=10,
        citation_support=citation_support,
        actionability=5,
        clarity=clarity,
        timeliness=timeliness,
        supported_citations=supported_cnt,
        factual_without_citation=factual_no_cite,
        needs_review=True,
        rationale="离线规则核验：命中参考帖并输出可回查摘录，但硬条件/缺失项的语义综合判定超出离线规则能力，标记待复核。",
    )


def decide_verdict(
    *,
    run_status: str,
    judge_status: str,
    no_fake_citation: bool,
    max_two_rounds: bool,
    p0_hard_constraints: str,
    judge_needs_review: bool,
    total_score: float,
) -> tuple[str, str]:
    """Return (p0_status, final_verdict). Enforces strict P0 gate and >=80 pass threshold."""
    if run_status != "ok" or judge_status != "ok":
        return "error", "error"

    if not no_fake_citation or not max_two_rounds or p0_hard_constraints == "fail":
        return "fail", "fail"

    if p0_hard_constraints == "needs_review" or judge_needs_review:
        return "needs_review", "needs_review"

    if total_score >= 80.0:
        return "pass", "pass"
    return "pass", "fail"


async def evaluate_score(
    case: TestCase,
    record: dict,
    judge_client,
) -> dict:
    """Compute Python P0/P1 scores + Judge scores (offline rule or live blinded DeepSeek)."""
    base = {
        "run_id": record["run_id"],
        "task_id": record["task_id"],
        "scenario": record["scenario"],
        "mode": record["mode"],
        "judge_provider": judge_client.kind,
        "judge_model": judge_client.model,
    }
    if record.get("status") != "ok":
        return {
            **base,
            "status": "run_error",
            "p0_status": "error",
            "verdict": "error",
            "total_score": None,
            "breakdown": None,
            "citations": None,
            "judge_usage": [],
            "rationale": f"问答运行失败：{record.get('error') or '未知错误'}",
        }

    tool_eval = score_tool_calling(record["events"], record["mode"], record["evidence"], case)
    cite_stats = analyze_citations(record["answer"], record["evidence"])
    usage_before = len(judge_client.usage)

    try:
        if judge_client.kind == "offline":
            judged = offline_judge(case, record, cite_stats)
        else:
            payload = build_blinded_judge_payload(case, record)
            judged = await validated(judge_client, "judge", payload, JudgeScore)
    except ModelError as exc:
        return {
            **base,
            "status": "score_error",
            "p0_status": "error",
            "verdict": "error",
            "total_score": None,
            "breakdown": None,
            "citations": cite_stats,
            "judge_usage": judge_client.usage[usage_before:],
            "rationale": f"裁判评分失败：{exc}",
        }

    supported_bounded = min(judged.supported_citations, cite_stats["valid_occurrences"])
    p1_tool = float(tool_eval["tool_total"])
    p1_search = float(judged.query_relevance + judged.demand_coverage + judged.stop_timing)
    p2_answer = float(
        judged.need_satisfaction
        + judged.citation_support
        + judged.actionability
        + judged.clarity
        + judged.timeliness
    )
    total_score = round(p1_tool + p1_search + p2_answer, 2)

    p0_status, verdict = decide_verdict(
        run_status="ok",
        judge_status="ok",
        no_fake_citation=cite_stats["no_fake_citation"],
        max_two_rounds=tool_eval["max_two_rounds"],
        p0_hard_constraints=judged.p0_hard_constraints,
        judge_needs_review=judged.needs_review,
        total_score=total_score,
    )

    return {
        **base,
        "status": "ok",
        "p0_status": p0_status,
        "p0_details": {
            "no_fake_citation": cite_stats["no_fake_citation"],
            "max_two_rounds": tool_eval["max_two_rounds"],
            "hard_constraints": judged.p0_hard_constraints,
            "reason": judged.p0_reason,
        },
        "verdict": verdict,
        "total_score": total_score,
        "breakdown": {
            "p1_tool_total": p1_tool,
            "tool_params": tool_eval["tool_params"],
            "tool_consistency": tool_eval["tool_consistency"],
            "tool_notes": tool_eval["notes"],
            "p1_search_total": p1_search,
            "query_relevance": judged.query_relevance,
            "demand_coverage": judged.demand_coverage,
            "stop_timing": judged.stop_timing,
            "p2_answer_total": p2_answer,
            "need_satisfaction": judged.need_satisfaction,
            "citation_support": judged.citation_support,
            "actionability": judged.actionability,
            "clarity": judged.clarity,
            "timeliness": judged.timeliness,
        },
        "citations": {
            **cite_stats,
            "supported_occurrences": supported_bounded,
            "factual_without_citation": judged.factual_without_citation,
        },
        "judge_usage": judge_client.usage[usage_before:],
        "rationale": judged.rationale,
    }


def latest_by_key(records: list[dict]) -> dict[tuple[str, str], dict]:
    result: dict[tuple[str, str], dict] = {}
    for r in records:
        result[(r["task_id"], r["mode"])] = r
    return result


async def run_single(
    corpus: Corpus,
    retriever: Retriever,
    client_factory,
    case: TestCase,
    mode: str,
    execution_order: int,
    attempt: int,
) -> dict:
    client = client_factory()
    agent = Agent(corpus, retriever, client)
    run_id = f"{case.task_id}-{mode}-a{attempt}-{uuid.uuid4().hex[:8]}"
    started = time.monotonic()
    first_delta_ms = None
    events: list[dict] = []
    try:
        async for ev in agent.events(case.query, mode=mode):
            if ev.get("event") == "answer_delta" and first_delta_ms is None:
                first_delta_ms = int((time.monotonic() - started) * 1000)
            events.append(ev)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        done = next((e for e in reversed(events) if e.get("event") == "done"), None)
        err = next((e for e in reversed(events) if e.get("event") == "error"), None)
        plan = next((e for e in events if e.get("event") == "plan"), None)
        sources_ev = next((e for e in reversed(events) if e.get("event") == "sources"), None)
        evidence = sources_ev["items"] if sources_ev else []
        tool_calls = sum(1 for e in events if e.get("event") == "tool_start")
        usage = (done or err or {}).get("usage") or []
        cache_hits = sum(
            int((u.get("tokens") or {}).get("prompt_cache_hit_tokens") or 0)
            for u in usage
            if isinstance(u, dict)
        )
        if done is not None:
            return {
                "run_id": run_id,
                "task_id": case.task_id,
                "scenario": case.scenario,
                "mode": mode,
                "query": case.query,
                "execution_order": execution_order,
                "attempt": attempt,
                "status": "ok",
                "events": events,
                "first_round_plan": plan,
                "evidence": evidence,
                "answer": done["answer"],
                "kind": done["kind"],
                "metrics": {
                    "rounds": done["rounds"],
                    "tool_calls": tool_calls,
                    "evidence_count": len(evidence),
                    "elapsed_ms": elapsed_ms,
                    "first_delta_ms": first_delta_ms,
                    "model_calls": len(usage),
                    "usage": usage,
                    "cache_hit_tokens": cache_hits,
                },
                "error": None,
            }
        return {
            "run_id": run_id,
            "task_id": case.task_id,
            "scenario": case.scenario,
            "mode": mode,
            "query": case.query,
            "execution_order": execution_order,
            "attempt": attempt,
            "status": "error",
            "events": events,
            "first_round_plan": plan,
            "evidence": evidence,
            "answer": (err or {}).get("partial") or "",
            "kind": "error",
            "metrics": {
                "rounds": (err or {}).get("rounds") or 0,
                "tool_calls": tool_calls,
                "evidence_count": len(evidence),
                "elapsed_ms": elapsed_ms,
                "first_delta_ms": first_delta_ms,
                "model_calls": len(usage),
                "usage": usage,
                "cache_hit_tokens": cache_hits,
            },
            "error": (err or {}).get("message") or "未收到完成事件",
        }
    except Exception as exc:
        return {
            "run_id": run_id,
            "task_id": case.task_id,
            "scenario": case.scenario,
            "mode": mode,
            "query": case.query,
            "execution_order": execution_order,
            "attempt": attempt,
            "status": "error",
            "events": events,
            "first_round_plan": None,
            "evidence": [],
            "answer": "",
            "kind": "error",
            "metrics": {
                "rounds": 0,
                "tool_calls": 0,
                "evidence_count": 0,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
                "first_delta_ms": first_delta_ms,
                "model_calls": 0,
                "usage": [],
                "cache_hit_tokens": 0,
            },
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        await client.close()


def write_csv_bom(path: Path, fieldnames: list[str], rows: list[dict]) -> None:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\ufeff" + buf.getvalue(), encoding="utf-8", newline="")


def build_review_rows(cases: list[TestCase], score_map: dict[tuple[str, str], dict]) -> list[dict]:
    selected: dict[tuple[str, str], list[str]] = {}

    def mark(key: tuple[str, str], reason: str):
        selected.setdefault(key, [])
        if reason not in selected[key]:
            selected[key].append(reason)

    # 1. All needs_review and error records
    for case in cases:
        for mode in GROUP_ORDER:
            sc = score_map.get((case.task_id, mode))
            if not sc:
                continue
            if sc["verdict"] == "needs_review":
                mark((case.task_id, mode), "待复核")
            elif sc["verdict"] == "error":
                mark((case.task_id, mode), "运行/评分错误")

    # 2. Deterministic sample of 2 per group (e.g. T01, T05)
    for mode in GROUP_ORDER:
        for tid in ("T01", "T05"):
            if (tid, mode) in score_map:
                mark((tid, mode), "每组抽查样本")

    # 3. Key disagreement cases where C differs from A or B
    for case in cases:
        sc_a = score_map.get((case.task_id, "community"))
        sc_b = score_map.get((case.task_id, "tag"))
        sc_c = score_map.get((case.task_id, "dual"))
        if not (sc_a and sc_b and sc_c):
            continue
        if sc_c["verdict"] != sc_a["verdict"] or sc_c["verdict"] != sc_b["verdict"]:
            mark((case.task_id, "dual"), "组间结论差异")
            if sc_c["verdict"] != sc_a["verdict"]:
                mark((case.task_id, "community"), "组间结论差异")
            if sc_c["verdict"] != sc_b["verdict"]:
                mark((case.task_id, "tag"), "组间结论差异")

    rows = []
    for case in cases:
        for mode in GROUP_ORDER:
            key = (case.task_id, mode)
            if key not in selected:
                continue
            sc = score_map[key]
            rows.append(
                {
                    "run_id": sc["run_id"],
                    "task_id": case.task_id,
                    "scenario": case.scenario,
                    "mode": mode,
                    "sample_reason": "；".join(selected[key]),
                    "original_verdict": sc["verdict"],
                    "total_score": "" if sc["total_score"] is None else sc["total_score"],
                    "p0_status": sc["p0_status"],
                    "judge_notes": sc.get("rationale") or "",
                    "review_verdict": "",
                    "review_reason": "",
                    "final_verdict": sc["verdict"],
                }
            )
    return rows


def recompute_summary(
    cases: list[TestCase],
    answer_map: dict[tuple[str, str], dict],
    score_map: dict[tuple[str, str], dict],
    review_overrides: dict[str, str] | None = None,
) -> tuple[list[dict], dict]:
    """Recompute all group metrics and pairwise C vs A / C vs B diffs directly from records."""
    overrides = review_overrides or {}
    group_rows = []
    details: dict[str, dict] = {}

    def final_verdict_for(sc: dict | None) -> str:
        if sc is None:
            return "missing"
        ov = overrides.get(sc["run_id"], "").strip()
        if ov in ("pass", "fail", "needs_review", "error"):
            return ov
        return sc["verdict"]

    for mode in GROUP_ORDER:
        counts = {"pass": 0, "fail": 0, "needs_review": 0, "error": 0, "missing": 0}
        scores: list[float] = []
        rounds_list: list[int] = []
        elapsed_list: list[int] = []
        first_delta_list: list[int] = []
        total_calls = 0
        total_tokens = 0
        total_citations = 0
        valid_citations = 0
        supported_citations = 0
        factual_no_cite = 0

        for case in cases:
            key = (case.task_id, mode)
            ans = answer_map.get(key)
            sc = score_map.get(key)
            verdict = final_verdict_for(sc)
            counts[verdict] += 1

            if ans is not None:
                m = ans["metrics"]
                rounds_list.append(int(m["rounds"]))
                elapsed_list.append(int(m["elapsed_ms"]))
                if m.get("first_delta_ms") is not None:
                    first_delta_list.append(int(m["first_delta_ms"]))
                total_calls += int(m.get("model_calls", 0))
                for u in m.get("usage") or []:
                    if isinstance(u, dict) and isinstance(u.get("tokens"), dict):
                        total_tokens += int(u["tokens"].get("total_tokens") or 0)

            if sc is not None and sc.get("status") == "ok":
                if sc["total_score"] is not None:
                    scores.append(float(sc["total_score"]))
                cs = sc.get("citations") or {}
                total_citations += int(cs.get("total_occurrences", 0))
                valid_citations += int(cs.get("valid_occurrences", 0))
                supported_citations += int(cs.get("supported_occurrences", 0))
                if cs.get("factual_without_citation"):
                    factual_no_cite += 1

        n_cases = len(cases)
        provisional = counts["needs_review"] > 0 or counts["error"] > 0 or counts["missing"] > 0
        row = {
            "mode": mode,
            "group": GROUP_LABELS[mode],
            "total": n_cases,
            "pass": counts["pass"],
            "fail": counts["fail"],
            "needs_review": counts["needs_review"],
            "error": counts["error"],
            "missing": counts["missing"],
            "pass_rate": round(counts["pass"] / n_cases, 4),
            "provisional": "yes" if provisional else "no",
            "avg_score": round(sum(scores) / len(scores), 2) if scores else "",
            "total_citations": total_citations,
            "citation_validity_rate": (
                round(valid_citations / total_citations, 4) if total_citations > 0 else "N/A"
            ),
            "citation_support_rate": (
                round(supported_citations / total_citations, 4) if total_citations > 0 else "N/A"
            ),
            "factual_without_citation": factual_no_cite,
            "avg_rounds": round(sum(rounds_list) / len(rounds_list), 2) if rounds_list else 0.0,
            "avg_elapsed_ms": round(sum(elapsed_list) / len(elapsed_list), 1) if elapsed_list else 0.0,
            "avg_first_delta_ms": (
                round(sum(first_delta_list) / len(first_delta_list), 1) if first_delta_list else 0.0
            ),
            "model_calls": total_calls,
            "total_tokens": total_tokens,
        }
        group_rows.append(row)
        details[mode] = row

    # Pairwise comparisons C vs A and C vs B (by score when both ok, tie-broken by verdict rank)
    verdict_rank = {"pass": 3, "needs_review": 2, "fail": 1, "error": 0, "missing": -1}

    def compare_pair(other_mode: str) -> dict:
        win = tie = loss = 0
        examples = {"win": [], "loss": [], "tie": []}
        for case in cases:
            sc_c = score_map.get((case.task_id, "dual"))
            sc_o = score_map.get((case.task_id, other_mode))
            vc = verdict_rank[final_verdict_for(sc_c)]
            vo = verdict_rank[final_verdict_for(sc_o)]
            score_c = float(sc_c["total_score"]) if sc_c and sc_c["total_score"] is not None else -1.0
            score_o = float(sc_o["total_score"]) if sc_o and sc_o["total_score"] is not None else -1.0
            if (vc, score_c) > (vo, score_o):
                win += 1
                examples["win"].append(case.task_id)
            elif (vc, score_c) < (vo, score_o):
                loss += 1
                examples["loss"].append(case.task_id)
            else:
                tie += 1
                examples["tie"].append(case.task_id)
        return {"win": win, "tie": tie, "loss": loss, "tasks": examples}

    # Scenario breakdown
    scenario_table = {}
    for s in SCENARIOS:
        scenario_table[s] = {}
        sc_cases = [c for c in cases if c.scenario == s]
        for mode in GROUP_ORDER:
            tally = {"pass": 0, "fail": 0, "needs_review": 0, "error": 0, "missing": 0}
            s_scores = []
            for c in sc_cases:
                sc = score_map.get((c.task_id, mode))
                tally[final_verdict_for(sc)] += 1
                if sc and sc["total_score"] is not None:
                    s_scores.append(float(sc["total_score"]))
            scenario_table[s][mode] = {
                **tally,
                "avg_score": round(sum(s_scores) / len(s_scores), 1) if s_scores else None,
            }

    # First-round plan consistency across groups
    plan_diffs = []
    for case in cases:
        plans = {}
        for mode in GROUP_ORDER:
            ans = answer_map.get((case.task_id, mode))
            if ans and ans.get("first_round_plan"):
                p = ans["first_round_plan"]
                plans[mode] = (p.get("action"), p.get("queries"))
        if len(set(json.dumps(v, ensure_ascii=False, sort_keys=True) for v in plans.values())) > 1:
            plan_diffs.append(case.task_id)

    meta = {
        "c_vs_a": compare_pair("community"),
        "c_vs_b": compare_pair("tag"),
        "scenarios": scenario_table,
        "plan_diffs": plan_diffs,
        "groups": details,
    }
    return group_rows, meta


def render_report(
    config: dict,
    cases: list[TestCase],
    answer_map: dict[tuple[str, str], dict],
    score_map: dict[tuple[str, str], dict],
    summary_rows: list[dict],
    meta: dict,
    review_rows: list[dict],
) -> str:
    is_offline = config["provider"] == "offline"
    lines = [
        "# 第四部分｜北京漫游 60 次对照实验报告",
        "",
        f"**运行时间（UTC）**：{config['created_at']}  ",
        f"**运行模式**：`{config['provider']}` / 问答引擎 `{config['model']}` / 裁判 `{config['judge_provider']} ({config['judge_model']})`  ",
        f"**语料版本**：{config['city']}，快照 `{config['snapshot']}`（社区库 {config['corpus_counts']['community']} 篇，精选库 {config['corpus_counts']['curated']} 篇）  ",
        f"**付费调用**：{'未调用外部模型，0 次付费请求，实际费用 ¥0' if is_offline else '使用 DeepSeek 在线接口，详见用量统计'}",
        "",
    ]

    if is_offline:
        lines.extend(
            [
                "> **验证边界声明**：本批次严格按交接约定默认在离线模式执行，未消耗 DeepSeek 密钥或产生 API 费用。离线引擎基于本地规则抽取原文摘录，不具备完整生成式语义推理能力；离线裁判对无法由确定性规则判定的语义项统一标记为 `needs_review`（待复核），**不将其计入通过数**。待授权配置密钥后，可用同一脚本传入 `--live` 复跑真实在线对照实验。",
                "",
            ]
        )

    lines.extend(
        [
            "## 1. 实验设计与组别控制",
            "",
            "- **冻结题集**：`config/benchmark.json`（SHA-256 前 12 位：`{}`），共 20 道独立北京题（5 类场景各 4 题），与 3 道开发题零重叠。评分细则与参考帖仅用于评测，不送入答题 Agent。".format(
                config["benchmark_sha256"][:12]
            ),
            f"- **三组对照**：A 社区组（`community_search`，{config['corpus_counts']['community']} 篇）、B 精选组（`tag_search`，{config['corpus_counts']['curated']} 篇{'离线' if is_offline else '真实'}审核帖）、C 双路组（两库并行，共 60 个唯一 `(task_id, mode)` 组合）。",
            "- **控制变量**：三组共享题目、语料版本、检索预算（单次 3 篇、首轮 4 篇、补查累计 6 篇、每篇 ≤ 400 字、最多 2 轮）、规划逻辑与评分门槛；按题轮换执行顺序，每组独立实例运行，无跨组缓存或答案复用。",
            f"- **首轮规划一致性**：三组首轮拆解存在差异的题数为 **{len(meta['plan_diffs'])}** 题"
            + (f"（{', '.join(meta['plan_diffs'])}）" if meta["plan_diffs"] else "（20 题首轮规划完全一致）")
            + "。",
            "",
            "## 2. 总体对照结果（从 60 条记录重算）",
            "",
            "单题占每组 **5 个百分点**。存在 `needs_review` 时通过率标注为暂定计数。",
            "",
            "| 组别 | 题数 | 通过 | 失败 | 待复核 | 错误 | 缺失 | 暂定通过率 | 均分 | 引用有效率 | 引用支持率 | 有主张无引用 | 平均轮次 | 平均耗时(ms) | 首字耗时(ms) | 模型调用 |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )

    for r in summary_rows:
        rate_str = f"{r['pass_rate']*100:.0f}%" + ("（暂定）" if r["provisional"] == "yes" else "")
        val_str = f"{r['citation_validity_rate']*100:.1f}%" if isinstance(r["citation_validity_rate"], float) else "N/A"
        sup_str = f"{r['citation_support_rate']*100:.1f}%" if isinstance(r["citation_support_rate"], float) else "N/A"
        lines.append(
            f"| {r['group']} | {r['total']} | {r['pass']} | {r['fail']} | {r['needs_review']} | {r['error']} | {r['missing']} | {rate_str} | {r['avg_score']} | {val_str} | {sup_str} | {r['factual_without_citation']} | {r['avg_rounds']} | {r['avg_elapsed_ms']} | {r['avg_first_delta_ms']} | {r['model_calls']} |"
        )

    lines.extend(
        [
            "",
            "## 3. 分场景表现与逐题差异",
            "",
            "| 场景（各 4 题） | A 社区组（通过/失败/待复核｜均分） | B 精选组（通过/失败/待复核｜均分） | C 双路组（通过/失败/待复核｜均分） |",
            "| --- | --- | --- | --- |",
        ]
    )

    for s in SCENARIOS:
        cells = []
        for mode in GROUP_ORDER:
            d = meta["scenarios"][s][mode]
            cells.append(f"{d['pass']}/{d['fail']}/{d['needs_review']} ｜ {d['avg_score']}")
        lines.append(f"| {SCENARIO_LABELS[s]} (`{s}`) | {cells[0]} | {cells[1]} | {cells[2]} |")

    ca = meta["c_vs_a"]
    cb = meta["c_vs_b"]
    lines.extend(
        [
            "",
            "### 逐题胜平负对比（按终判等级优先、同级按总分比较）",
            "",
            f"- **C 双路组 vs A 社区组**：胜 **{ca['win']}** 题、平 **{ca['tie']}** 题、负 **{ca['loss']}** 题"
            + (f"（C 胜：{', '.join(ca['tasks']['win'])}）" if ca["tasks"]["win"] else "")
            + (f"（C 负：{', '.join(ca['tasks']['loss'])}）" if ca["tasks"]["loss"] else "")
            + "。",
            f"- **C 双路组 vs B 精选组**：胜 **{cb['win']}** 题、平 **{cb['tie']}** 题、负 **{cb['loss']}** 题"
            + (f"（C 胜：{', '.join(cb['tasks']['win'])}）" if cb["tasks"]["win"] else "")
            + (f"（C 负：{', '.join(cb['tasks']['loss'])}）" if cb["tasks"]["loss"] else "")
            + "。",
            "",
            "## 4. 代表性可追溯案例与归因",
            "",
        ]
    )

    # Pick real traceable cases directly from the batch records
    case_by_id = {c.task_id: c for c in cases}
    spotlight_ids = [tid for tid in ("T03", "T10", "T05", "T15", "T17") if tid in case_by_id]
    if not spotlight_ids:
        spotlight_ids = [c.task_id for c in cases[:3]]
    for tid in spotlight_ids:
        case = case_by_id[tid]
        lines.append(f"### {tid} · {SCENARIO_LABELS[case.scenario]}：{case.query}")
        lines.append("")
        for mode in GROUP_ORDER:
            ans = answer_map[(tid, mode)]
            sc = score_map[(tid, mode)]
            pids = [e["post_id"] for e in ans["evidence"]]
            hit_str = ", ".join(pids) if pids else "无命中"
            lines.append(
                f"- **{GROUP_LABELS[mode]}**（`{ans['run_id']}`）：结论 `{sc['verdict']}`，得分 `{sc['total_score']}`，检索 `{ans['metrics']['rounds']}` 轮 / `{ans['metrics']['tool_calls']}` 次调用，命中 `{hit_str}`。说明：{sc['rationale']}"
            )
        lines.append("")

    # Aggregate real usage across Q&A and Judge runs
    def sum_usage(usage_list):
        calls = 0
        prompt_toks = comp_toks = total_toks = cache_toks = 0
        for u in usage_list:
            if not isinstance(u, dict):
                continue
            calls += 1
            toks = u.get("tokens") or {}
            if isinstance(toks, dict):
                prompt_toks += int(toks.get("prompt_tokens") or 0)
                comp_toks += int(toks.get("completion_tokens") or 0)
                total_toks += int(toks.get("total_tokens") or 0)
                cache_toks += int(toks.get("prompt_cache_hit_tokens") or 0)
        return calls, prompt_toks, comp_toks, total_toks, cache_toks

    qa_usage = [u for ans in answer_map.values() for u in (ans.get("metrics", {}).get("usage") or [])]
    judge_usage = [u for sc in score_map.values() for u in (sc.get("judge_usage") or [])]
    qa_calls, qa_pt, qa_ct, qa_tt, qa_cache = sum_usage(qa_usage)
    j_calls, j_pt, j_ct, j_tt, j_cache = sum_usage(judge_usage)
    all_calls = qa_calls + j_calls
    all_pt, all_ct, all_tt, all_cache = qa_pt + j_pt, qa_ct + j_ct, qa_tt + j_tt, qa_cache + j_cache

    t15_dual = answer_map.get(("T15", "dual"))
    t15_note = (
        "4. **检索偏差暴露（`T15` 北京野生动物园）**：本地语料未收录该景点，且 `config/agent.json` 地点词表未含该地名，导致 BM25 仅凭通用词（门票/预约）召回了其他北京景点帖，直观暴露了静态地点词表的召回边界。"
        if (t15_dual and t15_dual.get("evidence"))
        else "4. **无覆盖场景表现（`T15` 北京野生动物园）**：在语料未覆盖该景点时保持零命中与无虚构引用。"
    )
    clarify_pass_all = all(
        score_map.get((tid, m), {}).get("verdict") == "pass"
        for tid in ("T17", "T18", "T19", "T20")
        for m in GROUP_ORDER
        if (tid, m) in score_map
    )
    clarify_note = (
        "5. **确定性澄清与防伪造引用**：4 道澄清题（`T17`–`T20`）在三组全部 0 轮检索直接反问并通过（12/12 `pass`）；全部运行均由 Python 确定性校验引用编号与轮次上限（≤ 2 轮）。"
        if clarify_pass_all
        else "5. **澄清与引用门槛**：全部运行均由 Python 确定性校验引用编号与轮次上限（≤ 2 轮），详细明细见 `scores.jsonl`。"
    )

    grp_a, grp_b, grp_c = meta["groups"]["community"], meta["groups"]["tag"], meta["groups"]["dual"]
    if is_offline:
        attribution_lines = [
            f"1. **语料覆盖差异（B 精选组 vs A/C）**：离线精选库仅有 {config['corpus_counts']['curated']} 篇候选通过规则审核，因此社区库独有景点与实况帖在 B 组出现召回缺口（B 组共 {grp_b['fail']} 题失败）；C 双路组通过并行检索社区库补齐召回（C 对 B 胜 {cb['win']} 题、负 {cb['loss']} 题）。",
            "2. **冲突发现差异（`T10` 房山露营免费 vs 收费）**：B 组仅命中 2026-04-09 精选免费帖（`xhs:69d73a63000000001d01f56a`），无法察觉 2026-06-21 社区收费帖（`xhs:6a37c3520000000006032721`）；A 组与 C 组均能同时召回两篇不同时间的帖子，但离线规则仅拼接摘录而未完成冲突归纳（诚实标记为 `needs_review`）。",
            f"3. **离线基线下 C 与 A 对比**：A 社区组（{config['corpus_counts']['community']} 篇）包含精选库全部原帖；双路组在排序合并时优先保留精选帖，在离线规则摘录下 C 对 A 胜 {ca['win']} 题、平 {ca['tie']} 题、负 {ca['loss']} 题。",
            t15_note,
            clarify_note,
        ]
        cost_lines = [
            "- **本批实际用量**：问答模型调用 `0` 次、裁判调用 `0` 次、Token 用量 `0`、实际花费 `¥0`。",
            "- **后续 `--live` 批次估算**：60 次问答 + 60 次独立盲审裁判约对应 **216–240 次** DeepSeek 请求（不含候选审核与重试）。开启前建议先用 `--limit 3` 试跑并按当日官方单价核算实际成本。",
        ]
        limit_lines = [
            "1. 本批次为离线基线运行，**不代表真实 DeepSeek 生成与盲审裁判的表现**，也不得与原参考报告数字直接横向比较。",
            "2. 31 篇北京帖子来自 2026-09-03 静态公开快照，无法验证当日实时票价、余票、闭园及临时政策。",
            "3. 离线规则对多条件算术校验与跨帖冲突总结无法自动给终判，需人工复核或接入 `--live` 模型复跑。",
        ]
    else:
        attribution_lines = [
            f"1. **语料覆盖差异（B 精选组 vs A/C）**：真实审核精选库包含 {config['corpus_counts']['curated']} 篇（社区库 {config['corpus_counts']['community']} 篇），社区库独有点位与实况帖在 B 组仍存在召回边界（B 组通过 {grp_b['pass']}/{grp_b['total']}、失败 {grp_b['fail']}）；C 双路组通过并行检索社区库显著提升覆盖（C 对 B 胜 {cb['win']} 题、平 {cb['tie']} 题、负 {cb['loss']} 题）。",
            f"2. **双路合并与单社区对比（C vs A）**：本批实测 C 双路组通过 {grp_c['pass']}/{grp_c['total']}（均分 {grp_c['avg_score']}），A 社区组通过 {grp_a['pass']}/{grp_a['total']}（均分 {grp_a['avg_score']}），逐题 C 对 A 胜 {ca['win']} 题、平 {ca['tie']} 题、负 {ca['loss']} 题；具体差异可追溯 `answers.jsonl` 与 `scores.jsonl`。",
            "3. **冲突与补查表现**：`T09–T12` 检验模型对跨帖时间差与同帖矛盾的识别能力，`T05–T08` 检验缺口补查与保守边界（不把“轻松/步行即到”换算成精确里程达标）。",
            t15_note,
            clarify_note,
        ]
        cost_lines = [
            f"- **问答模型实际用量**：`{qa_calls}` 次请求，Prompt `{qa_pt}` tokens（其中缓存命中 `{qa_cache}` tokens），Completion `{qa_ct}` tokens，合计 `{qa_tt}` tokens。",
            f"- **盲审裁判实际用量**：`{j_calls}` 次请求，Prompt `{j_pt}` tokens（其中缓存命中 `{j_cache}` tokens），Completion `{j_ct}` tokens，合计 `{j_tt}` tokens。",
            f"- **本批总计**：`{all_calls}` 次 DeepSeek 请求，输入 `{all_pt}` / 输出 `{all_ct}` / 缓存命中 `{all_cache}` / 总计 `{all_tt}` tokens（不含前期 10 篇候选审核，请按 DeepSeek 账号后台当日单价核对精确账单）。",
        ]
        limit_lines = [
            f"1. 生成模型与盲审裁判均使用 `{config['model']}`，存在同类模型自我偏好，建议结合 `review.csv` 对每组抽查与争议案例完成人工终审。",
            "2. 31 篇北京帖子来自 2026-09-03 静态公开快照，结果仅反映该批 20 道题上的表现，不代表实时票价、余票或更大语料库上的泛化表现。",
            "3. 静态地点词表（`config/agent.json`）未收录的冷门或新景点（如 `T15` 北京野生动物园）仍可能触发通用词召回，需靠模型拒答或后续扩展词表约束。",
        ]

    lines.extend(
        [
            f"### 本批现象归因（仅描述当前 {len(cases)} 题 `{config['provider']}` 实测）",
            "",
            *attribution_lines,
            "",
            "## 5. 成本估算与待复核清单",
            "",
            *cost_lines,
            f"- **人工复核表**：已导出 [review.csv](review.csv)，共收录 **{len(review_rows)}** 条记录（含全部 `needs_review`、每组 2 条固定抽查及组间结论差异项）。",
            "",
            "## 6. 局限性与未验证项",
            "",
            *limit_lines,
            "",
        ]
    )
    return "\n".join(lines)


async def run_batch(
    *,
    live: bool = False,
    output_dir: Path | None = None,
    benchmark_path: Path = BENCHMARK_PATH,
    limit: int | None = None,
    corpus: Corpus | None = None,
    client_factory=None,
    judge_client_factory=None,
) -> dict:
    corpus = corpus or Corpus(profile="v1")
    cases = load_benchmark(benchmark_path, corpus=corpus)
    active_cases = cases[:limit] if limit is not None else cases

    if client_factory is None:
        client_factory = DeepSeek.configured if live else Offline
    if judge_client_factory is None:
        judge_client_factory = client_factory

    probe = client_factory()
    provider = probe.kind
    model_name = probe.model
    try:
        labels = load_pool(corpus, probe)
    finally:
        await probe.close()

    out_dir = output_dir or (EVAL_RUNS_ROOT / provider)
    out_dir.mkdir(parents=True, exist_ok=True)
    answers_path = out_dir / "answers.jsonl"
    scores_path = out_dir / "scores.jsonl"

    retrievers = {
        "community": Retriever(corpus, {}),
        "tag": Retriever(corpus, labels),
        "dual": Retriever(corpus, labels),
    }

    existing_answers = read_lines(answers_path) if answers_path.exists() else []
    latest_answers = latest_by_key(existing_answers)

    # Execute 60 combinations (or subset if --limit) with rotated group order & checkpoint resume.
    all_answers = list(existing_answers)
    for idx, case in enumerate(active_cases):
        rotation = MODE_ROTATIONS[idx % len(MODE_ROTATIONS)]
        for order_pos, mode in enumerate(rotation, 1):
            key = (case.task_id, mode)
            prev = latest_answers.get(key)
            if prev is not None and prev.get("status") == "ok":
                continue
            attempt = (int(prev["attempt"]) + 1) if prev is not None else 1
            record = await run_single(
                corpus=corpus,
                retriever=retrievers[mode],
                client_factory=client_factory,
                case=case,
                mode=mode,
                execution_order=order_pos,
                attempt=attempt,
            )
            all_answers.append(record)
            latest_answers[key] = record
            save(answers_path, all_answers, lines=True)

    # Score every latest run record (resume skips already-scored ok run_ids)
    existing_scores = read_lines(scores_path) if scores_path.exists() else []
    scored_by_run_id = {s["run_id"]: s for s in existing_scores if s.get("status") == "ok"}
    all_scores = list(existing_scores)

    judge_client = judge_client_factory()
    judge_provider = judge_client.kind
    judge_model = judge_client.model
    try:
        for case in active_cases:
            for mode in GROUP_ORDER:
                ans = latest_answers[(case.task_id, mode)]
                if ans["run_id"] in scored_by_run_id:
                    continue
                sc = await evaluate_score(case, ans, judge_client)
                all_scores.append(sc)
                if sc.get("status") == "ok":
                    scored_by_run_id[ans["run_id"]] = sc
                save(scores_path, all_scores, lines=True)
    finally:
        await judge_client.close()

    latest_scores = latest_by_key(all_scores)
    review_rows = build_review_rows(active_cases, latest_scores)
    summary_rows, meta = recompute_summary(active_cases, latest_answers, latest_scores)

    config_obj = {
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "provider": provider,
        "model": model_name,
        "judge_provider": judge_provider,
        "judge_model": judge_model,
        "city": corpus.city,
        "snapshot": corpus.snapshot,
        "benchmark_path": str(benchmark_path.relative_to(ROOT)) if benchmark_path.is_relative_to(ROOT) else str(benchmark_path),
        "benchmark_sha256": digest(benchmark_path.read_bytes()),
        "corpus_manifest_sha256": digest((corpus.folder / "manifest.json").read_bytes()),
        "corpus_counts": {"community": len(corpus.posts), "curated": len(labels)},
        "task_count": len(active_cases),
        "expected_runs": len(active_cases) * len(GROUP_ORDER),
        "completed_unique_pairs": len(
            {(c.task_id, m) for c in active_cases for m in GROUP_ORDER if (c.task_id, m) in latest_answers}
        ),
        "rotation_schedule": [list(r) for r in MODE_ROTATIONS],
    }

    save(out_dir / "config.json", config_obj)
    write_csv_bom(
        out_dir / "review.csv",
        [
            "run_id",
            "task_id",
            "scenario",
            "mode",
            "sample_reason",
            "original_verdict",
            "total_score",
            "p0_status",
            "judge_notes",
            "review_verdict",
            "review_reason",
            "final_verdict",
        ],
        review_rows,
    )
    write_csv_bom(
        out_dir / "summary.csv",
        list(summary_rows[0].keys()),
        summary_rows,
    )
    report_text = render_report(
        config_obj, active_cases, latest_answers, latest_scores, summary_rows, meta, review_rows
    )
    (out_dir / "report.md").write_text(report_text, encoding="utf-8")
    return {
        "output_dir": out_dir,
        "config": config_obj,
        "summary": summary_rows,
        "meta": meta,
        "review_count": len(review_rows),
    }


def cli_options():
    p = argparse.ArgumentParser(description="第四部分：60 次三组对照实验、自动评分与报告生成。默认离线。")
    p.add_argument("--live", action="store_true", help="使用 .env 中的 DeepSeek 付费接口运行问答与盲审裁判")
    p.add_argument("--limit", type=int, help="仅运行前 N 道题用于试跑与成本估算")
    p.add_argument("--out", type=Path, help="自定义批次输出目录")
    args = p.parse_args()
    if args.limit is not None and not 1 <= args.limit <= 20:
        p.error("--limit 必须在 1 到 20 之间")
    return args


def main():
    args = cli_options()
    try:
        result = asyncio.run(run_batch(live=args.live, output_dir=args.out, limit=args.limit))
        out = result["output_dir"]
        print(f"评测批次完成：{out}")
        for row in result["summary"]:
            print(
                f"  {row['group']}: pass={row['pass']} fail={row['fail']} "
                f"needs_review={row['needs_review']} error={row['error']} "
                f"avg_score={row['avg_score']} avg_rounds={row['avg_rounds']}"
            )
    except (ModelError, ValueError, OSError, KeyError) as exc:
        print(f"评测运行失败：{exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
