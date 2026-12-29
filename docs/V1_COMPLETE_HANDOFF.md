# 北京漫游（Agentic Search）· 第一版完整代码上下文交接文档（v1 Complete）

**工作目录**：`F:\AgenticSearch`（Windows PowerShell）  
**版本定位**：第一版（v1）完整可运行代码与验收归档，**第一至第四部分已全部开发完成并通过回归验收**。  
**验证环境**：Python `3.14.6`（项目 `.venv`）、Node.js `24.21.0`、npm `12.2.0`。  
**默认安全边界**：所有入口默认运行在离线模式（`offline / local-rules-v1`），不自动消耗外部 API 费用；仅在显式传入 `--live` 或设置 `AGENTIC_SEARCH_LIVE=1` 时读取本地 `.env` 调用 DeepSeek。

---

## 1. 第一版（v1）全阶段成果总览

| 阶段 | 核心交付 | 关键产物 | 当前状态 |
| --- | --- | --- | --- |
| **第一部分 · 语料** | FreshCrawl 小红书 `2026-09-03` 公开快照清洗、六城证据对比选出北京、互动分前 30% 待审候选 | `backend/scripts/build_corpus.py`、`data/corpus/`（社区库 31 篇、候选 10 篇） | 已完成，9 项回归测试通过 |
| **第二部分 · Agent** | 三级标签树（15 个叶标签）、jieba + BM25 双路检索、时间衰减重排、最多 2 轮并行检索、去重与引用校验、DeepSeek 客户端 | `backend/app/agent.py`、`retrieval.py`、`store.py`、`llm.py`、`offline.py`、`runs/part2/` | 已完成，15 项回归测试通过；已完成离线（6 篇）与 DeepSeek 在线（9 篇）两套精选库 |
| **第三部分 · 桌面网页与接口** | FastAPI 健康检查与 SSE 流式接口、有界多轮上下文消解、React + TypeScript + Vite 桌面双栏问答页 | `backend/app/api.py`、`web/`、`backend/tests/test_api.py`、`docs/part3.md` | 已完成，6 项后端测试 + 9 项前端测试 + 5 组桌面视口浏览器实测通过 |
| **第四部分 · 对照实验与评分** | 冻结 20 题正式测试集、60 次三组（A 社区 / B 精选 / C 双路）对照实验、P0/P1/P2 自动评分、盲审裁判、断点续跑与实验报告 | `config/benchmark.json`、`backend/app/eval.py`、`backend/tests/test_eval.py`、`runs/part4/offline/`、`runs/part4/live/` | 已完成，5 项评测测试通过；已完成离线 60 次基线与 DeepSeek 在线 60 次实测（0 错误） |

---

## 2. 第一版完整文件地图

### 后端（`backend/`）
- `backend/app/schemas.py`：核心 Pydantic 严格模型（`Review`、`Search`、`Plan`、`Check`、`ContextTurn`、`SearchContext`、`SearchRequest`、`TestCase`、`JudgeScore`）。
- `backend/app/prompts.py`：分阶段提示词（`COMMON`、`REVIEW`、`PLAN`、`CHECK`、`ANSWER`、`JUDGE`）。注：`store.py` 缓存指纹绑定 `COMMON` 与 `REVIEW`，修改会触发重新审核。
- `backend/app/retrieval.py`：社区库（90 天半衰期时间衰减）与精选库（无时间衰减、标签过滤+关键词回退）双路 BM25 索引、400 字摘录截取与确定性去重合并（首轮上限 4 篇，补查累计上限 6 篇）。
- `backend/app/store.py`：第一部分 SHA-256 校验、候选审核缓存与精选库发布（离线写入 `runs/part2/offline/tag_pool.jsonl`，在线写入 `data/corpus/tag_pool.jsonl`）。
- `backend/app/llm.py`：DeepSeek 异步流式/JSON HTTP 客户端、敏感文本脱敏、重试退避、`validated()` 结构校验与错误回传修正。
- `backend/app/offline.py`：离线规则引擎（审核、规划、有界多轮指代消解、补查判断与摘录输出）。
- `backend/app/agent.py`：统一事件流 `Agent.events(query, mode="dual", context=None, cancel_event=None)`，完全兼容单轮 CLI 与多轮 Web 调用。
- `backend/app/api.py`：FastAPI 服务（`GET /api/health`、`POST /api/search` SSE 推流、断连取消、同源托管 `web/dist`）。
- `backend/app/eval.py`：第四部分 60 次对照实验执行器、P0/P1/P2 评分器、盲审裁判封装、复核表与报告生成器。
- `backend/app/__main__.py`：第二部分 CLI（`review`、`search`、`ask`、`demo`）。
- `backend/requirements.lock`：Python 依赖锁文件（含 `fastapi`、`uvicorn`、`httpx`、`pydantic`、`jieba`、`rank-bm25` 等）。
- `backend/tests/`：`test_corpus.py`（9 项）、`test_agent.py`（15 项）、`test_api.py`（6 项）、`test_eval.py`（5 项），共 **35 项**。

### 前端（`web/`）
- 配置与锁文件：`web/package.json`、`web/package-lock.json`、`web/tsconfig.json`、`web/vite.config.ts`（配置 `/api` 同源代理到 `127.0.0.1:8000`）、`web/index.html`。
- 核心引擎：`web/src/types/search.ts`、`web/src/lib/sse.ts`、`web/src/lib/citations.ts`、`web/src/lib/context.ts`、`web/src/lib/searchState.ts`、`web/src/hooks/useSearchStream.ts`。
- 桌面组件与样式：`web/src/App.tsx`、`Header.tsx`、`HomeView.tsx`、`Composer.tsx`、`Conversation.tsx`、`SearchTrace.tsx`、`AnswerView.tsx`、`SourcePanel.tsx`、`SourceCard.tsx`、`Icons.tsx`、`web/src/styles/tokens.css`、`web/src/styles/app.css`。
- 前端测试：`web/src/__tests__/sse_and_citations.test.ts`（4 项）、`web/src/__tests__/app_ui.test.tsx`（5 项），共 **9 项**。

### 配置、文档与运行产物
- `config/`：`corpus.json`、`destinations.csv`、`taxonomy.json`、`agent.json`、`dev_cases.json`（3 题开发集）、`benchmark.json`（20 题冻结正式集）。
- `docs/`：`DEVELOPMENT_HANDOFF.md`（原交接文档）、`part2.md`、`part3.md`、`V1_COMPLETE_HANDOFF.md`（本文档）及 `docs/plan/01–04*.md`。
- `runs/`：`runs/part2/{offline,live}/`、`runs/part4/{offline,live}/`（已纳入 `.gitignore`，仅留本地）。

---

## 3. 第三部分详解：桌面网页、FastAPI 接口与多轮上下文

### 3.1 开发了什么

1. **FastAPI 后端服务（`backend/app/api.py`）**
   - `GET /api/health`（支持 `?recheck=1`）：返回城市、快照日、运行模式（`offline` / `live`）、模型名、社区库与精选库数量及就绪状态。模块导入时不自动下载数据、不建库、不调用模型；未就绪时 `counts` 为 `null`（不猜测数量），且绝不回显密钥。
   - `POST /api/search`：使用 Pydantic `SearchRequest` 在开流前严格校验输入（`query` 去除空白后 1–1,000 字符；`context.recent` 最多 3 组且每组摘要 ≤ 300 字符；禁止多余字段），参数错误返回 HTTP 422，索引未就绪返回 HTTP 503。
   - 正常请求返回 `text/event-stream; charset=utf-8`，每次请求独立实例化客户端与 `Agent`（复用只读 `Corpus` 和 `Retriever`），通过 `request.is_disconnected()` 与 `asyncio.Event` 联动监听客户端取消，断开后立即停止后续检索与模型调用。
   - 生产构建后（存在 `web/dist` 时）支持同源静态托管，单进程即可提供页面与 `/api/*`。

2. **有界多轮上下文（`schemas.py`、`agent.py`、`offline.py`、`prompts.py`）**
   - `Agent.events()` 新增可选 `context` 与 `cancel_event` 参数，不传时与第二部分单轮调用行为 100% 一致。
   - 仅用历史最近 3 轮已完成问答的精简约束和 `pending_clarification` 消解指代（绝不把上一轮答案当作新证据），取消/中断/失败轮次不进入下一轮上下文。
   - 离线规则支持：待澄清原问接续（如「我想坐地铁去那里」→「地坛公园」）、承接前文地点与同行人（如「带父母去八达岭，直通车从哪里出发？」→「那坐高铁呢？」）、新条件覆盖旧条件（如「这次我一个人去」移除父母偏好）、切换新北京目的地时不串题；在线模式由 DeepSeek 规划器结合 `context` 生成 `resolved_query` 并一致传递至证据检查与最终作答。

3. **React + TypeScript + Vite 桌面前端（`web/`）**
   - **视觉与双栏布局**：严格按 `docs/plan/03-frontend-design.md` 落实清爽极简浅色风格（画布 `#FFFFFF`、资料栏 `#FBFCFB`、主色 `#086551`、浅强调 `#EDF6F2`、正文 `16/28 px`）。首页居中 `max-width: 720px` + 天坛线稿 + 3 个推荐胶囊（点击仅填入并聚焦，非空草稿提供「替换草稿 / 保留原文」保护）；结果页 `max-width: 1440px` 居中双栏，右栏宽度 `clamp(286px, 32%, 400px)`，左右独立滚动，左栏阅读区与底部固定输入框对齐 `max-width: 760px`。
   - **输入与滚动交互**：底部固定输入框初始 1 行、自动增长至 6 行后内部滚动，绝不遮挡最后一行消息；支持 `Enter` 发送、`Shift + Enter` 换行，严格拦截中文输入法选词期间的 `Enter`；空输入与超 1,000 字符禁止提交且不覆盖右栏；距底部 ≤ 64 px 自动跟随流式输出，主动上滑暂停跟随并显示「回到最新」。
   - **SSE 解析、引用与状态隔离**：`sse.ts` 使用 `TextDecoder('utf-8')` 增量流解码处理中文跨字节、分段事件与同包多事件；`citations.ts` 缓冲流式末尾未闭合的 `[` / `[1`，仅将本轮冻结 `sources` 内的完整编号渲染为可点击按钮，无效编号（如 `[99]`）保留原文并标「无法核对」，正文纯文本安全渲染（杜绝 XSS）；按 `request_id + call_id` 归属工具调用、按 `turnId + ref` 精确回查历史引用；手动回看旧轮次期间新事件不抢焦点，点「回到最新回答」恢复最新轮状态（含空状态）。
   - **进度与异常处理**：检索过程 `SearchTrace` 搜索时自动展开，正常 `done` 后自动折叠为一行，可随时展开回看；正确区分 Agent 内部 `stop`（跳过重复补查）与用户点击「停止生成」；全面覆盖 10 类异常与空状态（待澄清、超出北京范围、零命中保留同宽右栏、部分通道失败、用户停止、意外断流、发送前 HTTP 503、引用待核对、服务离线/索引未就绪），重试复用原问题与原上下文且不覆盖用户新草稿；「新对话」在存在草稿或生成中时弹窗确认，刷新清空内存会话。

### 3.2 怎么测试

1. **后端接口与多轮自动化测试（`backend/tests/test_api.py`）**：使用 `httpx.ASGITransport` 直接驱动 FastAPI，无网络依赖，测试健康检查就绪/未就绪与 `?recheck=1`、开流前 422/503 校验、`dev01–dev03`/异地/零命中 SSE 流、多轮追问与澄清接续、单路检索失败容错、流中断保留片段以及 `cancel_event` 取消停止。
2. **前端协议与 UI 自动化测试（Vitest + React Testing Library）**：
   - `sse_and_citations.test.ts`：单字节切片压力测试 UTF-8 中文跨块解码、同包多事件与 `\r\n\r\n` 帧、流式引用尾缀缓冲与无效编号识别、**直接回放第二部分真实 `runs/part2/offline/dual/dev01–03.jsonl`** 验证去重/轮次/不重复追加、乱序 `tool_end`、`duplicate_query` 的 `stop` 事件、停止后忽略迟到片段、历史回看锁与有界上下文裁剪。
   - `app_ui.test.tsx`：推荐点击不发请求、草稿替换保护、空白/超 1,000 字/中文 IME 选词/`Shift+Enter` 拦截、跨轮 `[1]` 回查与零命中右栏持久化、返回最新恢复空状态、XSS 标签纯文本渲染、生成中停止与重试不覆盖新草稿、意外断流、HTTP 503 与零命中区分、新对话草稿确认。
3. **真实本地服务 + 浏览器端到端联调**：启动 `uvicorn` 同源托管 `web/dist`（`http://127.0.0.1:8000`），分别在离线模式与在线模式打开真实浏览器，完整实操首页推荐、草稿保护、`dev01`、`dev02`、`dev03` 澄清接续、八达岭直通车→高铁追问、异地城市提示、零命中保留右栏 + 第 1 轮 `[1]` 回查 + 返回最新、刷新清空，并实测 5 组桌面视口几何布局。

### 3.3 测试结果

- **后端 `test_api.py`**：**6/6 通过**（且原有 24 项第一、二部分测试全部通过，零回归）。
- **前端检查与测试**：`tsc -b --noEmit` **0 错误**；Vitest **9/9 通过**（零警告）；`vite build` 生产构建成功（`860 ms`，产出 `web/dist`）。
- **5 组桌面视口真实浏览器布局验收（均无横向溢出，底部输入框完整可见）**：

| 视口尺寸 | 左栏 (`main.conversation-column`) | 右栏 (`aside.source-panel`) | 底部输入区底边 | 横向溢出 |
| --- | --- | --- | --- | --- |
| `1024 × 700` | `696.32 px` | `327.68 px`（32%） | `700.00 ≤ 700` | 无 |
| `1280 × 720` | `880.00 px` | `400.00 px`（上限） | `720.00 ≤ 720` | 无 |
| `1366 × 768` | `966.00 px` | `400.00 px` | `768.00 ≤ 768` | 无 |
| `1440 × 900` | `1040.00 px` | `400.00 px` | `900.00 ≤ 900` | 无 |
| `1920 × 1080` | `1040.00 px`（`1440 px` 居中，左侧 `x=240`） | `400.00 px` | `1080.00 ≤ 1080` | 无 |

- **在线模式浏览器预览验证**：以 `AGENTIC_SEARCH_LIVE=1` 启动后，浏览器实测顶栏正确显示 `在线模型模式 · 精选 9 · 社区 31` 与 `北京 · 快照 2026-09-03`。

---

## 4. 第四部分详解：60 次对照实验、自动评分与实验报告

### 4.1 开发了什么

1. **冻结 20 题正式测试集（`config/benchmark.json`）**
   - 全部基于北京 31 篇真实语料设计，**5 类场景各 4 题 = 20 题**，与 `dev01–dev03` 零重叠，包含 `task_id`、`scenario`、`query`、`hard_constraints`、`expected_behavior`、`rubric_notes`、`reference_ids`、`allow_no_search`、`allow_no_citation`：
     - `multi_constraint`（`T01–T04`）：房山大西沟 8km/台阶多核验、顺义苏庄闸桥无卫生间排除项、昌平杏花村 96 元预算与电源（社区独有）、故宫珍宝馆+城楼不打车顺序。
     - `follow_up`（`T05–T08`）：房山十渡 500 米/无台阶补查、国博天安门东出口与 3 公里补查、八达岭直通车/高铁衔接与无台阶补查、颐和园佛香阁阶梯与轮椅补查。
     - `conflict`（`T09–T12`）：天安门升旗放票时间冲突（8/27 提前 9 天 12:00 vs 8/31 提前 7 天 12:30）、房山玻璃水露营免费 vs 收费冲突（4/9 精选免费帖 vs 6/21 社区收费帖）、环球影城同帖“无花车”与“18:30 花车”内部矛盾、八达岭公众号预约 vs 推广直通车上车买票差异。
     - `insufficient`（`T13–T16`）：故宫明日实时余票、奥森北园明火与停车费缺失、北京野生动物园（语料完全未覆盖）、金海湖地铁直达与宠物清洁费缺失。
     - `clarify`（`T17–T20`）：缺失具体目的地的 4 道澄清题，预设 0 轮反问满分规则，不强迫凑引用。

2. **60 次对照实验与自动评分框架（`backend/app/eval.py`）**
   - **三组严格对照**：A 社区组（`community_search`）、B 精选组（`tag_search`）、C 双路组（两库并行），共 60 个唯一 `(task_id, mode)` 组合；按题轮换执行顺序（`A/B/C`、`B/C/A`、`C/A/B`），每组独立 `Agent` 与客户端，无跨组缓存或答案复用，且绝不向答题 Agent 传入 `rubric_notes` 或 `reference_ids`。
   - **断点续跑**：读取 `answers.jsonl` 与 `scores.jsonl`，已 `ok` 的 `(task_id, mode)` 自动跳过，仅重试基础设施/校验 `error` 项并递增 `attempt` 保留完整历史（不因分低重抽）。
   - **P0 + P1 + P2 评分体系**：
     - **P0 硬门槛**：Python 确定性检查无伪造引用且检索轮次 ≤ 2；裁判核对硬条件满足情况。伪造引用或违反硬条件即使总分 ≥ 80 也直接判 `fail`；无法判定则标记 `needs_review`（不计入通过）。
     - **P1 工具调用（10 分，Python）**：参数/格式/叶标签/轮次上限（5 分）+ `call_id` 对应、去重、证据篇数/字数上限与跨轮不重复查询（5 分）。
     - **P1 搜索质量（30 分，裁判）**：查询相关性 15 + 需求覆盖 10 + 停止时机 5。
     - **P2 回答质量（60 分，裁判）**：需求满足 20 + 引用支持 20 + 可执行性 10 + 表达 5 + 时效性 5。单项严格离散取 0 / 半分 / 满分，通过线为 **P0 通过且总分 ≥ 80**。
   - **双模式裁判与盲审**：离线模式采用保守确定性规则裁判（无法判定的语义项标 `needs_review`）；`--live` 模式调用独立 DeepSeek 盲审请求（隐藏 `mode`、`run_id` 与工具库名，统一证据格式），校验不合法重试 1 次（修复 `validated()` 回传具体字段错误，解决了 `deepseek-flash` 偶发输出顶层多余 `tag_ids` 或给出 `18/8` 中间分的问题），两次不合法记 `score_error`。
   - **完整交付产物**：自动输出 `config.json`、`answers.jsonl`、`scores.jsonl`、`review.csv`（含全部待复核、每组 2 条固定抽查及组间差异项）、`summary.csv`（由 60 条明细直接重算）和 `report.md`。

### 4.2 怎么测试

1. **评测框架单元测试（`backend/tests/test_eval.py`）**：验证 20 题/5 场景/60 组合及零开发题重叠不变量；验证 `79` 分失败、`80` 分且过 P0 通过、`95` 分伪造引用失败、`95` 分违反硬条件失败、`needs_review` 不计通过；验证拒绝第 3 轮与跨轮重复词；使用 `httpx.MockTransport` 模拟 DeepSeek 盲审裁判，验证组名与工具库名完全隐藏、首次非法 JSON 重试成功、两次非法记 `score_error`；验证断点续跑仅重跑失败项并保留历史 `attempt`。
2. **离线 60 次基线实验**：执行 `python -m backend.app.eval`，产出 `runs/part4/offline/` 全套 6 个文件，验证 0 付费调用下的全链路与重算守恒。
3. **真实 DeepSeek 在线审核与 60 次实验**：先执行 `review --live --limit 2` 试审验证通道，再完成 10 篇全量 `review --live`（入选 9 篇）；随后 `eval --live --limit 1` 试跑 1 题确认协议，再执行全量 `eval --live` 跑完 60 次问答 + 60 次盲审裁判，并对首轮出现的 16 项结构校验错误修复 `validated()` 错误反馈后断点续跑至 **0 错误**。

### 4.3 测试结果

#### 单元测试与全量回归
- `backend/tests/test_eval.py`：**5/5 通过**；全项目后端 `unittest` **35/35 通过**（`4.26s`）；`pip check` 无冲突；前端 `typecheck` 0 错误、Vitest **9/9 通过**、`vite build` 成功。

#### 离线 60 次基线结果（`runs/part4/offline/report.md`，0 次模型调用 / ¥0）

| 组别 | 通过 / 失败 / 待复核 / 错误 | 暂定通过率 | 均分 | 引用有效率 | 平均轮次 | 平均耗时 (ms) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| A 社区组（31 篇） | 7 / 0 / 13 / 0 | 35%（暂定） | 85.62 | 100.0% | 1.05 | 10.7 |
| B 精选组（6 篇离线） | 5 / 9 / 6 / 0 | 25%（暂定） | 68.62 | 100.0% | 1.05 | 5.0 |
| C 双路组 | 7 / 0 / 13 / 0 | 35%（暂定） | 85.62 | 100.0% | 1.05 | 12.4 |

#### 真实 DeepSeek 在线 60 次结果（`runs/part4/live/report.md`，`deepseek-flash` 问答 + 盲审）

| 组别 | 通过 / 失败 / 待复核 / 错误 | 通过率 | 均分 | 引用有效率 | 引用支持率 | 平均轮次 | 平均耗时 (ms) | 首字耗时 (ms) | 问答调用 / Tokens |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| **A 社区组**（31 篇） | 18 / 2 / 0 / 0 | **90%** | 95.12 | 100.0% | 58.3% | 1.50 | 3,375.9 | 2,864.8 | 58 / 78,039 |
| **B 精选组**（9 篇在线） | 11 / 6 / 3 / 0 | **55%**（暂定） | 78.38 | 100.0% | 61.5% | 1.65 | 2,914.2 | 2,547.8 | 53 / 53,089 |
| **C 双路组** | 18 / 2 / 0 / 0 | **90%** | 94.75 | 100.0% | **69.2%** | 1.50 | **3,310.6** | **2,627.5** | **55 / 74,449** |

- **逐题对照结论（在线实测）**：
  - **C 双路组 vs B 精选组**：胜 **9** 题（`T03, T07, T09, T10, T11, T12, T13, T16, T18`）、平 **9** 题、负 **2** 题（`T08, T20`）。单靠 9 篇精选库无法覆盖社区独有景点（如昌平杏花村 `T03`、金海湖 `T16`）与跨时间冲突帖（如 `T09`、`T10`、`T12`），双路检索显著补齐召回缺口。
  - **C 双路组 vs A 社区组**：通过数持平（18/20），逐题 0 胜 18 平 2 负（`T05, T20` 细微分差）；但 C 组在**引用支持率**（69.2% vs 58.3%）、**端到端耗时**（3,310.6 ms vs 3,375.9 ms）、**首字耗时**（2,627.5 ms vs 2,864.8 ms）和**问答 Token 消耗**（74,449 vs 78,039）均优于 A 组。例如 `T10` 房山露营免费/收费冲突题中，C 组 1 轮（4 次调用）即召回 4 月免费帖与 6 月收费帖并准确说明时间差，而 A 组耗时 2 轮（5 次调用）。
  - **防幻觉实证（`T15` 北京野生动物园）**：静态地点词表未收录该地名导致 BM25 凭通用词“门票/预约”误召回 4–6 篇其他北京景点帖，在线模型三组均准确识别资料无关、拒绝套用其他景点规则且不编造票价（三组均获 100 分）。
- **在线批次实际总用量**（不含前期 10 篇审核）：问答 `166` 次（`205,577` tokens）+ 盲审裁判 `63` 次（`121,841` tokens）= 共 **`229` 次请求、`327,418` tokens**（其中缓存命中 `65,280` tokens）。

---

## 5. 常用复现、启动与停止命令（Windows PowerShell）

### 启动本地网页

```powershell
Set-Location -LiteralPath 'F:\AgenticSearch'
$env:PYTHONUTF8 = '1'

# 方式 A：默认离线模式（0 费用）
.\.venv\Scripts\python.exe -m uvicorn backend.app.api:app --host 127.0.0.1 --port 8000

# 方式 B：开启 DeepSeek 在线模式（需本地 .env 已配置 DEEPSEEK_API_KEY 且已完成 review --live）
$env:AGENTIC_SEARCH_LIVE = '1'
.\.venv\Scripts\python.exe -m uvicorn backend.app.api:app --host 127.0.0.1 --port 8000
```
- 访问地址：`http://127.0.0.1:8000`（如需前端热更新开发，另开终端在 `web/` 运行 `npm.cmd run dev` 访问 `http://127.0.0.1:5173`）。
- 停止服务：在对应终端按 `Ctrl + C`。

### 运行全量回归与构建

```powershell
Set-Location -LiteralPath 'F:\AgenticSearch'
$env:PYTHONUTF8 = '1'
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m unittest discover -s backend/tests -v

Set-Location -LiteralPath 'F:\AgenticSearch\web'
npm.cmd run typecheck
npm.cmd run test
npm.cmd run build
```

### 复跑对照实验

```powershell
Set-Location -LiteralPath 'F:\AgenticSearch'
$env:PYTHONUTF8 = '1'
# 离线基线（写入 runs/part4/offline/）
.\.venv\Scripts\python.exe -m backend.app.eval
# 在线全量（写入 runs/part4/live/，支持 --limit N 试跑与断点续跑）
.\.venv\Scripts\python.exe -m backend.app.eval --live
```

---

## 6. 已知限制、安全提示与后续（v2）演进建议

1. **密钥安全**：`.env` 已在 `.gitignore` 中排除，当前代码与日志扫描为 0 泄露；如密钥曾在会话中出现，建议后续在 DeepSeek 控制台轮换更新本地 `.env`。
2. **同类模型自评偏差**：在线实验问答与盲审裁判均使用 `deepseek-flash`，建议依据 `runs/part4/live/review.csv`（20 条）完成人工终判，或在 v2 引入不同系列裁判模型做交叉验证。
3. **语料规模与地点词表边界**：31 篇北京帖子来自 `2026-09-03` 静态快照，不反映当日实时票价/余票/临时政策；静态地点词表（`config/agent.json`）未收录冷门景点（如 `T15` 北京野生动物园）时 BM25 会退化为通用词召回，v2 可结合实体抽取或混合检索优化。
4. **首版产品范围**：当前前端仅验收桌面浏览器（`1024–1920 px`），刷新清空内存会话，不含移动端适配、登录与持久化历史列表，均为第一版既定边界。
