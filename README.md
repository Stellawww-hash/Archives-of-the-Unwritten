# Archives of the Unwritten

本项目是一个本地 MCP 服务 + Web dashboard。后端用 Markdown bucket 做长期条目存储，前端提供桌面控制台、手机页、星图和配置页面。

这份 README 是给后续维护者和 AI 助手看的：先读这里，再动代码，少靠猜。

## 快速启动

安装依赖：

```powershell
pip install -r requirements.txt
```

本地 dashboard / HTTP 服务：

```powershell
python -m uvicorn server:mcp.streamable_http_app --factory --host 0.0.0.0 --port 8000 --log-level info
```

打开：

```text
http://127.0.0.1:8000/dashboard
```

MCP stdio 场景可以直接运行：

```powershell
python server.py
```

如果要用 `python server.py` 起 HTTP 服务，需要设置：

```powershell
$env:OMBRE_TRANSPORT="streamable-http"
python server.py
```

## 目录结构

```text
.
├─ server.py                 # MCP 工具、HTTP API、dashboard 静态路由、运行时配置
├─ bucket_manager.py         # Markdown bucket CRUD、搜索、状态切换、命中统计
├─ dehydrator.py             # 历史命名；现在主要负责 AI 打标、摘要/合并/重打标辅助
├─ recall_engine.py          # recall/seek 的候选融合与打分
├─ memory_edges.py           # 显式记忆关系边
├─ cooccurrence_graph.py     # 精确共现图，用于召回 graph 分
├─ reflection_engine.py      # 关系天气、日印象、关系边/和弦类 enrichment
├─ decay_engine.py           # 权重衰减、settled/archive 相关权重
├─ import_memory.py          # 对话导入、导入状态、导入结果和审阅
├─ gateway.py                # OpenAI/Anthropic 兼容代理网关；不自动注入记忆
├─ utils.py                  # config 加载、时间、日志、文本工具
├─ config.example.yaml       # 配置模板
├─ config.yaml               # 本地配置；被 gitignore 忽略
├─ state/                    # 运行时配置、登录态等；被 gitignore 忽略
├─ buckets/                  # Markdown bucket 数据；被 gitignore 忽略
├─ dashboard.html            # 桌面 dashboard 主页面
├─ v2/
│  ├─ auth-token.js          # 前端 fetch 兼容/鉴权层。后端已有接口不要在这里 mock。
│  ├─ console/index.html     # 桌面控制台页面
│  ├─ mobile/index.html      # 手机入口；宽屏非手机 UA 会跳回 /dashboard
│  ├─ mobile/app.jsx         # 手机端 React 逻辑
│  ├─ mobile/app.css         # 手机端样式
│  ├─ cells/index.html       # cells 旧视图
│  ├─ network/index.html     # 星图页面
│  └─ assets/, network/assets/ # 打包资源、字体、静态 chunk
├─ docs/Tool Guide.md        # 给 MCP 使用者看的简版工具说明
├─ INTERNALS.md              # 较短的内部说明
├─ tests/                    # pytest 测试
└─ scripts/                  # 部署、导入、Supabase 同步、清理脚本
```

## 数据存储

bucket 是带 YAML frontmatter 的 Markdown 文件。主要目录：

```text
buckets/
├─ dynamic/     # 普通条目
├─ permanent/   # 长期核心条目
├─ feel/        # 感受、whisper、日印象、关系天气等
├─ archive/     # 低活跃归档
└─ trash/       # 软删除回收站
```

常见 metadata 字段：

| 字段 | 用途 |
| --- | --- |
| `id` / 文件名 | bucket 精确 ID |
| `name` | 标题 |
| `type` | `dynamic` / `permanent` / `feel` / `archive` |
| `kind` | 结构标记，如 `memory`、`core`、`followup`、`wake_context`、`floating_feeling`、`sourced_feeling` |
| `tags` | 标签；用户最多给 3 个，AI 打标可继续追加 |
| `importance` | 1-10 |
| `domain` | 主题域 |
| `valence` / `arousal` | 情感坐标 |
| `summary` | 摘要；召回时优先发摘要，没有摘要才发正文 |
| `settled` | 已沉底/已安置；旧的 `resolved` 前端口径已逐步改成 settled |
| `pinned` / `protected` | 常驻/核心类优先条目 |
| `anchor` | 少量长期锚点，和 pinned/protected 不是一回事 |
| `created` / `updated_at` / `last_active` | 时间字段 |

已废弃或不再主动使用的旧机制：年轮/comment、digested/processed-state、自动脱水作为主流程。

## MCP 工具

当前只暴露 5 个 MCP 工具。工具定义在 `server.py` 的 MCP tool 区域。

| 工具 | 作用 |
| --- | --- |
| `enter` | 读取当前接续入口。返回结构化 JSON：`handoff`、`core`、`anchors`。 |
| `inscribe` | 创建新条目。只需要正文、重要性、最多三个标签和结构标记。 |
| `seek` | 不知道精确 ID/标题时按关键词查找。 |
| `open` | 按精确 ID 或精确标题读取，可逗号/换行一次读多条。 |
| `gather` | 按创建时间收集最近条目，默认最近 24 小时。 |

### `enter` 返回什么

`enter()` 返回结构化对象，不是拼接文本：

- `status`: `ok` 或 `empty`
- `handoff`: 当前接续条，来自未 `settled` 的 `wake_context` / `session_context`
- `core`: 最多 3 条 `protected` 或 `pinned`
- `anchors`: 最多 2 条 `anchor=true`，排除 `pinned/protected/permanent/feel`

读到 `handoff` 后，后端会把当前接续条 `settled=true`，让它沉底。多条 wake context 存在时，只保留最新一条，其余也会沉底。

### `inscribe` 的结构标记

`inscribe(content, importance, tags, permanent, followup, feeling, sourced_feeling, wake_context)`：

- 默认：`dynamic`，`kind=memory`
- `permanent=true`：`type=permanent`，`kind=core`，`pinned=true`，`importance=10`
- `followup=true`：`kind=followup`，自动加 `followup`、`todo` 标签
- `feeling=true`：`type=feel`，`kind=floating_feeling`，自动加 `feeling`、`whisper`
- `sourced_feeling=true`：`type=feel`，`kind=sourced_feeling`，自动加 `feeling`、`sourced_feeling`
- `wake_context=true`：`kind=wake_context`，自动加 `wake_context`，作为下一次 `enter` 的 handoff

如果 `permanent`、`followup`、`feeling` 三个同时为真，后端会回落为普通 dynamic，避免分类冲突。

## 召回和搜索

主要路径：

- MCP `seek`: 使用 `recall_engine.select_recall_candidates`，返回匹配条目和调试信息。
- MCP `open`: 精确 ID/标题读取，支持 archive。
- MCP `gather`: 读最近创建的 active 条目，不包含 archive。
- HTTP `/api/recall`: dashboard 的召回模拟。返回 `graph_score`、`keyword_score`、`importance_score`、`freshness_score`。
- HTTP `/api/breath-debug`: dashboard 调试用。

显式边来自 `memory_edges.py`，共现图来自 `cooccurrence_graph.py`。只有图里实际连着的条目才会贡献 graph 分。

## Dashboard 和前端入口

主要页面：

| URL | 文件 | 说明 |
| --- | --- | --- |
| `/dashboard` | `dashboard.html` | 桌面主页面。窄屏或手机 UA 会自动跳 `/mobile`。 |
| `/mobile` | `v2/mobile/index.html` | 手机页。宽屏且非手机 UA 会跳回 `/dashboard`。 |
| `/console` | `v2/console/index.html` | 桌面控制台/配置页。 |
| `/network` | `v2/network/index.html` | 星图/关系网络。 |
| `/cells` | `v2/cells/index.html` | cells 旧视图。 |

`v2/auth-token.js` 会包一层 `window.fetch`，用于登录态和旧前端接口兼容。重要规则：

- 后端已经有真实接口时，不要在 `auth-token.js` 里返回假成功/空数组。
- 现在 `/api/config/api/*`、`/api/import/*`、`/api/trash*`、`/api/bucket/*/delete|restore|purge|redehydrate|merge-*`、`/api/hit-stats`、`/api/recent-searches` 都应直通后端。
- 如果页面看起来“按钮成功但数据没变”，第一优先检查 `v2/auth-token.js` 有没有拦截。

## HTTP API 分组

核心路由都在 `server.py`。

### 认证和静态页面

- `/auth/status`
- `/auth/setup`
- `/auth/login`
- `/auth/logout`
- `/health`
- `/dashboard`
- `/mobile`
- `/console`
- `/network`
- `/cells`
- `/v2/{path:path}`

首次打开 dashboard 会走本地密码设置。登录 session 存在 `state/.dashboard_sessions.json`。

### bucket CRUD

- `GET /api/buckets`
- `POST /api/memories`
- `POST /api/bucket/create`
- `GET /api/bucket/{bucket_id}`
- `PATCH /api/bucket/{bucket_id}`
- `POST /api/bucket/{bucket_id}/summary`
- `POST /api/bucket/{bucket_id}/update`
- `POST /api/bucket/{bucket_id}/delete`
- `POST /api/bucket/{bucket_id}/restore`
- `POST /api/bucket/{bucket_id}/purge`
- `GET /api/trash`
- `POST /api/trash/empty`

### 摘要、重打标、合并

- `POST /api/bucket/{bucket_id}/summary`
- `POST /api/bucket/{bucket_id}/redehydrate`
- `POST /api/bucket/{bucket_id}/redehydrate-commit`
- `POST /api/bucket/{bucket_id}/merge-preview`
- `POST /api/bucket/{bucket_id}/merge-commit`

摘要不会自动生成；前端编辑页手动生成或手写后保存。召回时如果有 `summary`，优先发 `summary`。

### 搜索、召回、统计

- `GET /api/search`
- `GET /api/recall`
- `GET /api/breath-debug`
- `GET /api/hit-stats`
- `POST /api/hit-stats/reset`
- `GET /api/recent-searches`

### 导入

- `POST /api/import/upload`
- `GET /api/import/status`
- `POST /api/import/pause`
- `GET /api/import/patterns`
- `GET /api/import/results`
- `POST /api/import/review`

实现主要在 `import_memory.py`，HTTP 包装在 `server.py`。

### 星图和关系边

- `GET /api/network`
- `GET /api/edges`
- `POST /api/edges`
- `POST /api/edges/review`
- `DELETE /api/edges`

关系类型定义在 `memory_edges.py`。自动候选需要用户在前端 review 后才成为显式边。

### 配置

- `GET /api/config`
- `POST /api/config`
- `GET /api/config/api`
- `POST /api/config/api/profile`
- `POST /api/config/api/profile/{id}/delete`
- `POST /api/config/api/active`
- `POST /api/config/api/test`
- `GET/POST /api/config/strategy`
- `GET/POST /api/decay-config`
- `POST /api/decay-config/reset`
- `GET/POST /api/scoring-config`
- `POST /api/scoring-config/reset`
- `GET/POST /api/prompts-config`
- `POST /api/prompts-config/reset`
- `POST /api/prompts-config/align-upstream`
- `GET /api/status`

API profile 存在 `state/config.runtime.yaml` 的 `api_profiles` 下。激活 profile 会同步更新当前 `tagging` 和内存里的 `dehydrator` 实例。

## 配置加载顺序

配置入口在 `utils.load_config()`。

大致顺序：

1. 内置 defaults
2. `config.yaml`
3. `state/config.runtime.yaml` 或 `OMBRE_RUNTIME_CONFIG_PATH`
4. 环境变量覆盖

敏感 key 优先用环境变量：

- `OMBRE_API_KEY`
- `OMBRE_BASE_URL`
- `OMBRE_TAGGING_BASE_URL`
- `OMBRE_TAGGING_MODEL`
- `OMBRE_MODEL`
- `OMBRE_REFLECTION_API_KEY`
- `OMBRE_REFLECTION_BASE_URL`
- `OMBRE_REFLECTION_MODEL`
- `OMBRE_DASHBOARD_PASSWORD`

本地不提交：

- `config.yaml`
- `state/`
- `buckets/`
- `*.log`
- `.env`

## AI/模型使用点

`tagging` 模型目前用于：

- `inscribe` 时自动打 `domain`、`valence`、`arousal`、`suggested_name`、AI tags
- 手动生成摘要
- 手动重打标/重提取
- 合并预览/提交里的文本合并

`reflection` 可以单独配置模型；没配时通常回退到 tagging 配置。

## 修改时优先看哪里

| 要改什么 | 优先看 |
| --- | --- |
| MCP 工具行为 | `server.py` 的 `@mcp.tool` 区域 |
| dashboard API | `server.py` 的 `@mcp.custom_route` 区域 |
| bucket 文件格式/状态 | `bucket_manager.py` |
| 搜索/召回排序 | `recall_engine.py`、`bucket_manager.py`、`cooccurrence_graph.py` |
| 显式关系边 | `memory_edges.py`、`/api/edges` |
| 自动和弦/关系天气/日印象 | `reflection_engine.py` |
| AI 打标/摘要/合并 | `dehydrator.py` |
| 导入页面和导入逻辑 | `import_memory.py`、`v2/mobile/app.jsx`、`v2/console/ombre-bridge.js` |
| 手机端 UI | `v2/mobile/app.jsx`、`v2/mobile/app.css` |
| 桌面页 UI | `dashboard.html`、`v2/console/index.html` |
| 前端请求莫名不进后端 | `v2/auth-token.js` |
| runtime 配置页面 | `v2/console/index.html`、`server.py` 配置路由 |

## 常用验证

语法检查：

```powershell
python -m py_compile server.py bucket_manager.py dehydrator.py decay_engine.py reflection_engine.py import_memory.py
```

测试：

```powershell
pytest -q
```

只测静态 dashboard：

```powershell
pytest -q tests/test_dashboard_static.py
```

确认服务活着：

```powershell
Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8000/health
```

查 8000 端口当前进程：

```powershell
Get-NetTCPConnection -LocalPort 8000 -State Listen |
  Select-Object -ExpandProperty OwningProcess |
  ForEach-Object { Get-CimInstance Win32_Process -Filter "ProcessId=$_" }
```

## 维护注意

- 不要把 `buckets/`、`state/`、`config.yaml`、日志提交进 git。
- 不要把后端已有的接口在 `v2/auth-token.js` 里 mock 成假成功。
- dashboard 页面有缓存时，改 `auth-token.js` 后记得更新 HTML 里的 `?v=...`。
- `dehydrator.py` 文件名是历史遗留，不代表现在还保留“自动脱水”主机制。
- `settled` 是当前沉底字段；旧文案里的 resolved/digested 不应重新引回核心流程。
- `anchor`、`pinned`、`protected` 含义不同：anchor 是少量长期锚点；pinned/protected 是 `enter` core 区的优先来源。
- `wake_context` 是一次性 handoff：`enter` 读完会沉底，不适合作为长期常驻。

