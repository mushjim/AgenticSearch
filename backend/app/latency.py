"""V2 latency optimization feature flags, speculative guardrails, and runtime budget/cost telemetry."""
from collections import deque
from dataclasses import dataclass
import logging
import os
import threading
import uuid
from typing import Mapping

logger = logging.getLogger("agentic_search.latency")

# Default DeepSeek pricing per 1M tokens (CNY), overridable for paired comparisons.
DEFAULT_PRICING = {
    "cache_hit_per_1m": 0.2,
    "cache_miss_per_1m": 2.0,
    "output_per_1m": 3.0,
}

# Measured V2 baseline average cost per submitted query (CNY) for deepseek-flash (36-case paired run).
KNOWN_BASELINE_AVG_COST = {
    "deepseek-flash": 0.00828,
}


def _env_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_float(env: Mapping[str, str], name: str, default: float | None) -> float | None:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw.strip())
        return val if val > 0 else default
    except ValueError:
        return default


def conservative_prompt_tokens(system_msg: str, user_msg: str) -> int:
    """Verifiable conservative upper bound (>=1 tok/ASCII, >=1.5 tok/CJK, >=2 tok/4B emoji + framing)."""
    combined = system_msg + user_msg
    raw_bytes = len(combined.encode("utf-8"))
    return max(1, max(len(combined), (raw_bytes + 1) // 2) + 64)


@dataclass(frozen=True)
class LatencyFlags:
    shared_http_pool: bool = True
    query_analysis_cache: bool = True
    parallel_check_facts: bool = True
    parallel_verify_compose: bool = True
    early_first_paragraph: bool = True
    max_speculative_inflight: int = 1
    max_speculative_calls_per_request: int = 2
    max_cost_ratio: float = 1.15

    @classmethod
    def baseline(cls) -> "LatencyFlags":
        return cls(
            shared_http_pool=False,
            query_analysis_cache=False,
            parallel_check_facts=False,
            parallel_verify_compose=False,
            early_first_paragraph=False,
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "LatencyFlags":
        source = os.environ if env is None else env

        def _flag(name: str, legacy: str, default: bool) -> bool:
            if name in source and str(source.get(name, "")).strip():
                return _env_bool(source, name, default)
            return _env_bool(source, legacy, default)

        def _num(name: str, legacy: str, default: float | None) -> float | None:
            if name in source and str(source.get(name, "")).strip():
                return _env_float(source, name, default)
            return _env_float(source, legacy, default)

        if not _flag("AGENTIC_LATENCY_OPT", "AGENTIC_V2_LATENCY_OPT", True):
            return cls.baseline()
        ratio = _num("AGENTIC_MAX_COST_RATIO", "AGENTIC_V2_MAX_COST_RATIO", 1.15) or 1.15
        return cls(
            shared_http_pool=_flag("AGENTIC_SHARED_HTTP_POOL", "AGENTIC_V2_SHARED_HTTP_POOL", True),
            query_analysis_cache=_flag("AGENTIC_QUERY_ANALYSIS_CACHE", "AGENTIC_V2_QUERY_ANALYSIS_CACHE", True),
            parallel_check_facts=_flag("AGENTIC_PARALLEL_CHECK_FACTS", "AGENTIC_V2_PARALLEL_CHECK_FACTS", True),
            parallel_verify_compose=_flag("AGENTIC_PARALLEL_VERIFY_COMPOSE", "AGENTIC_V2_PARALLEL_VERIFY_COMPOSE", True),
            early_first_paragraph=_flag("AGENTIC_EARLY_FIRST_PARAGRAPH", "AGENTIC_V2_EARLY_FIRST_PARAGRAPH", True),
            max_cost_ratio=ratio,
        )

    def as_dict(self) -> dict[str, bool]:
        return {
            "shared_http_pool": self.shared_http_pool,
            "query_analysis_cache": self.query_analysis_cache,
            "parallel_check_facts": self.parallel_check_facts,
            "parallel_verify_compose": self.parallel_verify_compose,
            "early_first_paragraph": self.early_first_paragraph,
        }


def _record_cost(rec: dict, rates: Mapping[str, float]) -> tuple[str, dict]:
    """Classify and price a single LLM usage record once without double-counting."""
    tokens = rec.get("tokens")
    if isinstance(tokens, dict) and tokens.get("prompt_tokens") is not None:
        prompt = max(0, int(tokens.get("prompt_tokens") or 0))
        hit = min(prompt, max(0, int(tokens.get("prompt_cache_hit_tokens") or 0)))
        miss = max(0, prompt - hit)
        comp = max(0, int(tokens.get("completion_tokens") or 0))
        cost_hit = hit * rates["cache_hit_per_1m"] / 1_000_000.0
        cost_miss = miss * rates["cache_miss_per_1m"] / 1_000_000.0
        cost_out = comp * rates["output_per_1m"] / 1_000_000.0
        return "actual", {
            "cache_hit_tokens": hit,
            "cache_miss_tokens": miss,
            "output_tokens": comp,
            "cost_cache_hit": cost_hit,
            "cost_cache_miss": cost_miss,
            "cost_output": cost_out,
            "cost": cost_hit + cost_miss + cost_out,
        }

    billing_state = rec.get("billing_state")
    status = rec.get("status")
    dispatched = rec.get("dispatched")

    # Never sent over the network -> 0 cost.
    if billing_state == "unbilled_cancelled" or status == "cancelled_before_send" or dispatched is False:
        return "unbilled_cancelled", {"cost": 0.0}

    # Explicit server-side rejection before generation (auth/quota/rate-limit/5xx) with no usage returned.
    if billing_state == "failed_unbilled" or (
        isinstance(status, int) and status != 200 and billing_state != "pending_reconciliation"
    ):
        return "failed_unbilled", {"cost": 0.0}

    # Dispatched but usage unknown (cancelled mid-flight, timeout, or network interruption):
    # reserve verifiable upper bound using full max_tokens and cache-miss input pricing.
    if (
        billing_state == "pending_reconciliation"
        or status in ("cancelled", "timeout")
        or rec.get("candidate_status") == "cancelled"
    ):
        est_prompt = rec.get("estimated_prompt_tokens")
        max_out = rec.get("reserved_output_tokens") or rec.get("max_tokens")
        if not isinstance(est_prompt, (int, float)) or not isinstance(max_out, (int, float)) or est_prompt <= 0 or max_out <= 0:
            return "unbounded_unknown", {"cost": 0.0}
        miss = int(est_prompt)
        out = int(max_out)
        cost_miss = miss * rates["cache_miss_per_1m"] / 1_000_000.0
        cost_out = out * rates["output_per_1m"] / 1_000_000.0
        return "pending_reconciliation", {
            "cache_hit_tokens": 0,
            "cache_miss_tokens": miss,
            "output_tokens": out,
            "cost_cache_hit": 0.0,
            "cost_cache_miss": cost_miss,
            "cost_output": cost_out,
            "cost": cost_miss + cost_out,
        }

    # Any other dispatched record missing tokens cannot be bounded safely.
    if dispatched:
        return "unbounded_unknown", {"cost": 0.0}
    return "failed_unbilled", {"cost": 0.0}


def usage_cost_breakdown(usage: list[dict], pricing: Mapping[str, float] | None = None) -> dict:
    """Compute separated actual vs pending-reconciliation cost totals with zero double-counting."""
    rates = dict(DEFAULT_PRICING)
    if pricing:
        rates.update(pricing)

    actual_cache_hit = 0
    actual_cache_miss = 0
    actual_output = 0
    actual_cost_hit = 0.0
    actual_cost_miss = 0.0
    actual_cost_out = 0.0
    actual_cost = 0.0
    actual_calls = 0

    pending_calls = 0
    pending_prompt = 0
    pending_output = 0
    pending_cost = 0.0
    unbounded_unknown_calls = 0
    unbilled_cancelled_calls = 0

    speculative_calls = 0
    adopted_calls = 0
    discarded_calls = 0
    cancelled_calls = 0
    validation_retries = 0
    network_retries = 0
    primary_actual_cost = 0.0
    primary_pending_cost = 0.0

    seen_call_ids: set[str] = set()
    counted_calls = 0

    for rec in usage:
        call_id = rec.get("call_id")
        if isinstance(call_id, str) and call_id:
            if call_id in seen_call_ids:
                continue
            seen_call_ids.add(call_id)
        counted_calls += 1

        is_spec = bool(rec.get("speculative"))
        if is_spec:
            speculative_calls += 1
        cand = rec.get("candidate_status")
        if cand == "adopted":
            adopted_calls += 1
        elif cand == "discarded":
            discarded_calls += 1
        elif cand == "cancelled" or rec.get("status") in ("cancelled", "cancelled_before_send"):
            cancelled_calls += 1
        if rec.get("validation_error"):
            validation_retries += 1
        if (rec.get("attempt") or 1) > 1:
            network_retries += 1

        category, detail = _record_cost(rec, rates)
        if category == "actual":
            actual_calls += 1
            actual_cache_hit += detail["cache_hit_tokens"]
            actual_cache_miss += detail["cache_miss_tokens"]
            actual_output += detail["output_tokens"]
            actual_cost_hit += detail["cost_cache_hit"]
            actual_cost_miss += detail["cost_cache_miss"]
            actual_cost_out += detail["cost_output"]
            actual_cost += detail["cost"]
            if not is_spec:
                primary_actual_cost += detail["cost"]
        elif category == "pending_reconciliation":
            pending_calls += 1
            pending_prompt += detail["cache_miss_tokens"]
            pending_output += detail["output_tokens"]
            pending_cost += detail["cost"]
            if not is_spec:
                primary_pending_cost += detail["cost"]
        elif category == "unbounded_unknown":
            unbounded_unknown_calls += 1
        elif category == "unbilled_cancelled":
            unbilled_cancelled_calls += 1

    total_upper_bound = actual_cost + pending_cost
    return {
        "calls": counted_calls,
        "actual_calls": actual_calls,
        "speculative_calls": speculative_calls,
        "adopted_calls": adopted_calls,
        "discarded_calls": discarded_calls,
        "cancelled_calls": cancelled_calls,
        "unbilled_cancelled_calls": unbilled_cancelled_calls,
        "pending_reconciliation_calls": pending_calls,
        "unbounded_unknown_calls": unbounded_unknown_calls,
        "estimated_cancelled_calls": pending_calls,
        "validation_retries": validation_retries,
        "network_retries": network_retries,
        "cache_hit_tokens": actual_cache_hit,
        "cache_miss_tokens": actual_cache_miss + pending_prompt,
        "output_tokens": actual_output + pending_output,
        "actual_cache_hit_tokens": actual_cache_hit,
        "actual_cache_miss_tokens": actual_cache_miss,
        "actual_output_tokens": actual_output,
        "pending_prompt_tokens": pending_prompt,
        "pending_output_tokens": pending_output,
        "cost_cache_hit": round(actual_cost_hit, 8),
        "cost_cache_miss": round(actual_cost_miss, 8),
        "cost_output": round(actual_cost_out, 8),
        "actual_cost": round(actual_cost, 8),
        "pending_reconciliation_cost": round(pending_cost, 8),
        "total_cost": round(total_upper_bound, 8),
        "total_cost_upper_bound": round(total_upper_bound, 8),
        "primary_cost_upper_bound": round(primary_actual_cost + primary_pending_cost, 8),
        "has_unreconciled_cost": bool(pending_calls or unbounded_unknown_calls),
    }


def estimate_speculative_call_cost(
    prompt_tokens_upper: int,
    max_output_tokens: int = 2000,
    pricing: Mapping[str, float] | None = None,
) -> float:
    """Conservative reservation for a speculative call prior to completion."""
    rates = dict(DEFAULT_PRICING)
    if pricing:
        rates.update(pricing)
    # Reserve cache-miss prompt + conservative fraction or full max_tokens output.
    return (
        prompt_tokens_upper * rates["cache_miss_per_1m"]
        + max_output_tokens * rates["output_per_1m"]
    ) / 1_000_000.0


class RuntimeBudgetController:
    """Thread-safe rolling-window budget controller enforcing <= 1.15x baseline average cost."""

    def __init__(
        self,
        *,
        baseline_avg_cost: float | None = None,
        max_ratio: float = 1.15,
        window_size: int = 100,
        min_baseline_samples: int = 5,
        pricing: Mapping[str, float] | None = None,
    ):
        self._lock = threading.Lock()
        self.baseline_avg_cost = baseline_avg_cost
        self.max_ratio = max_ratio
        self.window_size = max(1, window_size)
        self.min_baseline_samples = max(1, min_baseline_samples)
        self.pricing = dict(DEFAULT_PRICING)
        if pricing:
            self.pricing.update(pricing)

        self._window: deque[dict] = deque(maxlen=self.window_size)
        self._baseline_samples: list[float] = []
        self._active_requests: set[str] = set()
        self._finished_requests: set[str] = set()
        self._reservations: dict[str, tuple[str, float]] = {}  # res_id -> (request_id, reserved_cost)
        self._unbounded_unknown_total = 0
        self.primary_budget_alerts = 0

    @classmethod
    def for_model(cls, model: str, flags: LatencyFlags, env: Mapping[str, str] | None = None) -> "RuntimeBudgetController":
        source = os.environ if env is None else env
        explicit = (
            _env_float(source, "AGENTIC_BASELINE_AVG_COST", None)
            if "AGENTIC_BASELINE_AVG_COST" in source and str(source.get("AGENTIC_BASELINE_AVG_COST", "")).strip()
            else _env_float(source, "AGENTIC_V2_BASELINE_AVG_COST", None)
        )
        baseline = explicit if explicit is not None else KNOWN_BASELINE_AVG_COST.get(model)
        return cls(baseline_avg_cost=baseline, max_ratio=flags.max_cost_ratio)

    def begin_request(self, request_id: str) -> None:
        with self._lock:
            self._active_requests.add(request_id)

    def _projected_avg_locked(self, extra_cost: float) -> tuple[float, int]:
        submitted = len(self._window) + len(self._active_requests)
        denom = max(1, submitted)
        window_cost = sum(item["total_cost_upper_bound"] for item in self._window)
        reserved_cost = sum(cost for _, cost in self._reservations.values())
        return (window_cost + reserved_cost + extra_cost) / denom, denom

    def try_reserve_speculative(self, request_id: str, estimated_cost: float) -> tuple[bool, str | None, str | None]:
        """Atomically check rolling-window budget and reserve speculative cost before dispatch."""
        with self._lock:
            if self.baseline_avg_cost is None:
                return False, None, "insufficient_baseline"
            if self._unbounded_unknown_total > 0:
                return False, None, "unreconciled_unknown_cost"
            if estimated_cost < 0:
                estimated_cost = 0.0
            limit = self.baseline_avg_cost * self.max_ratio
            projected_avg, _ = self._projected_avg_locked(estimated_cost)
            if projected_avg > limit + 1e-12:
                return False, None, "budget_limit_exceeded"
            res_id = uuid.uuid4().hex
            self._active_requests.add(request_id)
            self._reservations[res_id] = (request_id, estimated_cost)
            return True, res_id, None

    def release_reservation(self, reservation_id: str | None) -> None:
        if not reservation_id:
            return
        with self._lock:
            self._reservations.pop(reservation_id, None)

    def finish_request(
        self,
        request_id: str,
        usage: list[dict],
        *,
        is_baseline_sample: bool = False,
    ) -> dict:
        """Finalize request accounting once, releasing any active speculative reservations."""
        breakdown = usage_cost_breakdown(usage, pricing=self.pricing)
        primary_alert = False
        with self._lock:
            # Release any lingering reservations for this request.
            for res_id in [k for k, (req, _) in self._reservations.items() if req == request_id]:
                self._reservations.pop(res_id, None)
            self._active_requests.discard(request_id)

            if request_id not in self._finished_requests:
                self._finished_requests.add(request_id)
                entry = {
                    "request_id": request_id,
                    "actual_cost": breakdown["actual_cost"],
                    "pending_reconciliation_cost": breakdown["pending_reconciliation_cost"],
                    "total_cost_upper_bound": breakdown["total_cost_upper_bound"],
                    "unbounded_unknown_calls": breakdown["unbounded_unknown_calls"],
                }
                self._window.append(entry)
                self._unbounded_unknown_total = sum(
                    item["unbounded_unknown_calls"] for item in self._window
                )
                if is_baseline_sample and self.baseline_avg_cost is None and not breakdown["has_unreconciled_cost"]:
                    self._baseline_samples.append(breakdown["actual_cost"])
                    if len(self._baseline_samples) >= self.min_baseline_samples:
                        self.baseline_avg_cost = sum(self._baseline_samples) / len(self._baseline_samples)

                if self.baseline_avg_cost is not None:
                    limit = self.baseline_avg_cost * self.max_ratio
                    if breakdown["primary_cost_upper_bound"] > limit + 1e-12:
                        primary_alert = True
                        self.primary_budget_alerts += 1
                        logger.warning(
                            "primary_budget_alert request_id=%s primary_cost=%.6f limit=%.6f",
                            request_id,
                            breakdown["primary_cost_upper_bound"],
                            limit,
                        )

            avg_now, denom = self._projected_avg_locked(0.0)
            return {
                "baseline_avg_cost": self.baseline_avg_cost,
                "budget_limit_per_query": (
                    round(self.baseline_avg_cost * self.max_ratio, 8)
                    if self.baseline_avg_cost is not None
                    else None
                ),
                "rolling_avg_cost_upper_bound": round(avg_now, 8),
                "rolling_submitted": denom,
                "primary_budget_alert": primary_alert,
                "request_actual_cost": breakdown["actual_cost"],
                "request_pending_cost": breakdown["pending_reconciliation_cost"],
                "request_has_unreconciled": breakdown["has_unreconciled_cost"],
            }

    def snapshot(self) -> dict:
        with self._lock:
            avg_now, denom = self._projected_avg_locked(0.0)
            return {
                "baseline_avg_cost": self.baseline_avg_cost,
                "max_ratio": self.max_ratio,
                "rolling_submitted": denom,
                "rolling_completed": len(self._window),
                "active_requests": len(self._active_requests),
                "inflight_reservations": len(self._reservations),
                "inflight_reserved_cost": round(sum(c for _, c in self._reservations.values()), 8),
                "rolling_avg_cost_upper_bound": round(avg_now, 8),
                "unbounded_unknown_calls": self._unbounded_unknown_total,
                "primary_budget_alerts": self.primary_budget_alerts,
            }


class SpeculativeGuard:
    """Enforces at most one concurrent speculative call per request, congestion pause, and runtime budget."""

    def __init__(
        self,
        flags: LatencyFlags,
        *,
        budget_controller: RuntimeBudgetController | None = None,
        request_id: str = "",
    ):
        self.flags = flags
        self.budget = budget_controller
        self.request_id = request_id or uuid.uuid4().hex
        self.inflight = 0
        self.launched = 0
        self.paused_reason: str | None = None
        self._active_reservation_id: str | None = None

    def try_acquire(self, client, *, estimated_cost: float = 0.0) -> tuple[bool, str | None]:
        if self.paused_reason:
            return False, self.paused_reason
        if getattr(client, "rate_limited", False):
            self.paused_reason = "rate_limited"
            return False, self.paused_reason
        if self.inflight >= self.flags.max_speculative_inflight:
            return False, "inflight_limit"
        if self.launched >= self.flags.max_speculative_calls_per_request:
            return False, "request_budget_limit"
        res_id = None
        if self.budget is not None:
            ok, res_id, reason = self.budget.try_reserve_speculative(self.request_id, estimated_cost)
            if not ok:
                return False, reason
        self._active_reservation_id = res_id
        self.inflight += 1
        self.launched += 1
        return True, None

    def release(self) -> None:
        if self.budget is not None and self._active_reservation_id:
            self.budget.release_reservation(self._active_reservation_id)
            self._active_reservation_id = None
        if self.inflight > 0:
            self.inflight -= 1

    def pause(self, reason: str) -> None:
        if not self.paused_reason:
            self.paused_reason = reason


def llm_wall_clock_ms(usage: list[dict]) -> int:
    """Merge overlapping [started_ms, ended_ms] intervals to measure actual LLM wall time."""
    intervals = []
    for rec in usage:
        start = rec.get("started_ms")
        end = rec.get("ended_ms")
        if isinstance(start, (int, float)) and isinstance(end, (int, float)) and end >= start:
            intervals.append((int(start), int(end)))
    if not intervals:
        return sum(int(rec.get("elapsed_ms") or 0) for rec in usage)
    intervals.sort()
    merged_start, merged_end = intervals[0]
    total = 0
    for start, end in intervals[1:]:
        if start <= merged_end:
            merged_end = max(merged_end, end)
        else:
            total += merged_end - merged_start
            merged_start, merged_end = start, end
    total += merged_end - merged_start
    return total
