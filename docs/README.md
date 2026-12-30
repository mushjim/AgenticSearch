# 项目文档导航

从 [项目 README](../README.md) 查看整体介绍。运行和排查时，先看使用指南；查找某次改动的背景或验收记录时，查阅开发计划与迭代交接。

## 使用指南

- [四垂类检索与路由指南](retrieval-guide.md)涵盖构建、启动、检索、在线事实核验和专项评测命令。
- [正式问答评测操作指南](evaluation-guide.md)涵盖 `evaluation` CLI 入口、题库全 AI 审核冻结、费用控制、AI 盲审复评/仲裁与指标（含平均 TTFT）口径。

## 开发与评测计划

- [正式评测第一轮修改意见书](plan/v2-evaluation-revision-plan.md)保留 2026-12-27 的全 AI 审核方案与八项修订要求，实施记录见 [2026-12-29 评测交接](handoff/2026-12-29-v2-evaluation-revision-handoff.md)。
- [耗时优化方案](V2_LATENCY_OPTIMIZATION_PLAN.md)记录耗时优化设计、实施顺序和验收指标（已实施，结果见 [2026-12-26 耗时优化交接](handoff/2026-12-26-v2-latency-optimization-handoff.md)）。
- [正式评测方案](plan/v2-evaluation-plan.md)记录题库、对照组、评分、采样和失败归因（阶段 1–5 与 400 条消融已实施，结果见 [2026-12-27 正式评测交接](handoff/2026-12-27-v2-evaluation-handoff.md)）。
- [正式评测开发计划](plan/v2-evaluation-development-plan.md)列出七个阶段的开发任务、产物、费用控制和验收清单。

## 迭代交接记录

- [2026-12-30 单版本合一重构与 V1 清理交接](handoff/2026-12-30-single-version-consolidation-handoff.md)记录收编 V1 公共建库工具、删除 V1 专属代码/配置/旧评测/旧文档、源码与 CLI 去 `_v2` 命名、保留 `data/corpus_v2` 与 `runs/v2` 兼容及全量回归（后端 69/69、前端 16/16）结果。
- [2026-12-29 评测修订落地、TTFT 展示与 400 条在线消融交接](handoff/2026-12-29-v2-evaluation-revision-handoff.md)记录修改意见书八项修订（`P1-01`–`P2-05`）、全 AI 盲审复评与仲裁、平均 TTFT 展示、McNemar 精确检验及新版 400 条在线消融结果（[formal-20261227-rev2 报告](../runs/v2/qa_eval/formal-20261227-rev2/report.md)）。
- [2026-12-27 正式问答评测系统实现、题库冻结与 400 条消融交接](handoff/2026-12-27-v2-evaluation-handoff.md)记录阶段 1–4 评测包开发与离线验收、阶段 5 正式 100 题库冻结（`v2-qa-100-v1`）、`facts_v2`/`judge_v2` 校验修复，以及零异常 400 条在线消融结果（[formal-20261227-v2 报告](../runs/v2/qa_eval/formal-20261227-v2/report.md)）。
- [2026-12-26 耗时优化复核与修复记录](handoff/2026-12-26-v2-latency-review-fixes.md)记录续写事实关系校验、提前首段收紧与 P2 缺口恢复、取消费用上界与运行时预算保护的修复及在线复测验收。
- [2026-12-26 耗时优化实施与在线测试交接](handoff/2026-12-26-v2-latency-optimization-handoff.md)记录开关与可观测性、连接池与查询分析复用、两处受控并发、提前首段追加、离线一致性回放及 [36 题在线成对评测报告](../runs/v2/latency-paired-36x1-20261226/REPORT.md)。
- [2026-12-26 实体门控与成文迭代交接](V2_HANDOFF_20261226.md)记录专名门控和 Verify-then-Compose 回答成文改动及验收结果。
- [早期基线与课程报告对照交接](v2takeoff.md)记录系统架构基线及与课程 Final Report 的技术差异。

## 新增 Markdown 的目录与命名

需要长期维护的项目说明、设计、计划和交接放在 `docs/`。新增或替换文档时，同步更新本导航，并将旧方案标注为历史记录。

| 类型 | 存放位置 | 命名示例 |
| --- | --- | --- |
| 使用、维护或技术说明 | `docs/` | `retrieval-guide.md`、`evaluation-guide.md` |
| 开发、设计或评测计划 | `docs/plan/` | `evaluation-plan.md`、`latency-optimization-plan.md` |
| 版本交接和迭代记录 | `docs/handoff/` | `2026-12-26-search-handoff.md` |
