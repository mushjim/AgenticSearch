"""Small in-memory fixtures. No model download or paid calls."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import numpy as np

from backend.app.agent import Agent
from backend.app.api import create_app, load_runtime_state
from backend.app.embeddings import DeterministicHashEmbedder, MODEL_DIR, encode_pool
from backend.app.hybrid import extract_salient_entities, parse_salient_entities
from backend.app.llm import DeepSeek, ModelError, validated
from backend.app.retrieval import COMMUNITY, TAG, Retriever
from backend.app.router import train_router
from backend.app.schemas import Check, CORPUS_V2, Search
from backend.app.store import Corpus, V2_FILES, load_v2_bundle, save
from backend.app.taxonomy_builder import build_taxonomy, curate_offline, polish, review_pool
from backend.scripts.build_corpus_v2 import CFG, FIELDS, RAW, build, prepare, sha

T15 = "北京野生动物园门票怎么预约，开车去方便吗？"
TOPICS = {
    "food": ["巧克力蛋糕", "酸奶面包", "香辣火锅", "咖喱鸡肉"],
    "travel": ["地坛公园", "西湖景区", "九寨沟", "八达岭长城"],
    "beauty": ["口红色号", "补水面膜", "防晒霜", "精华液"],
    "parenting": ["宝宝奶瓶", "婴儿车", "尿布台", "幼儿园"],
}


def fixture(folder):
    posts = []
    for v, subjects in TOPICS.items():
        for subject in subjects:
            for i in range(12):
                text = (subject + CFG["verticals"][v])*25 + "".join(chr(0x5000+j) for j in range(60))
                posts.append(dict(post_id=f"{v}-{len(posts)}", vertical=v, tags=[subject], score=12-i,
                                  title=subject, text=text+str(i), published_at="2026-06-05"))
    save(folder/"community_pool.jsonl", posts, lines=True)
    save(folder/"candidates.jsonl", posts, lines=True)
    (folder/"vertical_stats.csv").write_text("vertical,clean\n", encoding="utf-8")
    x = encode_pool(folder, posts, DeterministicHashEmbedder(256))
    cfg = dict(CFG, min_cluster_size=5, l2_per_vertical=[2, 2], l3_per_l2=[2, 2])
    tree, centers, primary = build_taxonomy(posts, x, cfg)
    pool = curate_offline(posts, x, tree, centers, primary, cfg)
    save(folder/"taxonomy_v2.json", tree)
    np.save(folder/"centroids.npy", centers)
    save(folder/"tag_pool.jsonl", pool, lines=True)
    train_router(folder, posts, x, primary, tree)
    files = [*V2_FILES, "community_pool.jsonl", "candidates.jsonl", "vertical_stats.csv"]
    save(folder/"manifest.json", dict(profile="v2", source={"snapshot": CFG["snapshot"]}, city="多垂类",
                                     verticals=CFG["verticals"], taxonomy={k: len(tree[k]) for k in ("l1", "l2", "l3")},
                                     outputs_sha256={k: sha(folder/k) for k in files}))
    return posts, x, tree, centers, primary, pool


class V2PipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.folder = Path(tmp.name)
        cls.posts, cls.x, cls.tree, cls.centers, cls.primary, cls.pool = fixture(cls.folder)
        cls.corpus = Corpus(cls.folder, profile="v2")
        cls.bundle = load_v2_bundle(cls.folder)
        cls.router = cls.bundle["router"]
        cls.searcher = Retriever(cls.corpus, **cls.bundle)

    def test_cleaning_global_dedup_and_score(self):
        def row(v, key, content):
            return dict(vertical=v, note_id=key, title=v, post_text=content*40,
                        tags="美食|攻略", search_keyword="生活", published_at="2026-09-03",
                        **dict.fromkeys(FIELDS.values(), "2"))
        raw = [row(v, str(i), v+chr(0x4e00+i)) for i, v in enumerate(TOPICS)]
        rows = [row("fitness", "x", "重复"), *raw, row("food", "y", "重复"),
                row("food", "0", "新帖"), row("travel", "z", "")]
        posts, stats = prepare(rows)
        self.assertEqual((posts, stats), prepare(rows))
        self.assertEqual(set(p["vertical"] for p in posts), set(TOPICS))
        self.assertEqual(len(posts), 4)
        self.assertEqual(posts[0]["score"], 15)
        self.assertEqual(stats["food"]["duplicate_body"], 1)
        self.assertEqual(stats["food"]["duplicate_id"], 1)

    @unittest.skipUnless(RAW.exists(), "需要本地固定快照")
    def test_pinned_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            meta = build(directory)
            self.assertEqual(sum(r["raw"] for r in meta["flow"].values()), 6167)
            self.assertEqual({k: r["clean"] for k, r in meta["flow"].items()},
                             {"food": 1439, "travel": 1063, "beauty": 957, "parenting": 792})
            corpus = Corpus(directory, profile="v2")
            self.assertEqual((len(corpus.posts), len(corpus.candidates)), (4251, 1277))
            self.assertEqual(len({p["post_id"] for p in corpus.candidates}), 1277)

    def test_tree_and_curated_pool(self):
        self.assertEqual(len(self.tree["l1"]), 4)
        self.assertTrue(np.allclose(np.linalg.norm(self.centers, axis=1), 1))
        self.assertEqual(set(self.primary), set(self.tree["l3"]))
        self.assertEqual(sum(n["size"] for n in self.tree["l3"].values()), len(self.posts))
        self.assertTrue(self.pool)
        for item in self.pool:
            idx = list(self.corpus.posts).index(item["post_id"])
            self.assertEqual(item["tag_ids"][0], self.primary[idx])
            self.assertTrue(1 <= len(item["tag_ids"]) <= 3)
            self.assertGreaterEqual(item["centroid_sim"], CFG["min_centroid_sim"])
        ads = [dict(p, text=p["text"]+"立即咨询") for p in self.posts]
        self.assertFalse(curate_offline(ads, self.x, self.tree, self.centers, self.primary))

    def test_router_roundtrip_and_override(self):
        with np.load(self.folder/"router_v2.npz", allow_pickle=False) as arrays:
            self.assertEqual(arrays["W_l1"].shape, (4, 256))
        self.assertEqual(self.router.meta["cv"]["folds"], 5)
        for i in range(0, len(self.posts), 48):
            result = self.router.route(self.posts[i]["title"], self.x[i])
            self.assertEqual(result.l1_labels, [self.posts[i]["vertical"]])
            self.assertIn(self.primary[i], result.tag_ids)
            self.assertLessEqual(len(result.tag_ids), 3)
            self.assertTrue(all(self.tree["l3"][k]["vertical"] in result.l1_labels for k in result.tag_ids))
        explicit = self.router.prepare("面膜", [self.primary[0]])
        self.assertEqual(explicit.route.l1_labels, ["food"])
        with self.assertRaises(ValueError):
            self.router.prepare("面膜", ["metro"])

    def test_rrf_and_time(self):
        req = self.router.prepare("地坛公园", [self.primary[48]])
        for tool in [COMMUNITY, TAG]:
            hit = self.searcher.search(tool, req, 3, 1, "a")["hits"][0]
            self.assertAlmostEqual(hit["rrf_score"], .45/(60+hit["bm25_rank"])+.55/(60+hit["dense_rank"]))
            self.assertAlmostEqual(hit["time_weight"], .96 if tool == COMMUNITY else 1)
            self.assertAlmostEqual(hit["score"], hit["time_weight"]*hit["relevance"])
        for policy, expected in (("stable", .99), ("general", .96), ("volatile", .88)):
            req.freshness = policy
            row = self.searcher.search(COMMUNITY, req, 3, 1, "a")["hits"][0]
            self.assertAlmostEqual(row["time_weight"], expected)
        self.assertEqual(self.searcher.hybrid.search(COMMUNITY, req, 3, decay_on=False)["hits"][0]["time_weight"], 1)

    def test_route_evidence_and_shared_scores(self):
        req = self.router.prepare("八达岭长城")
        np.testing.assert_allclose(req.community_scores, self.x @ req.vector)
        support, _ = self.router._support(req.query, req.community_scores)
        self.assertIn(self.primary[84], support)
        self.assertFalse(self.router._support(req.query, np.zeros(len(self.posts)))[0])
        explicit = self.router.prepare(req.query, [self.primary[0]])
        self.assertEqual(explicit.tag_ids, [self.primary[0]])

    @unittest.skipUnless((CORPUS_V2/"router_v2.npz").exists() and (MODEL_DIR/"onnx/model.onnx").exists(),
                         "需要本地 BGE 和 V2 索引，测试不会下载模型")
    def test_real_route_relevance(self):
        router = load_v2_bundle()["router"]
        for query in ("八达岭长城直通车发车地点", "去八达岭怎么坐高铁", "带父母去八达岭长城 直通车乘车点",
                      "北京北站 高铁 八达岭长城 少走路 无台阶 带父母", "八达岭直通车从哪里发车"):
            with self.subTest(query=query):
                result = router.prepare(query).route
                self.assertEqual(result.l1_labels, ["travel"])
                topics = [router.meta["keywords"][k] for k in result.tag_ids]
                self.assertTrue(topics and all("北京" in terms for terms in topics), topics)
        swiss = router.route("瑞士旅游攻略")
        self.assertIn("瑞士", router.meta["keywords"][swiss.tag_ids[0]])
        self.assertEqual(router.route("带轮尿布台 购买前注意事项 身高170厘米以上 小房间").l1_labels,
                         ["parenting"])
        self.assertEqual(len(router.route("带娃去上海迪士尼吃什么").l1_labels), 2)

    def test_scoped_fallback(self):
        idx = 48
        # Isolate scope behavior from the number of branches selected by Ward.
        router = SimpleNamespace(tree={"l3": {
            "target": dict(parent="a", keywords=[]),
            "sibling": dict(parent="a", keywords=[]),
            "distant": dict(parent="b", keywords=[]),
            "food": dict(parent="c", keywords=[]),
        }})
        labels = {self.posts[i]["post_id"]: [key] for i, key in ((0, "food"), (idx, "target"))}
        tools = Retriever(self.corpus, **dict(self.bundle, labels=labels, router=router))
        for expected in ("l2", "l1"):
            request = self.router.prepare("地坛公园", [self.primary[idx]])
            request.route.tag_ids = ["sibling" if expected == "l2" else "distant"]
            request.route.l2_ids = ["a" if expected == "l2" else "b"]
            result = tools.search(TAG, request, 3, 1, "x")
            self.assertEqual(result["fallback"], expected)
            self.assertEqual([h["post_id"] for h in result["hits"]], [self.posts[idx]["post_id"]])

    def test_gate_and_manifest(self):
        for name in ("北京野生动物园", "山姆会员店", "环球影城", "雅诗兰黛"):
            self.assertIn(name, extract_salient_entities(name+"怎么预约", {}, 100))
        for tool in (TAG, COMMUNITY):
            result = self.searcher.search(tool, Search(query=T15, tag_ids=[]), 3, 1, "test")
            self.assertEqual(result["status"], "empty")
            self.assertIn("北京野生动物园", result["gated_entities"])
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for path in self.folder.iterdir():
                (folder/path.name).write_bytes(path.read_bytes())
            (folder/"embedding_ids.json").write_text("[]")
            with self.assertRaises(ValueError):
                load_v2_bundle(folder)

    def test_entity_decomposition_units_and_strong_gating(self):
        gz_body = "广州又一个清新新公园 知识城的枫下湿地公园 免费露营 黄埔"
        sh_body = "上海也有一个枫下湿地公园 周末露营"
        for q in ("广州黄埔枫下湿地公园 自驾 停车 免费", "广州枫下湿地公园 地铁出口",
                  "广州黄埔的枫下湿地公园坐地铁怎么去", "广州 枫下湿地公园 停车"):
            specs = parse_salient_entities(q, {}, 100)
            self.assertEqual(len(specs), 1, q)
            self.assertEqual(specs[0].core, "枫下湿地公园", q)
            self.assertTrue(specs[0].matches(gz_body), q)
            self.assertFalse(specs[0].matches(sh_body), q)
        for q in ("上海枫下湿地公园 自驾 停车 免费", "上海 枫下湿地公园 自驾 停车 免费"):
            specs = parse_salient_entities(q, {}, 100)
            self.assertEqual(len(specs), 1, q)
            self.assertFalse(specs[0].matches(gz_body), q)
            self.assertTrue(specs[0].matches(sh_body), q)

        zoo = parse_salient_entities(T15, {}, 100)
        self.assertEqual([s.core for s in zoo], ["北京野生动物园"])
        self.assertFalse(zoo[0].prefixes)

        gugong = parse_salient_entities("北京故宫 门票 预约", {}, 100)
        self.assertEqual(len(gugong), 1)
        self.assertEqual((gugong[0].core, gugong[0].prefixes), ("故宫", ("北京",)))
        self.assertTrue(gugong[0].matches("北京旅游攻略 故宫提前预约"))
        self.assertFalse(gugong[0].matches("台北故宫博物院攻略"))

        for q in ("450克吐司 250克高筋粉 干酵母 用量", "吐司 250克高筋粉 干酵母 用量 比例", "微波炉做200克红薯叶"):
            self.assertEqual(extract_salient_entities(q, {}, 100), [], q)
        self.assertEqual(extract_salient_entities("宝宝餐椅 HC568手动版 HC308 对比", {}, 100), ["hc568", "hc308"])

        self.assertEqual(extract_salient_entities("听雨麓星轨公园 地铁 怎么去 交通路线", {}, 100), ["听雨麓星轨公园"])
        self.assertEqual(extract_salient_entities("月绒山茶粉底液 02号色 粉调 黄调", {}, 100), ["月绒山茶粉底液"])

        chanel = parse_salient_entities("干皮 香奈儿持妆粉底液 分区上妆 全脸涂抹", {}, 100)
        self.assertEqual([s.label for s in chanel], ["香奈儿持妆粉底液"])
        self.assertTrue(chanel[0].matches("香奈儿是我的人生粉底液 持妆粉底液"))
        self.assertFalse(chanel[0].matches("香奈儿丝绒69口红试色 涂抹丝滑"))

    @unittest.skipUnless((CORPUS_V2/"router_v2.npz").exists() and (MODEL_DIR/"onnx/model.onnx").exists(),
                         "需要本地 BGE 和 V2 索引，测试不会下载模型")
    def test_real_entity_gating_and_targets(self):
        corpus = Corpus(profile="v2")
        retriever = Retriever(corpus, **load_v2_bundle(corpus=corpus))
        def recs(q):
            req = retriever.router.prepare(q)
            out = set()
            for tool in (TAG, COMMUNITY):
                out.update(corpus.posts[h["post_id"]]["source_record"] for h in retriever.search(tool, req, 3, 1, "t")["hits"])
            return out
        self.assertIn(9261, recs("广州黄埔枫下湿地公园 自驾 停车 免费"))
        self.assertIn(9261, recs("广州枫下湿地公园 地铁出口 带宝宝"))
        self.assertEqual(recs("上海枫下湿地公园 自驾 停车 免费"), set())
        self.assertEqual(recs("上海 枫下湿地公园 自驾 停车 免费"), set())
        self.assertIn(5233, recs("450克吐司 250克高筋粉 干酵母 用量"))
        self.assertIn(61, recs("香奈儿持妆粉底液 叠涂第二层 缺点 干皮"))
        for neg in (T15, "桃汀巷柚子餐厅 双人套餐 价格", "听雨麓星轨公园 地铁 怎么去 交通路线",
                    "月绒山茶粉底液 02号色 粉调 黄调", "松栎桥幼儿园 小班 每月收费"):
            with self.subTest(query=neg):
                self.assertEqual(recs(neg), set())

    def test_health_and_stream(self):
        with patch("backend.app.store.CORPUS_V2", self.folder):
            state = load_runtime_state(False, "v2")
        app = create_app(state_loader=lambda: state)

        async def check():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                health = (await client.get("/api/health")).json()
                self.assertTrue(health["ready"])
                self.assertEqual(health["profile"], "v2")
                self.assertEqual(health["taxonomy"]["l1"], 4)
                for q in ["地坛公园", T15]:
                    response = await client.post("/api/search", json={"query": q})
                    frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
                    self.assertEqual(frames[0]["profile"], "v2")
                    self.assertTrue(next(e["routing"]["l1"] for e in frames if e["event"] == "tool_start"))
                    self.assertEqual(next(e["retrieval_mode"] for e in frames if e["event"] == "tool_end"), "hybrid")
                    self.assertEqual(frames[-1]["kind"], "empty" if q == T15 else "answer")
        asyncio.run(check())

    def test_live_check_payload_variants(self):
        def check(value, profile="v2"):
            client = SimpleNamespace(structured=AsyncMock(return_value=value))
            return asyncio.run(validated(client, "check", {"profile": profile}, Check,
                                         context={"leaves": {}}))

        follow = dict(action="follow_up", covered=[], gap="缺少停车依据",
                      queries=["北京野生动物园 自驾停车"], conflict=False)
        parsed = check(follow)
        self.assertEqual(parsed.queries[0].model_dump(), {"query": follow["queries"][0], "tag_ids": []})
        answer = dict(action="answer", covered=[], gap="", queries=[], conflict=False, answer="检查阶段的草稿")
        self.assertNotIn("answer", check(answer).model_dump())
        for invalid in (dict(follow, queries=[" "]), dict(follow, queries=["a"]*4),
                        dict(follow, queries=[dict(query="a", tag_ids=["metro"])]),
                        dict(answer, unexpected=True), dict(answer, answer=123)):
            with self.assertRaises(ModelError):
                check(invalid)
        for value in (answer, follow):
            with self.assertRaises(ModelError):
                check(value, "v1")

    def test_live_protocol_and_cached_review(self):
        calls = []
        def respond(request):
            payload = json.loads(request.content)
            data = json.loads(payload["messages"][1]["content"])
            calls.append(data)
            self.assertIn("育儿", payload["messages"][0]["content"])
            if "nodes" in data:
                result = dict(nodes={k: dict(name=k, description="主题") for k in data["nodes"]})
            elif "text" in data:
                result = dict(keep=True, tag_ids=list(data["taxonomy"])[:1],
                              evidence_spans=[data["text"][:6]], reason="有信息")
            else:
                self.assertNotIn("taxonomy", data)
                if "searched" in data:
                    result = dict(action="answer", gap="", covered=[], queries=[])
                else:
                    result = dict(action="search", hard=[], soft=[], queries=[dict(query=T15, tag_ids=[])])
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(result)}}]})

        async def check():
            client = DeepSeek(key="mock", transport=httpx.MockTransport(respond))
            tree = json.loads(json.dumps(self.tree))
            await polish(tree, self.posts, client)
            self.assertEqual(len(calls), 4)
            with tempfile.TemporaryDirectory() as tmp:
                for _ in range(2):
                    reviewed = await review_pool(self.pool[:1], self.posts, tree, client, 1, Path(tmp))
                    self.assertEqual(reviewed[0]["provider"], "live")
            self.assertEqual(len(calls), 5)
            frames = [e async for e in Agent(self.corpus, self.searcher, client).events(T15)]
            self.assertEqual(frames[-1]["kind"], "empty")
            await client.close()
        asyncio.run(check())
