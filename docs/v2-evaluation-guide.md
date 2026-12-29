# Agentic Search V2 正式问答评测操作指南与指标定义

本文档对应 [V2 正式评测修改意见书](plan/v2-evaluation-revision-plan.md)、[V2 正式评测方案](plan/v2-evaluation-plan.md) 与 [V2 正式评测分阶段开发计划](plan/v2-evaluation-development-plan.md)。

**审核治理决定**：题库审核、20 题分层抽查、答卷盲审复评、争议仲裁与失败归因复查均由 **AI** 执行（温度 `0`，独立请求与上下文）；程序负责确定性校验、唯一终判计算、任务调度、逐请求原子记账与发布闭环拦截。取消手工填表导入与自报抽查数量参数。未决争议保留为 `unresolved` 并阻止发布。

## 1. 目录与数据产物

```text
config/evaluation_v2.json                   非敏感配置（组别、温度、配额、预算、单价）
backend/app/evaluation_v2/                  正式问答评测包
data/eval_v2/<version>/
  questions.jsonl  rubrics.jsonl  manifest.json
  program_audit.jsonl  ai_audit.jsonl  audit.csv  exclusions.jsonl
runs/v2/qa_eval/<run_id>/
  manifest.json  tasks.jsonl  usage.jsonl  usage_dispatch.jsonl
  ablation/  sampling/                      轨迹与初评（只追加）
  review_plan.jsonl  ai_reviews.jsonl  adjudications.jsonl  review_status.json
  review.csv                                只读查看表（稳定 review_id，不可导入终判）
  summary.csv  paired.csv  stability.csv  failures.csv  strong_retest_queue.json  report.md
```

## 2. 常用命令（默认离线，只读与重算零外部请求）

### 2.1 只读校验与费用区间估算

```powershell
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 validate --estimate-cost
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 validate --benchmark-dir data/eval_v2/v2-qa-100-v1 --require-full-100 --require-frozen --check-corpus
```

### 2.2 题库程序审核、全 AI 审核与基于日志的冻结

```powershell
# 1. 程序检查（写入 program_audit.jsonl，并基于现有 ai_audit.jsonl 派生只读 audit.csv，永不清空旧 AI 日志）
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 benchmark audit --benchmark-dir data/eval_v2/<version> --require-full-100

# 2. 运行题库 AI 初审（100 题）+ 20 题分层 AI 盲审复查（默认离线模拟；在线须显式 --live --budget-limit-cny）
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 benchmark ai-audit --benchmark-dir data/eval_v2/<version>

# 3. 冻结：完全从 program_audit 与 ai_audit.jsonl 派生校验，不接受自报数量或标志
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 benchmark freeze --benchmark-dir data/eval_v2/<version> --version <version>
```

### 2.3 正式批次执行与断点续跑

- 在线模式必须显式传入 `--live` 与 `--budget-limit-cny`，由 `PerRequestBudgetHook` 在**每一次实际模型请求（含校验重试与网络重试）派发前**按实际输入保守上界与输出上限原子预留；未知计费或超出上限时立即暂停派发。
- `--resume` 会先校验 `tasks_sha256` 及重建后的完整预期任务集合与顺序，再允许续跑或提升预算上限。

```powershell
# 执行消融 400 条（D 组采用单查询专用规划/补查提示词，同时保留越界截断审计）
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 run --run-id <run_id> --benchmark-dir data/eval_v2/<version> --batches ablation --schedule-batches ablation,sampling --as-of 2026-12-27 --live --budget-limit-cny <上限> --concurrency 4

# 断点续跑 800 条采样
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 run --run-id <run_id> --benchmark-dir data/eval_v2/<version> --batches sampling --live --budget-limit-cny <新上限> --concurrency 4 --resume
```

### 2.4 全 AI 盲审复评、仲裁与报告重算

```powershell
# 1. 规划并冻结应审队列（稳定 5 字段 review_id + 内容与初评指纹，只读预览可加 --dry-run）
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 review plan --run-dir runs/v2/qa_eval/<run_id> --benchmark-dir data/eval_v2/<version>

# 2. 执行 AI 盲审与必要时的 AI 仲裁（默认离线；在线须 --live --budget-limit-cny）
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 review run --run-dir runs/v2/qa_eval/<run_id> --benchmark-dir data/eval_v2/<version>

# 3. 逐项核查争议与 60 条随机复审闭环状态（零请求）
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 review status --run-dir runs/v2/qa_eval/<run_id> --benchmark-dir data/eval_v2/<version>

# 4. 重算全部报表与 report.md（支持 --output-dir 输出到独立版本目录，不覆盖历史报告）
.\.venv\Scripts\python.exe -m backend.app.evaluation_v2 report --run-dir runs/v2/qa_eval/<run_id> --benchmark-dir data/eval_v2/<version>
```

## 3. 核心指标与发布门控口径

| 指标 / 规则 | 口径说明 |
| --- | --- |
| 稳定复核 ID | `rev-<16hex>` 由 `(run_id, batch, task_id, arm, sample_index)` 派生，跨批次增删或重排永不错配，并绑定内容/初评/细则/提示词指纹 |
| 唯一计分入口 | 初评、盲审复评与仲裁共用 `compute_score_from_semantic`，程序重算 P1 工具 10 分、P1 检索 30 分、P2 回答 60 分与 P0 门控；确定性违规不可被 AI 覆盖，P0 失败归零并保留原始分项，P0 通过且 ≥ 80 分才通过 |
| **平均 TTFT (ms)** | 请求开始至首个非空 `answer_delta` 的时间均值（同步在 `summary.csv` 输出 `avg_ttft_ms` / `p50_ttft_ms` / `p95_ttft_ms`）；在 `early_first_paragraph=false` 且非流式结构化 `compose_v2` 下，TTFT 与完整答题等待一致，报告中单独说明 |
| 同题配对与 McNemar 检验 | 仅纳入双方均有二元终判的同题配对，输出百分点差、按题号 Bootstrap 95% CI、胜平负、**双侧精确 McNemar 检验 p 值**及同结果分数差；分领域/分场景标明探索性质 |
| 证据链失败归因 | 判定 `verify_false_drop` 须确认原文支持、核验被拒且最终答案未覆盖；判定 `comprehension_or_compose` 须确认可见摘录含关键证据片段；证据不足一律记 `unattributed` |
| 严格发布门控 | 要求题库通过 `ai-audit-v2` 冻结、1,200 完整任务集合匹配、400 消融 + 800 采样均有二元终判、100 题四级稳定性完整、全部争议逐项核销、60 条独立无争议随机复审闭环，且零缺失/零未决/零陈旧回执/零技术异常 |
