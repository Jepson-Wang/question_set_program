# 学生学情分析系统

基于 LangGraph ReAct 的 AI 辅导后端。学生提交题目或自然语言请求后，Agent 自主选择工具完成知识点提取、变式题生成、通用问答和画像读写；三层记忆（Redis 短期窗口 + MySQL 对话归档 + MySQL 长期画像）维持跨轮上下文；另有一条 RAG 知识库入库链路，把 PDF / Word 资料和模型生成的题目经第三方复核后写入题库。

后端在 `backend/`（FastAPI），前端在 `frontend/`（React 19 + Vite + TypeScript + Tailwind v4）。

---

## 架构总览

```
                 ┌────────────── frontend (React, SSE) ──────────────┐
                 └───────────────────────┬───────────────────────────┘
                                         │ JWT
┌────────────────────────────────────────▼─────────────────────────────────────┐
│ FastAPI                                                                       │
│   /login   /sessions   /health   /agent/analyse   /agent/analyse/stream       │
│                                        │                                      │
│                       会话归属校验（404）→ 按 session_id 加锁排队              │
│                                        │                                      │
│   ┌─────────────── LangGraph ReAct ────▼──────────────────────┐               │
│   │  react_think ──(action)──▶ execute_tool ──▶ react_think … │  最多 8 轮    │
│   │      │                        │ 身份注入 / 调用预算 / 参数校验            │
│   │      └─(final_result)─▶ END   ▼                            │               │
│   │                 8 个 Tool  +  Skill 剧本（SKILL.md 热加载） │               │
│   └───────────────────────────────────────────────────────────┘               │
│                                        │                                      │
│   记忆： Redis 短期窗口 ──Lua 原子淘汰──▶ pending ──后台归档──▶ MySQL 原文 + 摘要 │
│         Redis 画像候选池 ──频次确认──▶ MySQL 长期画像（注入 system prompt）      │
└───────────────────────────────────────────────────────────────────────────────┘

RAG 入库（CLI）： PDF/Word → 结构化 → 精确去重 → 向量化 → 近似去重 → 第三方复核
                 → Chroma 向量库 + BM25/知识点倒排索引      （不通过 → MySQL 隔离区）
```

---

## 核心设计

每条按「遇到的问题 → 怎么做 → 保证了什么」组织，括号里是代码位置。

### 1. 短期记忆：并发安全的窗口 + 可靠归档

- **问题**：最初把会话窗口存成一个 JSON 字符串，每次「读出 → Python 里改 → 写回」，两个并发请求会互相覆盖、丢消息。
- **做法**：
  - 窗口改为 Redis LIST，「LPUSH + 续 TTL + 超限条目 RPOPLPUSH 到 pending 队列」写成一段 Lua 脚本，一次 `EVAL` 原子执行（`agents/memory/short_term_memory.py`）。
  - 被挤出的条目由后台 `asyncio.Task` 写入 MySQL `memory_record`，**写成功才从 pending 删除（ack）**；以原始条目的 sha1 作唯一键，重试写同一条会被数据库挡下（`agents/memory/memory_manager.py`）。
  - 后台任务集合持有强引用，防止事件循环只持弱引用导致任务被回收；关停时先等待在途任务，超时再取消。没归档完的条目由下次启动时的 `drain_pending()` 补做。
- **保证**：写入不丢、归档至少一次且不重复（at-least-once + 幂等），进程在任意时间点崩溃都能恢复。

### 2. 会话摘要：从原文重算，不在摘要上叠摘要

- **问题**：增量摘要（在上一版摘要上继续压缩）每轮都会失真，越聊越偏。
- **做法**：每新增 5 条归档记录，就从**原始记录**重新生成一次会话摘要；单次输入有条数、单条字数和总字数上限，并按输入长度设置超时（`agents/agent/session_digest_agent.py`）。摘要失败只记日志，下一批归档时重试。
- **保证**：摘要是可重跑的派生数据，原文永远是事实来源；单次摘要的 token 成本有上界。

### 3. 用户画像：频次确认 + 跨存储一致性

- **问题**：学生说一次「这次简单点」不代表长期偏好；而画像同时涉及 Redis 和 MySQL，没有分布式事务。
- **做法**：
  - 年级、学科直接落库；薄弱点、偏好先进 Redis 候选池，**同一取值被提交达到阈值（默认 2 次）才写入 MySQL**。取值是枚举，定义在 `agents/skills/profile_schema/SKILL.md` 的词表里，字符串相等即语义相等，计数才成立；词表外的内容转存 `notes`。
  - 计数是一段 Lua 脚本：同值 +1 并续期，不同值重置为 1。脚本**先读、最后只写一次**，因为 Lua 没有回滚，中途出错不会留下半成品（`agents/memory/profile_candidates.py`）。
  - 先写 MySQL，再对候选做 compare-and-delete（只删取值仍等于晋升值的字段），避免误删并发写入的新值。
  - MySQL 侧用 `SELECT ... FOR UPDATE` 读取再整列重写 JSON，防止并发更新丢失；首次建档依赖 `user_id` 唯一约束，冲突时转为更新（`dao/user_profile_mapper.py`）。
- **保证**：任一步失败的结果是「下次再晋升一次」，配合幂等合并，只会重复、不会丢失。
- 画像在每次请求开始时格式化一次，放进 **system prompt** 而不是用户输入，避免模型把「函数=薄弱」读成「用户在问函数」。

### 4. 同会话请求串行化

- **问题**：同一会话的两个请求并发执行时，提问和回答会交叉落库，一个问题配上另一个问题的答案；两次请求读到的上下文快照也会互相踩。
- **做法**（`core/session_lock.py`）：
  - 每个 `session_id` 一把 `asyncio.Lock`，同会话排队、不同会话并行。锁覆盖整个请求：写提问 → 构建上下文 → 跑 Agent → 写回答 → 写记忆。
  - 锁条目按「持有者 + 等待者」引用计数，归零即回收，锁字典不会随会话数无限增长；等待者也必须计数，否则持有者一走条目被回收，同一会话会出现两把锁。
  - 流式接口不能用 `async with`（函数返回时流还没开始发），改为手动加锁，在生成器的 `finally` 和自定义响应类 `__call__` 的 `finally` 两处释放，`release` 幂等。客户端断开时 async generator 的 `finally` 不会立即执行，靠响应类这一层兜底，会话不会被锁死（`api/user_api/agent_api.py`）。
  - 会话归属校验放在锁外，统一返回 404：越权请求占不到别人的锁，也无法枚举会话 id。

### 5. ReAct Agent 的可控性

- **问题**：模型会对不满意的工具反复重试、把用户身份当参数乱填、或者在轮次用尽时返回空答案。
- **做法**（`agents/agent/react_agent.py`）：
  - `react_think` / `execute_tool` 双节点循环，最多 8 轮。解析层同时认正文 JSON `{thought, action, action_args, final_result}` 和原生 `tool_calls`；任何解析失败都降级为一次终止回答，不会让异常打断整张图。
  - **工具调用预算**：每个工具单次请求最多调用 3 次（`TOOL_MAX_CALLS` 可单独配置）。超限的调用不执行，而是回一条 observation 让模型换思路；剩余预算同时写进 system prompt，模型能提前规划。
  - **身份注入**：`user_id` / `session_id` 由服务端从 token 取出并覆盖模型填写的值，提示词注入无法诱导越权读写他人数据。
  - 最后一轮模型仍想调工具时，改用已有的真实工具结果作答，并过滤掉写给模型的内部提示和 Skill 剧本。
  - 按工具 `_arun` 的签名丢弃多余参数，缺必填参数和工具异常都转成 observation，不向模型回显异常原文。

### 6. Tools 与 Skills 分离

| 维度 | Tools | Skills |
|---|---|---|
| 形态 | LangChain `BaseTool` 子类，全部 async | `agents/skills/<name>/SKILL.md` |
| 性质 | 可执行的工具 | 剧本（prompt）+ 可选的可执行代码块 |
| 注册 | `agents/tools/__init__.py` 的 `TOOLS` | 目录 + frontmatter 自动发现 |
| 更新 | 改代码，重启 | 改文件，按 mtime 缓存，下次调用生效 |

Agent 需要时用 `load_skill_tool` 把剧本拉进上下文。`SKILL.md` 里的 `skill:validator`、`skill:vocab` 代码块由 `skill_runner.py` 执行：同一份 Markdown 既给模型读，又给代码用来校验，规则和校验不会漂移。只给入库流程用的 Skill 标记为 `visibility: internal`，不会出现在 Agent 的 Skill 列表里。

### 7. RAG 入库：先去重、再复核、失败即拒

- **问题**：资料里抽出来的题和模型生成的题都可能重复或答案错误，直接入库会污染后续检索。
- **做法**（`agents/rag/ingest/service.py`）：

  ```
  精确去重 → 向量化 → 近似去重 → 第三方复核 → 写入向量库 → 重建词法索引
                                     └→ 不通过的进隔离区（MySQL rag_quarantine）
  ```

  - 两级去重都在复核之前：重复的题不值得再花一次裁判调用。题目 id 是规范化题干的 sha1，重复入库天然幂等。
  - 裁判必须与出题模型**不同家族**，否则会偏袒同家族模型的输出；裁判先**独立解题**再与给定答案比对，而不是问「这个答案对吗」。
  - **失败即拒**：调用失败、输出解析不了、检查项不是字面的 `true`，一律判不通过进隔离区；隔离区状态用条件更新，多人同时审核只有一人生效。
  - 教材讲解来自权威原文，只做精确去重，不经复核。
- **存储层**（`agents/rag/store/`）：向量库用 Protocol 抽象，内存实现与 LlamaIndex + Chroma 实现跑同一套契约测试；Chroma 适配层处理了分数换算（`exp(-距离)` 换回余弦）、`add` 不覆盖、距离空间校验等静默错误。BM25 用 jieba 搜索引擎模式分词，索引以不可变快照整体替换，检索时不加锁也看不到建了一半的索引。

### 8. 测试与 CI

- 400+ 个测试用例：假 LLM 的单元测试、SQLite 的 DAO 测试、真实 Redis（db 15）测试、真实 MySQL 行锁并发测试、原始 ASGI 协议的断连测试。
- CI（`.github/workflows/ci.yml`）启动 `redis:8.0` 和 `mysql:8.4`，设置 `REQUIRE_REDIS=1` / `REQUIRE_MYSQL=1`，缺服务时直接失败而不是跳过；另有 ruff、hadolint、actionlint、前端构建和镜像构建冒烟。
- 读配置的模块在子进程里测试；测试用 AST 扫描代码里所有 `getenv`，与 `tests/isolation.py` 的 `CONFIG_KEYS` 双向比对，防止测试静默读到宿主机的配置。

---

## 技术栈

| 领域 | 选型 |
|---|---|
| Web | FastAPI、Uvicorn、SSE |
| Agent | LangGraph、LangChain |
| LLM | 阿里云 DashScope（OpenAI 兼容端点） |
| 存储 | MySQL 8（SQLAlchemy async + asyncmy）、Redis 8.0+、Chroma |
| 检索 | LlamaIndex、rank_bm25、jieba |
| 鉴权 | JWT（HS256，PyJWT）、bcrypt |
| 前端 | React 19、Vite、TypeScript、Tailwind v4、KaTeX |
| 工程 | pytest、ruff、GitHub Actions、Docker |

---

## 快速开始

### 前置条件

- Python 3.14
- MySQL 8（需要先手动 `CREATE DATABASE`，表由启动钩子自动创建）
- **Redis 8.0 及以上**：画像候选池用到 `HSETEX`，启动时会检查版本，低于 8.0 拒绝启动
- Node.js 24（前端）

### 1. 安装依赖

```bash
python -m venv backend/.venv
source backend/.venv/bin/activate      # Windows: backend\.venv\Scripts\activate
pip install -r backend/requirements.txt
```

### 2. 配置 `backend/.env`

```dotenv
# 必填
API_KEY=                   # DashScope API Key
API_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
MODEL_NAME=qwen-plus       # 默认模型（ReAct 主循环）
EMBEDDING_MODEL=text-embedding-v4
SQL_DATABASE_URL=mysql+asyncmy://user:pass@host:3306/dbname
JWT_SECRET_KEY=            # 缺失时服务拒绝启动
REDIS_HOST=
REDIS_PORT=6379
REDIS_USERNAME=
REDIS_PASSWORD=

# 可选：各子 Agent 的模型覆盖，留空则用 MODEL_NAME
COMMON_MODEL=
EXTRACT_MODEL=
QUESTION_SET_MODEL=
DIGEST_MODEL=

# 可选：行为开关
APP_DEBUG=                 # 默认关闭
CORS_ALLOW_ORIGINS=        # 逗号分隔，默认 *
PROFILE_PROMOTE_THRESHOLD= # 偏好晋升阈值，默认 2

# RAG 入库需要：裁判模型（必须与 MODEL_NAME 不同家族）
JUDGE_API_URL=
JUDGE_API_KEY=
JUDGE_MODEL=
```

`.env` 按绝对路径加载，从哪个目录启动都能读到。调参类配置写错时回落到默认值并记 error 日志，不会阻止启动；密钥类配置缺失则直接拒绝启动。

### 3. 启动后端

必须在**仓库根目录**运行（代码使用 `backend.*` 绝对导入）：

```bash
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --reload
```

启动时依次：检查 Redis 版本 → 自动建表 → 补做上次未完成的记忆归档。OpenAPI 文档位于 `http://127.0.0.1:8000/docs`。

### 4. 启动前端

```bash
cd frontend
npm ci
npm run dev        # http://localhost:5173，/login /agent /sessions /health 代理到 8000
```

### Docker

```bash
docker build -t question-set .
docker run --env-file backend/.env -p 8000:8000 question-set
```

镜像以非 root 用户运行，`HEALTHCHECK` 探测 `/health`。

---

## 请求流程

```
POST /agent/analyse/stream   { session_id, text }
  │ JWT 鉴权（用户身份只取自 token）
  │ 校验会话归属，不属于当前用户 → 404
  │ 获取会话锁（同会话排队）
  │ 写入用户消息（chat_message）
  │ 构建状态：
  │    user_input   = 会话摘要 + 最近 3 轮原文 + 当前问题
  │    system prompt = 工具/Skill 清单 + 长期画像 + 剩余调用预算
  │ 运行 ReAct 图，逐节点推送 SSE：thinking / observation / skill_loaded / result
  │ 写入助手消息
  │ 写入短期记忆（原始用户文本，不含拼接的上下文）→ 超限条目后台归档
  └ 释放会话锁，推送 [DONE]
```

展示用的完整对话存在 `chat_session` / `chat_message`；模型看到的上下文来自记忆系统，经过裁剪和摘要。两者分开写入。

---

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/login/register` | 注册 |
| POST | `/login/login` | 登录，返回 JWT（24 小时有效） |
| POST | `/sessions` | 新建会话 |
| GET | `/sessions` | 当前用户的会话列表 |
| GET | `/sessions/{session_id}/messages` | 会话的历史消息 |
| POST | `/agent/analyse` | 运行 Agent，一次性返回结果 |
| POST | `/agent/analyse/stream` | 运行 Agent，SSE 推送过程与结果 |
| GET | `/health` | 存活探针，不访问依赖 |
| GET | `/health/ready` | 就绪探针，并发探测 Redis 与 MySQL，单项 2 秒超时，失败返回 503 |

除 `/login/*` 和 `/health*` 外，都需要 `Authorization: Bearer <token>`。

---

## RAG 入库命令行

需要先配置 `JUDGE_*` 三项，否则入库拒绝执行（退出码 2 表示裁判配置有误，而不是入库失败）。

```bash
python -m backend.agents.rag.ingest file 你的资料目录 --grade 七年级
python -m backend.agents.rag.ingest generate --kp 一元一次方程 --grade 七年级 -n 5
```

Chroma 本地库不支持多进程同时写入。命令行入库后需要重启服务，服务里的词法索引才会包含新题。

---

## 目录结构

```
backend/
├── main.py                  # FastAPI 入口：中间件、路由、启停钩子
├── agents/
│   ├── agent/               # react_agent（主循环）与各子 Agent、get_llm、embedding
│   ├── tools/               # 8 个 BaseTool，TOOLS / TOOL_MAP 是唯一分发表
│   ├── skills/              # SKILL.md 剧本、loader（mtime 缓存）、skill_runner
│   ├── memory/              # 短期记忆、长期画像、画像候选池、MemoryManager
│   └── rag/
│       ├── config.py        # RagSettings
│       ├── models.py        # QuestionItem / KnowledgeChunk / JudgeResult
│       ├── runtime.py       # 进程内组装各 RAG 组件
│       ├── store/           # Embedder、向量库协议与 Chroma 实现、BM25 词法索引
│       └── ingest/          # 加载、结构化、种子题生成、去重、复核、入库服务、CLI
├── api/
│   ├── dependencies.py      # JWT 鉴权依赖
│   ├── health_api.py        # /health、/health/ready
│   └── user_api/            # agent_api、session_api、login_api
├── core/
│   ├── hooks.py             # 启动（Redis 版本检查、建表、补做归档）与关停
│   ├── session_lock.py      # 按会话串行化的锁池
│   ├── executors.py         # 阻塞调用专用线程池
│   ├── security.py          # JWT 签发与校验
│   └── app_settings.py      # 调参类配置
├── dao/                     # 数据访问：会话、记忆、画像、RAG 隔离区
├── model/                   # SQLAlchemy ORM
├── schemas/                 # Pydantic 请求与响应
├── middleware/logging.py    # 日志配置与请求耗时中间件
├── utils/redis_client.py
├── scripts/rag_probe.py     # 外部接口（重排、向量化、Chroma）探针
└── tests/
frontend/
└── src/
    ├── api/                 # http、auth、sessions、stream（SSE）
    ├── store/               # auth（token）、chat（会话与消息缓存）
    ├── pages/               # AuthPage、ChatPage
    └── components/          # Sidebar、MessageList、Composer、Answer、MarginNotes
```

---

## 测试

```bash
python -m pytest backend/tests -q
```

- 本地缺少 Redis 或 MySQL 时，对应测试自动跳过；设置 `REQUIRE_REDIS=1` / `REQUIRE_MYSQL=1` 则改为失败（CI 的做法）。
- Redis 测试使用 db 15。
- MySQL 行锁测试读取 `TEST_SQL_DATABASE_URL`，**必须指向单独的测试库**，不要指向开发库。

---

## 开发约定

- **全链路异步**：数据库、Redis、LLM 调用一律 async，新代码保持一致。
- **阻塞调用**放进 `core/executors.py` 的专用线程池，不用 `run_in_executor(None, ...)`。
- **不在 Python 侧对 Redis 做读-改-写**：短期记忆和候选池都把读和写放在同一段 Lua 脚本里，新代码照此处理。
- **新增 Tool**：在 `agents/tools/` 写一个带 async `_arun` 的 `BaseTool` 子类，加进 `TOOLS`。需要用户身份的工具，要加到 `tool_exec_node` 的身份注入逻辑里。
- **新增 Skill**：新建 `agents/skills/<name>/SKILL.md` 并写好 frontmatter，无需注册和重启。`SKILL.md` 里的代码块会被执行，修改时按修改 Python 代码对待。
- **新增环境变量**：同时加进 `backend/tests/isolation.py` 的 `CONFIG_KEYS`，否则 CI 会失败。
- **新增 `GraphState` 字段**：只在 `api/user_api/agent_api.py` 的 `_build_state` 里初始化，节点中用 `state.get(...)` 读取。
- **记忆写入用原始用户文本**，不要写拼接了历史上下文的 `user_input`。
- **日志**：`from backend.middleware.logging import get_logger`，不用 `print()`。
