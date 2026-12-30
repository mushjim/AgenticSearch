"""Command line for building indexes, curation, routing, and local search/QA."""
import argparse
import asyncio
from dataclasses import asdict
import json
import sys

from .agent import Agent
from .llm import DeepSeek, ModelError
from .offline import Offline
from .retrieval import MODES, Retriever
from .schemas import Labeled, ROOT, RUNS_DIR
from .store import Corpus, load_bundle, save


def options():
    p = argparse.ArgumentParser(description="本地攻略检索。默认离线，--live 或 --live-naming 使用 DeepSeek。")
    p.add_argument("command", choices=["build", "review", "route", "search", "ask", "demo"])
    p.add_argument("query", nargs="?")
    p.add_argument("--download", action="store_true", help="缺少原始 CSV 时下载固定快照（仅用于 build）")
    p.add_argument("--live-naming", action="store_true", help="使用 DeepSeek 润色聚类名称（仅用于 build）")
    p.add_argument("--live", action="store_true", help="使用 .env 配置的真实付费接口")
    p.add_argument("--mode", choices=MODES, default="dual")
    p.add_argument("--tags", nargs="*", default=[])
    p.add_argument("--limit", type=int, help="在线精审最多新增审核 N 条（需与 --live 联用）")
    args = p.parse_args()
    if args.command in ("search", "ask", "route") and not (args.query or "").strip():
        p.error("请提供问题")
    if args.download and args.command != "build":
        p.error("--download 仅用于 build")
    if args.live_naming and args.command != "build":
        p.error("--live-naming 仅用于 build")
    if args.limit is not None and (args.command not in ("review", "build") or args.limit < 1 or not args.live):
        p.error("--limit 仅用于 build/review 且必须为正整数，并需显式启用 --live")
    return args


async def run(args):
    client = DeepSeek.configured() if args.live or args.live_naming else Offline()
    directory = RUNS_DIR / client.kind
    try:
        if args.command in ("build", "review"):
            from .build import build_index

            meta = await build_index(
                download=args.download,
                naming=client if args.live_naming else None,
                reviewer=client if args.live else None,
                limit=args.limit,
            )
            print(meta["selected"], meta["taxonomy"])
            return
        corpus = Corpus()
        print(f"提供方 {client.kind} / {client.model} · {corpus.city} · 快照 {corpus.snapshot}")
        bundle = load_bundle(corpus=corpus)
        router = bundle["router"]
        Labeled.model_validate({"tag_ids": args.tags}, context={"leaves": router.tree["l3"]})
        if args.command == "route":
            result = router.prepare(args.query, args.tags).route
            print(json.dumps({**asdict(result), **result.event(router.tree)}, ensure_ascii=False, indent=2))
            return
        tools = Retriever(corpus, **bundle)
        if args.command == "search":
            q = router.prepare(args.query, args.tags)
            print(json.dumps(q.route.event(router.tree), ensure_ascii=False))
            for i, tool in enumerate(MODES[args.mode], 1):
                print(json.dumps(tools.search(tool, q, 3, 1, f"r1-{i}"), ensure_ascii=False, indent=2))
            return
        agent = Agent(corpus, tools, client)
        if args.command == "demo":
            cases = json.loads((ROOT / "config/dev_cases.json").read_text("utf-8"))
        else:
            cases = [{"id": "ask", "query": args.query}]
        for case in cases:
            print("\n", case["query"])
            events = []
            async for ev in agent.events(case["query"], args.mode, tags=args.tags):
                events.append(ev)
                if ev["event"] == "answer_delta":
                    print(ev["text"], end="", flush=True)
                elif ev["event"] == "tool_end":
                    print(f'{ev["call_id"]} {ev["tool"]} {ev["status"]} {len(ev["hits"])} 篇')
                elif ev["event"] == "follow_up":
                    print("补查", ev["gap"])
            name = case["id"] if args.command == "demo" else ev["request_id"]
            path = directory / args.mode / (name + ".jsonl")
            save(path, events, lines=True)
            print("\n记录", path.relative_to(ROOT))
            if ev["event"] == "error":
                raise ModelError(ev["message"])
            if ev["citations"] and ev["citations"]["warning"]:
                print("引用需要复核", ev["citations"])
            for frame in events:
                if frame["event"] == "sources":
                    for item in frame["items"]:
                        print(f'[{item["ref"]}] {item["title"] or item["post_id"]}')
            print("搜索轮次", ev["rounds"], "模型请求", len(ev["usage"]))
    finally:
        await client.close()


if __name__ == "__main__":
    try:
        asyncio.run(run(options()))
    except (ModelError, ValueError, OSError, KeyError) as error:
        print(
            error if isinstance(error, ModelError) else "数据、标签或参数无效，请核对本地配置与文件。",
            file=sys.stderr,
        )
        sys.exit(1)
