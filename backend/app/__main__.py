"""Command line for development, curation, and local tool inspection."""
import argparse
import asyncio
import json
from dataclasses import asdict
import sys

from .agent import Agent
from .llm import DeepSeek, ModelError
from .offline import Offline
from .retrieval import MODES, Retriever
from .schemas import ROOT, Search, Labeled, active_profile
from .store import Corpus, curate, load_pool, load_v2_bundle, run_dir, save


def options():
    p = argparse.ArgumentParser(description="本地攻略检索。默认离线，--live 或 --live-naming 使用 DeepSeek。")
    p.add_argument("command",choices=["review","search","ask","demo","build-v2","route"])
    p.add_argument("--profile", choices=["v1","v2"])
    p.add_argument("--live-naming", action="store_true", help="使用 DeepSeek 润色聚类名称")
    p.add_argument("query",nargs="?")
    p.add_argument("--live",action="store_true",help="使用 .env 配置的真实付费接口")
    p.add_argument("--mode",choices=MODES,default="dual")
    p.add_argument("--tags",nargs="*",default=[])
    p.add_argument("--limit",type=int,help="V1 审核前 N 条，V2 最多新增 N 条精审")
    args=p.parse_args()
    if args.command in ("search","ask","route") and not (args.query or "").strip():
        p.error("请提供问题")
    if args.command in ("route", "build-v2"):
        if args.profile == "v1":
            p.error("该命令仅支持 V2")
        args.profile = "v2"
    args.profile = active_profile(args.profile)
    if args.live_naming and args.command != "build-v2":
        p.error("--live-naming 仅用于 build-v2")
    if args.limit is not None and (args.command not in ("review","build-v2") or args.limit<1
                                   or (args.profile == "v2" and not args.live)):
        p.error("--limit 用于审核且必须为正整数，V2 需显式启用 --live")
    return args


async def run(args):
    v2 = args.profile == "v2"
    client=DeepSeek.configured() if args.live or args.live_naming else Offline(args.profile)
    directory=ROOT/"runs/v2"/client.kind if v2 else run_dir(client)
    try:
        if args.command == "build-v2" or (args.command == "review" and v2):
            from .build_v2 import build_v2
            meta = await build_v2(naming=client if args.live_naming else None,
                                  reviewer=client if args.live else None, limit=args.limit)
            print(meta["selected"], meta["taxonomy"])
            return
        corpus=Corpus(profile=args.profile)
        print(f"提供方 {client.kind} / {client.model} · {corpus.city} · 快照 {corpus.snapshot}")
        if args.command=="review":
            records=await curate(corpus,client,args.limit)
            for r in records:
                print(r["post_id"],r["status"],",".join(r.get("review",{}).get("tag_ids",[])),
                      "缓存" if r.get("cached") else "")
            print("共",len(records),"篇，入选",sum(r["status"]=="keep" for r in records),
                  "篇，待处理",sum(r["status"]=="pending" for r in records),"篇")
            return
        if v2:
            bundle = load_v2_bundle(corpus=corpus)
            router = bundle["router"]
            Labeled.model_validate({"tag_ids": args.tags}, context={"leaves": router.tree["l3"]})
            if args.command == "route":
                result = router.prepare(args.query, args.tags).route
                print(json.dumps({**asdict(result), **result.event(router.tree)}, ensure_ascii=False, indent=2))
                return
            tools = Retriever(corpus, **bundle)
        else:
            labels={} if args.mode=="community" else load_pool(corpus,client)
            tools=Retriever(corpus,labels)
        if args.command=="search":
            if v2:
                q = router.prepare(args.query, args.tags)
                print(json.dumps(q.route.event(router.tree), ensure_ascii=False))
            else:
                q=Search(query=args.query,tag_ids=args.tags)
            for i,tool in enumerate(MODES[args.mode],1):
                print(json.dumps(tools.search(tool,q,3,1,f"r1-{i}"),ensure_ascii=False,indent=2))
            return
        agent=Agent(corpus,tools,client)
        if args.command=="demo":
            cases=json.loads((ROOT/"config/dev_cases.json").read_text("utf-8"))
        else:
            cases=[{"id":"ask","query":args.query}]
        for case in cases:
            print("\n",case["query"])
            events=[]
            async for ev in agent.events(case["query"],args.mode,tags=args.tags if v2 else ()):
                events.append(ev)
                if ev["event"]=="answer_delta":
                    print(ev["text"],end="",flush=True)
                elif ev["event"]=="tool_end":
                    print(f'{ev["call_id"]} {ev["tool"]} {ev["status"]} {len(ev["hits"])} 篇')
                elif ev["event"]=="follow_up":
                    print("补查",ev["gap"])
            name=case["id"] if args.command=="demo" else ev["request_id"]
            path=directory/args.mode/(name+".jsonl")
            save(path,events,lines=True)
            print("\n记录",path.relative_to(ROOT))
            if ev["event"]=="error":
                raise ModelError(ev["message"])
            if ev["citations"] and ev["citations"]["warning"]:
                print("引用需要复核",ev["citations"])
            for frame in events:
                if frame["event"]=="sources":
                    for item in frame["items"]:
                        print(f'[{item["ref"]}] {item["title"] or item["post_id"]}')
            print("搜索轮次",ev["rounds"],"模型请求",len(ev["usage"]))
    finally:
        await client.close()


if __name__=="__main__":
    try:
        asyncio.run(run(options()))
    except (ModelError,ValueError,OSError,KeyError) as error:
        print(error if isinstance(error,ModelError) else "数据、标签或参数无效，请核对本地配置与文件。",file=sys.stderr)
        sys.exit(1)
