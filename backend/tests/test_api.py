"""Part 3 backend API, SSE streaming, cancellation, and multi-turn context tests."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from backend.app.agent import Agent
from backend.app.api import RuntimeState, create_app, load_runtime_state
from backend.app.llm import ModelError
from backend.app.offline import Offline
from backend.app.retrieval import Retriever
from backend.app.schemas import ROOT
from backend.app.store import Corpus, curate, load_pool

CASES = json.loads((ROOT / "config/dev_cases.json").read_text("utf-8"))


def parse_sse_text(raw: str) -> list[dict]:
    events = []
    for block in raw.strip().split("\n\n"):
        if not block.strip():
            continue
        data_lines = []
        event_name = None
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            payload = json.loads("\n".join(data_lines))
            if event_name:
                assert payload.get("event") == event_name
            events.append(payload)
    return events


class ApiAndMultiTurnTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.corpus = Corpus()
        cls.folder = tempfile.TemporaryDirectory()
        cls.stub = patch("backend.app.store.RUNS", Path(cls.folder.name))
        cls.stub.start()
        cls.addClassCleanup(cls.folder.cleanup)
        cls.addClassCleanup(cls.stub.stop)
        client = Offline()
        asyncio.run(curate(cls.corpus, client))
        cls.labels = load_pool(cls.corpus, client)
        cls.retriever = Retriever(cls.corpus, cls.labels)

    def _ready_state(self, *, client_factory=Offline, retriever=None) -> RuntimeState:
        return RuntimeState(
            ready=True,
            status="ok",
            city=self.corpus.city,
            snapshot=self.corpus.snapshot,
            provider="offline",
            model="local-rules-v1",
            mode="dual",
            counts={"community": len(self.corpus.posts), "curated": len(self.labels)},
            message="",
            corpus=self.corpus,
            retriever=retriever or self.retriever,
            client_factory=client_factory,
        )

    async def _post_sse(self, app, payload: dict):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post("/api/search", json=payload)
            return resp, parse_sse_text(resp.text) if resp.status_code == 200 else None

    async def test_health_ready_and_unready(self):
        app = create_app(state_loader=lambda: self._ready_state())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/health")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["ready"])
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["city"], "北京")
        self.assertEqual(body["snapshot"], "2026-09-03")
        self.assertEqual(body["provider"], "offline")
        self.assertEqual(body["counts"], {"community": 31, "curated": 6})
        self.assertNotIn("api_key", str(body).lower())

        calls = {"n": 0}

        def flaky_loader():
            calls["n"] += 1
            if calls["n"] == 1:
                return RuntimeState(
                    ready=False,
                    status="index_not_ready",
                    city="北京",
                    snapshot="2026-09-03",
                    provider="offline",
                    model="local-rules-v1",
                    mode="dual",
                    counts=None,
                    message="尚未建立匹配的精选库。",
                )
            return self._ready_state()

        unready_app = create_app(state_loader=flaky_loader)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=unready_app), base_url="http://test") as client:
            first = await client.get("/api/health")
            self.assertEqual(first.status_code, 200)
            self.assertFalse(first.json()["ready"])
            self.assertIsNone(first.json()["counts"])

            second = await client.get("/api/health?recheck=1")
            self.assertEqual(second.status_code, 200)
            self.assertTrue(second.json()["ready"])
            self.assertEqual(second.json()["counts"]["curated"], 6)

    async def test_pre_stream_validation_and_unready_503(self):
        app = create_app(state_loader=lambda: self._ready_state())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            empty = await client.post("/api/search", json={"query": "   "})
            self.assertEqual(empty.status_code, 422)

            too_long = await client.post("/api/search", json={"query": "北" * 1001})
            self.assertEqual(too_long.status_code, 422)

            too_many_ctx = await client.post(
                "/api/search",
                json={
                    "query": "那坐高铁呢？",
                    "context": {
                        "recent": [
                            {"question": "q1", "summary": "s1"},
                            {"question": "q2", "summary": "s2"},
                            {"question": "q3", "summary": "s3"},
                            {"question": "q4", "summary": "s4"},
                        ],
                        "pending_clarification": None,
                    },
                },
            )
            self.assertEqual(too_many_ctx.status_code, 422)

            long_summary = await client.post(
                "/api/search",
                json={
                    "query": "那坐高铁呢？",
                    "context": {
                        "recent": [{"question": "q1", "summary": "摘" * 301}],
                        "pending_clarification": None,
                    },
                },
            )
            self.assertEqual(long_summary.status_code, 422)

            bad_extra = await client.post("/api/search", json={"query": "地坛", "unexpected": True})
            self.assertEqual(bad_extra.status_code, 422)

        unready_state = RuntimeState(
            ready=False,
            status="index_not_ready",
            city="北京",
            snapshot="2026-09-03",
            provider="offline",
            model="local-rules-v1",
            mode="dual",
            counts=None,
            message="本地精选库未就绪。",
        )
        unready_app = create_app(state_loader=lambda: unready_state)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=unready_app), base_url="http://test") as client:
            resp = await client.post("/api/search", json={"query": "地坛公园怎么走？"})
            self.assertEqual(resp.status_code, 503)
            self.assertIn("未就绪", resp.json()["detail"])

    async def test_dev_cases_sse_stream(self):
        app = create_app(state_loader=lambda: self._ready_state())

        # dev01: 1 round, 4 tool calls, 3 sources, valid citation [1]
        resp1, ev1 = await self._post_sse(app, {"query": CASES[0]["query"]})
        self.assertEqual(resp1.status_code, 200)
        self.assertIn("text/event-stream", resp1.headers["content-type"])
        self.assertEqual(ev1[0]["event"], "start")
        self.assertEqual(ev1[-1]["event"], "done")
        self.assertEqual(ev1[-1]["rounds"], 1)
        self.assertEqual(ev1[-1]["kind"], "answer")
        self.assertEqual(sum(e["event"] == "tool_start" for e in ev1), 4)
        sources1 = next(e["items"] for e in ev1 if e["event"] == "sources")
        self.assertEqual(len(sources1), 3)
        self.assertEqual(ev1[-1]["citations"]["valid"], [1])
        self.assertIn("D口", ev1[-1]["answer"])
        self.assertEqual(ev1[-1]["answer"], "".join(e["text"] for e in ev1 if e["event"] == "answer_delta"))

        # dev02: 2 rounds, follow_up, cannot guarantee 3km/no steps
        resp2, ev2 = await self._post_sse(app, {"query": CASES[1]["query"]})
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(ev2[-1]["rounds"], 2)
        self.assertEqual(sum(e["event"] == "follow_up" for e in ev2), 1)
        self.assertIn("不能保证", ev2[-1]["answer"])

        # dev03: 0 rounds clarify
        resp3, ev3 = await self._post_sse(app, {"query": CASES[2]["query"]})
        self.assertEqual(resp3.status_code, 200)
        self.assertEqual(ev3[-1]["rounds"], 0)
        self.assertEqual(ev3[-1]["kind"], "clarify")
        self.assertEqual(sum(e["event"] == "tool_start" for e in ev3), 0)

        # outside and empty
        _, ev_out = await self._post_sse(app, {"query": "去成都看熊猫怎么坐地铁？"})
        self.assertEqual(ev_out[-1]["kind"], "outside")
        self.assertEqual(ev_out[-1]["rounds"], 0)

        _, ev_empty = await self._post_sse(app, {"query": "量子纠缠相干态"})
        self.assertEqual(ev_empty[-1]["kind"], "empty")
        self.assertEqual(next(e["items"] for e in ev_empty if e["event"] == "sources"), [])

    async def test_multi_turn_context_and_clarification_resolution(self):
        app = create_app(state_loader=lambda: self._ready_state())

        # 1. Badaling direct bus -> follow-up high-speed rail -> solo override
        _, ev_bus = await self._post_sse(app, {"query": "带父母去八达岭，直通车从哪里出发？"})
        self.assertEqual(ev_bus[-1]["kind"], "answer")
        self.assertIn("八达岭", ev_bus[-1]["answer"])

        _, ev_hsr = await self._post_sse(
            app,
            {
                "query": "那坐高铁呢？",
                "context": {
                    "recent": [
                        {
                            "question": "带父母去八达岭，直通车从哪里出发？",
                            "summary": "目的地为八达岭，同行人为父母，上一问讨论直通车。",
                        }
                    ],
                    "pending_clarification": None,
                },
            },
        )
        plan_hsr = next(e for e in ev_hsr if e["event"] == "plan")
        self.assertEqual(plan_hsr["action"], "search")
        self.assertIn("八达岭", plan_hsr["resolved_query"])
        self.assertIn("父母", plan_hsr["soft"])
        self.assertEqual(ev_hsr[-1]["kind"], "answer")
        self.assertIn("高铁", ev_hsr[-1]["answer"])

        _, ev_solo = await self._post_sse(
            app,
            {
                "query": "这次我一个人去",
                "context": {
                    "recent": [
                        {
                            "question": "带父母去八达岭，直通车从哪里出发？",
                            "summary": "目的地为八达岭，同行人为父母。",
                        },
                        {
                            "question": "那坐高铁呢？",
                            "summary": "补全问题：带父母 八达岭 那坐高铁呢？",
                        },
                    ],
                    "pending_clarification": None,
                },
            },
        )
        plan_solo = next(e for e in ev_solo if e["event"] == "plan")
        self.assertEqual(plan_solo["action"], "search")
        self.assertIn("八达岭", plan_solo["resolved_query"])
        self.assertNotIn("父母", plan_solo["soft"])

        # 2. Switching destination drops unrelated old destination
        _, ev_switch = await self._post_sse(
            app,
            {
                "query": "天坛公园门票要提前约吗？",
                "context": {
                    "recent": [
                        {
                            "question": "带父母去八达岭，直通车从哪里出发？",
                            "summary": "目的地为八达岭，同行人为父母。",
                        }
                    ],
                    "pending_clarification": None,
                },
            },
        )
        plan_switch = next(e for e in ev_switch if e["event"] == "plan")
        self.assertEqual(plan_switch["resolved_query"], "")
        self.assertTrue(all("八达岭" not in q["query"] for q in plan_switch["queries"]))

        # 3. Pending clarification follow-up (dev03 -> 地坛公园)
        _, ev_clarify_reply = await self._post_sse(
            app,
            {
                "query": "地坛公园",
                "context": {
                    "recent": [],
                    "pending_clarification": "我想坐地铁去那里，怎么走？",
                },
            },
        )
        plan_reply = next(e for e in ev_clarify_reply if e["event"] == "plan")
        self.assertEqual(plan_reply["action"], "search")
        self.assertIn("地坛公园", plan_reply["resolved_query"])
        self.assertIn("D口", ev_clarify_reply[-1]["answer"])

    async def test_partial_tool_failure_stream_error_and_cancellation(self):
        # 1. Partial tool failure: tag_search fails, community_search succeeds
        class HalfBrokenRetriever:
            def __init__(self, inner):
                self.inner = inner

            def search(self, tool, request, limit, round_no, call_id):
                if tool == "tag_search":
                    raise RuntimeError("tag index offline")
                return self.inner.search(tool, request, limit, round_no, call_id)

        half_app = create_app(
            state_loader=lambda: self._ready_state(retriever=HalfBrokenRetriever(self.retriever))
        )
        _, ev_half = await self._post_sse(half_app, {"query": "地坛公园到五道营胡同怎么走？"})
        self.assertEqual(ev_half[-1]["event"], "done")
        self.assertEqual(ev_half[-1]["kind"], "answer")
        self.assertTrue(len(ev_half[-1]["failed_calls"]) > 0)
        self.assertTrue(len(next(e["items"] for e in ev_half if e["event"] == "sources")) > 0)

        # 2. Mid-stream error preserves partial text and never emits done
        class InterruptedOffline(Offline):
            async def answer(self, data):
                yield "已输出片段一"
                raise ModelError("上游连接意外断开", True)

        broken_app = create_app(state_loader=lambda: self._ready_state(client_factory=InterruptedOffline))
        _, ev_err = await self._post_sse(broken_app, {"query": "地坛公园怎么走？"})
        self.assertEqual(ev_err[-1]["event"], "error")
        self.assertEqual(ev_err[-1]["partial"], "已输出片段一")
        self.assertTrue(ev_err[-1]["retryable"])
        self.assertFalse(any(e["event"] == "done" for e in ev_err))

        # 3. Cancel event stops subsequent rounds/calls immediately
        cancel = asyncio.Event()
        agent = Agent(self.corpus, self.retriever, Offline())
        seen_events = []
        async for ev in agent.events(CASES[1]["query"], "dual", cancel_event=cancel):
            seen_events.append(ev)
            if ev["event"] == "check":
                cancel.set()
        self.assertFalse(any(e["event"] == "follow_up" for e in seen_events))
        self.assertFalse(any(e["event"] == "done" for e in seen_events))

    def test_default_runtime_loader_is_offline(self):
        state = load_runtime_state()
        self.assertTrue(state.ready)
        self.assertEqual(state.provider, "offline")
        self.assertEqual(state.counts, {"community": 31, "curated": 6})
