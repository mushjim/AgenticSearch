# V2 四垂类检索与路由

V1 继续使用北京快照和原有精选库。V2 在同一份 2026-09-03 快照上检索美食、旅游、美妆和育儿内容。CLI 的 `--profile` 优先于环境变量 `AGENTIC_SEARCH_PROFILE`，默认值为 `v1`。`build-v2` 和 `route` 直接使用 V2。两版使用相同的问答、引用与 SSE 接口。

## 启动与复现

在项目根目录使用 PowerShell。已有完整索引和前端构建时，从设置环境变量开始即可。

```powershell
Set-Location -LiteralPath 'F:\AgenticSearch'
$py = '.\.venv\Scripts\python.exe'
$env:PYTHONUTF8 = '1'
& $py -m pip install -r backend/requirements.lock
& $py -m backend.app build-v2
npm.cmd --prefix web ci
npm.cmd --prefix web run build

$env:AGENTIC_SEARCH_PROFILE = 'v2'
$env:AGENTIC_SEARCH_LIVE = '0'
& $py -m uvicorn backend.app.api:app --host 127.0.0.1 --port 8000
```

打开 [本地问答页](http://127.0.0.1:8000/) 或查看 [健康检查](http://127.0.0.1:8000/api/health)。用 Ctrl+C 停止。将 `$env:AGENTIC_SEARCH_PROFILE = 'v1'` 后重启恢复北京版。前端根据健康检查切换文案。检索完成后展开检索过程可见 L1、L3、混合检索、回退与未匹配的专名。

```powershell
& $py -m backend.app route "带娃去上海迪士尼吃什么"
& $py -m backend.app search "北京野生动物园门票怎么预约" --profile v2
& $py -m backend.app ask "黄皮怎么选粉色口红？" --profile v2
& $py -m backend.app search "去八达岭怎么坐高铁" --profile v2 --tags travel_l2_02_l3_02
& $py -m backend.app ask "地坛公园怎么走？" --profile v1
```

`--tags` 接收当前标签树中的 1 至 3 个不同叶 ID，覆盖自动路由。示例 ID 来自本次构建，重建后可用 `route` 查询当前值。精选通道按叶、父分支、垂类顺序回退，社区通道始终搜索全库。可加 `--mode tag` 单独检查精选通道。

## 数据、模型与训练

- 输入为已校验的 `data/raw/rednote_notes.csv`，缺少时可按 README 中第一部分的命令获取。清洗沿用 V1 的正文、互动量、日期和评分函数。全表保留首条可读的 ID 与正文签名，再取四垂类。第 6586 条美食帖与第 4788 条健身帖重复。四类原始 6,167 篇，保留美食 1,439、旅游 1,063、美妆 957、育儿 792 篇。
- `data/models/bge-small-zh-v1.5/` 保存 [BGE 中文小模型的 ONNX 导出](https://huggingface.co/Xenova/bge-small-zh-v1.5/tree/75c43b069aac4d136ba6bc1122f995fedcfd2781)。程序固定版本并校验权重和分词器的 SHA-256。首次构建缺文件时需要网络，约 95 MB。查询、服务启动和单测不会下载模型。锁文件安装 CPU 运行时，如果环境有 CUDA 执行提供程序则优先使用它。
- `data/corpus_v2/` 单独保存社区库、候选、统计、向量矩阵、行号映射、标签树、质心、精选库及路由参数。向量为 4,251 × 512 的归一化 float32。再次构建按语料指纹、模型版本和文件校验值复用向量。分阶段生成文件，最后替换清单。启动校验不通过时服务返回未就绪，可重新执行 `build-v2`。单独执行语料脚本仅生成基础清单，随后仍需运行完整构建。
- Ward 在每个垂类下按轮廓系数选分支，再分叶簇并合并小簇。离线命名使用类级 TF-IDF。垂类内按互动分取前 30% 共 1,277 条作为候选。自动精选允许叶内前 35% 补充小众主题，过滤强推广、正文不足 120 个汉字或少于 45 个不同汉字的记录，再按质心相似度分配 1 至 3 个叶标签。阈值见 `config/corpus_v2.json`。
- 路由器在 L1 置信度不足 0.65 或前两名差距不足 0.15 时考虑两个垂类。若近邻证据都指向首选垂类，且问题没有第二垂类的关键词，则收窄至首选。L3 基础分使用分类概率、质心相似度、关键词重合度，权重为 0.60、0.30、0.10。
- 查询时从社区库取最多 8 篇相近帖。按帖子所属垂类内的最近质心归类，结合共享短语和余弦相似度加权投票。某垂类获得至少一半票重时，该垂类的 L3 分数由 60% 基础分、40% 近邻支持度组成。旅游标签额外检查查询和近邻中的主题词，抑制无依据的地名。保留达到绝对阈值和垂类内最高分 60% 的至多 3 个叶标签，证据不足时回退到父分支。显式指定的叶标签不受自动路由影响。
- 查询向量由双路检索共享，社区检索复用路由阶段的全库相似度。五折交叉验证仍只衡量原始分类器和质心对文档聚类标签的复现能力，不包含在线查询的近邻修正。
- 每路取前 50 个候选，用 BM25 权重 0.45、向量权重 0.55 做 RRF，常数为 60。相关性由归一化 RRF、非负向量相似度、按 IDF 加权的查询词覆盖率组成，权重分别为 50%、35%、15%。同一名次的双路候选按最终分数合并。向量相似度下限为 0.45，存在动态专名却未匹配时需达到 0.78 才放行。专名由词性、文档频率和复合名称规则识别，可能有漏检或误判。
- 社区库相对快照计算年龄，时间权重为 `1 - p × (1 - 2^(-天数/90))`。配方和方法类、普通问题、易变信息的 p 分别为 0.02、0.08、0.24。精选库不衰减。参数和意图规则见 `backend/app/freshness.py`。SSE 的 tool_end 提供 freshness，命中明细含 relevance、time_weight、score。

## 在线事实核验

V2 请求在开始时读取服务器本地日期，分别传递 current_date、tomorrow、snapshot 和每条资料的 published_at。实时问题由程序先提示快照的时效限制。静态资料无法核实当前库存、余票或价格。

在线模型先按事实返回引用编号与引文。程序核对编号、原文、数值和日期，必要时补入同一篇的标题或摘录，禁止跨帖拼接数字或用并列编号推断对应关系。另一次同模型请求只返回通过核验的事实 ID。SSE 在核验完成后按事实发送 answer_delta，未通过的草稿不会下发。done.verification 含通过项与对应引文、过滤数量。没有可支持事实时允许保留检索资料并返回无法确认。此流程增加调用量和首段等待时间，不能保证所有语义判断正确。

## 可选在线能力

默认不发起付费调用。以下命令分别用于批量润色、增量精审和在线问答，均需配置 DeepSeek 密钥。启用后会把相关标题、帖子文本或问题与摘录发送到模型服务。首次精审建议限制条数。

```powershell
& $py -m backend.app build-v2 --live-naming
& $py -m backend.app build-v2 --live --limit 2
& $py -m backend.app ask "上海有哪些火锅店？" --profile v2 --live
```

每次构建重新生成离线初稿，若需同时润色和精审，可同时传入两项开关。润色按四个垂类各发一批。精审最多四路并发，缓存位于 `runs/v2/reviews/`，按模型、提示词、内容和候选标签区分。`--limit` 限制新增审核篇数，已缓存记录继续应用，未审核记录保留离线结果。省略限制时会审核全部离线入选记录，可能产生大量请求。Web 的 `AGENTIC_SEARCH_LIVE=1` 仅影响问答。

## 验收与评测

```powershell
$env:AGENTIC_SEARCH_PROFILE = 'v1'
$env:AGENTIC_SEARCH_LIVE = '0'
& $py -m pip check
& $py -m unittest discover -s backend/tests -v
& $py -m backend.app.eval_v2
npm.cmd --prefix web run typecheck
npm.cmd --prefix web run test
npm.cmd --prefix web run build
```

专项评测同时读取 V1 社区库和 V2 全套索引。首次运行会为去掉标题和标签的正文单独编码，缓存在 `runs/v2/`。结果见 [评测报告](../runs/v2/retrieval_eval_report.md) 与 [逐题明细](../runs/v2/metrics.json)。V1 正式评测命令仍为 `python -m backend.app.eval`。

### 初次构建基线（动态重排前）

初次离线构建有 17 个二级分支和 66 个叶标签，精选 1,052 篇，叶覆盖率 100%。文档五折验证中 L1 Top-1 为 98.52%，级联叶标签 Top-3 为 96.82%。该指标衡量分类器对固定聚类标签的复现能力。叶簇加权轮廓系数为 0.0338，主题之间存在重叠，自动标签仍需抽样检查。

140 条检索题按单个目标帖统计，混合检索 Recall@6 为 36.43%，纯 BM25 为 14.29%，纯向量为 20.00%。其他相关帖没有人工标注，不能直接据此估算问答通过率。T15 和另外 20 个未收录专名均未误召回，10 个在库专名均能在前六条中找到。样本有限，不能保证所有未知名称都会被拦截。
