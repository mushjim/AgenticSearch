"""Run directory management, append-only JSONL checkpoints, usage ledger, and budget guard."""
from __future__ import annotations

import json
from pathlib import Path
import threading
from typing import Any, Mapping, Sequence

from ..latency import DEFAULT_PRICING
from ..store import fingerprint, read_lines, save
from .contracts import (
    AIReviewRecord,
    AdjudicationRecord,
    BatchName,
    LedgerAccountName,
    ReviewPlanItem,
    RunManifest,
    ScoreRecord,
    TaskKey,
    TaskSpec,
    TrajectoryRecord,
    UsageLedgerEntry,
    utc_now_iso,
)
from .schedule import build_schedule, validate_schedule


def append_jsonl(path: Path, item: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(item, ensure_ascii=False) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)


def read_jsonl_optional(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return read_lines(path)


def price_usage_record(
    rec: Mapping[str, Any],
    pricing: Mapping[str, float] | None = None,
) -> tuple[int | None, int | None, int | None, float | None, bool, str]:
    """Return (cache_hit, cache_miss, output, cost_cny, cost_known, billing_state).

    Unknown token usage on a dispatched call stays explicitly unknown (cost_cny=None, cost_known=False).
    """
    rates = dict(DEFAULT_PRICING)
    if pricing:
        rates.update(pricing)

    billing_state = str(rec.get("billing_state") or "unknown")
    tokens = rec.get("tokens")
    if isinstance(tokens, Mapping) and tokens.get("prompt_tokens") is not None:
        prompt = max(0, int(tokens.get("prompt_tokens") or 0))
        hit = min(prompt, max(0, int(tokens.get("prompt_cache_hit_tokens") or 0)))
        miss = max(0, prompt - hit)
        out = max(0, int(tokens.get("completion_tokens") or 0))
        cost = (
            hit * rates["cache_hit_per_1m"]
            + miss * rates["cache_miss_per_1m"]
            + out * rates["output_per_1m"]
        ) / 1_000_000.0
        return hit, miss, out, round(cost, 8), True, "actual"

    status = rec.get("status")
    dispatched = rec.get("dispatched")
    if billing_state in ("unbilled_cancelled", "failed_unbilled") or dispatched is False:
        return 0, 0, 0, 0.0, True, billing_state
    if isinstance(status, int) and status != 200 and billing_state != "pending_reconciliation":
        return 0, 0, 0, 0.0, True, "failed_unbilled"

    return None, None, None, None, False, billing_state if billing_state != "unknown" else "unknown_usage"


def tasks_list_fingerprint(tasks: Sequence[TaskSpec]) -> str:
    return fingerprint([t.model_dump() for t in tasks])


class RunJournal:
    """Manages a single evaluation run folder with strict manifest validation and resume safety."""

    def __init__(self, run_dir: Path):
        self.run_dir = Path(run_dir)
        self.manifest_path = self.run_dir / "manifest.json"
        self.tasks_path = self.run_dir / "tasks.jsonl"
        self.usage_path = self.run_dir / "usage.jsonl"
        self.dispatch_log_path = self.run_dir / "usage_dispatch.jsonl"
        self.review_csv_path = self.run_dir / "review.csv"
        self.review_plan_path = self.run_dir / "review_plan.jsonl"
        self.ai_reviews_path = self.run_dir / "ai_reviews.jsonl"
        self.review_status_path = self.run_dir / "review_status.json"
        self.adjudications_path = self.run_dir / "adjudications.jsonl"

    def batch_dir(self, batch: BatchName) -> Path:
        return self.run_dir / batch

    def trajectories_path(self, batch: BatchName) -> Path:
        return self.batch_dir(batch) / "trajectories.jsonl"

    def scores_path(self, batch: BatchName) -> Path:
        return self.batch_dir(batch) / "scores.jsonl"

    def initialize_new(self, manifest: RunManifest, tasks: list[TaskSpec]) -> None:
        """Create a brand-new run directory. Fails explicitly if the directory already has run state."""
        if self.manifest_path.exists() or self.tasks_path.exists():
            raise FileExistsError(
                f"运行目录已存在批次清单：{self.run_dir}。如需断点续跑，请显式启用 resume 并指定原 run_id。"
            )
        if self.run_dir.exists() and any(self.run_dir.iterdir()):
            raise FileExistsError(f"运行目录非空，拒绝覆盖：{self.run_dir}")

        validate_schedule(tasks)
        t_sha = tasks_list_fingerprint(tasks)
        if manifest.tasks_sha256 is None:
            manifest = manifest.model_copy(update={"tasks_sha256": t_sha})
        elif manifest.tasks_sha256 != t_sha:
            raise ValueError("任务清单指纹与 manifest.tasks_sha256 不一致。")

        self.run_dir.mkdir(parents=True, exist_ok=True)
        for batch in manifest.batches:
            self.batch_dir(batch).mkdir(parents=True, exist_ok=True)
        save(self.manifest_path, manifest.model_dump())
        save(self.tasks_path, [t.model_dump() for t in tasks], lines=True)

    def load_manifest(self) -> RunManifest:
        if not self.manifest_path.exists():
            raise FileNotFoundError(f"缺少运行清单：{self.manifest_path}")
        return RunManifest.model_validate(json.loads(self.manifest_path.read_text(encoding="utf-8")))

    def load_tasks(self) -> list[TaskSpec]:
        if not self.tasks_path.exists():
            raise FileNotFoundError(f"缺少任务清单：{self.tasks_path}")
        return [TaskSpec.model_validate(row) for row in read_lines(self.tasks_path)]

    def verify_for_resume(
        self,
        *,
        expected_fingerprints: dict[str, Any],
        expected_mode: str,
        expected_profile: str = "v2",
        expected_task_ids: Sequence[str] | None = None,
        config: Mapping[str, Any] | None = None,
        new_budget_limit_cny: float | None = None,
    ) -> tuple[RunManifest, list[TaskSpec]]:
        """Validate manifest, fingerprints, and complete task schedule BEFORE mutating any state."""
        manifest = self.load_manifest()
        if manifest.profile != expected_profile:
            raise ValueError(f"恢复运行 profile 不匹配：清单={manifest.profile}，期望={expected_profile}")
        if manifest.mode != expected_mode:
            raise ValueError(f"恢复运行模式不匹配：清单={manifest.mode}，当前={expected_mode}")
        if manifest.fingerprints != expected_fingerprints:
            changed = [
                k
                for k in sorted(set(manifest.fingerprints) | set(expected_fingerprints))
                if manifest.fingerprints.get(k) != expected_fingerprints.get(k)
            ]
            raise ValueError(
                f"配置/代码/语料/题库指纹已变化（变化项：{changed}），禁止沿用旧批次，请新建 run_id。"
            )

        tasks = self.load_tasks()
        validate_schedule(tasks)
        actual_tasks_sha = tasks_list_fingerprint(tasks)
        if manifest.tasks_sha256 is not None and manifest.tasks_sha256 != actual_tasks_sha:
            raise ValueError("tasks.jsonl 任务清单指纹与 manifest.json 不一致，拒绝恢复。")

        if expected_task_ids is not None:
            ablation_arms = tuple((config or {}).get("batches", {}).get("ablation", {}).get("arms", ("A", "B", "C", "D")))
            sampling_arm = (config or {}).get("batches", {}).get("sampling", {}).get("arms", ["C"])[0]
            samples_per_task = int((config or {}).get("batches", {}).get("sampling", {}).get("samples_per_task", 8))
            expected_tasks = build_schedule(
                run_id=manifest.run_id,
                task_ids=expected_task_ids,
                batches=tuple(manifest.batches),
                ablation_arms=ablation_arms,
                sampling_arm=sampling_arm,
                samples_per_task=samples_per_task,
                order_seed=manifest.order_seed,
            )
            actual_keys = {t.key_tuple() for t in tasks}
            expected_keys = {t.key_tuple() for t in expected_tasks}
            if actual_keys != expected_keys:
                missing_k = sorted(expected_keys - actual_keys)[:5]
                extra_k = sorted(actual_keys - expected_keys)[:5]
                raise ValueError(
                    f"tasks.jsonl 任务集合与冻结题库预期集合不一致：缺失={missing_k}，多余={extra_k}"
                )
            if [t.model_dump() for t in tasks] != [t.model_dump() for t in expected_tasks]:
                raise ValueError("tasks.jsonl 任务顺序或元数据与预期调度不一致，拒绝恢复。")

        if new_budget_limit_cny is not None:
            if manifest.budget_limit_cny is not None and new_budget_limit_cny < manifest.budget_limit_cny:
                raise ValueError(
                    f"恢复运行时费用上限不可低于原上限（原={manifest.budget_limit_cny}，新={new_budget_limit_cny}）。"
                )
            manifest = manifest.model_copy(update={"budget_limit_cny": new_budget_limit_cny})
            save(self.manifest_path, manifest.model_dump())
        return manifest, tasks

    def append_trajectory(self, record: TrajectoryRecord) -> None:
        append_jsonl(self.trajectories_path(record.batch), record.model_dump())

    def append_score(self, record: ScoreRecord) -> None:
        append_jsonl(self.scores_path(record.batch), record.model_dump())

    def append_usage_entries(self, entries: list[UsageLedgerEntry]) -> None:
        for entry in entries:
            append_jsonl(self.usage_path, entry.model_dump())

    def append_dispatch_event(self, event: dict[str, Any]) -> None:
        append_jsonl(self.dispatch_log_path, event)

    def load_dispatch_events(self) -> list[dict[str, Any]]:
        return read_jsonl_optional(self.dispatch_log_path)

    def append_review_plan_items(self, items: list[ReviewPlanItem]) -> None:
        for item in items:
            append_jsonl(self.review_plan_path, item.model_dump())

    def load_review_plan(self) -> list[ReviewPlanItem]:
        return [ReviewPlanItem.model_validate(row) for row in read_jsonl_optional(self.review_plan_path)]

    def append_ai_review(self, record: AIReviewRecord) -> None:
        append_jsonl(self.ai_reviews_path, record.model_dump())

    def load_ai_reviews(self) -> list[AIReviewRecord]:
        return [AIReviewRecord.model_validate(row) for row in read_jsonl_optional(self.ai_reviews_path)]

    def append_adjudication(self, record: AdjudicationRecord) -> None:
        append_jsonl(self.adjudications_path, record.model_dump())

    def load_trajectories(self, batch: BatchName | None = None) -> list[TrajectoryRecord]:
        batches: tuple[BatchName, ...] = (batch,) if batch else ("ablation", "sampling")
        out: list[TrajectoryRecord] = []
        for b in batches:
            for row in read_jsonl_optional(self.trajectories_path(b)):
                out.append(TrajectoryRecord.model_validate(row))
        return out

    def load_scores(self, batch: BatchName | None = None) -> list[ScoreRecord]:
        batches: tuple[BatchName, ...] = (batch,) if batch else ("ablation", "sampling")
        out: list[ScoreRecord] = []
        for b in batches:
            for row in read_jsonl_optional(self.scores_path(b)):
                out.append(ScoreRecord.model_validate(row))
        return out

    def load_usage(self) -> list[UsageLedgerEntry]:
        return [UsageLedgerEntry.model_validate(row) for row in read_jsonl_optional(self.usage_path)]

    def load_adjudications(self) -> list[AdjudicationRecord]:
        return [AdjudicationRecord.model_validate(row) for row in read_jsonl_optional(self.adjudications_path)]

    def latest_trajectories(
        self, batch: BatchName | None = None
    ) -> dict[tuple[str, str, str, str, int], TrajectoryRecord]:
        latest: dict[tuple[str, str, str, str, int], TrajectoryRecord] = {}
        for rec in self.load_trajectories(batch):
            key = rec.task_key().key_tuple()
            if rec.adopted or key not in latest:
                latest[key] = rec
        return latest

    def trajectory_attempts(
        self, batch: BatchName | None = None
    ) -> dict[tuple[str, str, str, str, int], int]:
        counts: dict[tuple[str, str, str, str, int], int] = {}
        for rec in self.load_trajectories(batch):
            key = rec.task_key().key_tuple()
            counts[key] = max(counts.get(key, 0), rec.attempt)
        return counts

    def latest_scores(
        self, batch: BatchName | None = None
    ) -> dict[tuple[str, str, str, str, int], ScoreRecord]:
        latest: dict[tuple[str, str, str, str, int], ScoreRecord] = {}
        for rec in self.load_scores(batch):
            latest[rec.task_key().key_tuple()] = rec
        return latest

    def score_attempts(
        self, batch: BatchName | None = None
    ) -> dict[tuple[str, str, str, str, int], int]:
        counts: dict[tuple[str, str, str, str, int], int] = {}
        for rec in self.load_scores(batch):
            key = rec.task_key().key_tuple()
            counts[key] = max(counts.get(key, 0), rec.attempt)
        return counts


def build_usage_ledger_entries(
    *,
    run_id: str,
    account: LedgerAccountName,
    usage_records: list[dict[str, Any]],
    pricing: Mapping[str, float],
    batch: str = "",
    task_id: str = "",
    arm: str = "",
    sample_index: int | None = None,
    attempt: int = 1,
    is_retry: bool = False,
) -> list[UsageLedgerEntry]:
    """Convert raw LLM client usage records into separated ledger entries."""
    now = utc_now_iso()
    entries: list[UsageLedgerEntry] = []
    seen_ids: set[str] = set()
    for idx, rec in enumerate(usage_records, 1):
        cid = str(rec.get("call_id") or f"{task_id}-{account}-a{attempt}-{idx}")
        if cid in seen_ids:
            continue
        seen_ids.add(cid)
        hit, miss, out, cost, known, billing_state = price_usage_record(rec, pricing)
        eff_account: LedgerAccountName = (
            "retry"
            if (is_retry or (rec.get("attempt") or 1) > 1 or (rec.get("validation_attempt") or 1) > 1)
            else account
        )
        entries.append(
            UsageLedgerEntry(
                run_id=run_id,
                account=eff_account,
                batch=batch,
                task_id=task_id,
                arm=arm,
                sample_index=sample_index,
                attempt=attempt,
                stage=str(rec.get("stage") or "unknown"),
                call_id=cid,
                model=str(rec.get("served_model") or rec.get("model") or "unknown"),
                temperature=rec.get("temperature"),
                billing_state=billing_state,
                cache_hit_tokens=hit,
                cache_miss_tokens=miss,
                output_tokens=out,
                cost_cny=cost,
                cost_known=known,
                recorded_at=now,
            )
        )
    return entries


def summarize_usage_ledger(entries: list[UsageLedgerEntry]) -> dict[str, Any]:
    """Summarize tokens and costs by billing account, keeping unknown costs explicitly separated."""
    by_account: dict[str, dict[str, Any]] = {}
    total_calls = 0
    total_known_cost = 0.0
    unknown_cost_calls = 0
    total_hit = 0
    total_miss = 0
    total_out = 0

    for e in entries:
        total_calls += 1
        bucket = by_account.setdefault(
            e.account,
            {
                "calls": 0,
                "known_cost_calls": 0,
                "unknown_cost_calls": 0,
                "cache_hit_tokens": 0,
                "cache_miss_tokens": 0,
                "output_tokens": 0,
                "known_cost_cny": 0.0,
            },
        )
        bucket["calls"] += 1
        if e.cost_known and e.cost_cny is not None:
            bucket["known_cost_calls"] += 1
            bucket["known_cost_cny"] = round(bucket["known_cost_cny"] + e.cost_cny, 8)
            total_known_cost += e.cost_cny
            hit = e.cache_hit_tokens or 0
            miss = e.cache_miss_tokens or 0
            out = e.output_tokens or 0
            bucket["cache_hit_tokens"] += hit
            bucket["cache_miss_tokens"] += miss
            bucket["output_tokens"] += out
            total_hit += hit
            total_miss += miss
            total_out += out
        else:
            bucket["unknown_cost_calls"] += 1
            unknown_cost_calls += 1

    return {
        "total_calls": total_calls,
        "known_cost_cny": round(total_known_cost, 8),
        "unknown_cost_calls": unknown_cost_calls,
        "has_unknown_cost": unknown_cost_calls > 0,
        "cache_hit_tokens": total_hit,
        "cache_miss_tokens": total_miss,
        "output_tokens": total_out,
        "by_account": by_account,
    }


class BudgetGuard:
    """Thread-safe hard budget cap, per-request reservation, unknown-billing pause, and infra circuit breaker."""

    def __init__(
        self,
        *,
        budget_limit_cny: float | None,
        pricing: Mapping[str, float],
        existing_entries: list[UsageLedgerEntry] | None = None,
        existing_dispatch_events: list[dict[str, Any]] | None = None,
        consecutive_infra_limit: int = 5,
        pause_on_unknown_cost: bool = True,
    ):
        self._lock = threading.Lock()
        self.budget_limit_cny = budget_limit_cny
        self.pricing = dict(DEFAULT_PRICING)
        self.pricing.update(pricing)
        self.consecutive_infra_limit = max(1, int(consecutive_infra_limit))
        self.pause_on_unknown_cost = pause_on_unknown_cost

        summary = summarize_usage_ledger(existing_entries or [])
        self.spent_cny: float = float(summary["known_cost_cny"])
        self.unknown_cost_calls: int = int(summary["unknown_cost_calls"])
        self.inflight_reserved_cny: float = 0.0
        self.unknown_reserved_cny: float = 0.0
        self._inflight_by_call: dict[str, float] = {}
        self.consecutive_infra_errors: int = 0
        self.pause_reason: str | None = None

        # Reconcile pre-dispatch logs against settled usage entries on crash recovery
        if existing_dispatch_events:
            settled_ids = {e.call_id for e in (existing_entries or [])}
            dispatched_map: dict[str, float] = {}
            for ev in existing_dispatch_events:
                cid = str(ev.get("call_id") or "")
                if not cid:
                    continue
                state = ev.get("state")
                if state == "dispatched":
                    dispatched_map[cid] = float(ev.get("reserved_cny") or 0.0)
                elif state == "settled":
                    settled_ids.add(cid)
            for cid, res in dispatched_map.items():
                if cid not in settled_ids:
                    self.unknown_cost_calls += 1
                    self.unknown_reserved_cny = round(self.unknown_reserved_cny + max(0.0, res), 8)

    def worst_case_call_cost(self, est_prompt_tokens: int, max_output_tokens: int) -> float:
        cost = (
            max(1, int(est_prompt_tokens)) * self.pricing["cache_miss_per_1m"]
            + max(1, int(max_output_tokens)) * self.pricing["output_per_1m"]
        ) / 1_000_000.0
        return round(cost, 8)

    def estimate_step_reserve(
        self,
        *,
        expected_calls: int = 5,
        prompt_tokens_per_call: int = 2500,
        max_output_tokens_per_call: int = 2000,
    ) -> float:
        return round(expected_calls * self.worst_case_call_cost(prompt_tokens_per_call, max_output_tokens_per_call), 8)

    def _can_dispatch_locked(self, reserve_cny: float) -> tuple[bool, str | None]:
        if self.pause_reason:
            return False, self.pause_reason
        if self.consecutive_infra_errors >= self.consecutive_infra_limit:
            self.pause_reason = f"consecutive_infra_errors:{self.consecutive_infra_errors}"
            return False, self.pause_reason
        if self.pause_on_unknown_cost and self.unknown_cost_calls > 0:
            self.pause_reason = f"missing_billing_info:{self.unknown_cost_calls}"
            return False, self.pause_reason
        if self.budget_limit_cny is not None:
            projected = (
                self.spent_cny
                + self.unknown_reserved_cny
                + self.inflight_reserved_cny
                + max(0.0, reserve_cny)
            )
            if projected > self.budget_limit_cny + 1e-12:
                self.pause_reason = (
                    f"budget_limit_reached:spent={self.spent_cny:.6f},"
                    f"reserved={self.inflight_reserved_cny + self.unknown_reserved_cny:.6f},"
                    f"next={reserve_cny:.6f},limit={self.budget_limit_cny:.6f}"
                )
                return False, self.pause_reason
        return True, None

    def can_dispatch(self, reserve_cny: float) -> tuple[bool, str | None]:
        with self._lock:
            return self._can_dispatch_locked(reserve_cny)

    def reserve(self, reserve_cny: float) -> None:
        with self._lock:
            self.inflight_reserved_cny = round(self.inflight_reserved_cny + max(0.0, reserve_cny), 8)

    def reserve_call(self, call_id: str, est_prompt_tokens: int, max_output_tokens: int) -> tuple[bool, float, str | None]:
        """Atomically check budget & reserve worst-case cost for one actual HTTP request."""
        worst = self.worst_case_call_cost(est_prompt_tokens, max_output_tokens)
        with self._lock:
            ok, reason = self._can_dispatch_locked(worst)
            if not ok:
                return False, worst, reason
            self._inflight_by_call[call_id] = worst
            self.inflight_reserved_cny = round(sum(self._inflight_by_call.values()), 8)
            return True, worst, None

    def settle_call(self, call_id: str, record: Mapping[str, Any]) -> tuple[float | None, bool]:
        """Settle a single dispatched HTTP call. Locks conservative reservation & pauses if usage unknown."""
        _, _, _, cost_cny, cost_known, billing_state = price_usage_record(record, self.pricing)
        is_infra = bool(
            record.get("status") in ("timeout",)
            or (isinstance(record.get("status"), int) and (record["status"] == 429 or record["status"] >= 500))
        )
        with self._lock:
            reserved = self._inflight_by_call.pop(call_id, 0.0)
            self.inflight_reserved_cny = round(sum(self._inflight_by_call.values()), 8)
            if cost_known and cost_cny is not None:
                self.spent_cny = round(self.spent_cny + cost_cny, 8)
            else:
                self.unknown_cost_calls += 1
                self.unknown_reserved_cny = round(self.unknown_reserved_cny + reserved, 8)
                if self.pause_on_unknown_cost and not self.pause_reason:
                    self.pause_reason = f"missing_billing_info:{self.unknown_cost_calls}"
            if is_infra:
                self.consecutive_infra_errors += 1
                if self.consecutive_infra_errors >= self.consecutive_infra_limit and not self.pause_reason:
                    self.pause_reason = f"consecutive_infra_errors:{self.consecutive_infra_errors}"
            elif billing_state == "actual":
                self.consecutive_infra_errors = 0
        return cost_cny, cost_known

    def record_infra_outcome(self, *, infra_error: bool) -> None:
        with self._lock:
            if infra_error:
                self.consecutive_infra_errors += 1
                if self.consecutive_infra_errors >= self.consecutive_infra_limit and not self.pause_reason:
                    self.pause_reason = f"consecutive_infra_errors:{self.consecutive_infra_errors}"
            else:
                self.consecutive_infra_errors = 0

    def settle(self, reserve_cny: float, entries: list[UsageLedgerEntry], *, infra_error: bool = False) -> None:
        with self._lock:
            self.inflight_reserved_cny = round(max(0.0, self.inflight_reserved_cny - max(0.0, reserve_cny)), 8)
            for e in entries:
                if e.cost_known and e.cost_cny is not None:
                    self.spent_cny = round(self.spent_cny + e.cost_cny, 8)
                else:
                    self.unknown_cost_calls += 1
            if infra_error:
                self.consecutive_infra_errors += 1
            else:
                self.consecutive_infra_errors = 0

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            committed = self.spent_cny + self.unknown_reserved_cny + self.inflight_reserved_cny
            remaining = (
                round(max(0.0, self.budget_limit_cny - committed), 8)
                if self.budget_limit_cny is not None
                else None
            )
            return {
                "budget_limit_cny": self.budget_limit_cny,
                "spent_cny": round(self.spent_cny, 8),
                "unknown_reserved_cny": round(self.unknown_reserved_cny, 8),
                "remaining_cny": remaining,
                "inflight_reserved_cny": self.inflight_reserved_cny,
                "unknown_cost_calls": self.unknown_cost_calls,
                "consecutive_infra_errors": self.consecutive_infra_errors,
                "pause_reason": self.pause_reason,
            }


class PerRequestBudgetHook:
    """DeepSeek._request hook enforcing exact per-request reservation (including retries) and dispatch logging."""

    def __init__(self, guard: BudgetGuard, journal: RunJournal | None = None):
        self.guard = guard
        self.journal = journal
        self._io_lock = threading.Lock()

    def before_dispatch(
        self,
        *,
        call_id: str,
        stage: str,
        est_prompt_tokens: int,
        max_output_tokens: int,
        model: str,
    ) -> tuple[bool, str | None]:
        ok, reserved_cny, reason = self.guard.reserve_call(call_id, est_prompt_tokens, max_output_tokens)
        if not ok:
            return False, reason
        if self.journal is not None:
            with self._io_lock:
                self.journal.append_dispatch_event(
                    {
                        "call_id": call_id,
                        "stage": stage,
                        "model": model,
                        "est_prompt_tokens": est_prompt_tokens,
                        "max_output_tokens": max_output_tokens,
                        "reserved_cny": reserved_cny,
                        "state": "dispatched",
                        "recorded_at": utc_now_iso(),
                    }
                )
        return True, None

    def after_dispatch(self, record: Mapping[str, Any]) -> None:
        call_id = str(record.get("call_id") or "")
        if not call_id:
            return
        cost_cny, cost_known = self.guard.settle_call(call_id, record)
        if self.journal is not None:
            with self._io_lock:
                self.journal.append_dispatch_event(
                    {
                        "call_id": call_id,
                        "stage": str(record.get("stage") or ""),
                        "state": "settled" if cost_known else "unknown_cost",
                        "cost_cny": cost_cny,
                        "cost_known": cost_known,
                        "billing_state": str(record.get("billing_state") or ""),
                        "recorded_at": utc_now_iso(),
                    }
                )


def estimate_batch_cost_range(
    *,
    ablation_tasks: int,
    sampling_tasks: int,
    pricing: Mapping[str, float] | None = None,
    baseline_answer_cost_per_trajectory: float = 0.00828,
) -> dict[str, Any]:
    """Provide pre-run cost range estimate with explicit note on unmeasured components."""
    rates = dict(DEFAULT_PRICING)
    if pricing:
        rates.update(pricing)
    # Judge averages ~1 structured call (~2,500-4,500 input tokens, ~250-500 output tokens)
    judge_low = (2500 * rates["cache_hit_per_1m"] + 250 * rates["output_per_1m"]) / 1_000_000.0
    judge_high = (4500 * rates["cache_miss_per_1m"] + 500 * rates["output_per_1m"]) / 1_000_000.0

    ans_low = baseline_answer_cost_per_trajectory * 0.75
    ans_high = baseline_answer_cost_per_trajectory * 1.45

    ablation_low = ablation_tasks * (ans_low + judge_low)
    ablation_high = ablation_tasks * (ans_high + judge_high)
    sampling_low = sampling_tasks * (ans_low + judge_low)
    sampling_high = sampling_tasks * (ans_high + judge_high)

    return {
        "pricing_cny_per_1m": rates,
        "ablation_tasks": ablation_tasks,
        "sampling_tasks": sampling_tasks,
        "total_trajectories": ablation_tasks + sampling_tasks,
        "note_requests": "1,200 条轨迹不等同于 1,200 次模型请求；每条轨迹通常包含 plan/check/facts_v2/verify_v2/compose_v2 及 judge_v2 多次请求，重试另计。",
        "unmeasured_components": [
            "正式 100 题实际平均检索轮数、补查比例与重抽/校验重试率尚未在线实测",
            "温度 > 0 采样批次的缓存命中率与输出长度波动尚未在线实测",
            "若使用在线模型辅助出题或审核，费用需单列核算",
        ],
        "ablation_cny_range": [round(ablation_low, 4), round(ablation_high, 4)],
        "sampling_cny_range": [round(sampling_low, 4), round(sampling_high, 4)],
        "total_cny_range": [round(ablation_low + sampling_low, 4), round(ablation_high + sampling_high, 4)],
    }
