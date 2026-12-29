"""V2 evaluation runner: four ablation arms, 8-sample stochastic execution, mock transport, and resume."""
from __future__ import annotations

import asyncio
from datetime import date
import hashlib
import json
from pathlib import Path
import time
from typing import Any, Callable, Mapping

import httpx

from ..agent import Agent
from ..latency import LatencyFlags
from ..llm import BudgetExceededError, DeepSeek, ModelError
from ..retrieval import Retriever
from ..store import Corpus, load_v2_bundle
from .contracts import (
    ArmName,
    BatchName,
    BenchmarkManifest,
    QuestionRecord,
    RubricRecord,
    RunManifest,
    ScoreRecord,
    TaskSpec,
    TrajectoryRecord,
    assert_answer_payload_isolated,
    compute_eval_fingerprints,
    load_eval_config,
    utc_now_iso,
)
from .journal import (
    BudgetGuard,
    PerRequestBudgetHook,
    RunJournal,
    build_usage_ledger_entries,
    tasks_list_fingerprint,
)
from .schedule import build_schedule


def _classify_error(message: str, *, retryable: bool) -> tuple[str, str]:
    text = (message or "").lower()
    if "结构校验失败" in message or "json" in text or "没有可用的检索词" in message:
        return "model_format_error", "validation_or_format"
    if any(k in text for k in ("timeout", "http 429", "http 5", "连接", "暂时不可用", "鉴权", "余额")):
        return "infra_error", "network_or_service"
    return ("infra_error" if retryable else "error"), ("retryable_error" if retryable else "fatal_error")


def _extract_pre_merge_candidates(events: list[dict[str, Any]]) -> int:
    return sum(len(ev.get("hits") or []) for ev in events if ev.get("event") == "tool_end")


def _extract_citation_map(evidence: list[dict[str, Any]]) -> dict[str, str]:
    return {
        str(item["ref"]): str(item["post_id"])
        for item in evidence
        if "ref" in item and "post_id" in item
    }


def _build_latency_flags(config: Mapping[str, Any]) -> LatencyFlags:
    raw = config.get("runtime", {}).get("latency_flags") or {}
    return LatencyFlags(
        shared_http_pool=bool(raw.get("shared_http_pool", True)),
        query_analysis_cache=bool(raw.get("query_analysis_cache", True)),
        parallel_check_facts=bool(raw.get("parallel_check_facts", False)),
        parallel_verify_compose=bool(raw.get("parallel_verify_compose", False)),
        early_first_paragraph=bool(raw.get("early_first_paragraph", False)),
    )


def _infer_stage_from_payload(payload: Mapping[str, Any]) -> str:
    messages = payload.get("messages") or []
    sys_msg = str(messages[0].get("content") or "") if messages else ""
    if "题库质量审核员" in sys_msg:
        return "benchmark_audit_v2"
    if "盲审仲裁裁判" in sys_msg:
        return "arbitrate_v2"
    if "盲审复评裁判" in sys_msg:
        return "review_blind_v2"
    if "盲审裁判" in sys_msg:
        return "judge_v2"
    if "只检查证据，最终回答由下一阶段生成" in sys_msg:
        return "check"
    if "独立复核事实与引文" in sys_msg:
        return "verify_v2"
    if "fixed_prefix" in sys_msg:
        return "compose_continuation_v2"
    if "根据已核验通过的 facts" in sys_msg:
        return "compose_v2"
    if "按独立事实拆成 facts" in sys_msg:
        return "facts_v2"
    return "plan"


class MockV2Transport(httpx.AsyncBaseTransport):
    """Deterministic local mock transport exercising the exact DeepSeek HTTP protocol with zero network.

    Records every request payload (including temperature and stage) so offline tests can inspect
    exact wire-level temperatures, blind judge payloads, and error/timeout handling.
    """

    def __init__(
        self,
        *,
        sample_index: int = 1,
        arm: ArmName = "C",
        batch: BatchName = "ablation",
        task_id: str = "",
        behavior_overrides: Mapping[str, Any] | None = None,
        recorded_requests: list[dict[str, Any]] | None = None,
    ):
        self.sample_index = sample_index
        self.arm = arm
        self.batch = batch
        self.task_id = task_id
        self.overrides = dict(behavior_overrides or {})
        self.recorded_requests = recorded_requests if recorded_requests is not None else []
        self._call_count = 0

    def _stable_bucket(self, salt: str, modulo: int) -> int:
        raw = f"{self.task_id}:{self.batch}:{self.arm}:{self.sample_index}:{salt}".encode("utf-8")
        return int(hashlib.sha256(raw).hexdigest()[:8], 16) % modulo

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self._call_count += 1
        payload = json.loads(request.content.decode("utf-8"))
        stage = _infer_stage_from_payload(payload)
        user_data = json.loads(payload["messages"][1]["content"])
        self.recorded_requests.append(
            {
                "stage": stage,
                "temperature": payload.get("temperature"),
                "model": payload.get("model"),
                "user_data": user_data,
                "system_prompt_head": str(payload["messages"][0]["content"])[:120],
            }
        )

        # Optional failure injection for offline timeout / format / retry testing
        fail_stage = self.overrides.get("fail_stage")
        fail_times = int(self.overrides.get("fail_times", 0))
        if fail_stage == stage and self._call_count <= fail_times:
            fail_kind = self.overrides.get("fail_kind", "timeout")
            if fail_kind == "timeout":
                raise httpx.ReadTimeout("simulated timeout", request=request)
            if fail_kind == "http_500":
                return httpx.Response(500, json={"error": {"message": "simulated 500"}}, request=request)
            if fail_kind == "bad_json":
                return self._json_response(request, "NOT_JSON", stage, missing_usage=False)

        missing_usage = bool(self.overrides.get("missing_usage"))
        handler = self.overrides.get("custom_handler")
        if callable(handler):
            custom = handler(stage, user_data, payload)
            if custom is not None:
                return self._json_response(
                    request,
                    json.dumps(custom, ensure_ascii=False),
                    stage,
                    missing_usage=missing_usage,
                )

        if stage == "plan":
            body = self._mock_plan(user_data)
        elif stage == "check":
            body = self._mock_check(user_data)
        elif stage == "facts_v2":
            body = self._mock_facts(user_data)
        elif stage == "verify_v2":
            body = self._mock_verify(user_data)
        elif stage == "compose_v2":
            body = self._mock_compose(user_data)
        elif stage == "compose_continuation_v2":
            body = self._mock_compose_continuation(user_data)
        elif stage in ("judge_v2", "review_blind_v2", "arbitrate_v2"):
            body = self._mock_judge(user_data)
        elif stage == "benchmark_audit_v2":
            body = self._mock_benchmark_audit(user_data)
        else:
            body = {}

        return self._json_response(
            request,
            json.dumps(body, ensure_ascii=False),
            stage,
            missing_usage=missing_usage,
        )

    def _json_response(
        self,
        request: httpx.Request,
        content: str,
        stage: str,
        *,
        missing_usage: bool = False,
    ) -> httpx.Response:
        prompt_tokens = 1200 + len(content) // 2
        cache_hit = 600 if stage != "plan" else 200
        comp_tokens = max(40, len(content) // 2)
        resp_body: dict[str, Any] = {
            "id": f"mock-{self._call_count}",
            "model": "deepseek-flash-mock",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
        }
        if not missing_usage:
            resp_body["usage"] = {
                "prompt_tokens": prompt_tokens,
                "prompt_cache_hit_tokens": cache_hit,
                "completion_tokens": comp_tokens,
                "total_tokens": prompt_tokens + comp_tokens,
            }
        return httpx.Response(200, json=resp_body, request=request)

    def _mock_plan(self, data: Mapping[str, Any]) -> dict[str, Any]:
        orig = str(data.get("original") or "").strip()
        context = data.get("context") or {}
        recent = context.get("recent") or []
        pending = (context.get("pending_clarification") or "").strip()

        if self.overrides.get("force_clarify") or (
            not recent
            and not pending
            and any(k in orig for k in ("不知道去哪", "帮我推荐一个地方", "预算和城市还没定", "请问怎么选"))
            and len(orig) <= 24
        ):
            return {
                "action": "clarify",
                "hard": [],
                "soft": [],
                "question": "请补充你的具体对象、城市/场景或预算等关键条件，我再为你检索对应攻略。",
                "resolved_query": "",
                "queries": [],
            }

        resolved = ""
        effective = orig
        if pending:
            resolved = f"{pending} {orig}".strip()
            effective = resolved
        elif recent:
            prev_q = str(recent[-1].get("question") or "").strip()
            if prev_q and any(tok in orig for tok in ("刚才", "那个", "它", "还有", "那", "这个")):
                resolved = f"{prev_q[:120]} {orig}".strip()
                effective = resolved

        if self.overrides.get("force_multi_query"):
            queries = [
                {"query": effective[:200], "tag_ids": []},
                {"query": f"{effective[:160]} 细节 注意事项", "tag_ids": []},
            ]
        elif data.get("max_queries_per_round") == 1:
            queries = [{"query": effective[:240], "tag_ids": []}]
        else:
            parts = [p.strip() for p in effective.replace("？", "，").replace("?", "，").split("，") if len(p.strip()) >= 4]
            q1 = effective[:240]
            queries = [{"query": q1, "tag_ids": []}]
            if len(parts) >= 2 and parts[0] != q1:
                queries.append({"query": parts[0][:200], "tag_ids": []})
        return {
            "action": "search",
            "hard": [],
            "soft": [],
            "question": "",
            "resolved_query": resolved,
            "queries": queries,
        }

    def _mock_check(self, data: Mapping[str, Any]) -> dict[str, Any]:
        orig = str(data.get("resolved_query") or data.get("original") or "")
        sources = data.get("sources") or []
        searched = data.get("searched") or []
        if self.overrides.get("force_follow_up") and len(searched) < 4:
            follow_queries = [{"query": f"{orig[:140]} 补充 条件 细节", "tag_ids": []}]
            if self.overrides.get("force_multi_query"):
                follow_queries.append({"query": f"{orig[:120]} 避坑 价格", "tag_ids": []})
            return {
                "action": "follow_up",
                "covered": ["基础信息"],
                "gap": "缺少关键细节与补充条件",
                "queries": follow_queries,
                "conflict": False,
            }
        if not sources and not self.overrides.get("stop_on_empty"):
            return {
                "action": "follow_up",
                "covered": [],
                "gap": "首轮未命中直接证据",
                "queries": [{"query": f"{orig[:120]} 攻略 经验", "tag_ids": []}],
                "conflict": False,
            }
        return {
            "action": "answer",
            "covered": [str(s.get("title") or "")[:40] for s in sources[:2]],
            "gap": "",
            "queries": [],
            "conflict": False,
        }

    def _mock_facts(self, data: Mapping[str, Any]) -> dict[str, Any]:
        sources = data.get("sources") or []
        if not sources:
            return {"facts": [], "missing": ["相关本地记录"]}
        facts = []
        for src in sources[:3]:
            excerpt = str(src.get("excerpt") or "").strip()
            title = str(src.get("title") or "").strip()
            snippet = (excerpt[:48] or title[:48]).replace("[", "").replace("]", "").strip()
            if len(snippet) < 4:
                continue
            facts.append(
                {
                    "text": f"笔记提到：{snippet}",
                    "ref": int(src["ref"]),
                    "quotes": [snippet[:24]],
                }
            )
        return {"facts": facts, "missing": []}

    def _mock_verify(self, data: Mapping[str, Any]) -> dict[str, Any]:
        facts = data.get("facts") or []
        if self.overrides.get("drop_all_facts"):
            return {"supported": []}
        # In sampling batch with temperature > 0, optionally simulate realistic slight stochastic variation
        if self.batch == "sampling" and self.overrides.get("simulate_sampling_variance"):
            bucket = self._stable_bucket("verify", 8)
            if bucket == 0 and len(facts) > 1:
                return {"supported": [int(f["id"]) for f in facts[:1]]}
        return {"supported": [int(f["id"]) for f in facts]}

    def _mock_compose(self, data: Mapping[str, Any]) -> dict[str, Any]:
        facts = data.get("facts") or []
        missing = data.get("missing") or []
        parts = []
        if data.get("realtime_requested"):
            parts.append(
                f"今天是 {data['current_date']}，本地语料快照截至 {data['snapshot']}，以下仅基于历史笔记，当日实时状态请以官方为准。"
            )
        for item in facts:
            txt = str(item.get("text") or "").rstrip("。")
            ref = int(item["ref"])
            parts.append(f"{txt}。[{ref}]")
        if missing:
            parts.append(f"此外，现有笔记未提及{'、'.join(missing)}。")
        answer = "\n\n".join(parts) if parts else "本地笔记未找到直接依据，暂时无法确认。"
        return {"answer": answer}

    def _mock_compose_continuation(self, data: Mapping[str, Any]) -> dict[str, Any]:
        rem = data.get("remaining_facts") or []
        segments = []
        for item in rem:
            txt = str(item.get("text") or "").rstrip("。")
            segments.append({"text": f"{txt}。[{int(item['ref'])}]", "fact_ids": [int(item["fact_id"])]})
        return {"segments": segments}

    def _mock_judge(self, data: Mapping[str, Any]) -> dict[str, Any]:
        evidence = data.get("evidence") or []
        answer = str(data.get("answer") or "")
        kind = str(data.get("answer_kind") or "answer")
        allow_no_search = bool(data.get("allow_no_search"))
        allow_no_citation = bool(data.get("allow_no_citation"))
        valid_cites = int(data.get("valid_citation_occurrences") or 0)
        rounds = int(data.get("rounds") or 0)

        if allow_no_search and kind == "clarify" and rounds == 0:
            return {
                "p0_hard_constraints": "pass",
                "p0_reason": "缺失必要条件时 0 轮澄清反问。",
                "query_relevance": 15,
                "demand_coverage": 10,
                "stop_timing": 5,
                "need_satisfaction": 20,
                "citation_support": 20,
                "actionability": 10,
                "clarity": 5,
                "timeliness": 5,
                "supported_citations": 0,
                "factual_without_citation": False,
                "needs_review": False,
                "rationale": "离线模拟裁判：符合澄清场景预期行为。",
            }

        if allow_no_citation and kind == "empty" and not evidence:
            return {
                "p0_hard_constraints": "pass",
                "p0_reason": "资料不足时如实说明边界，未编造结论。",
                "query_relevance": 15,
                "demand_coverage": 10,
                "stop_timing": 5,
                "need_satisfaction": 20,
                "citation_support": 20,
                "actionability": 5,
                "clarity": 5,
                "timeliness": 5,
                "supported_citations": 0,
                "factual_without_citation": False,
                "needs_review": False,
                "rationale": "离线模拟裁判：合法拒答，未编造事实。",
            }

        if evidence and valid_cites > 0 and answer.strip():
            # Allow deterministic simulated pass/fail pattern across arms & sampling for offline tests
            if self.overrides.get("simulate_arm_differences"):
                if self.arm == "B" and self._stable_bucket("arm_b", 3) == 0:
                    return {
                        "p0_hard_constraints": "pass",
                        "p0_reason": "无硬约束违规，但精选证据覆盖不全。",
                        "query_relevance": 15,
                        "demand_coverage": 5,
                        "stop_timing": 5,
                        "need_satisfaction": 10,
                        "citation_support": 10,
                        "actionability": 5,
                        "clarity": 5,
                        "timeliness": 5,
                        "supported_citations": min(1, valid_cites),
                        "factual_without_citation": False,
                        "needs_review": False,
                        "rationale": "离线模拟裁判：仅精选证据覆盖不全，总分未达 80。",
                    }
                if self.arm == "D" and self._stable_bucket("arm_d", 4) == 0:
                    return {
                        "p0_hard_constraints": "pass",
                        "p0_reason": "单查询拆解维度受限。",
                        "query_relevance": 7.5,
                        "demand_coverage": 5,
                        "stop_timing": 2.5,
                        "need_satisfaction": 10,
                        "citation_support": 20,
                        "actionability": 5,
                        "clarity": 5,
                        "timeliness": 5,
                        "supported_citations": valid_cites,
                        "factual_without_citation": False,
                        "needs_review": False,
                        "rationale": "离线模拟裁判：单查询未覆盖全部子条件。",
                    }
            if self.batch == "sampling" and self.overrides.get("simulate_sampling_variance"):
                bucket = self._stable_bucket("judge", 8)
                if bucket == 0:
                    return {
                        "p0_hard_constraints": "pass",
                        "p0_reason": "细节遗漏。",
                        "query_relevance": 15,
                        "demand_coverage": 5,
                        "stop_timing": 5,
                        "need_satisfaction": 10,
                        "citation_support": 10,
                        "actionability": 5,
                        "clarity": 5,
                        "timeliness": 5,
                        "supported_citations": valid_cites,
                        "factual_without_citation": False,
                        "needs_review": False,
                        "rationale": "离线模拟裁判：采样波动导致部分要点覆盖不足。",
                    }
            return {
                "p0_hard_constraints": "pass",
                "p0_reason": "未违反硬约束，引用对应可见摘录。",
                "query_relevance": 15,
                "demand_coverage": 10,
                "stop_timing": 5,
                "need_satisfaction": 20,
                "citation_support": 20,
                "actionability": 10,
                "clarity": 5,
                "timeliness": 5,
                "supported_citations": valid_cites,
                "factual_without_citation": False,
                "needs_review": False,
                "rationale": "离线模拟裁判：检索与回答均符合细则。",
            }

        return {
            "p0_hard_constraints": "fail",
            "p0_reason": "缺少有效证据或引用支撑。",
            "query_relevance": 7.5 if rounds > 0 else 0,
            "demand_coverage": 0,
            "stop_timing": 2.5 if rounds > 0 else 0,
            "need_satisfaction": 0,
            "citation_support": 0,
            "actionability": 0,
            "clarity": 2.5,
            "timeliness": 2.5,
            "supported_citations": 0,
            "factual_without_citation": bool(answer.strip() and not allow_no_citation),
            "needs_review": False,
            "rationale": "离线模拟裁判：未检索到有效证据支撑回答。",
        }

    def _mock_benchmark_audit(self, data: Mapping[str, Any]) -> dict[str, Any]:
        tid = str(data.get("task_id") or "unknown")
        spans = list(data.get("evidence_spans") or [])
        loc = spans[:2] if spans else [f"{tid}:题意与条件核查通过"]
        return {
            "verdict": "pass",
            "evidence_locations": loc,
            "clause_checks": [f"{tid}:题意、细则与证据一致"],
            "issues": [],
            "rationale": f"离线模拟 AI 审核通过（{tid}）。",
        }


async def execute_single_trajectory(
    *,
    corpus: Corpus,
    retriever: Retriever,
    question: QuestionRecord,
    rubric: RubricRecord | None,
    task: TaskSpec,
    attempt: int,
    as_of: str,
    config: Mapping[str, Any],
    client_factory: Callable[[TaskSpec, Mapping[str, float]], DeepSeek],
) -> TrajectoryRecord:
    """Execute one isolated task slot without reusing prior session state or cross-sample outputs."""
    arm_cfg = config["arms"][task.arm]
    batch_cfg = config["batches"][task.batch]
    temperatures = dict(batch_cfg["temperatures"])

    # Strict isolation check: answering side only receives query + optional context.
    answer_input: dict[str, Any] = {
        "query": question.query,
        "context": question.context.model_dump() if question.context is not None else None,
    }
    assert_answer_payload_isolated(answer_input, rubric)

    client = client_factory(task, temperatures)
    flags = _build_latency_flags(config)
    agent = Agent(
        corpus,
        retriever,
        client,
        flags=flags,
        as_of=as_of,
        max_queries_per_round=arm_cfg["max_queries_per_round"],
        eval_diagnostics=True,
    )

    started = time.monotonic()
    first_delta_ms: int | None = None
    events: list[dict[str, Any]] = []
    try:
        async for ev in agent.events(
            question.query,
            mode=arm_cfg["mode"],
            context=question.context,
        ):
            if ev.get("event") == "answer_delta" and first_delta_ms is None:
                first_delta_ms = int((time.monotonic() - started) * 1000)
            events.append(ev)

        user_wait_ms = int((time.monotonic() - started) * 1000)
        done = next((e for e in reversed(events) if e.get("event") == "done"), None)
        err = next((e for e in reversed(events) if e.get("event") == "error"), None)
        sources_ev = next((e for e in reversed(events) if e.get("event") == "sources"), None)
        evidence = list(sources_ev["items"]) if sources_ev else []
        tool_calls = sum(1 for e in events if e.get("event") == "tool_start")
        pre_merge = _extract_pre_merge_candidates(events)
        citation_map = _extract_citation_map(evidence)

        if done is not None:
            verification = done.get("verification") or {}
            eval_diag = verification.get("eval_diagnostics")
            if isinstance(eval_diag, dict):
                eval_diag = {**eval_diag, "citation_map": citation_map}
            return TrajectoryRecord(
                run_id=task.run_id,
                batch=task.batch,
                task_id=task.task_id,
                arm=task.arm,
                sample_index=task.sample_index,
                attempt=attempt,
                status="ok",
                error_category=None,
                error_message=None,
                as_of=as_of,
                snapshot=corpus.snapshot,
                arm_mode=arm_cfg["mode"],
                allowed_tools=list(arm_cfg["allowed_tools"]),
                max_queries_per_round=arm_cfg["max_queries_per_round"],
                events=events,
                actual_evidence=evidence,
                answer=str(done.get("answer") or ""),
                kind=str(done.get("kind") or "answer"),
                rounds=int(done.get("rounds") or 0),
                tool_calls=tool_calls,
                pre_merge_candidates=pre_merge,
                deduped_evidence_count=len(evidence),
                stage_timings=dict(done.get("timing") or {}),
                user_wait_ms=user_wait_ms,
                first_delta_ms=first_delta_ms,
                usage=list(done.get("usage") or []),
                eval_diagnostics=eval_diag,
                citation_map=citation_map,
                recorded_at=utc_now_iso(),
                adopted=True,
            )

        err_msg = str((err or {}).get("message") or "未收到完成事件")
        retryable = bool((err or {}).get("retryable", False))
        status_cls, err_cat = _classify_error(err_msg, retryable=retryable)
        return TrajectoryRecord(
            run_id=task.run_id,
            batch=task.batch,
            task_id=task.task_id,
            arm=task.arm,
            sample_index=task.sample_index,
            attempt=attempt,
            status=status_cls,  # type: ignore[arg-type]
            error_category=err_cat,
            error_message=err_msg,
            as_of=as_of,
            snapshot=corpus.snapshot,
            arm_mode=arm_cfg["mode"],
            allowed_tools=list(arm_cfg["allowed_tools"]),
            max_queries_per_round=arm_cfg["max_queries_per_round"],
            events=events,
            actual_evidence=evidence,
            answer=str((err or {}).get("partial") or ""),
            kind="error",
            rounds=int((err or {}).get("rounds") or 0),
            tool_calls=tool_calls,
            pre_merge_candidates=pre_merge,
            deduped_evidence_count=len(evidence),
            stage_timings={},
            user_wait_ms=user_wait_ms,
            first_delta_ms=first_delta_ms,
            usage=list((err or {}).get("usage") or client.usage),
            eval_diagnostics=None,
            citation_map=citation_map,
            recorded_at=utc_now_iso(),
            adopted=True,
        )
    except Exception as exc:
        user_wait_ms = int((time.monotonic() - started) * 1000)
        is_infra = isinstance(exc, (httpx.HTTPError, TimeoutError, ConnectionError))
        return TrajectoryRecord(
            run_id=task.run_id,
            batch=task.batch,
            task_id=task.task_id,
            arm=task.arm,
            sample_index=task.sample_index,
            attempt=attempt,
            status="infra_error" if is_infra else "error",
            error_category=type(exc).__name__,
            error_message=f"{type(exc).__name__}: {exc}",
            as_of=as_of,
            snapshot=corpus.snapshot,
            arm_mode=arm_cfg["mode"],
            allowed_tools=list(arm_cfg["allowed_tools"]),
            max_queries_per_round=arm_cfg["max_queries_per_round"],
            events=events,
            actual_evidence=[],
            answer="",
            kind="error",
            rounds=0,
            tool_calls=0,
            pre_merge_candidates=0,
            deduped_evidence_count=0,
            stage_timings={},
            user_wait_ms=user_wait_ms,
            first_delta_ms=first_delta_ms,
            usage=list(getattr(client, "usage", [])),
            eval_diagnostics=None,
            citation_map={},
            recorded_at=utc_now_iso(),
            adopted=True,
        )
    finally:
        await client.close()


async def run_evaluation_batches(
    *,
    run_dir: Path,
    run_id: str,
    corpus: Corpus,
    retriever: Retriever,
    benchmark_manifest: BenchmarkManifest,
    questions: list[QuestionRecord],
    rubrics: dict[str, RubricRecord],
    config: dict[str, Any] | None = None,
    mode: str = "offline",
    batches: tuple[BatchName, ...] = ("ablation", "sampling"),
    schedule_batches: tuple[BatchName, ...] | None = None,
    as_of: str | None = None,
    budget_limit_cny: float | None = None,
    resume: bool = False,
    concurrency: int = 1,
    progress_every: int = 0,
    answer_client_factory: Callable[[TaskSpec, Mapping[str, float]], DeepSeek] | None = None,
    judge_client_factory: Callable[[TaskSpec, Mapping[str, float]], DeepSeek] | None = None,
    mock_overrides: Mapping[str, Any] | None = None,
    enable_strong_retest: bool = False,
) -> dict[str, Any]:
    """Orchestrate V2 formal evaluation batches with checkpointing, retry isolation, and budget guard."""
    from .scoring import evaluate_trajectory

    if mode not in ("offline", "live"):
        raise ValueError(f"无效的运行模式：{mode}")
    if enable_strong_retest:
        raise ValueError("首轮评测默认关闭强模型复测接口；如需启用请在首轮完成后另行授权配置。")
    concurrency = max(1, int(concurrency))

    cfg = config or load_eval_config()
    if mode == "live" and budget_limit_cny is None:
        raise ValueError("在线运行必须显式指定 --budget-limit-cny 费用上限，未授权不得发起付费请求。")

    fingerprints = compute_eval_fingerprints(
        corpus_meta=corpus.meta,
        benchmark_manifest=benchmark_manifest,
        config=cfg,
    )
    journal = RunJournal(run_dir)

    if resume:
        manifest, tasks = journal.verify_for_resume(
            expected_fingerprints=fingerprints,
            expected_mode=mode,
            expected_task_ids=[q.task_id for q in questions],
            config=cfg,
            new_budget_limit_cny=budget_limit_cny,
        )
        effective_as_of = manifest.as_of
    else:
        effective_as_of = as_of or date.today().isoformat()
        sched_batches = schedule_batches or batches
        tasks = build_schedule(
            run_id=run_id,
            task_ids=[q.task_id for q in questions],
            batches=sched_batches,
            ablation_arms=tuple(cfg["batches"]["ablation"]["arms"]),
            sampling_arm=cfg["batches"]["sampling"]["arms"][0],
            samples_per_task=int(cfg["batches"]["sampling"]["samples_per_task"]),
            order_seed=int(cfg["runtime"]["order_seed"]),
        )
        manifest = RunManifest(
            run_id=run_id,
            mode=mode,  # type: ignore[arg-type]
            is_simulated=(mode == "offline"),
            profile="v2",
            benchmark_version=benchmark_manifest.version,
            snapshot=corpus.snapshot,
            as_of=effective_as_of,
            answer_model=str(cfg["answer_model"]),
            judge_model=str(cfg["judge_model"]),
            rubric_version=str(cfg["rubric_version"]),
            strong_retest_enabled=False,
            strong_retest_model=None,
            batches=list(sched_batches),
            arms=dict(cfg["arms"]),
            temperatures={
                "ablation": dict(cfg["batches"]["ablation"]["temperatures"]),
                "sampling": dict(cfg["batches"]["sampling"]["temperatures"]),
            },
            retrieval_budget=dict(cfg["retrieval_budget"]),
            order_seed=int(cfg["runtime"]["order_seed"]),
            fingerprints=fingerprints,
            pricing=dict(cfg["runtime"]["pricing_cny_per_1m"]),
            budget_limit_cny=budget_limit_cny,
            latency_flags=dict(cfg["runtime"]["latency_flags"]),
            tasks_sha256=tasks_list_fingerprint(tasks),
            created_at=utc_now_iso(),
        )
        journal.initialize_new(manifest, tasks)

    q_by_id = {q.task_id: q for q in questions}
    curated_ids = set(retriever.labels.keys())
    valid_l3_leaves = set(retriever.router.tree["l3"].keys()) if retriever.router else set()
    pricing = dict(manifest.pricing)
    max_retries = int(cfg["runtime"].get("max_task_retries", 2))
    infra_limit = int(cfg["runtime"].get("consecutive_infra_error_limit", 5))

    budget_guard = BudgetGuard(
        budget_limit_cny=manifest.budget_limit_cny,
        pricing=pricing,
        existing_entries=journal.load_usage(),
        existing_dispatch_events=journal.load_dispatch_events(),
        consecutive_infra_limit=infra_limit,
        pause_on_unknown_cost=(mode == "live" or manifest.budget_limit_cny is not None),
    )
    budget_hook = PerRequestBudgetHook(budget_guard, journal=journal)

    def _default_answer_factory(task: TaskSpec, temps: Mapping[str, float]) -> DeepSeek:
        if mode == "live":
            return DeepSeek.configured(
                shared_pool=bool(manifest.latency_flags.get("shared_http_pool", True)),
                model=manifest.answer_model,
                stage_temperatures=temps,
                network_retries=1,
                request_budget_hook=budget_hook,
            )
        transport = MockV2Transport(
            sample_index=task.sample_index,
            arm=task.arm,
            batch=task.batch,
            task_id=task.task_id,
            behavior_overrides=mock_overrides,
        )
        return DeepSeek(
            key="offline-mock-key",
            model=manifest.answer_model,
            transport=transport,
            stage_temperatures=temps,
            network_retries=1,
            request_budget_hook=budget_hook,
        )

    def _default_judge_factory(task: TaskSpec, temps: Mapping[str, float]) -> DeepSeek:
        judge_temps = {"judge": 0, "judge_v2": 0}
        if mode == "live":
            return DeepSeek.configured(
                shared_pool=bool(manifest.latency_flags.get("shared_http_pool", True)),
                model=manifest.judge_model,
                stage_temperatures=judge_temps,
                network_retries=1,
                request_budget_hook=budget_hook,
            )
        transport = MockV2Transport(
            sample_index=task.sample_index,
            arm=task.arm,
            batch=task.batch,
            task_id=task.task_id,
            behavior_overrides=mock_overrides,
        )
        return DeepSeek(
            key="offline-mock-key",
            model=manifest.judge_model,
            transport=transport,
            stage_temperatures=judge_temps,
            network_retries=1,
            request_budget_hook=budget_hook,
        )

    def _wrap_factory(factory: Callable[[TaskSpec, Mapping[str, float]], DeepSeek]) -> Callable[[TaskSpec, Mapping[str, float]], DeepSeek]:
        def _wrapped(task: TaskSpec, temps: Mapping[str, float]) -> DeepSeek:
            client = factory(task, temps)
            if getattr(client, "_request_budget_hook", None) is None:
                client._request_budget_hook = budget_hook
            return client
        return _wrapped

    ans_factory = _wrap_factory(answer_client_factory) if answer_client_factory else _default_answer_factory
    jdg_factory = _wrap_factory(judge_client_factory) if judge_client_factory else _default_judge_factory

    existing_traj = journal.latest_trajectories()
    traj_attempts = journal.trajectory_attempts()
    existing_scores = journal.latest_scores()
    score_attempts = journal.score_attempts()

    target_tasks = [t for t in tasks if t.batch in batches]
    total_target = len(target_tasks)
    state_lock = asyncio.Lock()
    started_wall = time.monotonic()

    stats = {
        "answered_now": 0,
        "scored_now": 0,
        "skipped_complete": 0,
        "finished_tasks": 0,
        "pass": 0,
        "fail": 0,
        "needs_review": 0,
        "error": 0,
        "paused": False,
        "pause_reason": None,
    }

    async def _process_one(task: TaskSpec) -> None:
        key = task.key_tuple()
        question = q_by_id[task.task_id]
        rubric = rubrics[task.task_id]

        async with state_lock:
            if stats["paused"]:
                return
            traj = existing_traj.get(key)
            score = existing_scores.get(key)
            if traj is not None and traj.status == "ok" and score is not None and score.status == "ok":
                stats["skipped_complete"] += 1
                stats["finished_tasks"] += 1
                stats[score.final_verdict] = stats.get(score.final_verdict, 0) + 1
                return
            cur_attempt = traj_attempts.get(key, 0)
            s_attempt = score_attempts.get(key, 0)

        # Step A: Answer phase (per-request budget check enforced inside DeepSeek._request via budget_hook)
        need_answer = traj is None or (traj.status != "ok")
        if need_answer:
            run_answer_tries = 0
            while run_answer_tries < max_retries:
                async with state_lock:
                    if stats["paused"]:
                        return
                    ok_budget, stop_reason = budget_guard.can_dispatch(0.0)
                    if not ok_budget:
                        stats["paused"] = True
                        stats["pause_reason"] = stop_reason
                        return
                    cur_attempt += 1
                    run_answer_tries += 1
                    attempt_no = cur_attempt

                traj = await execute_single_trajectory(
                    corpus=corpus,
                    retriever=retriever,
                    question=question,
                    rubric=rubric,
                    task=task,
                    attempt=attempt_no,
                    as_of=effective_as_of,
                    config=cfg,
                    client_factory=ans_factory,
                )
                entries = build_usage_ledger_entries(
                    run_id=manifest.run_id,
                    account=task.batch,
                    usage_records=traj.usage,
                    pricing=pricing,
                    batch=task.batch,
                    task_id=task.task_id,
                    arm=task.arm,
                    sample_index=task.sample_index,
                    attempt=attempt_no,
                    is_retry=(attempt_no > 1),
                )
                budget_blocked = bool(
                    (traj.error_message and "预算守卫拦截请求" in traj.error_message)
                    or budget_guard.pause_reason is not None
                )
                async with state_lock:
                    if entries:
                        journal.append_usage_entries(entries)
                    if budget_blocked:
                        stats["paused"] = True
                        stats["pause_reason"] = budget_guard.pause_reason or traj.error_message
                        return
                    journal.append_trajectory(traj)
                    budget_guard.record_infra_outcome(infra_error=(traj.status == "infra_error"))
                    existing_traj[key] = traj
                    traj_attempts[key] = attempt_no
                    stats["answered_now"] += 1

                if traj.status == "ok" or traj.status == "model_format_error":
                    break
                if mode == "live" and run_answer_tries < max_retries:
                    await asyncio.sleep(2.0 * run_answer_tries)

        if traj is None:
            return

        # Step B: Judge phase (independent checkpoint — judge timeout only retries judge, never answer!)
        need_score = score is None or score.status == "score_error" or (
            traj.status == "ok" and score.status == "run_error"
        )
        if need_score:
            if traj.status != "ok":
                async with state_lock:
                    s_attempt += 1
                    s_no = s_attempt
                score = await evaluate_trajectory(
                    question=question,
                    rubric=rubric,
                    trajectory=traj,
                    judge_client=None,
                    corpus_posts=corpus.posts,
                    curated_ids=curated_ids,
                    valid_l3_leaves=valid_l3_leaves,
                    config=cfg,
                    attempt=s_no,
                    judge_mode="live" if mode == "live" else "mock",
                    judge_model=manifest.judge_model,
                )
                async with state_lock:
                    journal.append_score(score)
                    existing_scores[key] = score
                    score_attempts[key] = s_no
                    stats["scored_now"] += 1
            else:
                run_score_tries = 0
                while run_score_tries < max_retries:
                    async with state_lock:
                        if stats["paused"]:
                            return
                        ok_budget, stop_reason = budget_guard.can_dispatch(0.0)
                        if not ok_budget:
                            stats["paused"] = True
                            stats["pause_reason"] = stop_reason
                            return
                        s_attempt += 1
                        run_score_tries += 1
                        s_no = s_attempt

                    judge_client = jdg_factory(task, {"judge": 0, "judge_v2": 0})
                    try:
                        score = await evaluate_trajectory(
                            question=question,
                            rubric=rubric,
                            trajectory=traj,
                            judge_client=judge_client,
                            corpus_posts=corpus.posts,
                            curated_ids=curated_ids,
                            valid_l3_leaves=valid_l3_leaves,
                            config=cfg,
                            attempt=s_no,
                            judge_mode="live" if mode == "live" else "mock",
                            judge_model=manifest.judge_model,
                        )
                    finally:
                        await judge_client.close()

                    entries = build_usage_ledger_entries(
                        run_id=manifest.run_id,
                        account="judge",
                        usage_records=score.judge_usage,
                        pricing=pricing,
                        batch=task.batch,
                        task_id=task.task_id,
                        arm=task.arm,
                        sample_index=task.sample_index,
                        attempt=s_no,
                        is_retry=(s_no > 1),
                    )
                    budget_blocked = bool(
                        (score.status == "score_error" and "预算守卫拦截请求" in (score.rationale or ""))
                        or budget_guard.pause_reason is not None
                    )
                    async with state_lock:
                        if entries:
                            journal.append_usage_entries(entries)
                        if budget_blocked:
                            stats["paused"] = True
                            stats["pause_reason"] = budget_guard.pause_reason or score.rationale
                            return
                        journal.append_score(score)
                        budget_guard.record_infra_outcome(infra_error=(score.status == "score_error"))
                        existing_scores[key] = score
                        score_attempts[key] = s_no
                        stats["scored_now"] += 1

                    if score.status == "ok":
                        break
                    if mode == "live" and run_score_tries < max_retries:
                        await asyncio.sleep(2.0 * run_score_tries)

        if score is not None:
            async with state_lock:
                stats["finished_tasks"] += 1
                stats[score.final_verdict] = stats.get(score.final_verdict, 0) + 1
                if progress_every > 0 and (
                    stats["finished_tasks"] % progress_every == 0 or stats["finished_tasks"] == total_target
                ):
                    elapsed = time.monotonic() - started_wall
                    snap = budget_guard.snapshot()
                    print(
                        f"[progress] {stats['finished_tasks']}/{total_target} "
                        f"pass={stats['pass']} fail={stats['fail']} "
                        f"review={stats['needs_review']} err={stats['error']} "
                        f"spent=CNY {snap['spent_cny']:.4f} elapsed={elapsed:.1f}s",
                        flush=True,
                    )

    try:
        if concurrency <= 1:
            for task in target_tasks:
                await _process_one(task)
                if stats["paused"]:
                    break
        else:
            queue: asyncio.Queue[TaskSpec] = asyncio.Queue()
            for task in target_tasks:
                queue.put_nowait(task)

            async def _worker() -> None:
                while True:
                    if stats["paused"]:
                        return
                    try:
                        task = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    try:
                        await _process_one(task)
                    finally:
                        queue.task_done()

            workers = [asyncio.create_task(_worker()) for _ in range(min(concurrency, max(1, total_target)))]
            await asyncio.gather(*workers)
    finally:
        if mode == "live":
            await DeepSeek.close_shared_pools()

    return {
        "run_id": manifest.run_id,
        "run_dir": str(run_dir),
        "mode": manifest.mode,
        "as_of": manifest.as_of,
        "total_scheduled": total_target,
        "skipped_complete": stats["skipped_complete"],
        "answered_now": stats["answered_now"],
        "scored_now": stats["scored_now"],
        "paused": stats["paused"],
        "pause_reason": stats["pause_reason"],
        "budget": budget_guard.snapshot(),
    }
