"""Strict data contracts, config loading, isolation guards, and manifest fingerprinting."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, model_validator

from ..prompts import PROMPT_VERSIONS
from ..schemas import QueryText, ROOT, Record, SearchContext, Text
from ..store import digest, fingerprint, read_lines

EVAL_CONFIG_PATH = ROOT / "config/evaluation_v2.json"
EVAL_RUNS_ROOT = ROOT / "runs/v2/qa_eval"
EVAL_DATA_ROOT = ROOT / "data/eval_v2"

VerticalName = Literal["food", "travel", "beauty", "parenting"]
ScenarioName = Literal["multi_constraint", "follow_up", "conflict", "insufficient", "clarify"]
OriginName = Literal["post_reverse", "user_need", "insufficient", "clarify"]
ArmName = Literal["A", "B", "C", "D"]
BatchName = Literal["ablation", "sampling"]
VerdictName = Literal["pass", "fail", "needs_review", "unresolved", "error"]
P0StatusName = Literal["pass", "fail", "needs_review", "unresolved", "error"]
FailureReasonName = Literal[
    "query_decomposition",
    "retrieval_miss",
    "followup_or_stop_timing",
    "verify_false_drop",
    "comprehension_or_compose",
    "citation_error",
    "question_or_rubric_issue",
    "unattributed",
]
LedgerAccountName = Literal[
    "benchmark_gen",
    "benchmark_audit",
    "ablation",
    "sampling",
    "judge",
    "ai_review",
    "ai_arbitration",
    "retry",
    "strong_retest",
]

VERTICAL_ORDER: tuple[VerticalName, ...] = ("food", "travel", "beauty", "parenting")
SCENARIO_ORDER: tuple[ScenarioName, ...] = (
    "multi_constraint",
    "follow_up",
    "conflict",
    "insufficient",
    "clarify",
)
ORIGIN_ORDER: tuple[OriginName, ...] = ("post_reverse", "user_need", "insufficient", "clarify")
ARM_ORDER: tuple[ArmName, ...] = ("A", "B", "C", "D")
FAILURE_REASON_ORDER: tuple[FailureReasonName, ...] = (
    "query_decomposition",
    "retrieval_miss",
    "followup_or_stop_timing",
    "verify_false_drop",
    "comprehension_or_compose",
    "citation_error",
    "question_or_rubric_issue",
    "unattributed",
)
FAILURE_REASON_LABELS: dict[str, str] = {
    "query_decomposition": "查询拆解错误",
    "retrieval_miss": "检索漏召回",
    "followup_or_stop_timing": "补查或停止时机不当",
    "verify_false_drop": "事实核验误删",
    "comprehension_or_compose": "理解或成文错误",
    "citation_error": "引用错误",
    "question_or_rubric_issue": "题目或评分问题",
    "unattributed": "待归因",
}

FORBIDDEN_ANSWER_REQUEST_KEYS = frozenset(
    {
        "rubric",
        "rubric_notes",
        "reference_ids",
        "alternative_reference_ids",
        "evidence_spans",
        "expected_behavior",
        "hard_constraints",
        "soft_preferences",
        "required_facts",
        "acceptable_alternatives",
        "scenario",
        "origin",
        "vertical",
        "allow_no_search",
        "allow_no_citation",
        "reference_evidence",
    }
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def load_eval_config(path: Path = EVAL_CONFIG_PATH) -> dict[str, Any]:
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    if cfg.get("profile") != "v2":
        raise ValueError(f"评测配置 profile 必须为 v2，当前为 {cfg.get('profile')!r}")
    return cfg


class QuestionRecord(Record):
    """Public question payload sent to the answering side. No rubric or label leakage."""

    task_id: Text
    query: QueryText
    context: SearchContext | None = None


class RubricRecord(Record):
    """Private per-question rubric visible only to judge, audit, and human reviewers."""

    task_id: Text
    vertical: VerticalName
    scenario: ScenarioName
    origin: OriginName
    hard_constraints: list[Text] = Field(default_factory=list)
    soft_preferences: list[Text] = Field(default_factory=list)
    expected_behavior: QueryText
    reference_ids: list[Text] = Field(default_factory=list)
    alternative_reference_ids: list[Text] = Field(default_factory=list)
    evidence_spans: list[Text] = Field(default_factory=list)
    rubric: QueryText
    required_facts: list[Text] = Field(default_factory=list)
    acceptable_alternatives: list[Text] = Field(default_factory=list)
    allow_no_search: bool = False
    allow_no_citation: bool = False
    missing_facts_notes: str = ""
    clarification_impact: str = ""

    @model_validator(mode="after")
    def origin_matches_scenario(self):
        if self.scenario == "insufficient" and self.origin != "insufficient":
            raise ValueError("insufficient 题目的 origin 必须为 insufficient")
        if self.scenario == "clarify" and self.origin != "clarify":
            raise ValueError("clarify 题目的 origin 必须为 clarify")
        if self.scenario in ("multi_constraint", "follow_up", "conflict") and self.origin not in (
            "post_reverse",
            "user_need",
        ):
            raise ValueError(f"{self.scenario} 题目的 origin 必须为 post_reverse 或 user_need")
        return self


class BenchmarkManifest(Record):
    version: Text
    profile: Literal["v2"] = "v2"
    snapshot: Text
    corpus_sha256: Text
    created_at: Text
    frozen: bool = False
    is_synthetic: bool = False
    total_questions: int = Field(ge=1)
    vertical_counts: dict[str, int]
    scenario_counts: dict[str, int]
    origin_counts: dict[str, int]
    questions_sha256: Text
    rubrics_sha256: Text
    audit_completed: bool = False
    human_spotcheck_count: int = Field(default=0, ge=0)
    ai_initial_audit_count: int = Field(default=0, ge=0)
    ai_spotcheck_count: int = Field(default=0, ge=0)
    ai_spotcheck_ids: list[str] = Field(default_factory=list)
    audit_log_sha256: str | None = None
    audit_schema_version: str = "legacy"
    disputes_resolved: bool = False
    notes: str = ""


class BenchmarkAuditLLMOutput(Record):
    verdict: Literal["pass", "revise", "dispute"]
    evidence_locations: list[Text] = Field(min_length=1, max_length=8)
    clause_checks: list[Text] = Field(min_length=1, max_length=8)
    issues: list[str] = Field(default_factory=list, max_length=12)
    rationale: QueryText


class BenchmarkAIAuditRecord(Record):
    """Append-only structured AI audit/review receipt for a single benchmark question."""

    audit_id: Text
    task_id: Text
    stage: Literal["initial_ai_audit", "spotcheck_ai_review", "dispute_ai_review"]
    question_sha256: Text
    rubric_sha256: Text
    model: Text
    prompt_version: Text
    temperature: float | int = 0
    verdict: Literal["pass", "revise", "dispute", "error"]
    evidence_locations: list[str] = Field(default_factory=list)
    clause_checks: list[str] = Field(default_factory=list)
    issues: list[str] = Field(default_factory=list)
    rationale: str = ""
    usage_call_ids: list[str] = Field(default_factory=list)
    audited_at: Text


class TaskKey(Record):
    """Five-field unique identity for every formal evaluation task slot."""

    run_id: Text
    batch: BatchName
    task_id: Text
    arm: ArmName
    sample_index: int = Field(ge=1)

    def key_tuple(self) -> tuple[str, str, str, str, int]:
        return (self.run_id, self.batch, self.task_id, self.arm, self.sample_index)

    def key_str(self) -> str:
        return f"{self.run_id}:{self.batch}:{self.task_id}:{self.arm}:s{self.sample_index}"


class TaskSpec(TaskKey):
    execution_order: int = Field(ge=1)


class FailureAttribution(Record):
    primary_reason: FailureReasonName = "unattributed"
    evidence: str = ""
    secondary_reason: FailureReasonName | None = None
    first_divergence_stage: str = ""


class RunManifest(Record):
    run_id: Text
    mode: Literal["offline", "live"]
    is_simulated: bool
    profile: Literal["v2"] = "v2"
    benchmark_version: Text
    snapshot: Text
    as_of: Text
    answer_model: Text
    judge_model: Text
    rubric_version: Text
    strong_retest_enabled: bool = False
    strong_retest_model: str | None = None
    batches: list[BatchName]
    arms: dict[str, dict[str, Any]]
    temperatures: dict[str, dict[str, float | int]]
    retrieval_budget: dict[str, Any]
    order_seed: int
    fingerprints: dict[str, Any]
    pricing: dict[str, float]
    budget_limit_cny: float | None = None
    latency_flags: dict[str, bool]
    tasks_sha256: str | None = None
    created_at: Text


class TrajectoryRecord(Record):
    run_id: Text
    batch: BatchName
    task_id: Text
    arm: ArmName
    sample_index: int = Field(ge=1)
    attempt: int = Field(ge=1)
    status: Literal["ok", "model_format_error", "infra_error", "error"]
    error_category: str | None = None
    error_message: str | None = None
    as_of: Text
    snapshot: Text
    arm_mode: Literal["community", "tag", "dual"]
    allowed_tools: list[str]
    max_queries_per_round: int | None = None
    events: list[dict[str, Any]] = Field(default_factory=list)
    actual_evidence: list[dict[str, Any]] = Field(default_factory=list)
    answer: str = ""
    kind: str = "error"
    rounds: int = Field(default=0, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    pre_merge_candidates: int = Field(default=0, ge=0)
    deduped_evidence_count: int = Field(default=0, ge=0)
    stage_timings: dict[str, Any] = Field(default_factory=dict)
    user_wait_ms: int = Field(default=0, ge=0)
    first_delta_ms: int | None = None
    usage: list[dict[str, Any]] = Field(default_factory=list)
    eval_diagnostics: dict[str, Any] | None = None
    citation_map: dict[str, str] = Field(default_factory=dict)
    recorded_at: Text
    adopted: bool = True

    def task_key(self) -> TaskKey:
        return TaskKey(
            run_id=self.run_id,
            batch=self.batch,
            task_id=self.task_id,
            arm=self.arm,
            sample_index=self.sample_index,
        )


class ScoreRecord(Record):
    run_id: Text
    batch: BatchName
    task_id: Text
    arm: ArmName
    sample_index: int = Field(ge=1)
    attempt: int = Field(ge=1)
    rubric_version: Text
    judge_mode: Literal["offline", "live", "mock"]
    judge_model: Text
    status: Literal["ok", "run_error", "score_error"]
    p0_status: P0StatusName
    p0_details: dict[str, Any] = Field(default_factory=dict)
    breakdown: dict[str, Any] | None = None
    raw_score: float | None = None
    final_score: float | None = None
    original_verdict: VerdictName
    final_verdict: VerdictName
    dispute_reasons: list[str] = Field(default_factory=list)
    citations: dict[str, Any] | None = None
    rationale: str = ""
    judge_usage: list[dict[str, Any]] = Field(default_factory=list)
    judge_elapsed_ms: int = Field(default=0, ge=0)
    user_wait_ms: int = Field(default=0, ge=0)
    total_elapsed_ms: int = Field(default=0, ge=0)
    failure_attribution: FailureAttribution | None = None
    adjudication_history: list[dict[str, Any]] = Field(default_factory=list)
    reviewed_at: str | None = None
    recorded_at: Text

    def task_key(self) -> TaskKey:
        return TaskKey(
            run_id=self.run_id,
            batch=self.batch,
            task_id=self.task_id,
            arm=self.arm,
            sample_index=self.sample_index,
        )


class ReviewPlanItem(Record):
    """Immutable planned AI review slot keyed by stable 5-field review_id and content versions."""

    review_id: Text
    plan_version: Text
    run_id: Text
    batch: BatchName
    task_id: Text
    arm: ArmName
    sample_index: int = Field(ge=1)
    content_fingerprint: Text
    initial_score_fingerprint: Text
    benchmark_version: Text
    rubric_version: Text
    review_prompt_version: Text
    source: Literal["dispute", "random_spotcheck"]
    dispute_reasons: list[str] = Field(default_factory=list)
    stratum: Text
    seed: int
    created_at: Text

    def task_key_tuple(self) -> tuple[str, str, str, str, int]:
        return (self.run_id, self.batch, self.task_id, self.arm, self.sample_index)


class AIReviewRecord(Record):
    """Append-only receipt for one blind AI review or AI arbitration request."""

    review_request_id: Text
    review_id: Text
    run_id: Text
    batch: BatchName
    task_id: Text
    arm: ArmName
    sample_index: int = Field(ge=1)
    stage: Literal["blind_review", "arbitration"]
    content_fingerprint: Text
    initial_score_fingerprint: Text
    benchmark_version: Text
    rubric_version: Text
    prompt_version: Text
    model: Text
    temperature: float | int = 0
    attempt: int = Field(default=1, ge=1)
    status: Literal["ok", "unresolved", "error"]
    semantic_scores: dict[str, Any] | None = None
    recomputed_p0_status: P0StatusName
    recomputed_p0_details: dict[str, Any] = Field(default_factory=dict)
    recomputed_breakdown: dict[str, Any] | None = None
    recomputed_raw_score: float | None = None
    recomputed_final_score: float | None = None
    recomputed_verdict: VerdictName
    recomputed_citations: dict[str, Any] | None = None
    evidence_citations: list[str] = Field(default_factory=list)
    rationale: str = ""
    unresolved_reason: str = ""
    usage_call_ids: list[str] = Field(default_factory=list)
    recorded_at: Text


class AdjudicationRecord(Record):
    """Versioned adjudication receipt; supports AI agreement/arbitration/unresolved and read-only legacy records."""

    record_id: Text
    run_id: Text
    batch: BatchName
    task_id: Text
    arm: ArmName
    sample_index: int = Field(ge=1)
    reviewer: Text
    original_verdict: VerdictName
    original_final_score: float | None = None
    original_breakdown: dict[str, Any] | None = None
    adjudicated_verdict: VerdictName
    adjudicated_final_score: float | None = None
    adjudicated_raw_score: float | None = None
    adjudicated_p0_status: P0StatusName | None = None
    adjudicated_p0_details: dict[str, Any] | None = None
    adjudicated_breakdown: dict[str, Any] | None = None
    adjudicated_citations: dict[str, Any] | None = None
    failure_primary_reason: FailureReasonName | None = None
    failure_evidence: str = ""
    failure_secondary_reason: FailureReasonName | None = None
    reason: Text
    source: Literal["dispute", "random_spotcheck", "manual"] = "manual"
    decision_source: Literal["ai_agreement", "ai_arbitration", "ai_unresolved", "legacy_manual"] = "legacy_manual"
    review_id: str | None = None
    content_fingerprint: str | None = None
    initial_score_fingerprint: str | None = None
    benchmark_version: str | None = None
    rubric_version: str | None = None
    review_prompt_version: str | None = None
    referenced_review_ids: list[str] = Field(default_factory=list)
    score_delta: float | None = None
    reviewed_at: Text


def stable_review_id(run_id: str, batch: str, task_id: str, arm: str, sample_index: int) -> str:
    """Deterministic anonymous review ID derived solely from the 5-field primary task key."""
    return "rev-" + fingerprint([run_id, batch, task_id, arm, int(sample_index)])[:16]


def question_content_sha256(question: QuestionRecord) -> str:
    return fingerprint(question.model_dump())


def rubric_content_sha256(rubric: RubricRecord) -> str:
    return fingerprint(rubric.model_dump())


def trajectory_content_fingerprint(trajectory: TrajectoryRecord) -> str:
    """Stable hash of answer-side content so reviews cannot bind to edited or different trajectories."""
    return fingerprint(
        {
            "task_key": trajectory.task_key().key_tuple(),
            "attempt": trajectory.attempt,
            "status": trajectory.status,
            "kind": trajectory.kind,
            "rounds": trajectory.rounds,
            "answer": trajectory.answer,
            "actual_evidence": trajectory.actual_evidence,
            "events": [
                {
                    "event": e.get("event"),
                    "round": e.get("round"),
                    "call_id": e.get("call_id"),
                    "tool": e.get("tool"),
                    "query": e.get("query"),
                    "tag_ids": e.get("tag_ids"),
                    "action": e.get("action"),
                    "gap": e.get("gap"),
                }
                for e in trajectory.events
                if e.get("event") in ("plan", "tool_start", "check", "follow_up", "stop")
            ],
        }
    )


def initial_score_fingerprint(score: ScoreRecord) -> str:
    """Stable hash of immutable initial judge outcome."""
    return fingerprint(
        {
            "task_key": score.task_key().key_tuple(),
            "attempt": score.attempt,
            "rubric_version": score.rubric_version,
            "status": score.status,
            "p0_status": score.p0_status,
            "raw_score": score.raw_score,
            "final_score": score.final_score,
            "original_verdict": score.original_verdict,
            "breakdown": score.breakdown,
        }
    )


class UsageLedgerEntry(Record):
    run_id: Text
    account: LedgerAccountName
    batch: str = ""
    task_id: str = ""
    arm: str = ""
    sample_index: int | None = None
    attempt: int = Field(default=1, ge=1)
    stage: Text
    call_id: Text
    model: Text
    temperature: float | int | None = None
    billing_state: Text
    cache_hit_tokens: int | None = None
    cache_miss_tokens: int | None = None
    output_tokens: int | None = None
    cost_cny: float | None = None
    cost_known: bool = True
    recorded_at: Text


def assert_answer_payload_isolated(payload: dict[str, Any], rubric: RubricRecord | None = None) -> None:
    """Reject any accidental inclusion of private rubric/reference/scenario fields in an answer call."""
    leaked = sorted(set(payload.keys()).intersection(FORBIDDEN_ANSWER_REQUEST_KEYS))
    if leaked:
        raise ValueError(f"答题请求包含禁止透传的私有评测字段：{leaked}")
    if rubric is not None:
        raw = json.dumps(payload, ensure_ascii=False)
        if rubric.rubric and len(rubric.rubric) >= 12 and rubric.rubric in raw:
            raise ValueError(f"答题请求正文泄露了评分细则内容：{rubric.task_id}")
        if rubric.expected_behavior and len(rubric.expected_behavior) >= 12 and rubric.expected_behavior in raw:
            raise ValueError(f"答题请求正文泄露了预期行为说明：{rubric.task_id}")
        for ref_id in rubric.reference_ids:
            if ref_id and ref_id in raw:
                raise ValueError(f"答题请求正文泄露了参考帖 ID：{ref_id}")


def validate_question_rubric_alignment(
    questions: list[QuestionRecord],
    rubrics: list[RubricRecord],
    *,
    require_full_100: bool = False,
    corpus_posts: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate ID uniqueness, 1:1 alignment, corpus references, and optional 100-question quotas."""
    if not questions:
        raise ValueError("题面列表为空。")
    if not rubrics:
        raise ValueError("评分细则列表为空。")

    q_ids = [q.task_id for q in questions]
    r_ids = [r.task_id for r in rubrics]
    if len(set(q_ids)) != len(q_ids):
        dups = sorted({tid for tid in q_ids if q_ids.count(tid) > 1})
        raise ValueError(f"题面存在重复 task_id：{dups}")
    if len(set(r_ids)) != len(r_ids):
        dups = sorted({tid for tid in r_ids if r_ids.count(tid) > 1})
        raise ValueError(f"评分细则存在重复 task_id：{dups}")

    missing_in_rubrics = sorted(set(q_ids) - set(r_ids))
    missing_in_questions = sorted(set(r_ids) - set(q_ids))
    if missing_in_rubrics or missing_in_questions:
        raise ValueError(
            f"题面与评分细则 task_id 不匹配：缺少细则={missing_in_rubrics}，多余细则={missing_in_questions}"
        )

    vertical_counts = {v: 0 for v in VERTICAL_ORDER}
    scenario_counts = {s: 0 for s in SCENARIO_ORDER}
    origin_counts = {o: 0 for o in ORIGIN_ORDER}
    by_vertical_scenario: dict[str, dict[str, int]] = {
        v: {s: 0 for s in SCENARIO_ORDER} for v in VERTICAL_ORDER
    }
    by_vertical_origin: dict[str, dict[str, int]] = {
        v: {o: 0 for o in ORIGIN_ORDER} for v in VERTICAL_ORDER
    }

    for r in rubrics:
        vertical_counts[r.vertical] += 1
        scenario_counts[r.scenario] += 1
        origin_counts[r.origin] += 1
        by_vertical_scenario[r.vertical][r.scenario] += 1
        by_vertical_origin[r.vertical][r.origin] += 1
        if corpus_posts is not None:
            bad_refs = [pid for pid in (*r.reference_ids, *r.alternative_reference_ids) if pid not in corpus_posts]
            if bad_refs:
                raise ValueError(f"{r.task_id} 引用了语料中不存在的帖子 ID：{bad_refs}")

    if require_full_100:
        cfg = config or load_eval_config()
        quotas = cfg["quotas"]
        if len(questions) != quotas["total_questions"]:
            raise ValueError(f"正式题库必须恰有 {quotas['total_questions']} 题，当前为 {len(questions)} 题。")
        for v in VERTICAL_ORDER:
            if vertical_counts[v] != quotas["per_vertical"]:
                raise ValueError(f"领域 {v} 必须恰有 {quotas['per_vertical']} 题，当前为 {vertical_counts[v]} 题。")
            for s, expected_s in quotas["scenario_per_vertical"].items():
                if by_vertical_scenario[v][s] != expected_s:
                    raise ValueError(
                        f"领域 {v} 场景 {s} 必须恰有 {expected_s} 题，当前为 {by_vertical_scenario[v][s]} 题。"
                    )
            for o, expected_o in quotas["origin_per_vertical"].items():
                if by_vertical_origin[v][o] != expected_o:
                    raise ValueError(
                        f"领域 {v} 来源 {o} 必须恰有 {expected_o} 题，当前为 {by_vertical_origin[v][o]} 题。"
                    )

    return {
        "total_questions": len(questions),
        "vertical_counts": vertical_counts,
        "scenario_counts": scenario_counts,
        "origin_counts": origin_counts,
        "by_vertical_scenario": by_vertical_scenario,
        "by_vertical_origin": by_vertical_origin,
    }


def load_benchmark_dataset(
    benchmark_dir: Path,
    *,
    require_full_100: bool = False,
    require_frozen: bool = False,
    corpus_posts: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
) -> tuple[BenchmarkManifest, list[QuestionRecord], dict[str, RubricRecord]]:
    folder = Path(benchmark_dir)
    manifest_path = folder / "manifest.json"
    questions_path = folder / "questions.jsonl"
    rubrics_path = folder / "rubrics.jsonl"
    for p in (manifest_path, questions_path, rubrics_path):
        if not p.exists():
            raise ValueError(f"题库目录缺少必需文件：{p}")

    manifest = BenchmarkManifest.model_validate(json.loads(manifest_path.read_text(encoding="utf-8")))
    if manifest.profile != "v2":
        raise ValueError(f"题库 profile 必须为 v2，当前为 {manifest.profile}")
    if require_frozen and not manifest.frozen:
        raise ValueError(f"题库 {manifest.version} 尚未冻结，禁止用于正式运行。")
    if require_frozen and manifest.is_synthetic:
        raise ValueError(f"合成题库 {manifest.version} 禁止用于正式运行。")

    q_sha = digest(questions_path.read_bytes())
    r_sha = digest(rubrics_path.read_bytes())
    if manifest.questions_sha256 != q_sha:
        raise ValueError("questions.jsonl 校验和与 manifest.json 不一致。")
    if manifest.rubrics_sha256 != r_sha:
        raise ValueError("rubrics.jsonl 校验和与 manifest.json 不一致。")

    questions = [QuestionRecord.model_validate(row) for row in read_lines(questions_path)]
    rubrics = [RubricRecord.model_validate(row) for row in read_lines(rubrics_path)]
    validate_question_rubric_alignment(
        questions,
        rubrics,
        require_full_100=require_full_100,
        corpus_posts=corpus_posts,
        config=config,
    )
    return manifest, questions, {r.task_id: r for r in rubrics}


def compute_eval_fingerprints(
    *,
    corpus_meta: dict[str, Any],
    benchmark_manifest: BenchmarkManifest,
    config: dict[str, Any],
) -> dict[str, Any]:
    """Build deterministic version fingerprints for corpus, benchmark, prompts, config, and code."""
    code_files = [
        ROOT / "backend/app/agent.py",
        ROOT / "backend/app/llm.py",
        ROOT / "backend/app/grounding.py",
        ROOT / "backend/app/freshness.py",
        ROOT / "backend/app/prompts.py",
        ROOT / "backend/app/retrieval.py",
        ROOT / "backend/app/hybrid.py",
        ROOT / "backend/app/router.py",
    ]
    eval_pkg = ROOT / "backend/app/evaluation_v2"
    if eval_pkg.exists():
        code_files.extend(sorted(eval_pkg.glob("*.py")))
    code_hashes = {
        str(p.relative_to(ROOT)).replace("\\", "/"): digest(p.read_bytes())[:16]
        for p in code_files
        if p.exists()
    }
    return {
        "corpus_outputs": dict(corpus_meta.get("outputs_sha256") or {}),
        "benchmark": {
            "version": benchmark_manifest.version,
            "questions_sha256": benchmark_manifest.questions_sha256,
            "rubrics_sha256": benchmark_manifest.rubrics_sha256,
        },
        "prompts": dict(PROMPT_VERSIONS),
        "config_sha256": fingerprint(config),
        "code_sha256": fingerprint(code_hashes),
    }
