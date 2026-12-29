# 第二部分｜北京旅游双路检索与 Agent

已实现 Python 命令行入口、三级标签、候选审核与缓存、双路 BM25、最多两轮并行检索、流式正文和引用校验。本次只做离线验证，未使用真实密钥或调用付费接口。网页和正式评测分别留到第三、四部分。

## 离线验证结果

- 社区库来自第一部分的 31 篇北京真实帖子。审核候选为互动分前 30% 的 10 篇。
- 离线规则根据正文中的路线、票价、交通等片段保留 6 篇，另 4 篇没有通过本地规则。它只覆盖部分标签，无法替代语义审核。**真实 DeepSeek 精选库尚未生成。**
- 同一组 3 道开发题分别走社区库、精选库、双路。验证 1 轮回答、2 轮补查、0 轮澄清三条路径。开发题不进入正式基准。
- 第一部分 9 项回归检查、第二部分 15 项测试均通过。模拟 HTTP 传输覆盖审核、规划、证据检查、流式回答、计量、鉴权错误、退避和断流。真实账号权限、线上模型输出、计费、时延均未验证。

| 开发题 | 双路运行行为 | 判断依据 |
| --- | --- | --- |
| 地坛公园到五道营胡同的顺序和地铁出口 | 首轮直接显示来源摘录 | 找到写明和平里北街 D 口、地坛北进南出及五道营的原帖，重复命中只分配一个编号。 |
| 带父母走到雍和宫，能否保证不超过 3 公里且无台阶 | 第一轮核对约束，第二轮补查后说明无法保证 | 路线不等于里程或无障碍证明。保留原问题和限制。 |
| 我想坐地铁去那里，怎么走 | 直接反问具体景点 | 地点缺失，不触发搜索。 |

## 安装步骤

在项目根目录使用 Windows PowerShell。当前环境已安装依赖并完成验证，Python 为 3.14.6。新机器用相同版本重建。已有第一部分语料时跳过下载。下列安装和首次数据下载需要联网，后续默认验证不访问网络。

```powershell
$env:PYTHONUTF8 = '1'
python -m venv .venv
$py = '.\.venv\Scripts\python.exe'
& $py -m pip install -r backend/requirements.lock
& $py -m pip check
& $py backend/scripts/build_corpus.py --download
```

原始数据和完整帖子默认只留在工作区。建库命令会校验第一部分固定快照。更换快照需先更新第一部分的目的地核对表和回归预期。

## 离线运行

```powershell
$env:PYTHONUTF8 = '1'
$py = '.\.venv\Scripts\python.exe'
& $py -m backend.app demo --mode community
& $py -m backend.app review
& $py -m backend.app search "地坛公园 地铁" --mode tag --tags metro
& $py -m backend.app search "地坛公园 地铁" --mode community
& $py -m backend.app ask "带父母从和平里北街经地坛、五道营到雍和宫，全程能保证不超过3公里且无台阶吗？"
& $py -m backend.app demo --mode tag
& $py -m backend.app demo --mode dual
& $py -m unittest discover -s backend/tests -v
```

默认模式为 `dual`。`search` 单独查看工具命中、排名、时间权重和标签回退。`ask` 处理一条独立问题。`demo` 重跑三道开发题。离线模式不读取 .env 中的密钥，不使用模型替代真实帖子，只按本地规则进行分类、改写、补查和原文摘录。任意问题的语义理解、否定分析及复杂行程推理不在离线验证能力范围内。

## 真实 DeepSeek 入口

只有明确传入 `--live` 的模型操作才允许发送请求。请先了解数据用途和 API 成本。真实审核会发送候选标题与正文，问答会发送问题、必要的标签和命中片段。客户端移除常见链接、账号和联系方式，仍应避免提交私密信息。模型与地址可在项目根目录的 `.env` 中设置，系统环境优先。密钥仅供后端读取，不要提交到仓库。

| 配置 | 用途 |
| --- | --- |
| DEEPSEEK_API_KEY | 自行在本地填入，不写入命令参数。 |
| DEEPSEEK_BASE_URL | 默认 https://api.deepseek.com，限制为官方 HTTPS 主机。 |
| DEEPSEEK_MODEL | 默认 deepseek-flash，实际使用以账号可用模型为准。 |

以下为未来切换到付费接口的可选操作，本轮未执行。先用 2 篇试审并检查 `runs/part2/live/reviews.jsonl` 和 `review_usage.json`，再完成剩余审核。`--limit` 只处理前 N 篇，完整审核成功后才发布精选库。

```powershell
$py = '.\.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath '.env')) { Copy-Item -LiteralPath '.env.example' -Destination '.env' }
# 本地配置完成并准备好付费验证后再执行下面几行
& $py -m backend.app review --live --limit 2
& $py -m backend.app review --live
& $py -m backend.app ask "地坛公园到五道营胡同如何坐地铁？" --live
```

真实审核按正文、标题、模型、提示词、标签树和来源版本缓存。入选要求 1–3 个合法叶标签和可逐字定位的证据片段。结构错误最多修正一次。失败记录为 pending，可再次运行 review 续做。HTTP 超时默认 60 秒，限流和临时故障最多重试 2 次。鉴权失败或余额不足直接结束。已有正文后若断流，保留片段并结束为 error，避免自动重播。

协议参考 [DeepSeek 调用说明](https://api-docs.deepseek.com/)、[JSON 输出](https://api-docs.deepseek.com/guides/json_mode) 和 [对话接口](https://api-docs.deepseek.com/api/create-chat-completion)。

## 代码与行为

| 入口 | 责任 |
| --- | --- |
| config/taxonomy.json | 旅游 → 4 个二级分类 → 15 个叶标签。每个 ID 唯一，反查得到完整路径。 |
| config/agent.json | 地名、词典、别名、半衰期及证据预算。 |
| backend/app/schemas.py、prompts.py | 约束结构化响应与提示词，拒绝不在清单内的标签。 |
| backend/app/llm.py、offline.py | 真实异步 HTTP 客户端和独立本地规则。 |
| backend/app/store.py | 核对第一部分文件校验值、缓存审核和发布精选库。 |
| backend/app/retrieval.py | jieba 分词、BM25、标签过滤、时间重排、原文截取和去重。 |
| backend/app/agent.py、__main__.py | 控制检索次数、并行调用、事件、引用校验和命令行入口。 |
| backend/tests/test_agent.py | 基于真实本地语料和隔离 HTTP 模拟的验证。 |

**检索默认值。** 每次取最多 3 篇，首轮最多 4 篇，补查后总计最多 6 篇，每篇不超过 400 字。单轮最多 3 个子问题、每个至多两个工具，共最多 6 次调用，另设 8 次硬上限。先按子问题顺序在两库间交替合并，精选优先，按帖子编号去重并保留全部命中来源。已识别的地点要求至少一个在标题或正文中命中，避免仅凭“台阶”等通用词召回无关地点。地点词表不完备，可能造成漏召回。

**时间处理。** 社区库以数据快照为基准，时间权重为 2 的负帖龄除以 90 次方，按 `权重 / (10 + BM25 名次)` 重排。缺日期使用中位权重，全部缺失时禁用衰减。精选库不按时间降权，无匹配标签时回退到精选库内部的关键词查询。引用编号校验只证明编号可回查，不能自动证明每个结论都得到原文支持。

## 输出和第三部分交接

- 离线文件位于 `runs/part2/offline/`。`tag_pool.jsonl` 是规则生成的开发库。`reviews.jsonl` 含入选、未入选或待重试状态，`ready.json` 绑定输入和库版本。`review_usage.json` 离线为空数组。
- `community/`、`tag/`、`dual/` 下的 `dev01.jsonl` 到 `dev03.jsonl` 保存开发题的事件，每次 demo 会覆盖对应模式的旧开发记录。单次 ask 按请求 ID 留档。运行记录可能含原问和帖子片段，仅供本地使用。
- 真实模式使用 `runs/part2/live/` 与 `data/corpus/tag_pool.jsonl`，禁止用离线文件代替。切换模型或修改标签树后需重新审核。模型请求记录包含用量、模型、耗时和状态，不保存认证头。
- 第三部分可以逐条读取 `Agent.events(query, mode)`。每个请求使用独立客户端及 Agent，复用只读检索索引。典型顺序为 start → plan → tool_start / tool_end → check → 可选 follow_up 与第二轮工具 → sources → answer_delta → done。异常终止为 error。只有通过校验的引用可作为可点击来源。网页尚未实现。
