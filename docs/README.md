# 项目文档导航

从[项目 README](../README.md)查看整体介绍。运行和排查 V2 时，先看 V2 使用指南。查找某次改动的背景或验收记录时，按版本查阅交接文档。

## V2 使用指南

- [V2 四垂类检索与路由](V2_RETRIEVAL.md)涵盖构建、启动、检索、在线事实核验和专项评测命令。
- [V2 正式问答评测操作指南](v2-evaluation-guide.md)涵盖 `evaluation_v2` CLI 入口、题库全 AI 审核冻结、费用控制、AI 盲审复评/仲裁与指标（含平均 TTFT）口径。

## V2 开发计划

- [V2 正式评测第一轮修改意见书](plan/v2-evaluation-revision-plan.md)保留 2026-12-27 的全 AI 审核方案与八项修订要求，实施记录见 [2026-12-29 评测交接](handoff/2026-12-29-v2-evaluation-revision-handoff.md)。早期人工复核方案留作历史记录，后续修订以二次审查意见为准。
- [V2 耗时优化方案](V2_LATENCY_OPTIMIZATION_PLAN.md)记录耗时优化设计、实施顺序和验收指标（已实施，结果见 [2026-12-26 耗时优化交接](handoff/2026-12-26-v2-latency-optimization-handoff.md)）。
- [V2 正式评测方案](plan/v2-evaluation-plan.md)记录题库、对照组、评分、采样和失败归因（阶段 1–5 与 400 条消融已实施，结果见 [2026-12-27 正式评测交接](handoff/2026-12-27-v2-evaluation-handoff.md)）。[原在线版](https://chatgpt.com/space/page_20d65fd8123c8191b7cd043391ce4556)留作历史记录。
- [V2 正式评测开发计划](plan/v2-evaluation-development-plan.md)列出七个阶段的开发任务、产物、费用控制和验收清单。[原在线版](https://chatgpt.com/space/page_94f9732f4f9081919b7e77c14f32bb00)留作历史记录。

## V2 迭代记录

- [2026-12-29 V2 评测修订落地、TTFT 展示与 400 条在线消融交接](handoff/2026-12-29-v2-evaluation-revision-handoff.md)记录修改意见书八项修订（`P1-01`–`P2-05`）、全 AI 盲审复评与仲裁、平均 TTFT 展示、McNemar 精确检验、`97/97` 离线回归及新版 400 条在线消融结果（[formal-20261227-rev2 报告](../runs/v2/qa_eval/formal-20261227-rev2/report.md)）。
- [2026-12-27 V2 正式问答评测系统实现、题库冻结与 400 条消融交接](handoff/2026-12-27-v2-evaluation-handoff.md)记录阶段 1–4 评测包开发与离线验收、阶段 5 正式 100 题库冻结（`v2-qa-100-v1`）、`facts_v2`/`judge_v2` 校验修复，以及零异常 400 条在线消融结果（[formal-20261227-v2 报告](../runs/v2/qa_eval/formal-20261227-v2/report.md)）。

- [2026-12-26 V2 耗时优化复核与修复记录](handoff/2026-12-26-v2-latency-review-fixes.md)记录续写事实关系校验、提前首段收紧与 P2 缺口恢复、取消费用上界与运行时预算保护的修复及在线复测验收。
- [2026-12-26 V2 耗时优化实施与在线测试交接](handoff/2026-12-26-v2-latency-optimization-handoff.md)记录开关与可观测性、连接池与查询分析复用、两处受控并发、提前首段追加、离线一致性回放及[36 题在线成对评测报告](../runs/v2/latency-paired-36x1-20261226/REPORT.md)。
- [2026-12-26 迭代交接](V2_HANDOFF_20261226.md)记录实体门控和回答成文改动，以及当时的验收结果。
- [V2 早期基线交接](v2takeoff.md)记录早期实现、已有实验及与 Final Report 的技术差异。

## V1 北京版参考

- [V1 完整交接](V1_COMPLETE_HANDOFF.md)是 V1 的实现与交付总览。
- [第二部分 · 双路检索与 Agent](part2.md)和[第三部分 · 桌面网页与接口](part3.md)说明对应模块的实现与验证方式。
- [早期开发交接](DEVELOPMENT_HANDOFF.md)保留第三部分开发前的设计与约定。
- 分阶段计划包括[语料与选城](plan/01-corpus.md)、[双路搜索与问答](plan/02-agent.md)、[网页与接口](plan/03-web.md)、[前端设计](plan/03-frontend-design.md)和[V1 对照评测](plan/04-evaluation.md)。

## 新增 Markdown 的目录与命名

需要长期维护的项目说明、设计、计划和交接放在 `docs/`。新增或替换文档时，同步更新本导航，并将旧方案标注为历史记录。以下规则适用于新增文件，已有文件继续使用原路径。

| 类型 | 存放位置 | 命名示例 |
| --- | --- | --- |
| 使用、维护或技术说明 | `docs/` | `v2-retrieval-guide.md` |
| 开发、设计或评测计划 | `docs/plan/` | `v2-evaluation-plan.md`、`v2-latency-optimization-plan.md` |
| 版本交接和迭代记录 | `docs/handoff/` | `2026-12-26-v2-search-handoff.md` |

- 新文件名使用小写英文、数字和连字符。按需加 `v1`、`v2` 等版本前缀。交接记录用 `YYYY-MM-DD` 开头。中文标题写在正文中，索引文件沿用 `README.md`。
- 文件名体现主题和用途，如 `evaluation-plan` 或 `retrieval-guide`。同一主题继续更新原文档，确需保留不同阶段的交接时用日期区分。
- 随运行生成的报告跟随对应批次放在 `runs/`，随数据生成的说明跟随数据放在 `data/`。需要长期查阅的结果可从本导航链接过去。
