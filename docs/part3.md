# 第三部分｜北京漫游桌面网页与 FastAPI 接口

已完成 FastAPI 服务、有界多轮上下文消解、React + TypeScript + Vite 桌面问答页及端到端本地联调。全程默认运行在**离线本地模式**，未调用 DeepSeek 付费接口，未进入第四部分（60 次正式评测）。

## 交付清单

| 路径 | 说明 |
| --- | --- |
| `backend/app/api.py` | FastAPI 服务，提供 `GET /api/health` 与 `POST /api/search`（Fetch + SSE 流式推送、客户端断连取消、未就绪 503 防护，以及可选 `web/dist` 同源托管）。 |
| `backend/app/agent.py` | 扩展 `Agent.events(query, mode="dual", context=None, cancel_event=None)`，完全兼容第二部分单轮调用与 CLI。 |
| `backend/app/offline.py` | 新增有界多轮上下文规则消解（承接地点/同行人、新条件覆盖旧条件、换目的地不串题、待澄清原问接续）。 |
| `backend/app/schemas.py`、`prompts.py` | 新增 `ContextTurn`、`SearchContext`、`SearchRequest` 及 `Plan.resolved_query`（保留 `COMMON`/`REVIEW` 不变，兼容既有精选库缓存指纹）。 |
| `backend/requirements.lock` | 新增 `fastapi`、`uvicorn` 及其依赖锁文件。 |
| `backend/tests/test_api.py` | 覆盖健康检查、参数校验、dev01–03 SSE 流、多轮追问、澄清接续、部分通道失败、断流与取消。 |
| `web/` | React 19 + TypeScript + Vite 桌面应用源码、`package.json`、`package-lock.json`、SSE 解析器、状态机与组件。 |
| `web/src/__tests__/` | 含第二部分真实 JSONL 回放、UTF-8 跨块拆包、引用缓冲校验、历史引用回查、停止/重试/断流与 XSS 防护测试。 |

## 本地启动、构建与停止（Windows PowerShell）

### 方式一：单服务运行（FastAPI 同源托管已构建的 `web/dist`）

```powershell
Set-Location -LiteralPath 'F:\AgenticSearch'
$env:PYTHONUTF8 = '1'
.\.venv\Scripts\python.exe -m uvicorn backend.app.api:app --host 127.0.0.1 --port 8000
```

- 浏览器访问：`http://127.0.0.1:8000`
- 停止服务：在启动终端按 `Ctrl + C`。

### 方式二：前后端开发联调（Vite 同源代理 `/api` 到 `127.0.0.1:8000`）

终端 1（后端）：

```powershell
Set-Location -LiteralPath 'F:\AgenticSearch'
$env:PYTHONUTF8 = '1'
.\.venv\Scripts\python.exe -m uvicorn backend.app.api:app --host 127.0.0.1 --port 8000
```

终端 2（前端）：

```powershell
Set-Location -LiteralPath 'F:\AgenticSearch\web'
npm.cmd run dev
```

- 浏览器访问：`http://127.0.0.1:5173`
- 停止服务：在两个终端分别按 `Ctrl + C`。

### 构建与全量测试命令

```powershell
Set-Location -LiteralPath 'F:\AgenticSearch'
$env:PYTHONUTF8 = '1'
$py = '.\.venv\Scripts\python.exe'
& $py -m pip check
& $py -m unittest discover -s backend/tests -v

Set-Location -LiteralPath 'F:\AgenticSearch\web'
npm.cmd run typecheck
npm.cmd run test
npm.cmd run build
```

## 验证范围与边界

- **实际运行模式**：全程使用 `offline`（`local-rules-v1`）与本地语料（社区库 31 篇、离线精选库 6 篇，快照 `2026-09-03`），**未发生任何付费 API 调用**。
- **真实端到端验证**：通过真实本地 FastAPI + 浏览器验证首页推荐填入与草稿保护、dev01/dev02/dev03、八达岭直通车→高铁追问、澄清接续、异地城市提示、零命中保留右栏、跨轮 `[1]` 历史引用回查与返回最新、刷新清空，以及 `1024×700`、`1280×720`、`1366×768`、`1440×900`、`1920×1080` 五组桌面视口布局。
- **自动化模拟验证**：单路检索失败、生成中断、主动停止后忽略迟到片段、重试不覆盖新草稿、HTTP 503 未就绪、无效引用编号 `[99]`、UTF-8 跨字节拆包、中文输入法选词与 XSS 文本渲染通过前后端自动化测试覆盖。
- **当前限制**：
  1. 真实 DeepSeek 在线模式（多轮语义理解、时延与计费）未经授权，尚未联调验证。
  2. 离线规则仅支持明确地点、同行人与交通方式的多轮消解，复杂语义指代仍依赖后续开启在线模型或用户澄清。
  3. 仅验收桌面浏览器，移动端布局与第四部分 60 次正式评测留待后续阶段。
