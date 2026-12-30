"""The live transport is constructed only with an explicit --live flag."""
import asyncio
import contextvars
import hashlib
import json
import os
import re
import time
from urllib.parse import urlsplit
import uuid
import weakref

import httpx
from dotenv import dotenv_values
from pydantic import ValidationError

from . import prompts
from .latency import LatencyFlags, conservative_prompt_tokens
from .schemas import ROOT


_CALL_META: contextvars.ContextVar[dict | None] = contextvars.ContextVar("deepseek_call_meta", default=None)
_SHARED_POOLS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple, httpx.AsyncClient]] = (
    weakref.WeakKeyDictionary()
)


class ModelError(RuntimeError):
    def __init__(self, message, retryable=False):
        super().__init__(message)
        self.retryable = retryable


class BudgetExceededError(ModelError):
    """Raised before dispatch when per-request budget reservation is rejected."""

    def __init__(self, message):
        super().__init__(message, retryable=False)


def safe_text(value):
    value = re.sub(r"https?://\S+|sk-[a-zA-Z0-9_-]{10,}|[\w.+-]+@[\w.-]+|@[\w.-]+", "[已隐藏]", value)
    return re.sub(r"(?<!\d)(?:1[3-9]\d{9}|\d{17}[\dXx])(?!\d)", "[已隐藏]", value)


def sanitize(obj):
    if isinstance(obj, dict):
        return {k: sanitize(v) for k,v in obj.items()}
    if isinstance(obj, list):
        return [sanitize(v) for v in obj]
    return safe_text(obj) if isinstance(obj, str) else obj


class DeepSeek:
    kind = "live"

    def __init__(self, *, key, model="deepseek-flash", base="https://api.deepseek.com",
                 transport=None, shared_pool=False, stage_temperatures=None, network_retries=None,
                 request_budget_hook=None):
        if not key or not key.strip():
            raise ModelError("缺少 DEEPSEEK_API_KEY，请在项目 .env 中配置。")
        url = urlsplit(base)
        if (url.scheme != "https" or url.netloc != "api.deepseek.com"
                or url.path.rstrip("/") not in ("", "/v1") or url.query or url.fragment):
            raise ModelError("请使用 DeepSeek 官方 HTTPS 地址。")
        self.model = model
        self.usage = []
        self.url = base.rstrip("/") + "/chat/completions"
        self.clock_origin = time.monotonic()
        self.rate_limited = False
        self._key = key.strip()
        self._timeout = 60
        self._stage_temperatures = {k: float(v) for k, v in (stage_temperatures or {}).items()}
        self._network_retries = None if network_retries is None else max(1, int(network_retries))
        self._request_budget_hook = request_budget_hook
        self._shared_pool = bool(shared_pool and transport is None)
        self._pool_key = (
            self.url,
            hashlib.sha256(self._key.encode("utf-8")).hexdigest(),
            self._timeout,
        )
        if self._shared_pool:
            self._client = None
            self._owns_client = False
        else:
            self._client = httpx.AsyncClient(
                headers={"Authorization": "Bearer " + self._key},
                timeout=self._timeout,
                transport=transport,
                follow_redirects=False,
            )
            self._owns_client = True

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        return self._get_http_client()

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        loop = asyncio.get_running_loop()
        loop_pools = _SHARED_POOLS.setdefault(loop, {})
        pooled = loop_pools.get(self._pool_key)
        if pooled is None or pooled.is_closed:
            pooled = httpx.AsyncClient(
                headers={"Authorization": "Bearer " + self._key},
                timeout=self._timeout,
                follow_redirects=False,
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
            loop_pools[self._pool_key] = pooled
        return pooled

    def bind_clock(self, origin: float) -> None:
        self.clock_origin = origin

    @classmethod
    def configured(cls, *, shared_pool: bool | None = None, model: str | None = None,
                   stage_temperatures=None, network_retries=None, request_budget_hook=None):
        env = {**dotenv_values(ROOT / ".env", interpolate=False), **os.environ}
        use_pool = LatencyFlags.from_env(env).shared_http_pool if shared_pool is None else shared_pool
        return cls(key=env.get("DEEPSEEK_API_KEY"),
                   model=model or env.get("DEEPSEEK_MODEL") or "deepseek-flash",
                   base=env.get("DEEPSEEK_BASE_URL") or "https://api.deepseek.com",
                   shared_pool=use_pool,
                   stage_temperatures=stage_temperatures,
                   network_retries=network_retries,
                   request_budget_hook=request_budget_hook)

    @classmethod
    async def close_shared_pools(cls) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop_pools = _SHARED_POOLS.pop(loop, {})
        for client in loop_pools.values():
            if not client.is_closed:
                await client.aclose()

    async def close(self):
        if self._owns_client and self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    async def _request(self, stage, prompt, data, stream):
        if stage in ("judge_v2", "review_blind_v2", "arbitrate_v2", "benchmark_audit_v2"):
            system_msg = prompt
        else:
            system_msg = prompts.COMMON_V2 + prompt
        if stage == "cluster_name":
            max_tokens = 4096
        elif stage == "facts_v2":
            max_tokens = 3000
        else:
            max_tokens = 2000
        raw_temp = self._stage_temperatures.get(stage, 0)
        temperature = 0 if float(raw_temp) == 0.0 else float(raw_temp)
        user_msg = json.dumps(sanitize(data), ensure_ascii=False)
        est_prompt_tokens = conservative_prompt_tokens(system_msg, user_msg)
        payload = {"model": self.model, "stream": stream, "temperature": temperature,
                   "thinking": {"type":"disabled"}, "max_tokens": max_tokens,
                   "messages": [{"role": "system", "content": system_msg},
                                {"role": "user", "content": user_msg}]}
        if stream:
            payload["stream_options"] = {"include_usage": True}
        else:
            payload["response_format"] = {"type":"json_object"}
        meta = _CALL_META.get() or {}
        speculative = bool(meta.get("speculative"))
        validation_attempt = int(meta.get("validation_attempt", 1))
        allow_network_retry = bool(meta.get("allow_network_retry", True)) and not speculative
        default_attempts = self._network_retries if self._network_retries is not None else 3
        max_attempts = default_attempts if allow_network_retry else 1
        records_sink = meta.get("records")
        http_client = self._get_http_client()

        for attempt in range(max_attempts):
            started = time.monotonic()
            call_id = uuid.uuid4().hex
            record = {
                "call_id": call_id,
                "stage": stage,
                "attempt": attempt + 1,
                "validation_attempt": validation_attempt,
                "model": self.model,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "estimated_prompt_tokens": est_prompt_tokens,
                "reserved_output_tokens": max_tokens,
                "tokens": None,
                "started_ms": max(0, int(1000 * (started - self.clock_origin))),
                "speculative": speculative,
                "pooled_http": self._shared_pool,
                "dispatched": False,
                "billing_state": "unbilled_cancelled",
            }
            budget_reserved = False
            if self._request_budget_hook is not None:
                ok_budget, stop_reason = self._request_budget_hook.before_dispatch(
                    call_id=call_id,
                    stage=stage,
                    est_prompt_tokens=est_prompt_tokens,
                    max_output_tokens=max_tokens,
                    model=self.model,
                )
                if not ok_budget:
                    record["status"] = "budget_blocked"
                    record["error_reason"] = stop_reason or "budget_limit_reached"
                    record["billing_state"] = "unbilled_cancelled"
                    self.usage.append(record)
                    if isinstance(records_sink, list):
                        records_sink.append(record)
                    raise BudgetExceededError(f"预算守卫拦截请求：{stop_reason}")
                budget_reserved = True
            self.usage.append(record)
            if isinstance(records_sink, list):
                records_sink.append(record)
            emitted = False
            try:
                record["dispatched"] = True
                record["billing_state"] = "in_flight"
                async with http_client.stream("POST", self.url, json=payload) as response:
                    code = response.status_code
                    record["status"] = code
                    if code in (401,403):
                        record["error_reason"] = f"http_{code}"
                        record["billing_state"] = "failed_unbilled"
                        raise ModelError("DeepSeek 鉴权失败，请检查配置。")
                    if code == 402:
                        record["error_reason"] = "http_402"
                        record["billing_state"] = "failed_unbilled"
                        raise ModelError("DeepSeek 账户余额不足。")
                    if code != 200:
                        record["error_reason"] = f"http_{code}"
                        record["billing_state"] = "failed_unbilled"
                        if code == 429 or code >= 500:
                            self.rate_limited = True
                        raise ModelError(f"DeepSeek HTTP {code}", code in (408,429) or code >= 500)
                    if not stream:
                        row = json.loads(await response.aread())
                        self._usage(record, row)
                        choice = row["choices"][0]
                        finish_reason = choice.get("finish_reason")
                        value = choice["message"]["content"]
                        if not isinstance(value, str):
                            record["error_reason"] = "non_text_response"
                            raise ModelError("非文本响应。", True)
                        if finish_reason == "length":
                            record["finish_reason"] = "length"
                        yield value
                        return
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        event = line[5:].strip()
                        if event == "[DONE]":
                            if not emitted:
                                record["error_reason"] = "empty_stream"
                                raise ModelError("模型没有输出正文。", True)
                            return
                        row = json.loads(event)
                        self._usage(record, row)
                        if "error" in row:
                            record["error_reason"] = "stream_error"
                            raise ModelError("模型返回流式错误。", True)
                        for item in row.get("choices", []):
                            if item.get("finish_reason") not in (None, "stop"):
                                record["error_reason"] = f"finish_{item.get('finish_reason')}"
                                raise ModelError("模型输出未完整结束。")
                            if chunk := item["delta"].get("content"):
                                if not isinstance(chunk, str):
                                    record["error_reason"] = "bad_chunk_type"
                                    raise ModelError("流式内容格式错误。", True)
                                emitted = True
                                yield chunk
                    record["error_reason"] = "stream_eof"
                    raise ModelError("模型连接提前结束。", True)
            except asyncio.CancelledError:
                if not record["dispatched"]:
                    record["status"] = "cancelled_before_send"
                    record["candidate_status"] = "cancelled"
                    record["billing_state"] = "unbilled_cancelled"
                elif record.get("tokens") is not None and record["tokens"].get("prompt_tokens") is not None:
                    record["status"] = "cancelled"
                    record["candidate_status"] = "cancelled"
                    record["billing_state"] = "actual"
                else:
                    record["status"] = "cancelled"
                    record["candidate_status"] = "cancelled"
                    record["billing_state"] = "pending_reconciliation"
                    record["estimated_prompt_tokens"] = conservative_prompt_tokens(system_msg, user_msg)
                    record["reserved_output_tokens"] = max_tokens
                raise
            except (httpx.HTTPError, ModelError, ValueError, TypeError, IndexError, KeyError, AttributeError) as exc:
                if "error_reason" not in record:
                    record["error_reason"] = type(exc).__name__
                if isinstance(exc, httpx.TimeoutException):
                    self.rate_limited = True
                    record["status"] = "timeout"
                    if record.get("tokens") is None:
                        record["billing_state"] = "pending_reconciliation"
                        record["estimated_prompt_tokens"] = conservative_prompt_tokens(system_msg, user_msg)
                        record["reserved_output_tokens"] = max_tokens
                elif record["billing_state"] == "in_flight":
                    if record.get("tokens") is not None and record["tokens"].get("prompt_tokens") is not None:
                        record["billing_state"] = "actual"
                    elif isinstance(exc, httpx.HTTPError):
                        record["billing_state"] = "pending_reconciliation"
                        record["estimated_prompt_tokens"] = conservative_prompt_tokens(system_msg, user_msg)
                        record["reserved_output_tokens"] = max_tokens
                    else:
                        record["billing_state"] = "failed_unbilled"
                if isinstance(exc, ModelError) and not exc.retryable:
                    raise
                if emitted:
                    raise ModelError("回答中断，已保留片段，请手动重试。", True) from None
                if attempt == max_attempts - 1:
                    raise ModelError("模型服务暂时不可用或返回格式错误。", True) from None
            finally:
                ended = time.monotonic()
                record["ended_ms"] = max(record["started_ms"], int(1000 * (ended - self.clock_origin)))
                record["elapsed_ms"] = int(1000 * (ended - started))
                if budget_reserved and self._request_budget_hook is not None:
                    self._request_budget_hook.after_dispatch(record)
            backoff = 2 ** attempt
            record["backoff_ms"] = int(1000 * backoff)
            await asyncio.sleep(backoff)

    @staticmethod
    def _usage(record, row):
        if row.get("model"):
            record["served_model"] = row["model"]
        if row.get("usage"):
            record["tokens"] = {k:row["usage"].get(k) for k in
                                ("prompt_tokens","completion_tokens","total_tokens","prompt_cache_hit_tokens")}
            if record["tokens"].get("prompt_tokens") is not None:
                record["billing_state"] = "actual"
                record.pop("estimated_prompt_tokens", None)
                record.pop("reserved_output_tokens", None)

    async def structured(self, stage, data):
        single_q = data.get("max_queries_per_round") == 1
        prompt = {
            "cluster_name": prompts.CLUSTER_NAME,
            "review_v2": prompts.REVIEW_V2,
            "plan": prompts.PLAN_V2_SINGLE_QUERY if single_q else prompts.PLAN_V2,
            "check": prompts.CHECK_V2_SINGLE_QUERY if single_q else prompts.CHECK_V2,
            "facts_v2": prompts.ANSWER_V2,
            "verify_v2": prompts.VERIFY_V2,
            "compose_v2": prompts.COMPOSE_V2,
            "compose_continuation_v2": prompts.COMPOSE_CONTINUATION_V2,
            "judge_v2": prompts.JUDGE_V2,
            "review_blind_v2": prompts.REVIEW_BLIND_V2,
            "arbitrate_v2": prompts.ARBITRATE_V2,
            "benchmark_audit_v2": prompts.BENCHMARK_AUDIT_V2,
        }[stage]
        value = "".join([v async for v in self._request(stage, prompt, data, False)])
        try:
            return json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"返回 JSON 语法不完整或因长度截断无法解析（{exc.msg}），请精简条目与引文并输出完整合法 JSON"
            ) from None


def _check_v2_payload(value):
    """Accept plain follow-up terms, but never use checker prose as an answer."""
    if not isinstance(value, dict):
        return value
    payload = value.copy()
    if payload.get("action") == "answer" and isinstance(payload.get("answer"), str):
        del payload["answer"]
    queries = payload.get("queries")
    if payload.get("action") == "follow_up" and isinstance(queries, list):
        payload["queries"] = [
            {"query": q, "tag_ids": []} if isinstance(q, str) else q for q in queries
        ]
    return payload


def _facts_v2_payload(value):
    """Normalize minor structural slips in facts_v2 without weakening grounding checks."""
    if not isinstance(value, dict) or not isinstance(value.get("facts"), list):
        return value
    raw_facts = value["facts"]
    cleaned_facts = []
    for item in raw_facts:
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        ref = item.get("ref")
        quotes = item.get("quotes")
        if isinstance(ref, str) and ref.strip().isdigit():
            ref = int(ref.strip())
        if isinstance(quotes, str):
            quotes = [quotes]
        if not isinstance(text, str) or not text.strip():
            continue
        if not isinstance(ref, int) or isinstance(ref, bool) or ref < 1:
            continue
        if not isinstance(quotes, list):
            continue
        cleaned_quotes = [q.strip()[:500] for q in quotes if isinstance(q, str) and q.strip()][:5]
        if not cleaned_quotes:
            continue
        cleaned_facts.append({"text": text.strip()[:500], "ref": ref, "quotes": cleaned_quotes})
    if raw_facts and not cleaned_facts:
        return value

    raw_missing = value.get("missing")
    if isinstance(raw_missing, str):
        cleaned_missing = [raw_missing.strip()[:500]] if raw_missing.strip() else []
    elif isinstance(raw_missing, list):
        cleaned_missing = [m.strip()[:500] for m in raw_missing if isinstance(m, str) and m.strip()][:12]
    else:
        cleaned_missing = []
    return {"facts": cleaned_facts[:20], "missing": cleaned_missing}


def _format_validation_error(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        parts = []
        for err in exc.errors()[:5]:
            loc = ".".join(str(p) for p in err.get("loc") or ())
            msg = err.get("msg", "")
            parts.append(f"{loc}: {msg}" if loc else msg)
        detail = "；".join(parts)
        return " ".join(detail.split())[:320]
    return " ".join(str(exc).split())[:320]


async def validated(client, stage, data, schema, *, context=None, cancelled=None,
                    max_attempts=2, speculative=False, allow_network_retry=True, records_out=None):
    for attempt in range(max_attempts):
        if cancelled and cancelled():
            raise ModelError("请求已取消。")
        attempt_records = []
        token = _CALL_META.set({
            "speculative": speculative,
            "validation_attempt": attempt + 1,
            "allow_network_retry": allow_network_retry and not speculative,
            "records": attempt_records,
        })
        try:
            value = await client.structured(stage, data)
            if stage == "check":
                value = _check_v2_payload(value)
            elif stage == "facts_v2":
                value = _facts_v2_payload(value)
            validation_context = (
                dict(context, retrying=bool(attempt or context.get("retrying")))
                if context and stage == "facts_v2"
                else context
            )
            result = schema.model_validate(value, context=validation_context)
            if data.get("current_date") and stage in ("plan", "check"):
                from .freshness import confuses_dates
                text = " ".join([getattr(result, k, "") for k in ("question", "resolved_query", "gap")]
                                + [q.query for q in result.queries])
                if confuses_dates(text, data):
                    raise ValueError("不得把语料快照日当作今天或明天，请使用 current_date 和 tomorrow")
                if (data.get("realtime_requested") and data["current_date"] != data["snapshot"]
                        and data["snapshot"] not in data["original"]
                        and any(data["snapshot"] in q.query for q in result.queries)):
                    raise ValueError("实时查询不得添加快照日期，请删除该日期")
            if stage == "plan" and result.action == "outside":
                raise ValueError("多垂类检索不限城市，请用 search 或 clarify")
            if stage == "review_v2":
                result.verify(data["text"])
            return result
        except (ValueError, TypeError) as exc:
            detail = _format_validation_error(exc)
            if attempt_records:
                attempt_records[-1]["validation_error"] = detail
            if attempt + 1 >= max_attempts:
                break
            data = {
                **data,
                "retry": f"上次结果校验未通过（{detail}）。请修正上述字段，严格按要求 JSON 结构返回，不要添加多余顶层字段。",
            }
        finally:
            _CALL_META.reset(token)
            if isinstance(records_out, list):
                records_out.extend(attempt_records)
    msg = f"{stage} 结构校验失败。" if max_attempts == 1 else f"{stage} 两次结构校验失败。"
    raise ModelError(msg, True)
