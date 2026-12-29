# Agentic Search V2 评测修订落地、TTFT 展示与 400 条在线消融交接（2026-12-29）

**交接日期** 2026-12-29　｜　**工作目录** `F:\AgenticSearch`　｜　**承接基线** [2026-12-27-v2-evaluation-handoff.md](2026-12-27-v2-evaluation-handoff.md)　｜　**实施依据** [v2-evaluation-revision-plan.md](../plan/v2-evaluation-revision-plan.md)

本次迭代按修改意见书完成了八项核心修订（`P1-01`–`P1-03`、`P2-01`–`P2-05`）、全 AI 盲审复评与仲裁闭环、双侧精确 McNemar 检验以及**问题平均 TTFT（首字/首段响应耗时）**主表展示，并完成了离线全量回归（`97/97` 通过）与新版 400 条在线消融实测（`formal-20261227-rev2`）。

> **保留基线说明**：历史运行目录 `runs/v2/qa_eval/formal-20261227/`、`runs/v2/qa_eval/formal-20261227-v2/`（含其非破坏性新口径对照目录 `report_rev2/`）及冻结题库 `data/eval_v2/v2-qa-100-v1/` 均完整保留，未覆盖原始记录。本机未初始化 Git 仓库，所有代码改动均直接在工作区生效。

---

## 1. 当前交付状态总览

| 模块 / 阶段 | 状态 | 核心产物与验证结论 |
| --- | --- | --- |
| 修改意见书八项修订（`P1-01`–`P2-05`） | **已完成** | 稳定 `rev-<16hex>` 复核 ID、统一程序计分入口、逐条争议与 60 抽查核销发布门控、D 组原生单查询规划/补查提示词、证据链失败归因、逐请求预留与 `usage_dispatch.jsonl` 对账、续跑全任务集校验、题库 AI 审核证据冻结。 |
| 平均 TTFT 展示与 McNemar 统计 | **已完成** | `summary.csv` / `report.md` / CLI 输出全面展示每组 **平均 TTFT(ms)**、**P50 / P95 TTFT(ms)**，并与完整答题等待、含裁判总耗时分列；`paired.csv` / `report.md` 纳入双侧精确 McNemar `p` 值。 |
| 全量离线测试与旧批非破坏重算 | **已验收** | 全量后端测试 **97/97 通过**（含新增 `test_evaluation_v2_revision_fixes.py`）；在 `formal-20261227-v2/report_rev2/` 生成新口径对比报告与 35 条归因差异表 [attribution_diff.csv](../../runs/v2/qa_eval/formal-20261227-v2/report_rev2/attribution_diff.csv)。 |
| 新版 400 条在线消融（`formal-20261227-rev2`） | **已完成** | 400/400 问答轨迹全部成功，终判 `pass=183 / fail=212 / needs_review=1 / score_error=4`；实耗 **6.7867 CNY**（预算上限 15.0 CNY，未知计费 `0`）；D 组事后截断从 **47/100 降至 0/100**。 |
| 4 条裁判异常重评 & 21 条 AI 复审队列 | **待授权执行** | 已生成冻结复审计划 [review_plan.jsonl](../../runs/v2/qa_eval/formal-20261227-rev2/review_plan.jsonl)（1 条争议 `rev-b3df9b41ad196d49` + 20 条消融分层随机抽查）；尚未调用线上复审 API。 |
| C 组 800 条独立采样 & 题库新版 AI 审核 | **未执行（待授权）** | `formal-20261227-rev2/tasks.jsonl` 已预留完整 1,200 槽位；`v2-qa-100-v1` 仍为旧版冻结清单（`publish_ready` 准确拦截并提示需新版 AI 审核重冻结）。 |

---

## 2. 八项修订与新增能力对照表

| 编号 | 核心改动 | 涉及文件 | 实测验收证据 |
| --- | --- | --- | --- |
| **P1-01** | 取消按行号生成的 `REV-0001` 与手填 CSV 导入终判；改为基于五字段主键 `(run_id, batch, task_id, arm, sample_index)` 的稳定 `rev-<16hex>`，并绑定答卷/证据/初评/题面/细则/提示词指纹；复审队列冻结于 `review_plan.jsonl`，回执追加写入 `ai_reviews.jsonl` 与 `adjudications.jsonl`；同版本重复运行不重复计费，错配/篡改回执一律拒收。 | `contracts.py`、`review.py`、`__main__.py` | 单测验证增补 800 采样后原 ID 不变、内容篡改拒收；`formal-20261227-rev2` 稳定生成 21 条 `rev-*` 队列。 |
| **P1-02** | 初评、AI 盲审复评、AI 仲裁统一走唯一程序计分入口 `compute_score_from_semantic()`，由程序强制执行 P0 否决归零与 `>= 80` 通过门槛，杜绝绕过规则直接录入终判。 | `scoring.py`、`review.py` | 单测验证 15 分或 P0 违规无法被任何复审/仲裁结果记为 `pass`。 |
| **P1-03** | 发布门控（`publish_ready`）改为逐条核销 `review_plan.jsonl` 中全部争议任务 ID 与 60 条独立无争议随机抽查 ID，并校验题库新版 AI 审核冻结状态、缺失/未决（`needs_review`/`unresolved`）/异常记录数。 | `review.py`、`metrics.py`、`report.py` | `formal-20261227-rev2` 报告准确列出 8 项未满足项（含具体 `missing_dispute_ids` 与 `error_keys`），标记 `publish_ready: false`。 |
| **P2-01** | 新增 D 组原生单查询提示词 `PLAN_V2_SINGLE_QUERY`、`CHECK_V2_SINGLE_QUERY`（纳入 `PROMPT_VERSIONS`），当 `max_queries_per_round == 1` 时自动路由并在 `stage_timings["query_plan_trace"]` 完整记录每轮 `planned/executed/dropped_queries`。 | `prompts.py`、`llm.py`、`agent.py` | 在线 400 题实测 D 组截断率由 **47/100 降至 0/100**（0/116 轮发生 `dropped_queries`）。 |
| **P2-02** | `infer_failure_attribution()` 改为证据链驱动：归因 `verify_false_drop` 前先核查最终回答是否已覆盖该事实；归因 `comprehension_or_compose` 前核查可见摘录是否真正覆盖核心证据片段；冲突题单侧缺失明确归因 `retrieval_miss`；证据不足记 `unattributed`。同时 `detect_batch_inconsistency_disputes()` 按检索过程区分合理 P1 差异。 | `scoring.py` | 旧批对照 [attribution_diff.csv](../../runs/v2/qa_eval/formal-20261227-v2/report_rev2/attribution_diff.csv) 中 `T12/A` 等 5 条 `verify_false_drop` 全部修正；新批 212 条失败中 `verify_false_drop = 0`。 |
| **P2-03** | `DeepSeek` 新增实例级 `request_budget_hook`，每次请求（含全部重试与裁判/复审调用）发出前先按最大输出保守预留费用并落盘 `usage_dispatch.jsonl`（`dispatched` → `settled`），超限前直接抛 `BudgetExceededError` 阻断；未知计费或崩溃未结算调用触发安全暂停。 | `llm.py`、`journal.py`、`runner.py` | `formal-20261227-rev2` 全程 2,348 次调用 `dispatched=2348 / settled=2348`（100% 闭环），`unknown_cost_calls=0`。 |
| **P2-04** | `RunManifest` 记录 `tasks_sha256`；续跑 `verify_for_resume()` 在修改任何清单字段前先执行 `validate_schedule`、比对 `tasks_sha256` 及重建全任务集合/顺序校验，拦截缺失、重复或篡改任务。 | `contracts.py`、`journal.py` | 单测验证任务删改、重复抵消及配置漂移均在落盘前被拒绝。 |
| **P2-05** | 题库程序审核（`program_audit.jsonl`）与追加式 AI 审核日志（`ai_audit.jsonl`）彻底分离；新增 `benchmark ai-audit`（全量 100 题初审 + 固定种子 20 题分层二审）与证据派生冻结 `freeze_benchmark_dir()`，取消人工抽查数量参数与签字确认。 | `contracts.py`、`prompts.py`、`benchmark.py`、`__main__.py` | 单测验证缺失原文定位、未完 20 题二审或版本漂移均阻止冻结。 |
| **TTFT + McNemar** | `metrics.py` 从轨迹 `first_delta_ms`（兼容 `stage_timings.first_answer_ms`）聚合 `avg_ttft_ms` / `p50_ttft_ms` / `p95_ttft_ms` 并显著展示于 `report.md`、`summary.csv` 与 CLI 返回；`paired.csv` 与 `report.md` 补充双侧精确二项 `mcnemar_exact_p(wins, losses)` 并规范探索性分群表述。 | `metrics.py`、`report.py`、`config/evaluation_v2.json` | 400 条在线轨迹 TTFT 覆盖率 100%，`report.md` 清晰区分平均 TTFT、完整等待与含裁判耗时。 |

### 本次修改/新增文件速查
- **核心链路**：[backend/app/prompts.py](../../backend/app/prompts.py)（新增 `PLAN_V2_SINGLE_QUERY`、`CHECK_V2_SINGLE_QUERY`、`REVIEW_BLIND_V2`、`ARBITRATE_V2`、`BENCHMARK_AUDIT_V2`，修正 `JUDGE_V2` 三档分值表述）、[backend/app/llm.py](../../backend/app/llm.py)、[backend/app/agent.py](../../backend/app/agent.py)
- **评测包与配置**：[config/evaluation_v2.json](../../config/evaluation_v2.json)、[contracts.py](../../backend/app/evaluation_v2/contracts.py)、[journal.py](../../backend/app/evaluation_v2/journal.py)、[runner.py](../../backend/app/evaluation_v2/runner.py)、[scoring.py](../../backend/app/evaluation_v2/scoring.py)、[review.py](../../backend/app/evaluation_v2/review.py)、[benchmark.py](../../backend/app/evaluation_v2/benchmark.py)、[metrics.py](../../backend/app/evaluation_v2/metrics.py)、[report.py](../../backend/app/evaluation_v2/report.py)、[__main__.py](../../backend/app/evaluation_v2/__main__.py)
- **测试与指南**：新增 [test_evaluation_v2_revision_fixes.py](../../backend/tests/test_evaluation_v2_revision_fixes.py)，更新既有 3 个 `test_evaluation_v2_*.py` 与 [docs/v2-evaluation-guide.md](../v2-evaluation-guide.md)

---

## 3. 新版 400 条在线消融结果（`formal-20261227-rev2`）

**运行条件**：`as_of=2026-12-27`、快照 `2026-09-03`、答题与盲评模型 `deepseek-flash`、消融全阶段温度 `0`、并发 `4`、关闭提前首段（`early_first_paragraph=false`）；总耗时 `14m0s`（832.4s），实际费用 **6.7867 CNY**（`ablation` 4.3559 / `judge` 2.1052 / `retry` 0.3255，未知计费 `0`）。

完整产物：[report.md](../../runs/v2/qa_eval/formal-20261227-rev2/report.md) · [summary.csv](../../runs/v2/qa_eval/formal-20261227-rev2/summary.csv) · [paired.csv](../../runs/v2/qa_eval/formal-20261227-rev2/paired.csv) · [failures.csv](../../runs/v2/qa_eval/formal-20261227-rev2/failures.csv) · [review_plan.jsonl](../../runs/v2/qa_eval/formal-20261227-rev2/review_plan.jsonl) · [usage.jsonl](../../runs/v2/qa_eval/formal-20261227-rev2/usage.jsonl)

### 3.1 消融主表（突出展示平均 TTFT 与 P50 / P95 TTFT）

> 注：因 `early_first_paragraph=false` 且 `compose_v2` 为非流式结构化成文，当前批次**平均 TTFT**（请求开始至首个非空 `answer_delta`）与完整答题等待时间数值基本一致；后续开启提前首段或流式成文时两者将自然分离。

| 组别 | 有效终判/计划 | 通过数 | 通过率 | P0 违规率 | 终判均分 | 平均轮数 | 平均工具调用 | **平均 TTFT (ms)** | **P50 / P95 TTFT (ms)** | 完整答题等待 (ms) | 含裁判总耗时 (ms) | 引用有效 / 支撑率 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| **A 仅社区** | 98 / 100 | 51 | 52.04% | 24.49% | 64.03 | 1.19 | 2.37 | **6457.1** | 6536.0 / 11524.6 | 6457.3 | 8383.8 | 100% / 95.87% |
| **B 仅精选** | 99 / 100 | 29 | 29.29% | 24.24% | 47.25 | 1.34 | 2.64 | **5387.9** | 5447.5 / 10420.4 | 5388.0 | 7374.1 | 100% / 94.09% |
| **C 双路并行** | 99 / 100 | 52 | 52.53% | 24.00% | 64.08 | 1.25 | 4.92 | **6549.9** | 6509.5 / 11862.6 | 6550.0 | 8691.3 | 100% / 95.35% |
| **D 双路单查询** | 99 / 100 | 51 | 51.52% | **19.19%** | 63.96 | **1.16** | **2.32** | **5871.6** | 6216.0 / 9997.0 | 5871.7 | 7821.0 | 100% / **97.65%** |

### 3.2 同题配对比较（双侧精确 McNemar 检验）

| 对比 | 有效配对 n | C 通过率 | 对照通过率 | 通过率差 (pp) | 95% CI (pp) | 胜 / 平 / 负 | McNemar 双侧 p | 同结果分数差 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **C − B** | 98 | 52.04% | 29.59% | **+22.45** | `[+12.24, +32.65]` | 26 / 68 / 4 | **0.0001** | +3.57 |
| **C − A** | 97 | 53.61% | 52.58% | +1.03 | `[-6.19, +8.25]` | 7 / 84 / 6 | 1.0000 | -1.16 |
| **C − D** | 98 | 52.04% | 52.04% | +0.00 | `[-8.16, +8.16]` | 8 / 82 / 8 | 1.0000 | -0.52 |

### 3.3 关键发现与跨批对照（`formal-20261227-rev2` vs `formal-20261227-v2/report_rev2`）

1. **双路 vs 仅精选（C − B）高度显著**：`+22.45 pp`（`p = 0.0001`）；探索性拆分下四领域点估计均为正（美食 +32.00 pp `p=0.0078`、美妆 +20.83 pp `p=0.125`、育儿 +20.00 pp `p=0.125`、旅游 +16.67 pp `p=0.2891`），`conflict` 场景 57.14% vs 0.00%（`p=0.0078`）。
2. **P2-01 消除 D 组截断偏差后的真实表现**：D 组事后截断从旧批 `47/100` 降至 **`0/100`**；无截断偏差下 `C − D` 配对通过率完全持平（`0.00 pp`，8 胜 8 负，`p = 1.0000`），而 D 组**平均 TTFT 快约 678 ms**（P95 快约 1,866 ms）、工具调用减半（2.32 vs 4.92）、P0 违规率最低（19.19%）、引用支撑率最高（97.65%）。
3. **P2-02 失败归因分布（212 条失败）**：`comprehension_or_compose` 82、`unattributed` 45、`query_decomposition` 32、`retrieval_miss` 30、`followup_or_stop_timing` 18、`citation_error` 5、`verify_false_drop` **0**（证据链门控消除了历史误归因）。
4. **通过率与延迟跨批波动说明**：本批四组通过率约 52%（旧批 `formal-20261227-v2` 约 59%），平均 TTFT 约 5.4–6.5s（旧批约 4.5–5.5s），主要受本次修正 `JUDGE_V2` 离散三档表述与线上 API 实时响应波动影响；由于 `JUDGE_V2` 提示词版本变更（`judge_v2: 86d74173cbba`），不同批次的分数不可直接混并。

---

## 4. 已知待办与异常诊断

1. **4 条 `score_error` 需诊断与重评**：`B11/A`、`B16/B`、`B17/A`、`T16/D` 均是**答题轨迹 `ok`、但 `judge_v2` 两次结构校验失败**（另有 6 条首次失败后自动重试恢复，共发生 134 次 `judge_v2` 重试）。原因为 `temperature=0` 下 `deepseek-flash` 对少数长证据样本反复输出不合法的离散分值或 JSON 结构；后续可考虑在 `judge_v2` 的第 2 次校验纠偏提示中显式回显上一轮解析错误字段或记录原始失败文本便于排障。
2. **1 条 `needs_review` 争议与 20 条随机抽查待跑 AI 复审**：`review_plan.jsonl` 已锁定 21 条任务（含 `T18/C` 对应 `rev-b3df9b41ad196d49`）。
3. **正式发布门槛（`publish_ready: false`）未满足项**：
   - 题库 `v2-qa-100-v1` 为旧版冻结格式，尚未跑新版 `benchmark ai-audit --live` 重冻结；
   - 消融 4 条 `score_error` 与 1 条 `needs_review` 尚未闭环；
   - C 组 800 条独立采样（`sampling`）尚未运行，故暂缺 `pass@k`、四级稳定性与 40 条采样随机 AI 复审。
4. **Windows 沙箱提示**：本机默认沙箱阻止访问外网 `api.deepseek.com`，执行任何 `--live` 命令需在允许网络的环境下运行；所有 `validate`、`offline`、`review plan/status`、`report` 与 `unittest` 均在纯离线零网络环境下运行。

---

## 5. 后续衔接命令

### 5.1 离线回归验收（零费用）

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s backend/tests -v
```

### 5.2 续跑补评 4 条 `score_error` 并执行 21 条全 AI 盲审/仲裁（预计约 0.3–0.6 CNY）

```powershell
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 run --run-id formal-20261227-rev2 --benchmark-dir data/eval_v2/v2-qa-100-v1 --batches ablation --live --budget-limit-cny 15.0 --concurrency 4 --resume
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 review run --run-dir runs/v2/qa_eval/formal-20261227-rev2 --benchmark-dir data/eval_v2/v2-qa-100-v1 --live --budget-limit-cny 2.0 --concurrency 4
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 report --run-dir runs/v2/qa_eval/formal-20261227-rev2 --benchmark-dir data/eval_v2/v2-qa-100-v1
```

### 5.3 续跑 C 组 800 条独立采样（同一批次，预计约 13–15 CNY）

```powershell
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 run --run-id formal-20261227-rev2 --benchmark-dir data/eval_v2/v2-qa-100-v1 --batches sampling --live --budget-limit-cny 25.0 --concurrency 4 --progress-every 10 --resume
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 review plan --run-dir runs/v2/qa_eval/formal-20261227-rev2 --benchmark-dir data/eval_v2/v2-qa-100-v1
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 review run --run-dir runs/v2/qa_eval/formal-20261227-rev2 --benchmark-dir data/eval_v2/v2-qa-100-v1 --live --budget-limit-cny 3.0 --concurrency 4
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 report --run-dir runs/v2/qa_eval/formal-20261227-rev2 --benchmark-dir data/eval_v2/v2-qa-100-v1
```

### 5.4 新版题库全 AI 审核与证据冻结（如需满足正式发布门槛）

```powershell
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 benchmark ai-audit --benchmark-dir data/eval_v2/v2-qa-100-v1 --live --budget-limit-cny 2.0 --concurrency 4
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 benchmark freeze --benchmark-dir data/eval_v2/v2-qa-100-v1
```
