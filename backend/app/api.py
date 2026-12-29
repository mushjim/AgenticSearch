"""FastAPI service exposing health and SSE streaming over the local Agent.

Default mode is strictly offline. Importing this module does not download data,
rebuild indexes, or invoke external model APIs.
"""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import time
from typing import Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .agent import Agent
from .latency import LatencyFlags, RuntimeBudgetController
from .llm import DeepSeek, ModelError
from .offline import Offline
from .retrieval import Retriever
from .schemas import ROOT, SearchRequest, active_profile
from .store import Corpus, load_pool, load_v2_bundle

logger = logging.getLogger("agentic_search.api")


@dataclass
class RuntimeState:
    ready: bool
    status: str
    city: str | None
    snapshot: str | None
    provider: str
    model: str
    mode: str
    counts: dict[str, int] | None
    message: str
    corpus: Corpus | None = None
    retriever: Retriever | None = None
    client_factory: Callable[[], object] | None = None
    profile: str = "v1"
    latency_flags: LatencyFlags = field(default_factory=LatencyFlags.from_env)
    budget_controller: RuntimeBudgetController | None = None

    def health_payload(self) -> dict:
        return {
            "profile": self.profile,
            "verticals": self.corpus.verticals if self.corpus else [],
            "taxonomy": self.corpus.meta.get("taxonomy") if self.corpus else None,
            "status": self.status,
            "ready": self.ready,
            "city": self.city,
            "snapshot": self.snapshot,
            "provider": self.provider,
            "model": self.model,
            "mode": self.mode,
            "counts": self.counts if self.ready else None,
            "message": self.message,
            "latency_flags": self.latency_flags.as_dict(),
        }


def _use_live_from_env() -> bool:
    return os.environ.get("AGENTIC_SEARCH_LIVE", "").strip().lower() in ("1", "true", "yes")


def load_runtime_state(live: bool | None = None, profile=None, *, flags: LatencyFlags | None = None) -> RuntimeState:
    profile = active_profile(profile)
    use_live = _use_live_from_env() if live is None else live
    provider = "live" if use_live else "offline"
    latency_flags = flags if flags is not None else LatencyFlags.from_env()
    client_factory = (
        (lambda: DeepSeek.configured(shared_pool=latency_flags.shared_http_pool))
        if use_live
        else (lambda: Offline(profile))
    )

    try:
        probe_client = DeepSeek.configured(shared_pool=False) if use_live else Offline(profile)
        model_name = probe_client.model
    except ModelError as exc:
        return RuntimeState(
            ready=False,
            status="config_error",
            profile=profile,
            city=None,
            snapshot=None,
            provider=provider,
            model="",
            mode="dual",
            counts=None,
            message=str(exc),
            latency_flags=latency_flags,
        )

    corpus = None
    try:
        corpus = Corpus(profile=profile)
    except (OSError, ValueError, KeyError) as exc:
        return RuntimeState(
            ready=False,
            status="corpus_not_ready",
            profile=profile,
            city=None,
            snapshot=None,
            provider=provider,
            model=model_name,
            mode="dual",
            counts=None,
            message="请先运行 python -m backend.app build-v2" if profile == "v2" else "本地语料或清单未就绪，请先核对 data/corpus 文件。",
            latency_flags=latency_flags,
        )

    try:
        if profile == "v2":
            retriever = Retriever(corpus, **load_v2_bundle(corpus=corpus))
            labels = retriever.labels
        else:
            labels = load_pool(corpus, probe_client)
            retriever = Retriever(corpus, labels)
    except ModelError as exc:
        return RuntimeState(
            ready=False,
            status="index_not_ready",
            profile=profile,
            city=corpus.city,
            snapshot=corpus.snapshot,
            provider=provider,
            model=model_name,
            mode="dual",
            counts=None,
            message=str(exc),
            latency_flags=latency_flags,
        )
    except Exception:
        return RuntimeState(
            ready=False,
            status="index_error",
            profile=profile,
            city=corpus.city,
            snapshot=corpus.snapshot,
            provider=provider,
            model=model_name,
            mode="dual",
            counts=None,
            message="本地检索索引初始化失败，请检查本地索引配置。",
            latency_flags=latency_flags,
        )

    return RuntimeState(
        ready=True,
        status="ok",
        profile=profile,
        city=corpus.city,
        snapshot=corpus.snapshot,
        provider=provider,
        model=model_name,
        mode="dual",
        counts={
            "community": len(corpus.posts),
            "curated": len(labels),
        },
        message="",
        corpus=corpus,
        retriever=retriever,
        client_factory=client_factory,
        latency_flags=latency_flags,
        budget_controller=(
            RuntimeBudgetController.for_model(model_name, latency_flags)
            if (use_live and profile == "v2")
            else None
        ),
    )


def format_sse(event_name: str, payload: dict) -> str:
    data = json.dumps(payload, ensure_ascii=False)
    return f"event: {event_name}\ndata: {data}\n\n"


def create_app(
    *,
    state_loader: Callable[[], RuntimeState] | None = None,
    static_dir: Path | None = None,
) -> FastAPI:
    loader = state_loader or load_runtime_state

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.runtime = loader()
        try:
            yield
        finally:
            await DeepSeek.close_shared_pools()

    app = FastAPI(title="Agentic Search API", version="0.4.0", lifespan=lifespan)

    def get_runtime() -> RuntimeState:
        runtime = getattr(app.state, "runtime", None)
        if runtime is None:
            runtime = loader()
            app.state.runtime = runtime
        return runtime

    @app.get("/api/health")
    async def health(recheck: bool = False):
        runtime = getattr(app.state, "runtime", None)
        if runtime is None or recheck or not runtime.ready:
            runtime = await asyncio.to_thread(loader)
            app.state.runtime = runtime
        return JSONResponse(content=runtime.health_payload())

    @app.post("/api/search")
    async def search(payload: SearchRequest, request: Request):
        runtime = get_runtime()
        if not runtime.ready or runtime.corpus is None or runtime.retriever is None or runtime.client_factory is None:
            raise HTTPException(
                status_code=503,
                detail=runtime.message or "本地检索服务尚未就绪，请检查索引后重试。",
            )

        try:
            client = runtime.client_factory()
        except ModelError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from None

        agent = Agent(
            runtime.corpus,
            runtime.retriever,
            client,
            flags=runtime.latency_flags,
            budget_controller=runtime.budget_controller,
        )
        cancel_event = asyncio.Event()

        async def watch_disconnect():
            while not cancel_event.is_set():
                if await request.is_disconnected():
                    cancel_event.set()
                    return
                await asyncio.sleep(0.05)

        async def stream():
            started = time.monotonic()
            watcher = asyncio.create_task(watch_disconnect())
            emitted_terminal = False
            terminal_status = "cancelled"
            request_id = ""
            partial = ""
            rounds = 0
            first_answer_ms: int | None = None
            early_first_paragraph = False
            try:
                async for ev in agent.events(
                    payload.query,
                    mode=payload.mode,
                    context=payload.context,
                    cancel_event=cancel_event,
                ):
                    if cancel_event.is_set() or await request.is_disconnected():
                        cancel_event.set()
                        break
                    name = ev.get("event", "message")
                    if ev.get("request_id"):
                        request_id = ev["request_id"]
                    if name == "answer_delta":
                        text = ev.get("text", "")
                        if first_answer_ms is None and text.strip():
                            first_answer_ms = int((time.monotonic() - started) * 1000)
                        partial += text
                    elif name == "tool_start":
                        rounds = max(rounds, int(ev.get("round", 0)))
                    elif name == "done":
                        emitted_terminal = True
                        terminal_status = "done"
                        timing = ev.get("timing") or {}
                        early_first_paragraph = bool(timing.get("early_first_paragraph"))
                    elif name == "error":
                        emitted_terminal = True
                        terminal_status = "error"
                    yield format_sse(name, ev)
            except asyncio.CancelledError:
                cancel_event.set()
                terminal_status = "cancelled"
                raise
            except ValueError as exc:
                terminal_status = "error"
                if not emitted_terminal and not cancel_event.is_set():
                    yield format_sse(
                        "error",
                        {
                            "event": "error",
                            "request_id": request_id,
                            "message": str(exc),
                            "retryable": False,
                            "partial": partial,
                            "rounds": rounds,
                            "usage": [],
                        },
                    )
            except Exception:
                terminal_status = "error"
                if not emitted_terminal and not cancel_event.is_set():
                    yield format_sse(
                        "error",
                        {
                            "event": "error",
                            "request_id": request_id,
                            "message": "服务端处理异常，请稍后重试。",
                            "retryable": True,
                            "partial": partial,
                            "rounds": rounds,
                            "usage": [],
                        },
                    )
            finally:
                cancel_event.set()
                watcher.cancel()
                try:
                    await watcher
                except asyncio.CancelledError:
                    pass
                total_ms = int((time.monotonic() - started) * 1000)
                logger.info(
                    "search_stream request_id=%s status=%s total_ms=%s first_answer_ms=%s early_lead=%s rounds=%s usage_calls=%s",
                    request_id or "-",
                    terminal_status,
                    total_ms,
                    first_answer_ms,
                    early_first_paragraph,
                    rounds,
                    len(getattr(client, "usage", [])),
                )
                await client.close()

        return StreamingResponse(
            stream(),
            media_type="text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    dist = static_dir if static_dir is not None else (ROOT / "web" / "dist")
    if dist.is_dir() and (dist / "index.html").is_file():
        assets_dir = dist / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/{full_path:path}")
        async def spa_fallback(full_path: str):
            if full_path.startswith("api/") or full_path == "api":
                raise HTTPException(status_code=404, detail="Not Found")
            candidate = (dist / full_path).resolve()
            if full_path and candidate.is_file() and str(candidate).startswith(str(dist.resolve())):
                return FileResponse(str(candidate))
            return FileResponse(
                str(dist / "index.html"),
                headers={"Cache-Control": "no-cache"},
            )

    return app


app = create_app()
