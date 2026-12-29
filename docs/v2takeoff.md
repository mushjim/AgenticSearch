# v2takeoff · Agentic Search V2 上下文交接

**交接日期** 2026-12-26　｜　**工作目录** `F:\AgenticSearch`　｜　**当前产品** 生活漫游（V2）与北京漫游（V1）

V2 已能在美食、旅游、美妆、育儿四个垂类上完成双路检索、最多两轮查证、逐条事实核验和带引用的问答。**本地训练了检索路由分类器，问答策略仍由 DeepSeek API 或离线规则驱动。** 原 Final Project 的开放兴趣点建树、训练轨迹合成、Qwen 策略后训练和独立 RaR 基准，是下一阶段最主要的技术差距。

接手后先看第 1 节确认环境，再按第 3 节判断技术差距。要修当前线上问题，直接从第 5 节的失败题和第 6 节的命令开始。已有索引可以直接使用，无需先重建。

## 1. 交接现场

| 项目 | 已核实的状态 |
| --- | --- |
| 服务 | 交接时 [健康检查](http://127.0.0.1:8000/api/health) 返回 `ready=true`、`profile=v2`、`provider=live`、`model=deepseek-flash`、`mode=dual`。[前端地址](http://127.0.0.1:8000/) 由 FastAPI 托管 `web/dist`。重新开机或切换终端后请重新查健康状态。 |
| 数据 | 语料快照为 **2026-09-03**。在线模式调用远程问答模型，资料仍取自本地静态库，无法查询此刻的库存、余票和临时政策。 |
| 运行环境 | Windows PowerShell，项目 `.venv` 使用 Python 3.14.6，Node.js 24.21.0，npm 12.2.0。当前 ONNX Runtime 使用 CPU。 |
| 默认模式 | 未设置环境变量时默认 V1、离线。Web 用 `AGENTIC_SEARCH_PROFILE` 和 `AGENTIC_SEARCH_LIVE`。CLI 的 `--profile` 优先于环境变量，付费问答需 `--live`。`route`、`build-v2` 直接选 V2。 |
| 验收 | 本次交接复跑 `pip check`、后端 **54/54**、前端类型检查与 **13/13** 测试，均通过。检查了 V2 清单中 3 个输入和 11 个输出的 SHA-256，并实际加载了向量、模型与路由。未新增付费问答。 |
| 版本留存 | 当前根目录无 Git 元数据。`.gitignore` 列出的 `data/raw/`、`data/models/`、`data/corpus_v2/`、`runs/` 都是本机文件。迁移时另存所需数据、索引和评测记录，尤其是 `runs/v2/` 下的复盘脚本。不要复制或提交 `.env` 密钥。 |

**参考入口**　[V1 完整交接](V1_COMPLETE_HANDOFF.md) · [V2 构建与运行说明](V2_RETRIEVAL.md) · [根目录 README](../README.md) · [最近在线复测](../runs/v2/live-verified-20261226/在线复测报告.md)

### 1.1 语料清单

唯一原始数据源为 `FreshCrawl/rednote-xiaohongshu-notes` 的 `data/raw/rednote_notes.csv`。四个目标垂类共 6,167 条原始记录。先对全表可读正文按 ID、正文签名去重，再保留目标垂类，避免跨类重复。可由 `source_record` 回查表头后的第几条 CSV 逻辑记录。

| L1 | 原始 | 社区库 | 垂类前 30% 候选 | 最终精选 | L2 | L3 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 美食 food | 1,910 | 1,439 | 432 | 290 | 4 | 18 |
| 旅游 travel | 1,402 | 1,063 | 319 | 306 | 5 | 18 |
| 美妆 beauty | 1,888 | 957 | 288 | 194 | 4 | 15 |
| 育儿 parenting | 967 | 792 | 238 | 262 | 4 | 15 |
| **合计** | **6,167** | **4,251** | **1,277** | **1,052** | **17** | **66** |

育儿精选数超过候选数有明确原因。入选范围取“垂类前 30%”与“叶簇前 35%”的并集，整个精选库有 **339 篇**来自垂类前 30% 以外。单标签 340 篇、双标签 260 篇、三标签 452 篇，覆盖全部 66 个叶标签。当前标签命名和 1,052 条精选记录均标为 `offline`。启用在线问答不会自动重新审核精选库。

可核对 [构建清单](../data/corpus_v2/manifest.json)、[各类统计](../data/corpus_v2/vertical_stats.csv)、[标签树](../data/corpus_v2/taxonomy_v2.json)、[路由元数据](../data/corpus_v2/router_meta.json) 和 [V2 参数](../config/corpus_v2.json)。

## 2. 从原始帖子到带引用的回答

### 2.1 代码定位

| 环节 | 入口 | 接手时要注意 |
| --- | --- | --- |
| 语料与发布 | [build_corpus_v2.py](../backend/scripts/build_corpus_v2.py)、[build_v2.py](../backend/app/build_v2.py)、[store.py](../backend/app/store.py) | 复用 V1 清洗、日期及互动分函数。完整构建先写临时目录，最后替换清单。`load_v2_bundle` 校验哈希、行序、维数、质心与标签归属。 |
| 文档向量 | [embeddings.py](../backend/app/embeddings.py) | BAAI/bge-small-zh-v1.5 的固定版本 Xenova ONNX 导出。标题、标签和正文前 512 字参与编码，分词器截至 512 tokens。CLS 池化后归一化，`embeddings.npy` 为 4,251 × 512 的 float32 矩阵。查询另加检索前缀。 |
| 建树与精选 | [taxonomy_builder.py](../backend/app/taxonomy_builder.py) | 按垂类做 Ward 聚类，轮廓系数选 4–5 个 L2，再按簇大小分 3–5 个 L3，合并不足 15 篇的小簇。类级 TF-IDF 命名。互动分为点赞 + 2×收藏 + 3×分享 + 1.5×评论。 |
| 精选过滤 | [curate_offline](../backend/app/taxonomy_builder.py) | 排除引流、正文不足 120 个汉字或不足 45 个不同汉字的帖子。主簇相似度至少 0.42，次簇至少 0.55，与主簇相差不超过 0.05，限同一 L1。 |
| 查询路由 | [router.py](../backend/app/router.py) | L1 与各垂类内 L3 分别训练平衡权重的逻辑回归，权重存 `router_v2.npz`。运行时用 NumPy 推理。`--tags` 可显式指定 1–3 个现有叶 ID。 |
| 检索、重排、合并 | [hybrid.py](../backend/app/hybrid.py)、[retrieval.py](../backend/app/retrieval.py)、[freshness.py](../backend/app/freshness.py) | 精选库按 L3 → L2 → 已选 L1 回退。社区库搜索全部帖子。先检查门控，再看时间权重和合并上限。 |
| 规划与核验 | [agent.py](../backend/app/agent.py)、[prompts.py](../backend/app/prompts.py)、[schemas.py](../backend/app/schemas.py)、[llm.py](../backend/app/llm.py)、[grounding.py](../backend/app/grounding.py) | 在线 V2 走 `plan → 检索 → check → 可选补查 → facts_v2 → verify_v2`。澄清、无命中或无候选事实时可提前结束。离线 [offline.py](../backend/app/offline.py) 使用规则与原文摘录。 |
| Web 与 CLI | [api.py](../backend/app/api.py)、[__main__.py](../backend/app/__main__.py)、[useSearchStream.ts](../web/src/hooks/useSearchStream.ts)、[searchState.ts](../web/src/lib/searchState.ts) | `POST /api/search` 返回 SSE。健康检查决定界面版本，启动阶段使用通用文案。Web 最近 3 轮、每轮摘要至多 300 字，刷新清空。 |
| 前端定位 | [SearchTrace.tsx](../web/src/components/SearchTrace.tsx)、[AnswerView.tsx](../web/src/components/AnswerView.tsx)、[citations.ts](../web/src/lib/citations.ts)、[SourcePanel.tsx](../web/src/components/SourcePanel.tsx) | 桌面双栏，按轮次回看原文。支持加粗分片与可点击编号。模型输出按文本和受控组件渲染，不直接注入 HTML。 |

### 2.2 排查一次请求时应关注的量

1. **看模型改写。** `start` 中核对版本、当前日期和快照日。比较 `start.query` 与 `plan` 中的 `resolved_query`、约束和实际子查询。CLI 的 `route` 只测给定文本，无法重现所有在线改写。
2. **看路由。** L1 的第一名概率 ≥ 0.65 且领先 ≥ 0.15 时取一类，否则考虑两类，再依据近邻和关键词收窄。L3 基础分为 60% 分类概率、30% 质心余弦、10% 关键词命中。最多 8 篇相近帖提供投票，某垂类获至少半数票重时按 60% 基础分、40% 近邻支持调整。旅游标签再检查主题依据。保留不低于 0.23 且达到本类最高分 60% 的候选，全局最多 3 个。`tool_start.routing.confidence` 表示首选 **L1** 的置信度。
3. **看候选如何丢失。** 每个库内 BM25 和稠密向量各取前 50。`RRF = 0.45/(60+r_bm25) + 0.55/(60+r_dense)`，缺席项记零。若标题、正文与标签均未匹配任何抽取专名，有专名时余弦下限 0.78，无专名时为 0.45。`gated_entities` 只在最终为空时返回，不能单靠它统计被过滤的全部帖子。
4. **看分数与名次。** `relevance = 0.50×61×RRF + 0.35×max(0,cosine) + 0.15×IDF加权词覆盖率`。社区库按快照日到发帖日的天数计算 `time_weight = 1 − p×(1 − 2^(−age/90))`。稳定方法、普通问题、易变信息的 p 分别为 0.02、0.08、0.24。显式实时请求强制使用易变档。精选库权重恒为 1。最终分为两者乘积。
5. **看模型实际读到了什么。** 每工具最多 3 篇，按名次轮转，同名次内再按分数排序，按 `post_id` 去重。第一轮最多 4 篇，补查后累计 6 篇，每篇摘录最多 400 字。第二轮不会淘汰第一轮已经保留的帖子。工具出现过的帖子未必进入 `sources`，原帖全文也未必在摘录里。
6. **看事实与引用。** 在线 V2 每条事实绑定单个 `ref` 和 1–3 段引文，程序检查来源、连续片段、日期、数值以及并列编号，允许有限的汉字数字和区间表达等价。短引文不足时可扩到**同一篇**的标题与摘录。另一次同模型请求只选通过的事实 ID，程序补引用。核验通过后按事实下发 `answer_delta`，实时提示可能先发出。`done.verification` 可查 `accepted`、`local_rejections`、`semantic_rejections`、`missing`，旧轨迹可能只有 `rejected` 总数。`kind=empty` 既可能是零命中，也可能是资料存在但没有可发布的事实。

## 3. 与原 Final Project 的技术差异

**对照依据**　用户提供的 COMP7607 课程报告 `Project-Final-Report.md`，题名为 *Tag-Enhanced Dual-Supply and Multi-Granularity Reinforced Agentic Search for Content Communities*。下表中的章节和行号对应这份附件，文件 SHA-256 为 `a194465442edc6ef6c4c1320f1e0cf0070c53b2829c5d29f5cd0474a3ce31a3c`。报告给出的 [原项目仓库](https://github.com/hkuaidt/agentic-search) 仅作追溯入口。本次核对以附件和本地源码为准，未逐文件审计远端仓库或复跑其 GPU 实验。

**先区分原报告的设计与实验范围。** 第 3.1 节表 2 明确说明，原实验用 API 完成离线兴趣点、标签和裁判工作，会话日志由模拟器生成。报告称实际训练了 Qwen3-8B 搜索策略，LUFFY-GRPO 则做了独立算法验证。下面分别说明本地对应到了哪一步。

### 3.1 语料供给、建树和检索

| 对照项 | 原报告的技术方案 | 本地 V2 与差距 |
| --- | --- | --- |
| 数据范围 · §3.1，199–213 行 | 知乎 KOL、小红书、豆瓣影评，约 5,000–8,000 篇，旅游、美食、影视综艺、求职学习。 | **部分覆盖**。单一小红书快照 4,251 篇。仅旅游、美食两类直接重合，美妆、育儿为本地选题。缺少多来源时间和互动字段统一。 |
| 兴趣点抽取 · §2.1.2，93–100 行 | 先产出摘要与开放兴趣点。方案描述 SFT 冷启动、语义 60% 与格式 40% 奖励、LUFFY-GRPO 混入高分教师示范来处理全零奖励组。 | **未实现该中间层**。当前直接编码整篇帖子。一篇多主题帖只有一个主簇，附加叶标签来自邻近质心。没有兴趣点级去重、教师混组或对应算法测试。 |
| 标签树 · §2.1.3，102–105 行 | 兴趣点字面去重、语义聚类，专家固定 L1。DeepSeek、GLM、Kimi 并行归纳，裁判审查覆盖与互斥，最多两轮反思后递归细分。 | **替代实现**。CSV 垂类固定 L1，文档级 Ward 切分 L2/L3；可选单模型润色既有簇名。润色不改变簇结构，缺少多模型归纳、互斥审查、粒度校准和外部话题覆盖验证。 |
| 准入和离线打标 · §2.1.3，107–110 行 | 严格 `S > τ`，等于阈值不入池，权威来源有独立考虑，增量重算。L1 多模型投票，L3 候选判别，从叶标签反查 L2。 | **部分实现**。本地用相对分位、信息量和簇相似度。能反查 L2，但没有权威来源通道、跨模型投票、周期增量准入。可选在线精审只复核离线已入选的记录。 |
| 开放集 · §2.1.3，110 行 | 无匹配时产出 `BLANK_TAG`，按 L1 累积到阈值后触发新叶扩展。 | **未实现**。查询的空 L3 会扩大检索范围，离线打标没有未知类队列。查询回退、实体零命中和离线发现新主题是三个不同事件。 |
| 双路检索 · §2.1.1、§3.1 | 共享底库，两工具对策略暴露 `(query, limit)`。精选无时间衰减，社区按真实时间戳做 90 天半衰期指数衰减，冲突时精选优先。 | **双路已实现，排序有意不同**。本地使用 BGE、BM25、RRF、实体门控和有界时间折扣。社区帖满 90 天后，易变档仍保留 88% 相关性分。没有强制精选胜出的冲突规则。报告表 6 的 60 天是独立机制实验参数。 |
| 在线路由 · §2.1.1，91 行 | 轻量 L1/L3 级联，提出多标签 BERT 或稠密语义匹配。 | **同类能力，不同实现**。本地使用逻辑回归、原型和近邻；额外支持 CLI 显式覆盖和可见路由轨迹。近邻投票复用全库点积，耗时随文档数和维度增长。原报告未规定本地这套 RRF 权重和阈值。 |

### 3.2 Agent、数据合成与训练

| 对照项 | 原报告的技术方案 | 本地 V2 与差距 |
| --- | --- | --- |
| 动作和预算 · §2.2.1，116–122 行 | 统一推理、合成、RL 采样运行时。最多两轮，每轮最多 8 个原子调用。策略输出分解、结构化工具动作或带帖子 ID 的回答。非法动作计入轮次，预算耗尽时强制收敛。 | **部分对齐**。也支持横向并行和按缺口补查。规划器给查询，程序按 `mode` 展开工具，不能让每条子查询自行选库。提示词建议 1–2 条，Schema 最多 3 条，双路实际最多 6 次，代码另设 8 次上限。格式纠正不消耗检索轮。第二轮后直接进入作答。 |
| 动态示例和 Checkpoint · §2.2.1，123 行 | 查询向量选同域 2 个例子。可在轨迹前缀替换分解并继续采样。 | **未实现**。使用固定提示词与最近对话摘要。前端原题重试、日志回放和评测跳过已完成项都不能替换中间动作后续跑。 |
| 纵向轨迹 · §2.2.2，126–128 行 | 基于同簇多帖反推复杂问题，混入不可答题。多模型走真实工具，裁判提炼优秀轨迹、Trajectory Rubric 和 Query Hint，再扩量筛选，导出前去 Hint 并剔除截断轨迹。 | **仅有评测数据和执行日志**。本地有按帖编写的题单及 SSE 轨迹，没有两阶段蒸馏、金标准轨迹库、去 Hint 导出和训练集隔离流程。 |
| 横向会话 · §2.2.2、§3.1 | 模拟 400–1,000 个会话，含约 12% 主题跳转噪声。按 1,800 秒切分、同义聚类，再挖相邻 2-Gram，构造应拆和不拆的样本并注入 Checkpoint。 | **未实现**。本地最近 3 轮服务于指代消解；测试中 4 组追问不构成会话挖掘数据集。 |
| SFT · §2.2.2、§3.1 表 2 | 1,500–3,000 条轨迹，Qwen3-8B 全参数 BF16，3 epochs，2×A100 80GB。只对模型生成片段计损失，屏蔽系统、用户和工具结果。使用 ZeRO-3、8-bit AdamW、FlashAttention-2、序列打包和 Liger。 | **未训练搜索策略**。本地 `router_v2.npz` 只保存分类器权重与质心；BGE 为预训练编码器，DeepSeek 为外部推理服务。缺训练样本导出、token 级掩码、策略权重及训练检查点。 |
| 奖励 · §2.3.1，137–144 行 | 格式 10%、查询 30%、结果 60%。格式含工具校验和跨步归因，查询按轮判，结果分安全、社区风格、引用与逻辑。引用伪造触发代码门控。 | **只有局部对应**。V1 的 `eval.py` 有相近分值与 P0 判定，V2 新增发布前事实核验。两者都没有把奖励送回策略优化。 |
| 三粒度 RL · §2.3.2、§3.1 表 2 | 500–800 问，每问 8 条轨迹，2 epochs。Qwen3-8B 用 LoRA（r=64，α=128，all-linear），GPU 0 跑 VERL/vLLM，GPU 1 托管冻结的 Qwen3-32B-AWQ 教师。 | **未实现**。无策略 rollout 分组、策略和教师 logprob、优势计算、优化器或训练消融。当前只有一次请求的有限检索与校验重试。 |

如果下一位开发者要复现训练，第 2.3.2 节的三个信号应分别实现和单测。**GSPO-token** 用有效生成 token 的序列几何平均重要性比率及非对称裁剪（0.0003 / 0.0004）。**GiGPO** 用决策前已有帖子集合的无序哈希分组，按剩余步数以 0.9 折扣，同组归一化，单例置零。**OPD** 使用同分词器教师与旧策略的逐 token 对数概率差，截断至 ±5。报告按 `轨迹优势 + 1.0×步骤优势 + 0.5×词元优势` 合成，非生成位置归零。这些是训练算法，与本地的时间折扣和检索融合权重无关。

### 3.3 评测和产品侧差异

- **原报告 §3.1–3.2** 使用独立 100 题 RaR。P0 先查硬约束、虚假引用和安全底线，证据不足待复核。P1 含工具 10 分和检索 30 分，P2 回答 60 分。P0 通过且总分至少 80 才通过。报告列出基座 22%、SFT 41%、完整系统 58%，完整系统平均 1.32 轮，引用准确率 95.2%，RT 均值 6.5 秒。其引用指标统计指向有效帖子 ID 的比例，RT 为同节点含裁判延迟的三次测量平均值。
- **本地评测** 分为 V1 北京 20 题三组对照、V2 文档分类五折、140 条检索查询、36 轮在线复核和 10 轮定向补测。库内核心回答按核对点判定，没有统一的 100 题 RaR 裁判。不能用 `23/24` 对比报告的 `58/100`，也不能直接比较本地 SSE 中位耗时与报告 RT。
- **原报告 §3.4** 每题独立采样 8 次，共 800 条轨迹，用 pass@1 与 pass@k 区分策略不稳定、能力不足、检索或量表缺陷、已稳定四类。本地补测有筛选条件，不能据此计算无偏 pass@k。原报告的 115 项单测含训练算法验证，与本地 54 项后端、13 项前端覆盖范围不同。
- **本地额外实现** 包括 V1/V2 隔离、离线规则路径、桌面双栏、历史引用跳转、动态时间折扣、服务端日期分离和逐事实审核。报告 §4 把边搜边生成、跨会话记忆等列为未来工作。本地在线事实先审核再推送，尚无边解码边注入新证据的能力。

## 4. 实验记录与可复用证据

**最需要避免的误读**　当前没有在最后一次修正后独立重跑全套 36 题。23/24 来自逐题取最近一次结果，其中 8 道库内题来自定向补测。若需要正式发布指标，应冻结当前代码，用新输出目录独立跑完整批次。

| 观测 | 旧版完整 36 轮 | 动态重排及初版核验 36 轮 | 最后修正后定向 10 轮 |
| --- | ---: | ---: | ---: |
| 库内主测核心回答通过 | 18/24 | 17/24 | 8/8 |
| 双主题两问都答全 | 1/4 | 2/4 | 0/1 |
| 目标原帖入选，按题与帖配对 | 24/32 | 29/32 | 非全量 |
| 首个回答片段中位耗时 | 2.10 秒 | 2.90 秒 | 2.77 秒 |
| 端到端中位耗时 | 2.98 秒 | 2.94 秒 | 2.77 秒 |
| 模型请求数 / tokens | 100 / 101,483 | 142 / 188,557 | 40 / 52,175 |

- 主测每类 8 轮，含 6 道库内题、1 道库外专名、1 道实时题，另加 4 道双主题。四类各有一次承接追问。目标原帖分母是 24 个库内目标加 8 个双主题子目标。固定旧版 82 条检索词回放，排序修改把入选数从 24 提至 **28/32**，在线重新规划则为 **29/32**。两组实验回答的问题不同。
- 新版完整批次的 L1 首子查询首选正确 31/32，按每个库内问题首条子查询至少有一个合适叶标签计算，L3 为 20/24。73 次路由的 P95 为 1.63 ms，不含查询向量编码。完整批次有 13 条草稿事实被过滤，其中有误删。修正等价数字和同帖引文后，8 道发生过过滤的题加 B4、F8 两道对照题，合计 9 道通过、1 道部分通过。
- 文档五折 L1 Top-1 为 98.52%，级联 L3 Top-3 为 96.82%。L3 来自全库固定聚类，指标反映复现聚类标签的能力。历史 [140 题检索报告](../runs/v2/retrieval_eval_report.md) 中 Hybrid Recall@6 为 36.43%，该记录早于近邻修正和动态重排，不能标为当前新版实测。

| 要追溯的结论 | 直接打开 |
| --- | --- |
| 最初 Web 联调、检查阶段 JSON 兼容问题 | [在线 UI 记录](../runs/v2/live-ui-20261226.md) |
| 旧版错误和消融对照 | [旧版报告](../runs/v2/live-audit-20261226/在线路由与回答质量报告.md) · [消融明细](../runs/v2/live-audit-20261226/counterfactuals.json) |
| 新版题目、汇总与原帖排序 | [题单](../runs/v2/live-verified-20261226/cases.json) · [指标](../runs/v2/live-verified-20261226/metrics.json) · [固定查询回放](../runs/v2/live-verified-20261226/fixed_queries.json) |
| 逐题答案与定向补测 | [完整轮逐题复核](../runs/v2/live-verified-20261226/逐题复核.csv) · [46 轮批次对照](../runs/v2/live-verified-20261226/批次对照.csv) · [调用量](../runs/v2/live-verified-20261226/batches.json) |

## 5. 下一位开发者从哪里继续

以下按产品问题排序，均为建议。若目标转为严格复现原报告，可直接看本节末尾的研究顺序。

| 优先级 | 已知问题与证据 | 建议修改与验收 |
| --- | --- | --- |
| 1 | [T2](../runs/v2/live-verified-20261226/traces/T2.json)、[X2](../runs/v2/live-verified-20261226/traces/X2.json) 把行政区与枫下湿地公园拼成连续实体，CSV 9261 被拦。[X4](../runs/v2/live-verified-20261226/recheck/traces/X4.json) 把“克高筋粉”当成专名，漏掉 5233。 | 先改 `hybrid.py` 中的 `extract_salient_entities` 和匹配逻辑，拆行政前缀、识别数字单位并保留主体。以 9261、5233 能进入最终资料且不混入其他城市同名地点为验收条件。 |
| 2 | [T7](../runs/v2/live-verified-20261226/traces/T7.json)、[B7](../runs/v2/live-verified-20261226/traces/B7.json) 的库外对象仍召回无关资料，最终核验阻止了错误事实。旧版对照中关闭门控会使 4 个库外专名全部误召回。 | 区分强实体和普通属性，避免“黄调”等泛词单独放行。保留 T15 北京野生动物园、F7/T7/B7/P7 作为负例，分别检查工具命中和最终回答。 |
| 3 | X2、X4 各漏一个子任务。某些查询词被场景带偏，模型也可能在资料不全时过早选择 `answer`。 | 对照 `plan.queries`、`tool_start.routing`、`tool_end.hits`、`sources.items[].via`，按子任务记录覆盖缺口。先验证每个子任务至少有一条支撑资料，再决定是否补查或明确列为缺失。继续保持两轮预算。 |
| 4 | [B4](../runs/v2/live-verified-20261226/recheck/traces/B4.json) 已避免猜测色号；[F8](../runs/v2/live-verified-20261226/recheck/traces/F8.json) 已分开当天、快照日、发帖日。[F4](../runs/v2/live-verified-20261226/recheck/traces/F4.json) 仍会列出其他配方和冗余缺口。 | 保留 B4、F8、F3、F4、P3 的回归。检查已答事实与 `missing` 是否矛盾，记录首段等待和核验用量。事实复核仍是同模型独立请求，不能作为独立人工裁判。 |

**如果以复现原报告为目标**，建议先对齐数据范围、独立测试集和评分口径，再把工具动作、轨迹协议、动态示例与 Checkpoint 固定下来。之后补兴趣点建树、开放集扩展、横纵两类训练数据和损失掩码。最后在明确训练资源后分别验证 SFT、GSPO-token、GiGPO、OPD 和 pass@k。现有 36 题已经参与调试，适合作回归集，正式评测应另留未参与开发的题。

## 6. 启动、排错与验收命令

在 Windows PowerShell 中按需运行。下列检查不触发在线问答。

```powershell
Set-Location -LiteralPath 'F:\AgenticSearch'
$py = '.\.venv\Scripts\python.exe'
$env:PYTHONUTF8 = '1'

# 先看现有实例，若已就绪就不需要重复启动
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/health' | ConvertTo-Json -Depth 4

# 离线诊断。先看原句，再用同一条工具查询检查召回
& $py -m backend.app route '八达岭长城直通车发车地点'
& $py -m backend.app search '广州黄埔枫下湿地公园 自驾 停车 免费' --profile v2
& $py -m backend.app search '枫下湿地公园 自驾 停车 免费' --profile v2
& $py -m backend.app search '450克吐司 250克高筋粉 干酵母 用量' --profile v2
& $py -m backend.app ask '不用烤箱怎么做芝士蛋糕？' --profile v2
```

若没有服务且本地模型、索引、前端已齐备，可直接启动。前台进程按 Ctrl+C 停止。设置环境变量只影响该终端新启动的进程。

```powershell
$env:AGENTIC_SEARCH_PROFILE = 'v2'
$env:AGENTIC_SEARCH_LIVE = '0'
& $py -m uvicorn backend.app.api:app --host 127.0.0.1 --port 8000
```

需要在线问答时，在启动前将 `AGENTIC_SEARCH_LIVE` 设为 `1` 并配置本地 `DEEPSEEK_API_KEY`。单次 CLI 在线问答使用 `ask` 加 `--profile v2 --live`。输入问题、相关摘要和证据会发送给模型服务，并产生费用。在线问答、在线命名和精审是独立开关。

**缺少构建产物时**，先读 [V2 构建说明](V2_RETRIEVAL.md)。Python 依赖锁在 [requirements.lock](../backend/requirements.lock)，前端在 [package-lock.json](../web/package-lock.json)。完整重建用 `& $py -m backend.app build-v2`，缺模型时会下载固定版本文件。不要仅运行 `backend.scripts.build_corpus_v2` 后就尝试启动，它只会发布基础语料清单。`build-v2 --live-naming` 会做付费命名，`build-v2 --live` 会精审离线入选帖，未给 `--limit` 可能产生上千次请求。V2 的 `review` 同样会进入构建流程。

**代码回归**沿用 V1 默认环境执行全套测试，V2 测试自行指定 profile。

```powershell
$env:AGENTIC_SEARCH_PROFILE = 'v1'
$env:AGENTIC_SEARCH_LIVE = '0'
& $py -m pip check
& $py -m unittest discover -s backend/tests -v
npm.cmd --prefix web run typecheck
npm.cmd --prefix web run test
npm.cmd --prefix web run build
```

**评测留存**　`python -m backend.app.eval` 固定跑 V1。`python -m backend.app.eval_v2` 跑 V2 离线专项，重写 `runs/v2/metrics.json` 和 `retrieval_eval_report.md`，需要保留旧基线时先归档。在线采集脚本 [probe.py](../runs/v2/live-verified-20261226/probe.py) 对已有题号直接读取缓存，重复运行不会得到新的完整成绩。新一轮请在 `runs/v2/` 新建同级批次目录，复制题单与采集脚本，保留旧 `traces/`。先确认健康检查为 `v2/live`，再显式执行付费采集。`--recheck` 按该批次的过滤记录选择题目，并使用原批次的上轮上下文。

**排错顺序**　先看 SSE 是否以 `done` 结束，再区分检索为空、事实核验后为空、模型结构校验失败。HTTP 200 只表示已开流。定位原帖用 `sources.items[].post_id` 对应 `community_pool.jsonl` 的 `post_id`，再根据 `source_record` 回查原始 CSV。原始快照、重建索引、旧版轨迹和最终补测轨迹需分别保留。
