"""Part 2 regression suite. MockTransport never reaches the DeepSeek service."""
import asyncio
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from pydantic import ValidationError

from backend.app.agent import Agent, check_refs
from backend.app.llm import DeepSeek, ModelError, validated
from backend.app.offline import Offline
from backend.app.retrieval import TAG, COMMUNITY, Retriever, decay, merge, norm
from backend.app.schemas import LEAVES, ROOT, Search, Review, Plan
from backend.app.store import Corpus, curate, load_pool, read_lines

CASES = json.loads((ROOT/"config/dev_cases.json").read_text("utf-8"))


async def collect(agent, question, mode="dual"):
    return [ev async for ev in agent.events(question,mode)]


class Local(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.corpus = Corpus()
        cls.folder = tempfile.TemporaryDirectory()
        cls.stub = patch("backend.app.store.RUNS",Path(cls.folder.name))
        cls.stub.start()
        cls.addClassCleanup(cls.folder.cleanup)
        cls.addClassCleanup(cls.stub.stop)
        client = Offline()
        asyncio.run(curate(cls.corpus,client))
        cls.labels = load_pool(cls.corpus,client)
        cls.retriever = Retriever(cls.corpus,cls.labels)

    def test_taxonomy(self):
        self.assertEqual(len(LEAVES),15)
        self.assertTrue(all(len(path)==3 and path[0]=="旅游" for path in LEAVES.values()))
        self.assertEqual(LEAVES["metro"],["旅游","交通出行","地铁换乘"])
        with self.assertRaises(ValidationError):
            Search(query="地铁",tag_ids=["交通出行"])
        with self.assertRaises(ValidationError):
            Plan(action="search", hard=[],soft=[],queries=[dict(query="地铁",tag_ids=[])]*4)
        with self.assertRaises(ValueError):
            Review(tag_ids=["metro"],keep=True,evidence_spans=["虚构地铁"],reason="测试").verify("原文")

    async def test_cache_and_provenance(self):
        client = Offline()
        client.structured = AsyncMock(side_effect=AssertionError("缓存未命中"))
        rows = await curate(self.corpus,client)
        self.assertEqual(len(rows),10)
        self.assertTrue(all(r["cached"] for r in rows))
        self.assertEqual(len(self.labels),6)
        for r in rows:
            if r["status"] == "keep":
                body = self.corpus.posts[r["post_id"]]["text"]
                self.assertTrue(all(s in body for s in r["review"]["evidence_spans"]))
        client.model = "changed"
        with self.assertRaises(ModelError):
            load_pool(self.corpus,client)

    async def test_failure_is_pending_not_rejected(self):
        with tempfile.TemporaryDirectory() as tmp, patch("backend.app.store.RUNS",Path(tmp)):
            client = Offline()
            client.structured = AsyncMock(side_effect=ModelError("timeout",True))
            with self.assertRaises(ModelError):
                await curate(self.corpus,client)
            self.assertEqual({r["status"] for r in read_lines(Path(tmp)/"offline/reviews.jsonl")},{"pending"})
            self.assertFalse((Path(tmp)/"offline/ready.json").exists())

    async def test_partial_resume(self):
        with tempfile.TemporaryDirectory() as tmp, patch("backend.app.store.RUNS",Path(tmp)):
            client = Offline()
            recs = await curate(self.corpus,client,2)
            self.assertEqual(sum(r["status"]=="pending" for r in recs),8)
            with self.assertRaises(ModelError):
                load_pool(self.corpus,client)
            recs = await curate(self.corpus,client)
            self.assertEqual(sum(r.get("cached",False) for r in recs),2)
            self.assertEqual(load_pool(self.corpus,client),self.labels)

    def test_independent_tools(self):
        self.assertEqual(decay("2026-06-05","2026-09-03"),0.5)
        self.assertEqual(decay("2026-03-07","2026-09-03"),0.25)
        self.assertEqual(norm("３ KM以内"),"3公里以内")
        q = Search(query="地坛公园 地铁",tag_ids=["metro"])
        tag = self.retriever.search(TAG,q,3,1,"t")
        self.assertFalse(tag["fallback"])
        self.assertTrue(tag["hits"])
        self.assertTrue(all("metro" in self.labels[h["post_id"]] and h["time_weight"]==1 for h in tag["hits"]))
        q = Search(query="地坛公园",tag_ids=["closure"])
        fallback = self.retriever.search(TAG,q,3,1,"f")
        self.assertTrue(fallback["fallback"])
        self.assertTrue(fallback["hits"])
        community = self.retriever.search(COMMUNITY,q,3,1,"c")
        self.assertTrue(community["hits"])
        self.assertTrue(all(h["score"]==h["time_weight"]/(10+h["bm25_rank"]) for h in community["hits"]))
        with self.assertRaises(ValueError):
            self.retriever.search("web_search",q,3,1,"f")

    def test_invalid_reference(self):
        refs = check_refs("第一条[1][99][2,3]",[{"ref":1}])
        self.assertEqual(refs["valid"],[1])
        self.assertEqual(refs["invalid"],["99","2,3"])
        self.assertTrue(check_refs("一条也没有",[{"ref":1}])["missing"])

    def test_limits_and_provenance(self):
        def batch(start,tool):
            return {"hits":[dict(post_id=str(i),excerpt="内容",title="文",published_at=None,
                                 rank=i-start+1,round=1,tool=tool,call_id=str(start))
                            for i in range(start,start+3)]}
        sources=[]
        merge(sources,[batch(1,TAG),batch(4,COMMUNITY),batch(1,COMMUNITY)],4)
        self.assertEqual([s["post_id"] for s in sources],["1","4","2","5"])
        self.assertEqual(len(sources[0]["via"]),2)
        merge(sources,[batch(7,TAG)],6)
        self.assertEqual(len(sources),6)

    async def test_development_cases(self):
        for mode in ("community","tag","dual"):
            for case,n in zip(CASES,(1,2,0)):
                events = await collect(Agent(self.corpus,self.retriever,Offline()),case["query"],mode)
                final = events[-1]
                self.assertEqual(final["rounds"],n)
                self.assertEqual(final["event"],"done")
                self.assertEqual(final["usage"],[])
                self.assertEqual(final["answer"],"".join(e["text"] for e in events if e["event"]=="answer_delta"))
                sources = next(e["items"] for e in events if e["event"]=="sources")
                self.assertEqual(len({s["post_id"] for s in sources}),len(sources))
                self.assertLessEqual(len(sources),6 if n==2 else 4)
                self.assertTrue(all(len(s["excerpt"])<=400 and s["excerpt"] in self.corpus.posts[s["post_id"]]["text"] for s in sources))
                calls = [e["call_id"] for e in events if e["event"]=="tool_start"]
                ends = [e["call_id"] for e in events if e["event"]=="tool_end"]
                self.assertEqual(calls,ends)
                self.assertEqual(len(set(calls)),len(calls))
                self.assertLessEqual(len(calls),n*8)
                if n==1:
                    self.assertIn("D口",final["answer"])
                    self.assertFalse(final["citations"]["warning"])
                elif n==2:
                    self.assertIn("不能保证",final["answer"])
                    self.assertIn("不超过3公里",str(events[1]["hard"]))
                    self.assertEqual(sum(e["event"]=="follow_up" for e in events),1)
                else:
                    self.assertEqual(final["kind"],"clarify")

    async def test_concurrent_calls(self):
        gate = threading.Barrier(2,timeout=3)
        def search(*args):
            gate.wait()
            return self.retriever.search(*args)
        agent=Agent(self.corpus,type("Pair",(),{"search":staticmethod(search)})(),Offline())
        events=await collect(agent,"地坛公园")
        self.assertEqual(events[-1]["event"],"done")

    async def test_duplicate_queries_and_unknown(self):
        class Repeat(Offline):
            async def structured(self,stage,data):
                if stage=="check":
                    return dict(action="follow_up",gap="缺口",covered=[],queries=[dict(query="地坛公园！",tag_ids=[])])
                return await super().structured(stage,data)
        ev=await collect(Agent(self.corpus,self.retriever,Repeat()),"地坛公园")
        self.assertEqual(ev[-1]["rounds"],1)
        self.assertTrue(any(e["event"]=="stop" for e in ev))
        agent=Agent(self.corpus,self.retriever,Offline())
        self.assertEqual((await collect(agent,"量子纠缠相干态"))[-1]["kind"],"empty")
        self.assertEqual((await collect(agent,"去成都看熊猫"))[-1]["kind"],"outside")
        with patch.object(self.retriever,"search",side_effect=RuntimeError("broken")):
            failure=await collect(agent,"地坛公园")
        self.assertEqual(failure[-1]["event"],"error")
        self.assertTrue(failure[-1]["retryable"])


class Transport(unittest.IsolatedAsyncioTestCase):
    def client(self,handler):
        client=DeepSeek(key="development-only",transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(client.close)
        return client

    async def test_json_retry_and_validation(self):
        requests=[]
        def respond(req):
            requests.append(json.loads(req.content))
            if len(requests)==1:
                return httpx.Response(429)
            value=dict(keep=True,reason="提到交通",tag_ids=["metro"],
                       evidence_spans=["没有写过" if len(requests)==2 else "地铁五号线"])
            return httpx.Response(200,json={"choices":[{"message":{"content":json.dumps(value)}}],
                                             "usage":{"total_tokens":27}})
        client=self.client(respond)
        with patch("backend.app.llm.asyncio.sleep",new_callable=AsyncMock):
            result=await validated(client,"review",{"text":"地铁五号线","title":"@user https://test.invalid"},Review)
        self.assertTrue(result.keep)
        self.assertEqual(len(requests),3)
        self.assertEqual(client.usage[-1]["tokens"]["total_tokens"],27)
        self.assertNotIn("test.invalid",str(requests))
        self.assertNotIn("development-only",str(client.usage))
        self.assertEqual(requests[0]["response_format"],{"type":"json_object"})

    async def test_auth_and_retries(self):
        with self.assertRaises(ModelError):
            DeepSeek(key="")
        client=self.client(lambda r:httpx.Response(401))
        with self.assertRaisesRegex(ModelError,"鉴权"):
            await client.structured("plan",{})
        self.assertEqual(len(client.usage),1)
        bad=self.client(lambda r:httpx.Response(503))
        with patch("backend.app.llm.asyncio.sleep",new_callable=AsyncMock):
            with self.assertRaises(ModelError):
                await bad.structured("plan",{})
        self.assertEqual(len(bad.usage),3)

    async def test_stream_and_interruption(self):
        def frame(text):
            return "data: "+json.dumps({"choices":[{"delta":{"content":text}}]})+"\n\n"
        body=frame("地坛[")+frame("1]")+'data: {"choices":[],"usage":{"total_tokens":31}}\n\n'
        client=self.client(lambda r:httpx.Response(200,text=body+"data: [DONE]\n\n"))
        self.assertEqual([c async for c in client.answer({})],["地坛[","1]"])
        self.assertEqual(client.usage[0]["tokens"]["total_tokens"],31)
        broken=self.client(lambda r:httpx.Response(200,text=body))
        parts=[]
        with self.assertRaisesRegex(ModelError,"中断"):
            async for part in broken.answer({}):
                parts.append(part)
        self.assertEqual(parts,["地坛[","1]"])
        self.assertEqual(len(broken.usage),1)


    async def test_full_protocol_isolated_from_offline(self):
        # Replay fake completions through the actual HTTP adapter and actual BM25 tools.
        calls = []
        def respond(request):
            self.assertEqual(request.url.host,"api.deepseek.com")
            req=json.loads(request.content)
            data=json.loads(req["messages"][1]["content"])
            calls.append(data)
            if req["stream"]:
                value={"choices":[{"delta":{"content":"证据见[1]"},"finish_reason":"stop"}]}
                return httpx.Response(200,text="data: "+json.dumps(value)+"\n\ndata: [DONE]\n\n")
            if "text" in data:
                result={"keep":True,"reason":"交通信息","tag_ids":["metro"],"evidence_spans":["和平里北街"]}
            elif "searched" not in data:
                result={"action":"search","hard":[],"soft":[],"queries":[{"query":"和平里北街","tag_ids":["metro"]}]}
            else:
                result={"action":"answer","covered":["地铁"],"gap":"","queries":[]}
            return httpx.Response(200,json={"choices":[{"message":{"content":json.dumps(result)}}]})

        client=self.client(respond)
        with tempfile.TemporaryDirectory() as tmp, patch("backend.app.store.RUNS",Path(tmp)):
            corpus=Corpus()
            corpus.folder=Path(tmp)/"corpus"
            corpus.candidates=corpus.candidates[:1]
            await curate(corpus,Offline())
            self.assertFalse((corpus.folder/"tag_pool.jsonl").exists())
            with self.assertRaises(ModelError):
                load_pool(corpus,client)
            await curate(corpus,client)
            search=Retriever(corpus,load_pool(corpus,client))
            events=await collect(Agent(corpus,search,client),"和平里北街坐地铁怎么走？")
            self.assertEqual(len(calls),4)
            self.assertEqual(events[-1]["event"],"done")
            self.assertEqual(events[-1]["citations"]["valid"],[1])
            self.assertEqual(len(events[-1]["usage"]),3)
            self.assertEqual(len(calls[-1]["sources"]),1)
            self.assertNotIn("post_id",calls[-1]["sources"][0])
            self.assertNotIn("development-only",str(events))

    async def test_interrupted_agent_preserves_text(self):
        class Partial(Offline):
            async def answer(self, data):
                yield "之前的内容"
                raise ModelError("中断",True)
        corpus=Corpus()
        agent=Agent(corpus,Retriever(corpus,{}),Partial())
        events=await collect(agent,"地坛公园","community")
        self.assertEqual(events[-1]["partial"],"之前的内容")
        self.assertEqual(events[-1]["event"],"error")
        self.assertFalse(any(e["event"]=="done" for e in events))
