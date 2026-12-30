# Agentic Search 单版本合一重构与 V1 清理交接（2026-12-30）

**交接日期** 2026-12-30　｜　**工作目录** `F:\AgenticSearch`　｜　**承接基线** [2026-12-29-v2-evaluation-revision-handoff.md](2026-12-29-v2-evaluation-revision-handoff.md)

本次迭代将仓库中并存的 **V1（北京漫游，单城 31 篇 + 纯 BM25）** 与 **V2（生活漫游，四垂类 4,251 篇 + 三级标签路由 + BGE 混合检索 + 事实核验 + 100 题问答评测）** 彻底合并为单一版本系统，去除了源码、配置、CLI、前端与文档中的 V1/V2 双轨分裂，同时完整保留了本地已构建索引、冻结题库、历史评测批次以及工作区既有的 8 项本地质量优化。

> **Git 与基线说明**：当前仓库已关联远端 `https://github.com/mushjim/AgenticSearch.git`（单 `main` 分支）。本次所有改动均保存在本地工作区，**尚未执行 `git commit` 或 `git push`**，待复核确认后再统一提交。本地 `.gitignore` 忽略目录 `data/corpus_v2/`、`runs/v2/` 及冻结题库 `data/eval_v2/v2-qa-100-v1/` 均保持原路径不动，未覆写任何历史数据或评测批次。

---

## 1. 核心背景与已确认决策

1. **V1 知识库覆盖核验**：直接比对本地 V1/V2 语料确认，V1 的 **31 篇**北京旅游帖 **31/31（100%）** 已全部包含在当前 4,251 篇四垂类社区库中（全库含「北京」帖子 108 篇，其中旅游垂类 69 篇）；V1 精选库 9 篇中有 7 篇也在当前 1,052 篇精选库中，其余 2 篇可在双路检索的社区路召回。无需迁移帖子数据。
2. **合并边界**：彻底合一为单一系统，将 V1 建库脚本里仍在复用的快照下载与文本清洗/互动分工具函数收编进统一脚本，删除所有 V1 专属代码、配置、旧评测、旧文档与 `profile=v1/v2` 分支切换。
3. **去 `_v2` 命名与数据兼容策略**：
   - **对外可见层全部去 `_v2` 化**：源码文件、配置、测试、CLI 命令、环境变量首选名与使用指南均去掉 `_v2` / `v2` 后缀。
   - **底层数据与账本保持向后兼容**：本地索引目录 `data/corpus_v2/`（含清单内的 `taxonomy_v2.json`、`router_v2.npz`）、冻结题库 `data/eval_v2/v2-qa-100-v1/`、历史运行目录 `runs/v2/`，以及 `llm.py` / `evaluation/` 中写入用量账本与 `PROMPT_VERSIONS` 指纹的内部阶段名（`facts_v2`、`verify_v2`、`compose_v2`、`compose_continuation_v2`、`judge_v2`、`review_blind_v2`、`arbitrate_v2`、`benchmark_audit_v2`、`review_v2`）保持原样，避免重建索引或破坏既有 `formal-20261227-rev2` 批次校验。
4. **保留既有 8 项未提交质量优化**：一并纳入本次重构基础，包含 `facts_v2` 提升 `max_tokens=3000` 与结构容错规范化 `_facts_v2_payload`、`_format_validation_error`、`finish_reason == "length"` 捕获与 `JSONDecodeError` 重试提示、`PLAN_V2`/`CHECK_V2` 澄清触发增强、`ATTR_STOP` 属性停用词补充、`realtime_notice` 文案润色、`api.py` `last_err` 日志及对应单测。

---

## 2. 变更清单与入口映射

### 2.1 新旧入口与文件映射

| 类别 | 改造前（旧路径 / 命令） | 改造后（统一路径 / 命令） | 说明 |
| --- | --- | --- | --- |
| 语料配置 | `config/corpus.json` + `config/corpus_v2.json` | [config/corpus.json](../../config/corpus.json) | 合并下载坐标（`dataset`/`revision`）与四垂类全部参数；删除 `corpus_v2.json` 及 V1 城市别名 |
| 评测配置 | `config/evaluation_v2.json` | [config/evaluation.json](../../config/evaluation.json) | 去 `_v2` 命名，保持与冻结题库及历史运行清单兼容 |
| 检索用例 | `config/retrieval_cases_v2.json` | [config/retrieval_cases.json](../../config/retrieval_cases.json) | 去 `_v2` 命名 |
| 语料脚本 | `backend/scripts/build_corpus.py` + `build_corpus_v2.py` | [backend/scripts/build_corpus.py](../../backend/scripts/build_corpus.py) | 收编下载/清洗/互动分函数与四垂类构建逻辑，支持 `--download` |
| 完整建库 | `backend/app/build_v2.py`（`build-v2`） | [backend/app/build.py](../../backend/app/build.py)（`python -m backend.app build`） | 新增 `--download`，移除 `--profile` |
| 检索专项评测 | `backend/app/eval_v2.py` | [backend/app/eval_retrieval.py](../../backend/app/eval_retrieval.py) | 专名误召回压测改为「无门控社区 vs 启用门控双路」，解除对 V1 语料的依赖 |
| 问答评测包 | `backend/app/evaluation_v2/` | [backend/app/evaluation/](../../backend/app/evaluation/__main__.py) | `python -m backend.app.evaluation <validate\|offline\|benchmark\|run\|review\|report>` |
| 延迟评测脚本 | `backend/scripts/eval_latency_v2.py` | [backend/scripts/eval_latency.py](../../backend/scripts/eval_latency.py) | 使用统一 `Corpus()` 与 `load_bundle()` |
| 使用指南 | `docs/V2_RETRIEVAL.md`、`docs/v2-evaluation-guide.md` | [docs/retrieval-guide.md](../retrieval-guide.md)、[docs/evaluation-guide.md](../evaluation-guide.md) | 同步更新全部 CLI 与配置路径 |
| 环境变量 | `AGENTIC_SEARCH_PROFILE=v2`、`AGENTIC_V2_*` | 无需 `PROFILE`；延迟开关优先 `AGENTIC_LATENCY_*` | 向下兼容读取旧 `AGENTIC_V2_*` 变量 |

### 2.2 核心代码重构明细

| 模块 | 关键改动 |
| --- | --- |
| [schemas.py](../../backend/app/schemas.py) & [store.py](../../backend/app/store.py) | 移除 `DEFAULT_PROFILE`、`active_profile`、V1 `CORPUS`/`RUNS`/`TREE`/`LEAVES`/`TestCase` 及 V1 `curate()`/`load_pool()`；统一 `CORPUS_DIR = ROOT / "data/corpus_v2"`、`RUNS_DIR = ROOT / "runs/v2"`、`INDEX_FILES` 与 `load_bundle()`；`Corpus()` 拒绝旧版 `profile == "v1"` 清单并兼容 `profile == "v2"` 或省略字段。 |
| [retrieval.py](../../backend/app/retrieval.py)、[hybrid.py](../../backend/app/hybrid.py)、[router.py](../../backend/app/router.py)、[taxonomy_builder.py](../../backend/app/taxonomy_builder.py) | 删除 V1 纯 BM25 `Index` 类与 `Retriever` 的 V1 分支，统一委托 `HybridSearch`；`tokenizer()` 不再读取已删的北京 `places`；`CFG` 导入切至 `backend.scripts.build_corpus`。 |
| [prompts.py](../../backend/app/prompts.py)、[llm.py](../../backend/app/llm.py)、[grounding.py](../../backend/app/grounding.py)、[offline.py](../../backend/app/offline.py) | 删除 6 段 V1 北京提示词（`COMMON`/`REVIEW`/`PLAN`/`CHECK`/`ANSWER`/`JUDGE`）、`DeepSeek.answer()` V1 流式入口与全部 V1 北京规则推理；`Offline.model` 统一为 `local-rules`；完整保留既有 8 项本地优化。 |
| [agent.py](../../backend/app/agent.py)、[api.py](../../backend/app/api.py)、[__main__.py](../../backend/app/__main__.py)、[latency.py](../../backend/app/latency.py) | 移除 `profile` 字段、参数与 `outside` 北京单城分支；`/api/health` 直接返回四垂类统计与 `taxonomy`；CLI 统一为 `build` / `review` / `route` / `search` / `ask` / `demo`；`LatencyFlags` 优先读取 `AGENTIC_LATENCY_*` 并回退兼容 `AGENTIC_V2_*`。 |
| [web/src/](../../web/src/App.tsx) | 清理 `index.html`、`App.tsx`、`Header.tsx`、`HomeView.tsx`、`Composer.tsx`、`AnswerView.tsx`、`SourcePanel.tsx`、`useSearchStream.ts`、`searchState.ts`、`types/search.ts` 中全部 `profile` 判断和「北京漫游」分支，统一展示 **生活漫游**。 |
| [backend/tests/](../../backend/tests/) & [web/src/__tests__/](../../web/src/__tests__/) | 删除 3 个 V1 专属后端测试（`test_corpus.py`、`test_eval.py`、`test_agent.py`）；重构 [test_api.py](../../backend/tests/test_api.py) 使用内存四垂类夹具；7 个原 `test_*v2*.py` 重命名为 `test_pipeline.py`、`test_grounding.py`、`test_latency.py` 及 4 个 `test_evaluation_*.py`；前端 [sse_and_citations.test.ts](../../web/src/__tests__/sse_and_citations.test.ts) 移除对 gitignored `runs/part2/` 的读取依赖，改为完全自包含夹具。 |

### 2.3 已删除的 V1 遗留文件
- **配置（3 个）**：`config/taxonomy.json`、`config/destinations.csv`、`config/benchmark.json`
- **后端代码（1 个）**：`backend/app/eval.py`
- **后端测试（3 个）**：`backend/tests/test_corpus.py`、`backend/tests/test_eval.py`、`backend/tests/test_agent.py`
- **文档（9 个）**：`docs/V1_COMPLETE_HANDOFF.md`、`docs/DEVELOPMENT_HANDOFF.md`、`docs/part2.md`、`docs/part3.md`、`docs/plan/01-corpus.md`、`docs/plan/02-agent.md`、`docs/plan/03-frontend-design.md`、`docs/plan/03-web.md`、`docs/plan/04-evaluation.md`

---

## 3. 验收与回归结果

在项目根目录 `F:\AgenticSearch` 离线环境（未设置任何 `AGENTIC_SEARCH_PROFILE` 环境变量，`AGENTIC_SEARCH_LIVE=0`）完成以下全量验证：

| 验证项 | 命令 | 结果 |
| --- | --- | --- |
| 依赖一致性 | `.\.venv\Scripts\python.exe -m pip check` | 通过（`No broken requirements found.`） |
| 后端全量单测 | `.\.venv\Scripts\python.exe -m unittest discover -s backend/tests -v` | **69 / 69 通过**（28.38s） |
| 前端类型检查 | `npm.cmd --prefix web run typecheck` | 通过（0 错误） |
| 前端单测 | `npm.cmd --prefix web run test` | **16 / 16 通过**（2 个测试文件，自包含无本地 `runs/` 依赖） |
| 前端生产构建 | `npm.cmd --prefix web run build` | 通过（`web/dist/` 已重建：`index.html`、`index-B3ZNfO84.js`、`index-C_WA2l8C.css`） |
| 默认 CLI 冒烟 | `route "带娃去上海迪士尼吃什么"`、`search "黄皮怎么选粉色口红？" --mode dual`、`ask "地坛公园到五道营胡同怎么走？"` | 通过（无需 profile 开关，北京问题直接命中原 citywalk 攻略帖 `[1]`） |
| 既有冻结题库与正式批次校验 | `python -m backend.app.evaluation validate --benchmark-dir data/eval_v2/v2-qa-100-v1 --require-full-100 --check-corpus --run-dir runs/v2/qa_eval/formal-20261227-rev2` | 通过（100 题、400 轨迹与评分校验一致） |
| 离线合成评测冒烟 | `python -m backend.app.evaluation offline --run-id smoke-unified --synthetic-count 4`（临时目录运行后已清理） | 通过（48/48 调度、答题、评分与报告生成成功） |
| FastAPI 探活 | `GET /api/health` 与 `GET /` | `200 OK`，`ready=true`，`counts={community: 4251, curated: 1052}`，`taxonomy={l1: 4, l2: 17, l3: 66}`，首页 `Cache-Control: no-cache` 且标题含「生活漫游」 |
| 残留引用扫描 | 全仓库扫描 `evaluation_v2`、`build_corpus_v2`、`build_v2`、`eval_v2`、`eval_latency_v2`、`load_v2_bundle`、`corpus_v2.json`、`AGENTIC_SEARCH_PROFILE`、`北京漫游` | 零失效残留（仅留刻意保留的 `data/eval_v2` 路径及前端防回归负断言） |

---

## 4. 后续接手注意点与待办

1. **Git 提交与推送**：当前改动仍在本地工作区未提交，审阅 `git status` / `git diff` 确认后执行提交并推送到 `origin/main` 即可更新 GitHub 展示。
2. **评测侧既有限制未变**：`formal-20261227-rev2` 仍处于 400 条消融完成状态，C 组 800 条采样、21 条 AI 复审队列及二次审查提到的模拟审核隔离/终判校验问题仍沿用 [2026-12-29 交接](2026-12-29-v2-evaluation-revision-handoff.md) 与 [README.md](../../README.md) 中的既有说明，本次重构未变更评测业务口径。
3. **常用启动与回归命令（新版）**：
   ```powershell
   Set-Location -LiteralPath 'F:\AgenticSearch'
   $env:PYTHONUTF8 = '1'
   $env:AGENTIC_SEARCH_LIVE = '0'
   $py = '.\.venv\Scripts\python.exe'

   # 启动网页服务（如需在线 DeepSeek，将 AGENTIC_SEARCH_LIVE 设为 '1'）
   & $py -m uvicorn backend.app.api:app --host 127.0.0.1 --port 8000

   # 全量回归
   & $py -m pip check
   & $py -m unittest discover -s backend/tests -v
   npm.cmd --prefix web run typecheck
   npm.cmd --prefix web run test
   npm.cmd --prefix web run build
   ```
