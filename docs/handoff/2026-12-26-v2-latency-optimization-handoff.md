# Agentic Search V2 耗时优化实施与在线测试交接（2026-12-26）

**交接日期** 2026-12-26　｜　**工作目录** `F:\AgenticSearch`　｜　**承接基线** [V2_HANDOFF_20261226.md](../V2_HANDOFF_20261226.md)　｜　**实施依据** [V2_LATENCY_OPTIMIZATION_PLAN.md](../V2_LATENCY_OPTIMIZATION_PLAN.md)

本次迭代按 [V2 耗时优化方案](../V2_LATENCY_OPTIMIZATION_PLAN.md) 完成了 V2 在线问答链路的全套耗时优化实施、前后端单调时钟与费用可观测性改造、独立开关与一键回退机制，以及离线一致性回放、36 题全量在线成对评测和真实浏览器端到端验证。

> **保留基线说明**：原有语料索引 `data/corpus_v2/` 及历史批次目录 `runs/v2/live-audit-20261226/`、`runs/v2/live-verified-20261226/` 均未改动；本次在线测试产物独立保存在 `runs/v2/latency-smoke-20261226/` 与 `runs/v2/latency-paired-36x1-20261226/`。本机未初始化 Git 仓库，所有代码改动均直接在工作区生效。

---

## 1. 当前运行现场与验收状态

| 项目 | 已核实状态 |
| --- | --- |
| 新版在线服务 | 已于 `http://127.0.0.1:8001/` 启动并验收（`8000` 端口当时仍被旧版服务进程占用，如需切回 `8000` 请先停止旧进程再重启）。`GET /api/health` 返回 `ready=true`、`profile=v2`、`provider=live`、`model=deepseek-flash`、`mode=dual`、社区 `4,251` 篇、精选 `1,052` 篇，且 5 项 `latency_flags` 均为 `true`。 |
| 语料与索引 | 未重建或修改 `data/corpus_v2/`，沿用 `2026-09-03` 静态快照与本地 BGE ONNX 模型。 |
| 后端验收 | `pip check` 通过；`unittest discover -s backend/tests -v` **72/72 通过**（含新增 `test_v2_latency.py` 14 项测试）。 |
| 离线检索回放 | `python -m backend.scripts.eval_latency_v2 --mode replay` 36 题回放：**目标原帖 34/34，负例误召回 0/4，`exact_invariance=true`**（缓存关/开结果排序、摘录、来源编号 100% 一致）。 |
| 前端验收 | `npm.cmd --prefix web run typecheck` 通过；`npm.cmd --prefix web run test` **16/16 通过**（新增 2 项首段追加、点击引用、单调时钟与串轮隔离测试）；`npm.cmd --prefix web run build` 通过（`web/dist` 已重建，产物 `index-C2B243my.js` / `index-Butx26be.css`）。 |
| 在线成对评测 | 36 题全量交替成对评测完成（[REPORT.md](../../runs/v2/latency-paired-36x1-20261226/REPORT.md)）：端到端均值 `3,418.3 ms → 2,724.3 ms`（**-20.3%**）、P95 `5,032 ms → 4,958 ms`（Max `6,885 → 5,184 ms`）、正式首段中位数 `3,551.0 ms → 2,373.0 ms`（提前首段子集 `2,145.0 ms`，覆盖率 **41.9%**）、失败率 **0.0%**、推测采用率 **93.5%**、缓存中性费用增幅 **+2.51%**（实测 `-13.16%`，均满足 ≤ 15% 约束）。 |

---

## 2. 本次修改清单

### 2.1 独立开关、可观测性与连接池复用

| 文件 | 核心改动 |
| --- | --- |
| [backend/app/latency.py](../../backend/app/latency.py) | 新增模块：<br>1. `LatencyFlags`：支持总开关 `AGENTIC_V2_LATENCY_OPT` 及 5 项独立开关（`AGENTIC_V2_SHARED_HTTP_POOL`、`AGENTIC_V2_QUERY_ANALYSIS_CACHE`、`AGENTIC_V2_PARALLEL_CHECK_FACTS`、`AGENTIC_V2_PARALLEL_VERIFY_COMPOSE`、`AGENTIC_V2_EARLY_FIRST_PARAGRAPH`），提供 `LatencyFlags.baseline()` 一键回退。<br>2. `SpeculativeGuard`：强制每题同时最多 1 个在途推测请求，遇限流/超时自动暂停后续预计算。<br>3. `llm_wall_clock_ms`：合并并发请求的 `[started_ms, ended_ms]` 重叠区间计算真实 LLM 墙钟耗时，避免重叠时长误相加。<br>4. `usage_cost_breakdown`：按统一费率分项统计缓存命中、缓存未命中、输出费用，纳入重试、作废与取消请求（用量未知的取消请求按保守上界估算并单独记账）。 |
| [backend/app/llm.py](../../backend/app/llm.py) | 1. 基于 `ContextVar` 为每条 `usage` 补记 `started_ms`、`ended_ms`、`validation_attempt`、`validation_error`、`backoff_ms`、`speculative`、`candidate_status`、`discard_reason`，以及取消时的 `estimated_prompt_tokens` / `conservative_output_tokens`。<br>2. 推测请求严格关闭自动校验重试与网络退避（`max_attempts=1`、`allow_network_retry=False`）；HTTP 429/5xx/超时标记 `rate_limited=True`。<br>3. 支持按事件循环与 `(url, sha256(key), timeout)` 隔离的 `httpx.AsyncClient` 共享连接池复用，每题 `usage` 与状态保持独立，自定义 `transport` 不进入共享池。<br>4. 注册 `"compose_continuation_v2"` 阶段提示词映射。 |
| [backend/app/api.py](../../backend/app/api.py) | 1. `RuntimeState` 持有 `LatencyFlags`，`/api/health` 暴露 `latency_flags` 字段。<br>2. SSE 流结束/异常/取消时记录 `request_id`、`status`、`total_ms`、`first_answer_ms`、`early_first_paragraph`、`rounds` 与 `usage_calls`。<br>3. 应用关闭时在 `lifespan` 中回收共享连接池；`spa_fallback` 返回 `index.html` 时增加 `Cache-Control: no-cache`。 |

### 2.2 请求内检索分析复用（保持检索行为完全一致）

| 文件 | 核心改动 |
| --- | --- |
| [backend/app/router.py](../../backend/app/router.py) | `RoutedQuery` 增加请求级私有字段 `analysis_cache`，随单次查询创建与销毁，跨请求零共享。 |
| [backend/app/hybrid.py](../../backend/app/hybrid.py) & [backend/app/retrieval.py](../../backend/app/retrieval.py) | 新增不可变 `QueryAnalysis` 及 `HybridSearch.prepare_request`；同一条查询并行调用 `tag_search` 与 `community_search` 时仅执行一次分词与专名实体解析，开关关闭可完全回退原路径。 |

### 2.3 受控并发与固定首段追加正文

| 文件 | 核心改动 |
| --- | --- |
| [backend/app/prompts.py](../../backend/app/prompts.py) | 1. 新增 `COMPOSE_CONTINUATION_V2`（以已展示的 `fixed_prefix` 为固定前缀，只生成覆盖 `remaining_facts` 的后续段落或列表，严禁重复首段或新增白名单外数字/引用）。<br>2. 新增 `PROMPT_VERSIONS`（各阶段系统提示词 SHA-256 摘要，用于严格输入一致性校验）。<br>3. 在 `COMPOSE_V2` 与 `COMPOSE_CONTINUATION_V2` 中明确不要照抄原问中未出现在 `facts` 的编号数字（如 B4 问句中的 `200/217/314`），避免触发无谓校验重试（不放宽本地数字白名单校验）。 |
| [backend/app/agent.py](../../backend/app/agent.py) | 1. **第一处并行（Check + 候选 Facts）**：首轮检索有证据、无工具失败且非实时请求时，保留 `check` 完整决策权，并行按 `first_round_gap=""`、`conflict=False` 推测提取候选 `Draft`；仅当 `check.action == "answer"` 且重建正式参数后的 16 项输入签名（原问、追问上下文、约束、来源顺序与内容、缺口、冲突、日期、工具失败状态、模型、提示词版本）完全一致时采用，否则立即取消并丢弃。<br>2. `done` 事件附带 `timing`（含 `total_ms`、`first_answer_ms`、`llm_wall_ms`、`early_first_paragraph` 及两处推测状态），`finally` 保证取消/异常时清理全部并发任务。<br>3. 严格保持 `done.answer` 与按顺序拼接的全部 `answer_delta` 逐字一致。 |
| [backend/app/grounding.py](../../backend/app/grounding.py) | 1. 新增 `verified_facts_events` 增量块流式生成器（保留 `verified_facts` 向后兼容默认走 `LatencyFlags.baseline()`）。<br>2. **第二处可选并行（Verify + 全文 Compose）**：仅对不走提前首段的请求启用，基于本地校验通过的事实预写全文；核验通过且事实顺序、缺失项、日期、来源、最终数字/引用白名单、模型与提示词版本完全一致并复检通过才采用，核验失败或任一差异立即丢弃重算。<br>3. **提前发送正式首段 + 只追加后文**：严格限定在单意图、无缺口/冲突/缺失项、非实时、非时效敏感、无工具失败、无多色号映射、无跨城歧义的保守范围；核验结束且 `sources` 已发送后，沿用单条自然完整的已核验 `Fact.text` + `[ref]` 并单独复查数字、日期与来源后立刻发出（单条事实即可完整直答时直接结束，跳过成文调用）；多条事实时调用 `compose_continuation_v2` 并校验完整拼接正文（防重复、防遗漏剩余来源、防新增数字/无效引用）后按段追加；后文失败时仅用剩余已核验事实尝试本地合并并复查整篇，无法安全补齐则抛错发出 `error` 保留已发首段，绝不标为成功。 |

### 2.4 前端单调时钟埋点与评测/测试套件

| 文件 | 核心改动 |
| --- | --- |
| [web/src/types/search.ts](../../web/src/types/search.ts)、[web/src/lib/searchState.ts](../../web/src/lib/searchState.ts)、[web/src/lib/metrics.ts](../../web/src/lib/metrics.ts) | 新增 `TurnTiming`、`DoneTiming`、`RECORD_ANSWER_PAINT` 与 `summarizeTurnMetrics`，按 `request_id` 对齐前后端指标并分别统计全部有答案题、提前首段子集与覆盖率。 |
| [web/src/hooks/useSearchStream.ts](../../web/src/hooks/useSearchStream.ts)、[web/src/components/AnswerView.tsx](../../web/src/components/AnswerView.tsx)、[web/src/components/Conversation.tsx](../../web/src/components/Conversation.tsx)、[web/src/App.tsx](../../web/src/App.tsx) | 在提交、首个非空正式段落 DOM 渲染与完整答案渲染处使用 `performance.now()` 记录单调时钟（排除进度条、占位文案与资料栏），同步汇总至 `window.__agenticMetrics`。 |
| [backend/scripts/eval_latency_v2.py](../../backend/scripts/eval_latency_v2.py) | 新增离线固定查询一致性回放（`--mode replay`）与付费交替成对评测脚本（`--mode live-paired --live`），冷启动单列、按题型汇总、输出 15% 费用门控与盲评文件 `blinded_review.json`。 |
| [backend/tests/test_v2_latency.py](../../backend/tests/test_v2_latency.py)、[web/src/__tests__/app_ui.test.tsx](../../web/src/__tests__/app_ui.test.tsx)、[web/src/__tests__/sse_and_citations.test.ts](../../web/src/__tests__/sse_and_citations.test.ts) | 新增 14 项后端单测与 2 项前端测试，覆盖开关回退、并集墙钟与取消计费、连接池隔离、分析缓存一致性、补查丢弃、事实剔除、核验失败、结构重试、无效引用、提前首段追加、后文失败兜底与报错、取消清理与并发串轮隔离。 |

---

## 3. 测试与评测结果明细

### 3.1 离线 36 题固定查询一致性回放（零费用）

- 执行命令：`python -m backend.scripts.eval_latency_v2 --mode replay`
- **召回与门控**：目标原帖 **34/34**，负例误召回 **0/4**，`exact_invariance = true`（0 处排序、摘录或编号差异）。
- **检索耗时**：关闭缓存均值 `41.83 ms`（P50 `40.84 ms` / P95 `62.72 ms`） → 开启缓存均值 **`39.33 ms`**（P50 `38.36 ms` / P95 `60.81 ms`）。

### 3.2 6 题在线冒烟成对评测（`runs/v2/latency-smoke-20261226/`）

- 抽测 `F1, F3, F7, T8, B4, X4`（`repeats=1`）：端到端均值 `3,568.2 ms → 2,823.3 ms`（-20.9%），P95 `6,243 ms → 4,860 ms`，失败率 `0%`，实测费用 `-5.31%`。
- **冒烟审计定位并修复两处问题**：
  1. `T8` 实时题因天然存在实时缺口，`check` 返回非空 `gap` 导致按 `gap=""` 预计算的 `facts_v2` 作废 → 改为实时请求跳过 `facts_v2` 预计算（保留 `verify_v2 + compose_v2` 并行）。
  2. `B4` 在基线与候选两端均在 `compose_v2` 首次尝试中因复述原问 `200/217/314` 触发数字白名单校验重试 → 在成文提示词补充说明缺失时用概括表述，不放宽任何本地校验。

### 3.3 36 题全量在线成对评测（`runs/v2/latency-paired-36x1-20261226/`）

详见 [REPORT.md](../../runs/v2/latency-paired-36x1-20261226/REPORT.md)、[summary.json](../../runs/v2/latency-paired-36x1-20261226/summary.json) 与盲评文件 [blinded_review.json](../../runs/v2/latency-paired-36x1-20261226/blinded_review.json)。

| 指标 | 基线（Baseline） | 候选（Candidate） | 变化 | 方案目标 / 约束 |
| --- | ---: | ---: | ---: | --- |
| 端到端均值 | 3,418.3 ms | **2,724.3 ms** | **-694.0 ms (-20.3%)** | ≤ 4,000 ms（达标） |
| 端到端中位数（P50） | 3,492.0 ms | **2,610.0 ms** | **-882.0 ms (-25.3%)** | — |
| 端到端 P95 / Max | 5,032 / 6,885 ms | **4,958 / 5,184 ms** | **-74 / -1,701 ms** | P95 ≤ 6,000 ms（达标） |
| 正式首段中位数（全部有答案题） | 3,551.0 ms (n=30) | **2,373.0 ms** (n=31) | **-1,178.0 ms (-33.2%)** | ≤ 2,500 ms（达标） |
| 正式首段中位数（提前首段子集） | — | **2,145.0 ms** (n=13) | 覆盖率 **41.9%** | 保守范围达标 |
| 失败率 | 2.78% (1/36, F6 `plan` 校验失败) | **0.00%** (0/36) | **-2.78 pp** | 无新增失败 |
| 推测请求采用率 | — | **93.5%**（43 采用 / 46 发起，3 作废，0 取消） | — | — |
| 均题费用变化（实测） | ¥0.00828 / 题 | **¥0.00719 / 题** | **-13.16%** | ≤ +15%（达标） |
| 均题费用变化（缓存中性，35 题双成功） | 164 次 / 198,074 prompt / 12,788 output | 167 次 (+1.83%) / 203,312 prompt (+2.64%) / 13,015 output (+1.78%) | **+2.51%** | ≤ +15%（达标） |

**分题型对照**：

| 题型 | 题数 | 基线均值 / P95 | 候选均值 / P95 | 候选首段中位数 | 质量核验要点 |
| --- | ---: | ---: | ---: | ---: | --- |
| 普通题 (`normal`) | 20 | 3,629.7 / 4,770 ms | **2,727.5 / 3,645 ms** | **2,240.0 ms** | B4 一次过校验（`3,644 ms`）无色号映射幻觉；T5 命中单条事实直答路径省去成文调用 |
| 双主题复杂题 (`multi_topic`, X1–X4) | 4 | 4,192.8 / 6,885 ms | **2,562.5 / 3,547 ms** | **2,291.5 ms** | 均未提前发首段，两问全答；X3 降 3,338 ms，X4 降 1,221 ms |
| 多轮追问 (`follow_up`, F2/T2/B2/P2) | 4 | 3,905.8 / 4,410 ms | **3,534.0 / 4,958 ms** | **2,924.5 ms** | 均正确承接上下文；P2 触发 `facts_v2` 引文校验重试 |
| 实时题 (`realtime`, F8/T8/B8/P8) | 4 | 3,176.5 / 4,822 ms | 3,409.0 / 5,184 ms | 3,360.0 ms | 均保留全文校验，明确区分请求日与快照日，不承诺实时余票/库存 |
| 库外负例 (`negative_missing`, F7/T7/B7/P7) | 4 | 1,341.3 / 1,559 ms | 1,375.5 / 1,592 ms | — | 4/4 零误召回 |

### 3.4 真实浏览器页面验证（`http://127.0.0.1:8001/`）

- `/api/health` 核实 `profile=v2`、`provider=live`、`model=deepseek-flash` 与全部 5 项 `latency_flags=true`。
- **第 1 轮（`不用烤箱怎么做芝士蛋糕？`）**：`4,000 ms` 完成，首段 `[2]` 与后续自然段、无序列表 `[4]`、`[2]` 顺序追加，点击 `[2]` 右栏高亮正常。
- **第 2 轮（`迪奥蓝金丝绒200、217、314哪支更适合黄皮深唇？...`）**：**`3,449 ms`** 完成（较原交接文档 `6,820 ms` 缩短约 49%），严守不编造色号映射；点击第 1 轮 `[2]` 可正常切换历史回看且原回答不变，控制台零报错。

---

## 4. 已知遗留与下一步建议

| 优先级 | 现象与背景 | 建议动作 |
| --- | --- | --- |
| 1 · 端口切换 | 验收时本机 `8000` 端口被旧版服务进程占用，新版运行在 `8001`。 | 日常通过 `8000` 使用前，先终止旧版 `8000` 进程再以最新版重启。 |
| 2 · 扩大复测与人工盲评 | 当前已完成 36 题 × 1 次成对评测并生成 [blinded_review.json](../../runs/v2/latency-paired-36x1-20261226/blinded_review.json)，尚未运行 36 题 × 3 次与未参与调试的新题复核。 | 如需发布口径的多次均值/波动区间，可运行 `--repeats 3` 并人工审阅盲评结果。 |
| 3 · `plan` 偶发顶层 `tag_ids` | 36 题评测中基线 F6 与候选 F2 均出现 `Plan` 返回多余顶层 `tag_ids` 字段触发校验重试（基线 F6 连续两次失败）。 | 如后续迭代需进一步压降重试率，可在不降低校验的前提下明确 `PLAN_V2` 禁止顶层 `tag_ids` 字段。 |
| 4 · 轻量 UI 与 Planner 遗留项 | 承接自 [V2_HANDOFF_20261226.md](../V2_HANDOFF_20261226.md)：历史回看横幅下 `已引用资料` 标题上缘仍有轻微裁切；Planner 跨城子查询保留城市限定尚未纳入本次耗时优化范围。 | 可在后续 UI/检索小迭代中单独处理。 |

---

## 5. 常用启动、开关回退与验收命令（Windows PowerShell）

```powershell
Set-Location -LiteralPath 'F:\AgenticSearch'
$py = '.\.venv\Scripts\python.exe'
$env:PYTHONUTF8 = '1'

# 1. 启动 V2 在线服务（默认开启全部 5 项优化；如需一键回退基线设 AGENTIC_V2_LATENCY_OPT=0）
$env:AGENTIC_SEARCH_PROFILE = 'v2'
$env:AGENTIC_SEARCH_LIVE = '1'
# 可选单项开关（默认均为 1）：
# $env:AGENTIC_V2_SHARED_HTTP_POOL = '1'
# $env:AGENTIC_V2_QUERY_ANALYSIS_CACHE = '1'
# $env:AGENTIC_V2_PARALLEL_CHECK_FACTS = '1'
# $env:AGENTIC_V2_PARALLEL_VERIFY_COMPOSE = '1'
# $env:AGENTIC_V2_EARLY_FIRST_PARAGRAPH = '1'
& $py -m uvicorn backend.app.api:app --host 127.0.0.1 --port 8000

# 2. 离线全量回归与 36 题检索一致性回放（零费用）
$env:AGENTIC_SEARCH_PROFILE = 'v1'
$env:AGENTIC_SEARCH_LIVE = '0'
& $py -m pip check
& $py -m unittest discover -s backend/tests -v
& $py -m backend.scripts.eval_latency_v2 --mode replay
npm.cmd --prefix web run typecheck
npm.cmd --prefix web run test
npm.cmd --prefix web run build

# 3. 付费在线交替成对评测（36 题 × 3 次，自动新建目录，不覆盖旧基线）
& $py -m backend.scripts.eval_latency_v2 --mode live-paired --live --repeats 3
```
