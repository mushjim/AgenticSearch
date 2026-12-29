"""Provider-independent event stream. No HTTP server or browser dependencies."""
import asyncio
import inspect
import json
import re
import time
import uuid

from .freshness import freshness_policy, realtime_notice, request_dates
from .grounding import (
    Draft,
    _cancel_task,
    _mark_records,
    diff_signatures,
    facts_input_signature,
    verified_facts_events,
)
from .latency import (
    LatencyFlags,
    RuntimeBudgetController,
    SpeculativeGuard,
    conservative_prompt_tokens,
    estimate_speculative_call_cost,
    llm_wall_clock_ms,
)
from .llm import ModelError, validated
from .prompts import ANSWER_V2, COMMON_V2, PROMPT_VERSIONS
from .retrieval import MODES, merge, norm
from .schemas import CONFIG, LEAVES, Check, Plan, SearchContext


def check_refs(answer, sources):
    allowed = {s["ref"] for s in sources}
    refs = re.findall(r"\[([^\[\]\n]+)\]", answer)
    valid = sorted({int(v) for v in refs if v in {str(i) for i in allowed}})
    invalid = [v for v in refs if v not in {str(i) for i in allowed}]
    return {
        "valid": valid,
        "invalid": invalid,
        "missing": bool(sources and not valid),
        "warning": bool(invalid or (sources and not valid)),
    }


def once(queries, seen):
    fresh = []
    for q in queries:
        key = re.sub(r"[\W_]", "", norm(q.query))
        if key and key not in seen:
            seen.add(key)
            fresh.append(q)
    return fresh


def evidence(sources):
    return [{k: s[k] for k in ("ref", "title", "published_at", "excerpt")} for s in sources]


class Agent:
    def __init__(
        self,
        corpus,
        retriever,
        client,
        router=None,
        flags: LatencyFlags | None = None,
        budget_controller: RuntimeBudgetController | None = None,
        *,
        as_of: str | None = None,
        max_queries_per_round: int | None = None,
        eval_diagnostics: bool = False,
    ):
        self.corpus, self.searcher, self.client = corpus, retriever, client
        self.router = router or getattr(retriever, "router", None)
        self.flags = flags if flags is not None else LatencyFlags.from_env()
        self.budget_controller = budget_controller
        self.as_of = as_of
        self.max_queries_per_round = max_queries_per_round
        self.eval_diagnostics = bool(eval_diagnostics)
        search_fn = getattr(self.searcher, "search", None)
        try:
            self._search_accepts_cache = (
                search_fn is not None and "use_analysis_cache" in inspect.signature(search_fn).parameters
            )
        except (TypeError, ValueError):
            self._search_accepts_cache = False

    async def _call(self, tool, q, n, cid):
        before = time.monotonic()
        try:
            if self._search_accepts_cache:
                result = await asyncio.to_thread(
                    self.searcher.search,
                    tool,
                    q,
                    CONFIG["per_call"],
                    n,
                    cid,
                    use_analysis_cache=self.flags.query_analysis_cache,
                )
            else:
                result = await asyncio.to_thread(self.searcher.search, tool, q, CONFIG["per_call"], n, cid)
        except Exception as exc:
            result = {"hits": [], "status": "error", "error": type(exc).__name__}
        return dict(result, call_id=cid, round=n, tool=tool, elapsed_ms=int((time.monotonic() - before) * 1000))

    async def events(self, query, mode="dual", context=None, cancel_event=None, tags=()):
        if mode not in MODES or not 1 <= len(query.strip()) <= 1000:
            raise ValueError("无效的模式或问题长度")
        parsed_context = None
        if context is not None:
            parsed_context = (
                context if isinstance(context, SearchContext) else SearchContext.model_validate(context)
            )
            if not parsed_context.recent and not parsed_context.pending_clarification:
                parsed_context = None

        def cancelled():
            return bool(cancel_event is not None and cancel_event.is_set())

        started = time.monotonic()
        if hasattr(self.client, "bind_clock"):
            self.client.bind_clock(started)
        usage_start = len(self.client.usage)
        request_id = uuid.uuid4().hex
        if self.budget_controller is not None:
            self.budget_controller.begin_request(request_id)
        spec_guard = SpeculativeGuard(
            self.flags,
            budget_controller=self.budget_controller,
            request_id=request_id,
        )
        stage_timings: dict = {
            "flags": self.flags.as_dict(),
            "speculative_facts_status": "not_started",
            "speculative_compose_status": "not_started",
            "early_first_paragraph": False,
        }
        first_answer_ms: int | None = None

        def event(name, **data):
            return dict(event=name, request_id=request_id, ms=int((time.monotonic() - started) * 1000), **data)

        city, snapshot = self.corpus.city, self.corpus.snapshot
        scope = {"profile": "v2", "verticals": self.corpus.verticals} if self.router else {}
        dates = request_dates(query, snapshot, as_of=self.as_of) if self.router else {}
        verification = None
        taxonomy = {} if self.router else {"taxonomy": LEAVES}
        validation = {"leaves": {}} if self.router else None
        yield event(
            "start",
            mode=mode,
            city=city,
            snapshot=snapshot,
            query=query,
            provider=self.client.kind,
            model=self.client.model,
            **({"current_date": dates["current_date"]} if dates else {}),
            **scope,
        )
        answer, kind, rounds, conflict = "", "answer", 0, False
        sources, failed, seen, history = [], [], set(), []
        routed_l1: list[str] = []
        gap = ""
        spec_facts_task: asyncio.Task | None = None
        spec_facts_sig: dict | None = None
        spec_facts_records: list[dict] = []
        use_v2_live = bool(self.router and self.client.kind == "live")
        time_sensitive = freshness_policy(query) == "volatile" if self.router else False

        try:
            if cancelled():
                return
            ctx = {"original": query, "city": city, "snapshot": snapshot, **scope, **dates}
            if self.max_queries_per_round is not None:
                ctx["max_queries_per_round"] = self.max_queries_per_round
            if parsed_context is not None:
                ctx["context"] = parsed_context.model_dump()
            t_plan = time.monotonic()
            plan = await validated(
                self.client, "plan", {**ctx, **taxonomy}, Plan, context=validation, cancelled=cancelled
            )
            stage_timings["plan_ms"] = int((time.monotonic() - t_plan) * 1000)
            if cancelled():
                return
            yield event("plan", **plan.model_dump())
            ctx.update(hard=plan.hard, soft=plan.soft)
            if plan.resolved_query.strip():
                ctx["resolved_query"] = plan.resolved_query.strip()
            if plan.action == "outside":
                kind, answer = "outside", f"当前知识库仅覆盖{city}，无法核实其他城市的行程。"
            elif plan.action == "clarify":
                kind, answer = "clarify", plan.question
            else:
                planned_r1 = [q.query for q in plan.queries]
                queries = once(plan.queries, seen)
                dropped_r1: list[str] = []
                if self.max_queries_per_round is not None and len(queries) > self.max_queries_per_round:
                    dropped_r1 = [q.query for q in queries[self.max_queries_per_round:]]
                    if self.eval_diagnostics:
                        stage_timings.setdefault("truncated_queries", []).append({"round": 1, "dropped": dropped_r1})
                    queries = queries[:self.max_queries_per_round]
                if self.eval_diagnostics:
                    stage_timings.setdefault("query_plan_trace", []).append(
                        {
                            "round": 1,
                            "planned_queries": planned_r1,
                            "executed_queries": [q.query for q in queries],
                            "dropped_queries": dropped_r1,
                        }
                    )
                if not queries:
                    raise ModelError("没有可用的检索词。")
                retrieve_ms_total = 0
                for n in (1, 2):
                    if cancelled():
                        return
                    rounds = n
                    t_ret = time.monotonic()
                    prepared = []
                    hybrid = getattr(self.searcher, "hybrid", None)
                    for q in queries:
                        if self.router:
                            def _prepare_one(raw_q=q):
                                rq = self.router.prepare(raw_q.query, tags or raw_q.tag_ids)
                                if ctx["realtime_requested"]:
                                    rq.freshness = "volatile"
                                if hybrid is not None and self.flags.query_analysis_cache:
                                    hybrid.prepare_request(rq, gated=True)
                                return rq

                            q = await asyncio.to_thread(_prepare_one)
                            if q.route and q.route.l1_labels:
                                routed_l1.extend(q.route.l1_labels)
                            if cancelled():
                                return
                        prepared.append(q)
                    jobs = [(tool, q) for q in prepared for tool in MODES[mode]][:8]
                    calls = [(tool, q, n, f"r{n}-{i}") for i, (tool, q) in enumerate(jobs, 1)]
                    for tool, q, _, cid in calls:
                        yield event(
                            "tool_start",
                            round=n,
                            call_id=cid,
                            tool=tool,
                            query=q.query,
                            tag_ids=q.tag_ids,
                            **({"routing": q.route.event(self.router.tree)} if self.router else {}),
                        )
                    results = await asyncio.gather(*(self._call(*call) for call in calls))
                    retrieve_ms_total += int((time.monotonic() - t_ret) * 1000)
                    if cancelled():
                        return
                    for result in results:
                        yield event("tool_end", **result)
                        if result["status"] == "error":
                            failed.append(result["call_id"])
                    if all(r["status"] == "error" for r in results) and not sources:
                        raise ModelError("本地检索工具未能运行，请检查索引。", True)
                    history.extend(q.query for q in queries)
                    merge(sources, results, CONFIG["round_caps"][n - 1])
                    if n == 2 or cancelled():
                        break

                    # Step 3A: optionally overlap round-1 check with speculative facts_v2.
                    # Realtime queries inherently carry a realtime gap, so skip gap="" speculation for them.
                    if (
                        use_v2_live
                        and self.flags.parallel_check_facts
                        and sources
                        and not failed
                        and not ctx.get("realtime_requested")
                    ):
                        spec_sources = evidence(sources)
                        spec_facts_data = {
                            **ctx,
                            "sources": spec_sources,
                            "first_round_gap": "",
                            "conflict": False,
                            "failed_calls": [],
                            "time_sensitive": time_sensitive,
                        }
                        est_prompt = conservative_prompt_tokens(
                            COMMON_V2 + ANSWER_V2, json.dumps(spec_facts_data, ensure_ascii=False)
                        )
                        est_cost = estimate_speculative_call_cost(est_prompt, 2000)
                        acquired, pause_reason = spec_guard.try_acquire(self.client, estimated_cost=est_cost)
                        if acquired:
                            spec_facts_sig = facts_input_signature(
                                spec_facts_data,
                                model=self.client.model,
                                prompt_version=PROMPT_VERSIONS["facts_v2"],
                            )
                            date_ctx = {
                                k: spec_facts_data[k]
                                for k in ("current_date", "tomorrow", "snapshot", "realtime_requested")
                            }
                            spec_by_ref = {s["ref"]: s for s in spec_sources}

                            async def _run_spec_facts():
                                try:
                                    return await validated(
                                        self.client,
                                        "facts_v2",
                                        spec_facts_data,
                                        Draft,
                                        context={**date_ctx, "by_ref": spec_by_ref},
                                        cancelled=cancelled,
                                        max_attempts=1,
                                        speculative=True,
                                        allow_network_retry=False,
                                        records_out=spec_facts_records,
                                    )
                                except ModelError:
                                    return None
                                finally:
                                    spec_guard.release()

                            spec_facts_task = asyncio.create_task(_run_spec_facts())
                            stage_timings["speculative_facts_status"] = "launched"
                        else:
                            stage_timings["speculative_facts_status"] = f"skipped:{pause_reason}"

                    t_check = time.monotonic()
                    check = await validated(
                        self.client,
                        "check",
                        {
                            **ctx,
                            **taxonomy,
                            "searched": history,
                            "sources": evidence(sources),
                            "failed_calls": failed,
                        },
                        Check,
                        context=validation,
                        cancelled=cancelled,
                    )
                    stage_timings["check_ms"] = int((time.monotonic() - t_check) * 1000)
                    if cancelled():
                        return
                    gap, conflict = check.gap, check.conflict
                    yield event("check", action=check.action, covered=check.covered, gap=gap, conflict=conflict)
                    if cancelled():
                        return
                    if check.action != "answer" and spec_facts_task is not None:
                        await _cancel_task(spec_facts_task)
                        spec_facts_task = None
                        _mark_records(spec_facts_records, "discarded", f"check_{check.action}")
                        stage_timings["speculative_facts_status"] = f"discarded:check_{check.action}"
                    if check.action == "clarify":
                        kind, answer = "clarify", gap
                        break
                    if check.action != "follow_up":
                        break
                    planned_next = [q.query for q in check.queries]
                    queries = once(check.queries, seen)
                    dropped_next: list[str] = []
                    if self.max_queries_per_round is not None and len(queries) > self.max_queries_per_round:
                        dropped_next = [q.query for q in queries[self.max_queries_per_round:]]
                        if self.eval_diagnostics:
                            stage_timings.setdefault("truncated_queries", []).append({"round": n + 1, "dropped": dropped_next})
                        queries = queries[:self.max_queries_per_round]
                    if self.eval_diagnostics:
                        stage_timings.setdefault("query_plan_trace", []).append(
                            {
                                "round": n + 1,
                                "planned_queries": planned_next,
                                "executed_queries": [q.query for q in queries],
                                "dropped_queries": dropped_next,
                            }
                        )
                    if not queries:
                        yield event("stop", reason="duplicate_query")
                        break
                    yield event("follow_up", gap=gap, queries=[q.model_dump() for q in queries])
                stage_timings["retrieve_ms"] = retrieve_ms_total
                if cancelled():
                    return
                if not answer and not sources:
                    if failed:
                        raise ModelError("部分检索失败，不能据此判定没有资料。", True)
                    kind, answer = "empty", "本地资料未找到匹配证据，无法确认。请补充具体景点或路线。"
                    if self.router:
                        answer = "本地快照未找到匹配资料，无法确认。请核对名称或补充关键词。"
            if cancelled():
                return
            yield event("sources", items=sources)
            if cancelled():
                return
            use_v2_compose = bool(not answer and use_v2_live)
            notice = "" if use_v2_compose else realtime_notice(ctx)
            if notice:
                notice += "\n"
                if first_answer_ms is None and notice.strip():
                    first_answer_ms = int((time.monotonic() - started) * 1000)
                yield event("answer_delta", text=notice)
                if cancelled():
                    return
            if answer:
                if spec_facts_task is not None:
                    await _cancel_task(spec_facts_task)
                    spec_facts_task = None
                    _mark_records(spec_facts_records, "discarded", "non_compose_path")
                    stage_timings["speculative_facts_status"] = "discarded:non_compose_path"
                if first_answer_ms is None and answer.strip():
                    first_answer_ms = int((time.monotonic() - started) * 1000)
                yield event("answer_delta", text=answer)
                answer = notice + answer
            elif use_v2_compose:
                answer = ""
                facts_data = {
                    **ctx,
                    "sources": evidence(sources),
                    "first_round_gap": gap,
                    "conflict": conflict,
                    "failed_calls": failed,
                    "time_sensitive": time_sensitive,
                }
                adopted_draft: Draft | None = None
                if spec_facts_task is not None:
                    official_sig = facts_input_signature(
                        facts_data,
                        model=self.client.model,
                        prompt_version=PROMPT_VERSIONS["facts_v2"],
                    )
                    if spec_facts_sig == official_sig:
                        t_wait_facts = time.monotonic()
                        cand_draft = await spec_facts_task
                        spec_facts_task = None
                        stage_timings["facts_ms"] = int((time.monotonic() - t_wait_facts) * 1000)
                        if cancelled():
                            _mark_records(spec_facts_records, "cancelled", "request_cancelled")
                            return
                        if cand_draft is not None:
                            adopted_draft = cand_draft
                            _mark_records(spec_facts_records, "adopted")
                            stage_timings["speculative_facts_status"] = "adopted"
                        else:
                            _mark_records(spec_facts_records, "discarded", "speculative_error")
                            stage_timings["speculative_facts_status"] = "discarded:speculative_error"
                    else:
                        diff = diff_signatures(official_sig, spec_facts_sig or {})
                        reason = "input_mismatch:" + ",".join(diff)
                        await _cancel_task(spec_facts_task)
                        spec_facts_task = None
                        _mark_records(spec_facts_records, "discarded", reason)
                        stage_timings["speculative_facts_status"] = f"discarded:{reason}"

                emitted_blocks = 0
                async for item_kind, item_payload in verified_facts_events(
                    self.client,
                    facts_data,
                    cancelled,
                    flags=self.flags,
                    precomputed_draft=adopted_draft,
                    spec_guard=spec_guard,
                    timing_out=stage_timings,
                    routed_l1=list(dict.fromkeys(routed_l1)),
                    include_eval_diagnostics=self.eval_diagnostics,
                ):
                    if cancelled():
                        return
                    if item_kind == "block":
                        chunk = ("\n\n" if emitted_blocks else "") + item_payload
                        emitted_blocks += 1
                        answer += chunk
                        if first_answer_ms is None and chunk.strip():
                            first_answer_ms = int((time.monotonic() - started) * 1000)
                        yield event("answer_delta", text=chunk)
                    elif item_kind == "result":
                        verification = item_payload
                if cancelled():
                    return
                if verification is not None and not verification["accepted"]:
                    kind = "empty"
            else:
                answer = notice
                async for chunk in self.client.answer(
                    {
                        **ctx,
                        "sources": evidence(sources),
                        "first_round_gap": gap,
                        "conflict": conflict,
                        "failed_calls": failed,
                    }
                ):
                    if cancelled():
                        return
                    if first_answer_ms is None and chunk.strip():
                        first_answer_ms = int((time.monotonic() - started) * 1000)
                    answer += chunk
                    yield event("answer_delta", text=chunk)
                if cancelled():
                    return
                if not answer.strip():
                    raise ModelError("未生成完整回答。", True)
            req_usage = self.client.usage[usage_start:]
            total_ms = int((time.monotonic() - started) * 1000)
            stage_timings["total_ms"] = total_ms
            stage_timings["first_answer_ms"] = first_answer_ms
            stage_timings["llm_wall_ms"] = llm_wall_clock_ms(req_usage)
            if self.budget_controller is not None:
                is_base = (
                    not self.flags.parallel_check_facts
                    and not self.flags.parallel_verify_compose
                    and not self.flags.early_first_paragraph
                )
                stage_timings["budget"] = self.budget_controller.finish_request(
                    request_id, req_usage, is_baseline_sample=is_base
                )
            yield event(
                "done",
                answer=answer,
                kind=kind,
                rounds=rounds,
                failed_calls=failed,
                conflict=conflict,
                usage=req_usage,
                citations=check_refs(answer, sources) if kind == "answer" else None,
                timing=stage_timings,
                **({"verification": verification} if verification is not None else {}),
            )
        except ModelError as exc:
            if cancelled():
                return
            req_usage = self.client.usage[usage_start:]
            yield event(
                "error",
                message=str(exc),
                retryable=exc.retryable,
                partial=answer,
                rounds=rounds,
                usage=req_usage,
            )
        finally:
            if spec_facts_task is not None:
                _mark_records(spec_facts_records, "cancelled" if cancelled() else "discarded", "cleanup")
                await _cancel_task(spec_facts_task)
            if self.budget_controller is not None:
                req_usage = self.client.usage[usage_start:]
                self.budget_controller.finish_request(request_id, req_usage)
