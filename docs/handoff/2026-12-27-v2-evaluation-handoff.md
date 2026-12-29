# Agentic Search V2 正式问答评测系统实现、题库冻结与 400 条消融交接（2026-12-27）

**交接日期** 2026-12-27　｜　**工作目录** `F:\AgenticSearch`　｜　**承接基线** [2026-12-26-v2-latency-review-fixes.md](2026-12-26-v2-latency-review-fixes.md)　｜　**实施依据** [v2-evaluation-plan.md](../plan/v2-evaluation-plan.md)、[v2-evaluation-development-plan.md](../plan/v2-evaluation-development-plan.md)

本次迭代按两份 V2 评测规划文档完成了以下全部工作：
1. **阶段 1–4 工程实现与离线验收**：无破坏扩展核心链路并新建独立评测包 `backend/app/evaluation_v2/`、非敏感配置 `config/evaluation_v2.json`、操作指南 [v2-evaluation-guide.md](../v2-evaluation-guide.md) 及 3 组离线测试，全量后端回归 `88/88` 通过。
2. **阶段 5 正式 100 题库构建、审核与冻结**：从 V2 全库（4,251 社区帖 / 1,052 精选帖）生成并审核冻结 `data/eval_v2/v2-qa-100-v1/`（100 题四领域精确配额、0 错误、0 警告、0 历史重复、20 题人工抽查确认冻结）。
3. **阶段 6 首轮 400 条在线消融与修复复测**：先跑首轮 400 条消融（`formal-20261227`）定位出两类纯结构校验瓶颈（61 条异常、零网络故障），完成针对性修复后以新批次 `formal-20261227-v2` 重跑干净的 **400 条消融**，异常率降至 **0.00%（0/400）**，实耗 **6.92 CNY**，并导出盲评人工复核表 `review.csv`。

> **保留基线说明**：旧入口 `backend/app/eval.py`（V1 20 题）与 `backend/app/eval_v2.py`（V2 检索专项）、语料索引 `data/corpus_v2/` 及历史评测目录 `runs/part4/`、`runs/v2/latency-*`、`runs/v2/live-*` 均未改动。本机未初始化 Git 仓库，所有代码改动均直接在工作区生效。

---

## 1. 当前交付状态总览

| 阶段 | 状态 | 核心产物 / 结论 |
| --- | --- | --- |
| 阶段 1–4 评测系统与离线验收 | **已完成** | `backend/app/evaluation_v2/`、`config/evaluation_v2.json`、`docs/v2-evaluation-guide.md`、`backend/tests/test_evaluation_v2_*.py`；全量后端回归 **88/88 通过**，真实索引离线冒烟通过。 |
| 阶段 5 正式 100 题库 | **已冻结** | `data/eval_v2/v2-qa-100-v1/`（`frozen: true`, `is_synthetic: false`）；100 题（每领域 25 题，场景 32/28/16/12/12，来源 48/28/12/12），51/76 证据题覆盖社区独有帖，全量程序+AI 复核 0 错误 0 警告，20 题人工抽查确认冻结。 |
| 阶段 6 在线消融（400 条） | **已完成（干净版）** | `runs/v2/qa_eval/formal-20261227-v2/`（[report.md](../../runs/v2/qa_eval/formal-20261227-v2/report.md)）；400/400 答题与裁判全部成功（`err=0`），耗时 `10m54s`，实耗 **6.92 CNY**（预算上限 15.0 CNY，未知计费 0）。首轮试跑 `formal-20261227/` 保留作对照记录。 |
| 阶段 6 在线采样（800 条） | **未执行（待授权）** | `formal-20261227-v2/tasks.jsonl` 已预留完整 1,200 个任务位（400 消融 + 800 采样），如需续跑可直接 `--resume --batches sampling`（预计约 13–14 CNY、约 22 分钟）。 |
| 阶段 7 人工终判与发布 | **待复核** | 已导出消融盲评复核表 [review.csv](../../runs/v2/qa_eval/formal-20261227-v2/review.csv)（34 行 = 14 争议项 + 4 组×5 条随机抽查），6 条 `needs_review` 待人工裁决。 |

---

## 2. 本次修改与新增文件清单

### 2.1 核心链路无破坏扩展（实例级传参，不改 Web 默认行为）

| 文件 | 核心改动 |
| --- | --- |
| [backend/app/freshness.py](../../backend/app/freshness.py) | `request_dates()` 增加可选参数 `as_of`，支持固定评测日期以确保跨天断点续跑口径一致；省略时保持 `date.today()`。 |
| [backend/app/prompts.py](../../backend/app/prompts.py) | 1. 新增独立盲审裁判提示词 `JUDGE_V2` 并纳入 `PROMPT_VERSIONS["judge_v2"]`。<br>2. 在 `ANSWER_V2` 明确 `facts` 最多 16 条、`missing` 最多 8 项的条数约束。<br>3. 在 `JUDGE_V2` 明确禁止输出 `15 / 18 / 7.5 / 8 / 4 / 3` 等非三档中间值。 |
| [backend/app/llm.py](../../backend/app/llm.py) | 1. `DeepSeek.__init__` / `configured()` 新增实例级 `stage_temperatures`、`network_retries` 与可选 `model`，在 `usage` 中记录实际发送的 `temperature`。<br>2. 注册 `judge_v2` 阶段并使其使用独立系统提示词（不混入答题侧 `COMMON_V2`）。 |
| [backend/app/grounding.py](../../backend/app/grounding.py) | 1. 拆分 `Fact.local_support_reason()` 提供本地过滤原因。<br>2. `verified_facts_events()` 新增可选 `include_eval_diagnostics=False`，仅在评测模式返回核验前后事实标识、本地/语义拒收明细与回退成文标记，保持前端 SSE 协议不变。<br>3. 放宽多条件复杂题的事实容量：`Draft.facts` 上限 `10 → 20`、`Draft.missing` 上限 `6 → 12`、`Fact.quotes` 上限 `3 → 5`、`ContinuationSegment.fact_ids` 上限 `10 → 20`。 |
| [backend/app/agent.py](../../backend/app/agent.py) | `Agent.__init__` 新增实例级 `as_of`、`max_queries_per_round`（D 组首轮与补查均强制单子查询，仍保留双工具并行）与 `eval_diagnostics`。 |
| [backend/app/schemas.py](../../backend/app/schemas.py) | `JudgeScore.discrete_scores` 改为一次性汇总报告所有非法分项，避免多字段同时出现中间分时耗尽校验重试。 |

### 2.2 新增 V2 正式评测包、配置与文档

| 文件 | 职责说明 |
| --- | --- |
| [config/evaluation_v2.json](../../config/evaluation_v2.json) | 非敏感配置：四组 A/B/C/D 工具白名单与单查询/精选边界规则、消融（全 0）与采样（`plan/check/compose_v2=0.7`、`facts_v2=0.3`、`verify_v2/judge_v2=0`）温度、100 题配额、检索预算、DeepSeek 单价与强模型复测默认关闭开关。 |
| [backend/app/evaluation_v2/contracts.py](../../backend/app/evaluation_v2/contracts.py) | Pydantic 严格契约（`QuestionRecord`、`RubricRecord`、`BenchmarkManifest`、`TaskKey`、`RunManifest`、`TrajectoryRecord`、`ScoreRecord`、`AdjudicationRecord`、`UsageLedgerEntry`）、答题载荷隔离校验及代码/提示词/配置/语料/题库指纹。 |
| [backend/app/evaluation_v2/schedule.py](../../backend/app/evaluation_v2/schedule.py) | 五项联合唯一主键 `(run_id, batch, task_id, arm, sample_index)` 调度器：消融 400 条按题轮换四组顺序，采样 800 条按轮次打散，保证 `ablation/C/s1` 与 `sampling/C/s1` 严格分离。 |
| [backend/app/evaluation_v2/journal.py](../../backend/app/evaluation_v2/journal.py) | 追加式检查点、目录冲突与指纹漂移拦截、分账账本 `usage.jsonl`（区分 `ablation`/`sampling`/`judge`/`retry` 等及未知用量）、`BudgetGuard`（费用上限、缺失计费暂停、连续基础设施异常熔断）与运行前费用区间估算。 |
| [backend/app/evaluation_v2/runner.py](../../backend/app/evaluation_v2/runner.py) | 四组与分阶段温度执行、受控并发（`--concurrency` + 锁保护预算与落盘）、答题与裁判独立检查点、断点续跑与 `MockV2Transport` 零网络协议级模拟器。 |
| [backend/app/evaluation_v2/scoring.py](../../backend/app/evaluation_v2/scoring.py) | RaR 三层十维计分、工具/预算/V2 叶标签/B 组精选边界/D 组单查询程序校验、分离参考帖与真实可见证据的盲评载荷构建、P0 否决归零（保留原始分与分项）、争议检测（含同证据同答相反判分）与 8 类失败归因。 |
| [backend/app/evaluation_v2/review.py](../../backend/app/evaluation_v2/review.py) | 全部争议项 + 固定种子分层随机抽查（消融 4 组×5 条 + 采样 4 领域×10 条 = 60 条，缺额同批补抽不重计）、盲评 `review.csv` 导出/校验导入、非破坏性 `adjudications.jsonl` 重建终判，抽查一致率与争议改判率分列。 |
| [backend/app/evaluation_v2/metrics.py](../../backend/app/evaluation_v2/metrics.py) & [report.py](../../backend/app/evaluation_v2/report.py) | 消融汇总、同题配对 `C-A`/`C-B`/`C-D`（百分点差、按题号配对 Bootstrap 95% CI、胜平负、同结果分数差）、`pass@1/2/4/8`、四级稳定性（A/B/C/D 及 `incomplete` 隔离）、零引用显示「不适用」、`strong_retest_queue.json` 预留及全套 CSV / `report.md` 重建。 |
| [backend/app/evaluation_v2/benchmark.py](../../backend/app/evaluation_v2/benchmark.py) | 历史 79 题排重（`dev_cases` + V1 20 题 + V2 检索改写 + V2 在线 36 题）、100 题程序审核、20 题人工抽查抽取、冻结门控及仅供离线验收的合成题生成器。 |
| [backend/app/evaluation_v2/__main__.py](../../backend/app/evaluation_v2/__main__.py) | 统一 CLI 入口：`validate`、`offline`、`benchmark`、`run`、`review`、`report`（只读校验、离线模拟与报告重算严格零外部请求）。 |
| [docs/v2-evaluation-guide.md](../v2-evaluation-guide.md) | 评测包操作说明、常用命令与指标口径文档。 |

### 2.3 新增离线测试与正式题库

- 离线测试套件（3 个文件，11 项综合用例）：
  - [test_evaluation_v2_contracts_and_schedule.py](../../backend/tests/test_evaluation_v2_contracts_and_schedule.py)
  - [test_evaluation_v2_runner_and_budget.py](../../backend/tests/test_evaluation_v2_runner_and_budget.py)
  - [test_evaluation_v2_scoring_and_metrics.py](../../backend/tests/test_evaluation_v2_scoring_and_metrics.py)
- 冻结正式题库目录 `data/eval_v2/v2-qa-100-v1/`：
  - [manifest.json](../../data/eval_v2/v2-qa-100-v1/manifest.json)、[questions.jsonl](../../data/eval_v2/v2-qa-100-v1/questions.jsonl)、[rubrics.jsonl](../../data/eval_v2/v2-qa-100-v1/rubrics.jsonl)
  - [audit.csv](../../data/eval_v2/v2-qa-100-v1/audit.csv)、[ai_audit.jsonl](../../data/eval_v2/v2-qa-100-v1/ai_audit.jsonl)、[insufficient_verification.jsonl](../../data/eval_v2/v2-qa-100-v1/insufficient_verification.jsonl)、[exclusions.jsonl](../../data/eval_v2/v2-qa-100-v1/exclusions.jsonl)、[human_spotcheck_20.md](../../data/eval_v2/v2-qa-100-v1/human_spotcheck_20.md)

---

## 3. 测试与在线消融结果汇总

### 3.1 离线回归与流程验收（零外部请求）

- **全量后端单测**：`.\.venv\Scripts\python.exe -m unittest discover -s backend/tests -v` → **88 tests OK**（涵盖 V1/V2 原有 77 项回归 + 新增 11 项 `evaluation_v2` 测试，包含 1,200 槽位调度、A/B/C/D 策略边界、分阶段线缆级温度核验、跨天续跑、裁判超时单步重试、预算暂停与补额续跑、RaR 边界 79/80 与 P0 归零、pass@k 与四级边界、零引用「不适用」及人工改判重算）。
- **真实索引离线 CLI 冒烟**：在 V2 本地 BGE ONNX + HybridSearch 索引上运行 `offline --synthetic-count 4`（48 条完整消融+采样轨迹、复核表导出、模拟报告生成）→ 全部通过，零网络调用。
- **正式 100 题库审核与冻结校验**：`validate --benchmark-dir data/eval_v2/v2-qa-100-v1 --require-full-100 --check-corpus` → 100 题精确对齐（400 消融 + 800 采样 = 1,200 唯一任务），程序审核 0 错误 0 警告，16 道冲突题全部具备双方逐字引文，12 道资料不足题全部经全库 4,251 帖主词+别名核验，已冻结锁定 SHA-256。

### 3.2 在线 400 条消融两轮对比（发现瓶颈 → 修复清零）

| 指标 | 首轮 `formal-20261227`（修复前） | 复测 `formal-20261227-v2`（修复后） |
| --- | ---: | ---: |
| 计划 / 完成答题 / 完成裁判 | 400 / 400 / 339 | **400 / 400 / 400** |
| 答题结构校验异常（`facts_v2` 超长） | 33 | **0** |
| 裁判结构校验异常（`judge_v2` 中间分） | 28 | **0** |
| 异常总计 | 61（15.25%） | **0（0.00%）** |
| 待复核（`needs_review`） | 6 | 6 |
| 重试调用次数 / 重试费用 | 260 次 / 0.52 CNY | **54 次 / 0.11 CNY** |
| 总耗时（并发 4） | 12m32s | **10m54s** |
| 实际总费用（未知计费数） | 7.19 CNY（0） | **6.92 CNY（0）** |

### 3.3 干净版 400 条消融主表（`formal-20261227-v2`，`as_of=2026-12-27`，全阶段温度 0）

完整产物见 [report.md](../../runs/v2/qa_eval/formal-20261227-v2/report.md)、[summary.csv](../../runs/v2/qa_eval/formal-20261227-v2/summary.csv)、[paired.csv](../../runs/v2/qa_eval/formal-20261227-v2/paired.csv)、[failures.csv](../../runs/v2/qa_eval/formal-20261227-v2/failures.csv)。

| 组别 | 有效终判/计划 | 通过数 | 通过率 | P0 违规率 | P1 工具 | P1 检索 | P2 回答 | 终判均分 | 平均轮数 | 用户等待 (ms) | 含裁判总耗时 (ms) | 引用有效/支撑率 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| A 仅社区 | 99 / 100 | 58 | **58.59%** | 23.00% | 10.00 | 24.62 | 46.77 | 66.20 | 1.25 | 5,248.1 | 6,667.5 | 100% / 98.70% |
| B 仅精选 | 97 / 100 | 30 | **30.93%** | 30.00% | 10.00 | 17.80 | 35.17 | 46.12 | 1.30 | 4,521.5 | 5,851.2 | 100% / 93.23% |
| C 双路并行 | 99 / 100 | 59 | **59.60%** | 20.00% | 10.00 | 24.50 | 47.30 | 69.00 | **1.19** | 5,497.4 | 6,876.0 | 100% / 96.54% |
| D 双路单查询 | 99 / 100 | 59 | **59.60%** | **16.00%** | 10.00 | 23.52 | 45.77 | **69.03** | 1.28 | 4,942.0 | 6,316.6 | 100% / 98.25% |

> 四组有事实主张却无引用答卷数均为 `0`；待人工复核的 6 条记录为 `T03/B`、`T14/B`、`T16/B`、`T18/A`、`T18/C`、`B10/D`。

### 3.4 同题配对比较与关键结论（`paired.csv`）

| 对比 | 配对数 | C 通过率 | 对照通过率 | 通过率差 (pp) | 95% CI (pp) | 胜 / 平 / 负 | 同结果分数差 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **C − B**（双路 vs 仅精选） | 96 | 59.38% | 31.25% | **+28.12** | `[+18.75, +38.54]` | 29 / 65 / 2 | +4.58 |
| **C − A**（双路 vs 仅社区） | 99 | 59.60% | 58.59% | **+1.01** | `[-6.06, +8.08]` | 8 / 84 / 7 | +1.58 |
| **C − D**（并行 vs 单查询） | 98 | 59.18% | 60.20% | **-1.02** | `[-8.16, +6.12]` | 6 / 85 / 7 | +0.18 |

**核心诊断结论**：
1. **双路 vs 仅精选（C − B）**：四领域全面显著领先（+23.81 pp 至 +40.00 pp），冲突题优势高达 **+57.14 pp**（8 胜 0 负）。
2. **双路 vs 仅社区（C − A）呈明显场景分化**：信息冲突题 C 组显著领先 **+26.67 pp**（60.00% vs 33.33%，CI `[+6.67, +46.67]`，4 胜 0 负），美妆领域领先 **+12.00 pp**；但旅游领域落后 **-16.67 pp**（62.50% vs 79.17%，0 胜 4 负），提示在固定 4/6 篇总证据预算下，精选路在旅游细分多约束题上偶发挤占了社区路更贴合细节的原帖。
3. **并行拆解 vs 单查询（C − D）**：并行拆解减少了检索轮数（1.19 vs 1.28）并在资料不足题上领先 **+25.00 pp**（58.33% vs 33.33%，3 胜 0 负），但总体通过率与单查询基本持平（-1.02 pp），且在需要补查题上略低（-11.11 pp）并略增首轮耗时（5.50s vs 4.94s）。
4. **失败主因（188 条失败轨迹）**：理解或成文错误 107 条（56.9%）、待归因 32 条、查询拆解错误 20 条、补查/停止时机 13 条、漏召回 8 条、核验误删 5 条、引用错误 3 条。
5. **口径局限**：答题与盲评均使用 `deepseek-flash`，仍可能存在同模型偏好；B 组沿用全库近邻辅助路由；领域与配置异于 Final，不直接与 Final 的 58% 排名对比。

---

## 4. 后续衔接命令

1. **导入消融人工复核并重算报告（零费用）**：人工填写 [review.csv](../../runs/v2/qa_eval/formal-20261227-v2/review.csv)（34 行）后执行：

```powershell
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 review import --run-dir runs/v2/qa_eval/formal-20261227-v2 --reviewer human
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 report --run-dir runs/v2/qa_eval/formal-20261227-v2 --benchmark-dir data/eval_v2/v2-qa-100-v1
```

2. **如需补跑 800 条独立采样（同一批次 `formal-20261227-v2`，预计约 13–14 CNY、约 22 分钟）**：

```powershell
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 run --run-id formal-20261227-v2 --benchmark-dir data/eval_v2/v2-qa-100-v1 --batches sampling --live --budget-limit-cny 25.0 --concurrency 4 --progress-every 10 --resume
```

完成后再重新执行 `review export`（补抽采样 4 领域×10 条 = 40 条 + 全部争议项）、人工复核导入与 `report` 重算，即可获得完整 1,200 条轨迹的 `pass@1/2/4/8` 与四级稳定性正式发布报告。
