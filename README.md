# Agentic Search · 生活漫游

基于中文社区帖子的本地检索与问答系统。V2 覆盖**美食、旅游、美妆、育儿**四个领域。用户可以查看 Agent 如何拆解问题、检索哪些帖子、为什么补查，并从回答中的引用回到原文摘录。

例如，问「有娃家庭值得买婴儿专用洗衣机吗？支持和反对的人各有什么理由？」时，Agent 可以分开寻找两种观点，再检查证据是否齐全。用户可在网页右侧逐条核对出处，继续追问某个条件。

[快速启动](#快速启动) · [搜索与问答](#搜索与问答) · [评测结果](#评测结果) · [复现与验证](#复现与验证) · [文档导航](docs/README.md)

| 版本 | 数据与检索 | 适用场景 |
|---|---|---|
| **V2 生活漫游** | 4,251 篇社区帖，其中 1,052 篇进入精选库。三级标签路由，BM25 与 BGE 向量混合检索 | 四领域问答、引用核验、检索与端到端评测 |
| **V1 北京漫游** | 31 篇北京旅游帖，双路 BM25 检索，离线规则与在线精审分别建库 | 回放早期实现、20 题三组对照 |

**运行默认值仍为 V1、离线、双路。** 下文命令显式启用 V2。离线模式使用本地规则和真实检索摘录，无需 API 密钥。在线模式调用 DeepSeek 进行规划、事实核验和回答生成，仍然只检索本地快照。

## 快速启动

以下示例在项目根目录的 Windows PowerShell 中运行。本机验证环境为 Python 3.14.6、Node.js 24.21.0、npm 12.2.0。若项目位于其他目录，替换第一行路径。

### 1. 选择 V2 和离线模式

```powershell
Set-Location -LiteralPath 'F:\AgenticSearch'
$env:PYTHONUTF8 = '1'
$env:AGENTIC_SEARCH_PROFILE = 'v2'
$env:AGENTIC_SEARCH_LIVE = '0'
$py = '.\.venv\Scripts\python.exe'
```

如果已有虚拟环境、`data/corpus_v2/`、`data/models/bge-small-zh-v1.5/` 和 `web/dist/index.html`，可以直接跳到第 3 步。

### 2. 首次安装与建库

```powershell
if (-not (Test-Path -LiteralPath $py)) { python -m venv .venv }
& $py -m pip install -r backend/requirements.lock
& $py -m pip check
npm.cmd --prefix web ci
npm.cmd --prefix web run build

# 缺少原始 CSV 时，下载固定快照并同时构建 V1 语料
if (-not (Test-Path -LiteralPath 'data/raw/rednote_notes.csv')) {
    & $py backend/scripts/build_corpus.py --download
}
& $py -m backend.app build-v2
```

- 原始数据来自 [FreshCrawl 小红书笔记数据集](https://huggingface.co/datasets/FreshCrawl/rednote-xiaohongshu-notes)。固定快照日期为 **2026-09-03**，来源版本与文件校验值见 [语料配置](config/corpus.json)。
- 首次安装依赖、获取快照和缺失的 [BGE ONNX 模型](backend/app/embeddings.py) 需要网络。建库默认使用本地聚类与筛选，不调用付费模型。若只使用命令行，可以跳过两条 npm 命令。
- `build-v2` 会更新当前 V2 索引及清单。复查既有实验时请保留对应版本的语料、标签树和模型，避免在原目录重建后混用不同版本。

### 3. 启动网页

```powershell
& $py -m uvicorn backend.app.api:app --host 127.0.0.1 --port 8000
```

打开 [生活漫游](http://127.0.0.1:8000/)，或查看 [健康检查](http://127.0.0.1:8000/api/health)。当前离线快照成功加载时可看到以下字段。

```json
{
  "ready": true,
  "profile": "v2",
  "provider": "offline",
  "counts": { "community": 4251, "curated": 1052 },
  "taxonomy": { "l1": 4, "l2": 17, "l3": 66 }
}
```

用 `Ctrl+C` 停止服务。前端开发时保持后端运行，在另一个终端从项目根目录执行 `npm.cmd --prefix web run dev`，访问 [Vite 开发页](http://127.0.0.1:5173/)。开发服务器将 `/api` 代理至本机 8000 端口。

### 4. 从命令行检查单个问题

在已执行第 1 步的终端运行。前三条命令依次查看标签路由、原始检索结果和完整问答轨迹。

```powershell
& $py -m backend.app route "带娃去上海迪士尼吃什么"
& $py -m backend.app search "黄皮怎么选粉色口红？" --profile v2 --mode dual
& $py -m backend.app ask "黄皮怎么选粉色口红？" --profile v2
```

`search` 和 `ask` 支持 `--mode community`、`--mode tag`、`--mode dual`。网页默认使用双路。V2 的 `ask` 将事件保存到 `runs/v2/offline/<mode>/` 或 `runs/v2/live/<mode>/`。也可通过 `--tags` 指定当前标签树中的 1～3 个叶标签，详见 [检索与路由指南](docs/V2_RETRIEVAL.md)。

## 搜索与问答

### 从帖子到带引用的回答

```mermaid
flowchart TD
    Q["问题与会话上下文"] --> P["拆解需求或请求澄清"]
    P -->|缺少必要条件| C["向用户追问"]
    P -->|可以检索| R["识别实体、时效和标签"]
    R --> A["社区检索 · 全库"]
    R --> B["精选检索 · 按标签缩小范围"]
    A --> M["合并排序、去重、截取证据"]
    B --> M
    M --> K{"证据足够吗？"}
    K -->|首轮有可补齐的缺口| R
    K -->|足够或已达两轮| O["离线摘录或在线核验成文"]
    O --> U["回答、引用及证据边界"]
```

| 环节 | 已实现的能力 | 代码入口 |
|---|---|---|
| 语料与标签 | 原始快照去重清洗，BGE 生成 512 维向量，Ward 分层聚类形成 4 个一级领域、17 个二级分支、66 个叶标签 | [建库](backend/app/build_v2.py) · [标签树](backend/app/taxonomy_builder.py) |
| 检索与路由 | 分类器、质心和近邻辅助选标签。关键词与向量结果按加权 RRF 融合，结合专名匹配和时效重排。精选路从叶标签向父级回退 | [路由](backend/app/router.py) · [混合检索](backend/app/hybrid.py) · [时效](backend/app/freshness.py) |
| 搜索决策 | 同轮可并行检索互补需求，有缺口时补查一次。每轮最多 8 次工具调用，每次最多 3 篇。首轮最多 4 篇，两轮累计最多 6 篇，每篇摘录最多 400 字 | [Agent](backend/app/agent.py) · [预算配置](config/agent.json) |
| 在线回答 | 从摘录提取事实，程序检查引用、引文、数字和日期，再由模型复核语义。优先用已核验事实成文，校验失败时回退，证据不足时说明缺口 | [事实核验](backend/app/grounding.py) · [提示词](backend/app/prompts.py) |
| 响应速度 | 连接池复用、查询分析缓存、受控并发、提前发送已核验首段，记录等待时间、取消和用量 | [延迟控制](backend/app/latency.py) · [优化验证](docs/handoff/2026-12-26-v2-latency-review-fixes.md) |
| 网页与接口 | FastAPI + SSE，React 19 + TypeScript + Vite。支持会话内追问、展开检索过程、点击引用、回看历史来源、停止与重试 | [API](backend/app/api.py) · [网页](web/src/App.tsx) |

社区路按问题类型调整时间权重，精选路保留长期有效的内容。两路使用同一份静态数据，无法确认今天的价格、库存或余票。引用编号有效只表示能找到对应帖子，仍需核对摘录是否支持具体结论。

### API 与在线模式

- `GET /api/health` 返回语料版本、模型提供方、索引规模和延迟开关。索引更新后可用 `?recheck=true` 重新检查。
- `POST /api/search` 接收 `query`、可选的 `mode` 和 `context`，以 SSE 返回规划、工具调用、来源、回答片段和结束状态。上下文可携带最近 3 轮摘要及待澄清问题。请求结构见 [schemas.py](backend/app/schemas.py)。

服务运行时，在另一个 PowerShell 终端发送请求，以下示例会在请求结束后打印收到的 SSE 事件。

```powershell
$body = @{ query = '黄皮怎么选粉色口红？'; mode = 'dual' } | ConvertTo-Json
$response = Invoke-WebRequest -Uri 'http://127.0.0.1:8000/api/search' -Method Post -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($body)) -UseBasicParsing
$response.Content
```

**启用 DeepSeek 会产生费用。** 仅在需要在线生成时，参考 [.env.example](.env.example) 在本地 `.env` 配置 `DEEPSEEK_API_KEY`，可选配置 `DEEPSEEK_MODEL`。问题、必要上下文与相关帖子摘录可能发送给模型服务。不要提交密钥、原始帖子全文或带访问参数的链接。

| 目标 | 操作 |
|---|---|
| 单次在线问答 | 在 `ask` 命令末尾加 `--live` |
| 网页在线问答 | 在启动服务的终端设置 `$env:AGENTIC_SEARCH_LIVE = '1'` 并重启。恢复离线时设为 `'0'` 后重启 |
| 检查延迟优化 | 健康检查中查看 `latency_flags`。设置 `AGENTIC_V2_LATENCY_OPT=0` 并重启可关闭优化 |
| 标签命名或精选精审 | `build-v2 --live-naming` 或 `build-v2 --live --limit 2` 会使用付费接口并重建索引。精审省略上限可能触发大量请求 |

## 评测结果

### 100 题问答对照实验

V2 复现了双路检索、横向拆解与纵向补查、RaR 三层十维评分、消融实验和多次采样统计。答题和盲评都使用 DeepSeek Flash，分开请求。当前项目没有训练原报告的 Qwen3 策略模型，也没有开展 SFT / RL 训练消融。领域、语料、模型和审核方式有差异，不能直接与原报告的通过率排名比较。

**当前批次 `formal-20261227-rev2` 为暂定结果。** 100 道题覆盖四个领域，每领域 25 题。共 32 道多条件规划、28 道补查、16 道信息冲突、12 道资料不足、12 道需要澄清。四组使用相同题面与最终证据预算。

| 组别 | 证据来源与搜索方式 | 通过 / 已判定 | 通过率 | 平均轮数 | 平均 TTFT |
|---|---|---:|---:|---:|---:|
| A 仅社区 | 全库，可并行拆解 | 51 / 98 | 52.04% | 1.19 | 6.46 秒 |
| B 仅精选 | 仅返回精选帖，可并行拆解 | 29 / 99 | 29.29% | 1.34 | 5.39 秒 |
| C 双路并行 | 社区与精选，可并行拆解 | 52 / 99 | 52.53% | 1.25 | 6.55 秒 |
| D 双路单查询 | 社区与精选，每轮一个子查询 | 51 / 99 | 51.52% | 1.16 | 5.87 秒 |

- **评分口径**。P0 检查硬约束、虚构引用等否决项。P1 工具调用 10 分、搜索过程 30 分，P2 回答质量 60 分。P0 通过且总分至少 80 分才通过。400 条答卷中 183 条通过、212 条失败、1 条待复审、4 条裁判评分异常。通过率分母仅含已有通过或失败判定的答卷。
- **精选库覆盖**。B 组选标签时仍可参考全库近邻，但只能引用精选帖。76 道证据题中有 29 道的主要参考帖全部在精选库之外。C 通过而 B 失败的 26 道题中，24 道的 C 组答案引用了精选库之外的主要参考帖。这能解释部分差距，参考帖也可能有替代证据。
- **同题对比**。只比较双方都有明确判定的题。C 对 B 提高 22.45 个百分点（98 题），C 对 A 提高 1.03 个百分点（97 题），C 对 D 持平（98 题）。本批未显示双路相对仅社区、并行拆解相对单查询的稳定通过率优势。
- **时延口径**。这里的 TTFT 是从请求开始到首个非空回答片段的耗时。本批关闭提前首段，TTFT 接近完整答题时间。另一次 [36 题耗时对照](runs/v2/latency-paired-36x1-20261226/REPORT.md) 中，启用优化后端到端中位数从 3.49 秒降至 2.61 秒。两个实验的题单和开关不同。

详见 [12 月 29 日交接](docs/handoff/2026-12-29-v2-evaluation-revision-handoff.md)、[本地报告](runs/v2/qa_eval/formal-20261227-rev2/report.md) 和 [配对结果](runs/v2/qa_eval/formal-20261227-rev2/paired.csv)。报告包含按题配对的置信区间、双侧精确 McNemar 检验、引用有效率和引用支撑率。

### 尚未完成的验证

计划共 1,200 条正式轨迹。已生成 400 条消融答卷，C 组每题 8 次独立采样的 **800 条尚未执行**。程序已支持 pass@1/2/4/8、四级稳定性分档与失败归因，当前没有正式稳定性结果。强模型复测默认关闭。

> **审核与数据隔离风险**  
> 题库仍为旧冻结格式，当前 21 条 AI 复审任务尚未执行。二次审查发现，模拟审核回执可能被当成正式结果，另有终判校验、续跑与费用对账问题。修复前，请勿在真实题库或在线批次目录中运行模拟审核、复审或重新冻结。建议仅运行下方的只读校验和独立模拟示例。

## 复现与验证

以下命令沿用快速启动中的 `$py`。本地数据、模型、运行报告及构建产物可能未随源码分发，见 [.gitignore](.gitignore)。没有历史批次时可以直接运行合成题示例。

### V2 问答评测

四道合成题会调度 16 条消融和 32 条重复采样。使用本地索引和模拟模型响应，不产生模型 API 费用。模拟分数与账本估算只用于检查程序流程。

```powershell
$runId = 'smoke-' + [guid]::NewGuid().ToString('N')
& $py -m backend.app.evaluation_v2 offline --run-id $runId --synthetic-count 4
```

查看 `runs/v2/qa_eval/offline-<runId>/report.md`。如有本地正式题库及历史批次，以下命令只读校验题量、语料引用和任务清单。输出中的 `frozen=true` 仍需结合 `audit_schema_version` 判断。

```powershell
& $py -m backend.app.evaluation_v2 validate --benchmark-dir data/eval_v2/v2-qa-100-v1 --require-full-100 --check-corpus --run-dir runs/v2/qa_eval/formal-20261227-rev2
```

评测模块还提供分组调度、答题与评分检查点、调用前费用预留、AI 复审与仲裁、报告重算。参阅 [评测配置](config/evaluation_v2.json)、[实验设计](docs/plan/v2-evaluation-plan.md) 和 [命令与产物](docs/v2-evaluation-guide.md)。涉及正式运行时以最新审查列出的限制为准。

### V2 检索专项

`backend.app.eval_v2` 用 140 条查询比较 BM25、纯向量、RRF 和混合检索，并检查标签路由及库外专名误召回。每题用单个目标帖计算 Recall@6，不能换算成问答通过率。五折交叉验证衡量的是分类器复现聚类标签的能力。

该入口也需要 V1 社区库。重跑会更新 `runs/v2/metrics.json` 和 [检索专项报告](runs/v2/retrieval_eval_report.md)，如需保留原结果请先归档。

```powershell
if (-not (Test-Path -LiteralPath 'data/corpus/manifest.json')) {
    & $py backend/scripts/build_corpus.py
}
& $py -m backend.app.eval_v2
```

### V1 北京版回放

使用同一份 CSV，显式切换 V1 后清洗北京语料、建立规则精选库并运行 20 题 × 3 组对照。V1 问答评测入口是 `backend.app.eval`。

```powershell
$env:AGENTIC_SEARCH_PROFILE = 'v1'
$env:AGENTIC_SEARCH_LIVE = '0'
& $py backend/scripts/build_corpus.py --download
& $py -m backend.app review --profile v1
& $py -m backend.app ask "地坛公园到五道营胡同怎么走？" --profile v1
& $py -m backend.app.eval
```

离线产物在 `runs/part2/offline/` 和 `runs/part4/offline/`。V1 在线精选库需要另行审核。切回 V2 时重新设置 `$env:AGENTIC_SEARCH_PROFILE = 'v2'` 并重启服务。历史资料见 [选城记录](data/corpus/selection.md)、[V1 完成交接](docs/V1_COMPLETE_HANDOFF.md) 和 [60 条在线对照报告](runs/part4/live/report.md)。

### 回归检查

在已按上文准备两版语料和索引的环境中执行。网页测试会读取 `runs/part2/offline/dual/dev01.jsonl` 至 `dev03.jsonl`。如果缺失，先执行 V1 的建库和 `review` 步骤，再运行 `& $py -m backend.app demo --profile v1 --mode dual` 生成回放。

```powershell
$env:AGENTIC_SEARCH_PROFILE = 'v1'
$env:AGENTIC_SEARCH_LIVE = '0'
& $py -m pip check
& $py -m unittest discover -s backend/tests -v
npm.cmd --prefix web run typecheck
npm.cmd --prefix web run test
npm.cmd --prefix web run build
```

## 目录与排查

| 位置 | 内容 |
|---|---|
| [backend/app/](backend/app/) | 检索、路由、Agent、模型客户端和 FastAPI 服务 |
| [backend/app/evaluation_v2/](backend/app/evaluation_v2/) | V2 问答评测、用量账本、复审与统计 |
| [backend/scripts/](backend/scripts/) | 语料构建和耗时对照脚本 |
| [web/src/](web/src/) | 对话、检索过程、来源面板与流式事件处理 |
| [config/](config/) | 语料、标签、检索预算与评测参数 |
| `data/`、`runs/` | 原始快照、索引、题库及各批次轨迹与报告 |
| [docs/](docs/README.md) | 项目指南、历次交接、开发计划和审查记录 |

| 现象 | 处理方式 |
|---|---|
| 页面仍显示「北京漫游」 | 检查健康接口的 `profile`。在启动后端的终端设置 V2 后重启，网页根据后端状态切换。 |
| `ready=false` 或搜索返回 503 | 先读健康接口的 `status` 和 `message`。V2 检查 CSV、模型及索引。V1 确认已为当前提供方建立精选库。 |
| 接口可用但首页 404 | 确认 `web/dist/index.html` 存在。构建前端后重新启动 FastAPI，或使用 Vite 开发页。 |
| 数据或模型校验失败 | 对照 [固定快照](config/corpus.json) 和 [模型版本](backend/app/embeddings.py) 检查缺失或损坏的文件，保留旧数据后再获取对应版本。 |
| 在线模式提示缺少密钥 | 检查本地 `.env` 或进程环境。只需本地检索时可关闭在线模式。 |
