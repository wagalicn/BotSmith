# botkit —— API型 Agent 快捷搭建骨架

<p align="right"><a href="README.md">中文</a> | <a href="README.en.md">English</a></p>

用配置快速搭一个 Agent，并通过 HTTP 接口对外使用。业务定制集中在两个文件，
**不需要改 Python 代码**：

- `bot.yaml` —— LLM、MCP 工具、身份规则、会话策略、文案、对外接口、Agent 名片
- `prompt.md` —— 这个 Agent 是谁、要做什么

搭好的 Agent 可以：

- **开成 HTTP 接口**（`POST /chat`）供 Dify、自研门户或任何第三方调用 —— 这是主要用法
- **接入企业微信**（长连接），直接在群里 @ 它对话 —— 另一种接入方式
- 两者可以**同时开**，也可以只开其中一个

**方向**：在这套快速搭建 API Agent 的能力上，再提供企业级门户来管理这些 Agent，
并让 Agent 之间能互相发现、联合调用。现在做到哪一步、接下来做什么，见 [TODO.md](TODO.md)。

**可视化配置**（推荐，尤其是给不熟命令行的同事）：

```
Windows   双击 start.bat
其他      ./start-ui.sh
```

浏览器会打开一个只有本机能访问的配置页面：新建/删除 Agent、填密钥、
**从真实工具列表里勾选**、绑定身份、写提示词（带实时预览和结构检查）、
挂技能文档、**开对外接口**、导入/导出配置、实时校验，还能**直接在页面里
跟 Agent 对话预览效果**（不依赖任何对外通道）。

**命令行**：

```bash
python -m botkit ui                            # 打开配置页面
python -m botkit new hr-assistant              # 生成骨架
python -m botkit validate bots/hr-assistant    # 校验配置（密钥自动打码）
python -m botkit serve-api bots/hr-assistant   # 只起对外 chat 接口（对接 Dify/门户，不连企微）
python -m botkit run bots/hr-assistant         # 连企微；若开了对外接口会一并起 /chat
```

两种方式可以混着用 —— 页面存盘会保留 `bot.yaml` 里的注释，
手改过的文件用页面打开也还是好的。

---

## 文档

| 看什么 | 去哪 |
|---|---|
| **第一次建 Agent** | [新建 Agent 步骤说明书](docs/新建Bot步骤说明书.md) —— 10 步，主线用配置页面，每步带预期结果和卡住了怎么办 |
| **查某个字段怎么配** | [配置参考](docs/配置参考.md) —— `bot.yaml` 全字段、hook、三个后端、处理流程 |
| **现在做到哪了、接下来做什么** | [TODO.md](TODO.md) —— 路线、已完成的、待确认的设计 |
| 这个项目是怎么回事 | 本文件 |

---

## 快速上手：开一个对外接口

最常见的用法 —— 把 Agent 开成 HTTP 接口，不连企微：

```bash
python -m botkit new my-agent                  # 生成骨架
# 在配置页填好 LLM/MCP 密钥、勾工具、写提示词、在「对外接口」页开开关
python -m botkit serve-api bots/my-agent       # 只起接口（Windows 可双击 start-api.bat）
```

接口契约：

```
POST http://<服务器IP>:<port>/chat
Header:  Authorization: Bearer <token>     # 必填
Body:    {"message": "用户说的话", "user": "L220104", "session_id": "conv-1"}
Resp:    {"reply": "Agent回复", "kind": "llm", "session_id": "conv-1"}

GET  http://<服务器IP>:<port>/health         # 探活，免鉴权
GET  http://<服务器IP>:<port>/.well-known/agent-card.json   # Agent 名片，要鉴权
```

- **`user` / `session_id` 由调用方提供**：门户/Dify 传当前用户和会话 ID。
  服务端会按它们在进程内保存多轮历史；同一 `session_id` 连续请求 = 连续多轮，
  不传则按 `user` 隔离。`user` 是调用系统声明的值，调用系统必须先完成真实用户认证。
- 接口绑定 `0.0.0.0`。应部署在受控网络或 TLS 反向代理后，并设置高熵 token；
  MCP 服务端仍须校验最终用户权限。配置页面继续只允许本机访问。

字段和 Dify 对接细节见 [配置参考的 api 段](docs/配置参考.md#api-对外接口)。

**让别人知道这个 Agent 是做什么的**：在 `bot.yaml` 的 `card` 段写一句话简介和技能说明，
别的系统（门户、其他 Agent）带 token 访问上面的名片地址，就能了解它。
字段和命名参考 [A2A 1.0](https://a2a-protocol.org/latest/specification/) 的 Agent Card，
**还不兼容 A2A**。多 Agent 网关里的路径是 `/<agent>/.well-known/agent-card.json`；
网关的 `GET /agents` 仍然免鉴权，只列名字和状态，不含简介。
详见[配置参考的 card 段](docs/配置参考.md#card-agent-名片)。

**需要 `/chat` 之外的专属端点？** Agent 可以在自己的 `hooks.py` 里实现
`register_routes`，把自定义 HTTP 路由（结构化分析、批量导入等）挂到同一个服务上，
不改骨架。**这项需要写 Python 代码**，用法、示例和 Checklist 见
[配置参考的自定义路由段](docs/配置参考.md#挂-agent-自己的自定义路由register_routes)。

---

## 它替你做了什么

一条消息进来（来自 `/chat` 接口或企微），框架按顺序处理：解析并校验身份 →
空消息/重置词/hook 拦截 → 拉取白名单内的 MCP 工具 → LLM function calling 循环 →
回复 → 存上下文。

具体每一步见[配置参考的流程说明](docs/配置参考.md#框架的处理流程)。

已经内置、你不用操心的部分：

- **多轮上下文**：按会话隔离可配，超轮次自动截断，空闲过期回收；
  默认落盘（SQLite），**重启后没过期的上下文自动恢复**，历史记录按天数保留，可在 `session.persist` 关闭
- **两种会话模式**：`session.mode: group` 群机器人（默认）；`chat` 个人对话，像 ChatGPT 一样长上下文：
  按 token 预算取历史，超出时把早期对话压成滚动摘要，工具调用和结果也记住
- **身份防伪造**：`identity.inject` 用可信身份覆盖模型编造的工号，
  并同步回上下文，模型不会照着被否掉的记录回答用户
- **工具白名单**：服务端有几十个工具时，只把这个 Agent 用得到的那几个交给模型
- **连接复用**：一轮对话内 MCP 只握手一次
- **多 MCP 服务端**：工具自动路由，一个挂了不影响其他
- **本地工具**：自带 `write_text_file` / `read_text_file` / `list_files`，在配置里按名启用，
  可生成 Markdown / HTML 报告；文件只能读写工作目录内。另有 `write_docx` / `read_docx` / `edit_docx` /
  `write_xlsx` / `read_xlsx` / `edit_xlsx`（Word、Excel，需 `pip install 'botsmith[office]'`）：
  读写之外可在原文件上修改、插表格和 mermaid 图，Excel 和 CSV 防公式注入
- **工具结果上限**：`llm.max_tool_result_chars`，工具一次返回整张大表也不会撑爆上下文
- **产出物按需注入与下载**：每个会话独立目录，每轮只把产出物清单拼进上下文，内容按需分段读；
  `/chat` 和企微回复带签名下载链接（默认 7 天有效，到期自动清理）
- **进度提示**：工具调用前按工具名推对应文案（企微场景）
- **异常兜底**：工具失败、模型编造工具名、LLM 挂掉都不会让 Agent 装死
- **报错可定位**：anyio TaskGroup 的异常组会拆开打，不再是一句
  `unhandled errors in a TaskGroup`
- **三个 LLM 后端**：默认 openai 官方 SDK；遇到不规范的兼容端点切 `aiohttp`
  裸 HTTP，能拿到原始响应排查；只提供 Claude 原生 Messages 协议的端点
  （如 Amazon Bedrock 上的 Claude）用 `anthropic`。切后端只改一行配置，
  工具调用和流式对上层行为一致
- **访问受限端点**：`llm.http_proxy` 让访问 LLM 的请求经代理转发，
  用于端点有地区/网络限制的场景（两个协议都支持）
- **token 用量**：每轮对话结束记一行累计 token（带工具调用时会多次请求 LLM，
  打的是本轮总量）。端点不返回用量就不打，不污染日志
- **对外 chat 接口**：一条 `POST /chat` 把 Agent 暴露给 Dify / 内部门户 / 任何第三方
- **Agent 名片**：`card` 段写简介和技能说明，`GET /.well-known/agent-card.json` 对外介绍自己
  （要鉴权，字段参考 A2A）。门户做 Agent 目录、别的 Agent 想找人帮忙，都先看它
- **自定义 HTTP 端点**：某个 Agent 需要 `/chat` 之外的专属端点时，通过 `register_routes`
  扩展点挂上，不改骨架。**这项需要写 Python 代码**（区别于纯配置就能改的对话/工具/文案），
  详见[配置参考](docs/配置参考.md#挂-agent-自己的自定义路由register_routes)
- **企业微信接入**：开箱即用的长连接方案，群里 @ 即可对话，和对外接口可并存
- **技能(skill)**：把业务说明/术语/FAQ 写成 `bots/_skills/*.md`，多个 Agent 勾选引用，
  启用后拼进系统提示词
- **配置导入/导出**：一个 Agent 的配置可导出成 JSON（自动脱敏、不含密钥）、导入建新 Agent，
  方便在环境间搬运
- **密钥集中管理**：LLM 地址/密钥/模型、MCP 地址与鉴权头、chat 接口 token 都在页面明文填，
  自动落 `.env`（不进 git），`bot.yaml` 里只留 `${VAR}` 占位符

---

## 对外接口详解（对接 Dify / 门户 / 第三方）

在配置页「对外接口」页打开开关、填端口和非空 token，
或直接在 `bot.yaml` 配 `api` 段。接口启用时缺少 token 会校验失败。

- **两种启动**：`serve-api`（只起接口、不连企微，这种 Agent 的企微 bot_id/secret 可以不填）
  或 `run`（连企微时一并起接口）。
- API 由调用方提供会话标识，服务端在进程内维护对话历史；接口绑定 `0.0.0.0`，
  应放在受控网络或 TLS 反向代理后。

**对接 Dify**：在 Dify 里用「自定义工具 / HTTP 请求」节点指向这个 `/chat`，
把 Dify 的当前用户传给 `user`、conversation_id 传给 `session_id`。

> 多 Agent 网关、SSE 和 Agent 名片已实现；门户、Agent 之间互相调用、Redis 与工程化工作的
> 当前状态见 [TODO.md](TODO.md)。

---

## 企业微信接入（可选）

除了对外接口，Agent 还能接入企业微信：从企微管理后台拿到 `bot_id` / `secret` 填进配置，
用 `run` 启动即可在群里 @ 它对话。企微和对外接口可以同时开，也可以只用其中一个。
详见[配置参考的 wecom 段](docs/配置参考.md#wecom-企微凭证)。

---

## 目录结构

```
bot-demo/
├── start.bat                 # Windows 双击打开配置页面
├── start-api.bat             # Windows 双击只起对外 chat 接口（不连企微）
├── start-ui.sh               # macOS / Linux 配置页面
├── start_ui.py               # 上面脚本共用的启动逻辑
├── README.md
├── README.en.md              # English version
├── TODO.md                   # 当前状态与后续计划
├── docs/
│   ├── 新建Bot步骤说明书.md
│   └── 配置参考.md
├── requirements.txt          # 依赖已钉版本
├── pyproject.toml            # 打包配置：pip install . 后可直接用 botkit 命令
├── pytest.ini
├── botkit/                   # 框架，同事不需要改
│   ├── cli.py                # ui / new / validate / run / serve-api
│   ├── config.py             # 配置加载与校验
│   ├── yaml_writer.py        # 生成带注释的 bot.yaml（页面存盘用）
│   ├── engine.py             # function calling 循环、身份注入
│   ├── llm/                  # 三个 LLM 后端（openai / aiohttp / anthropic）
│   ├── mcp_client.py         # MCP 连接、工具过滤、连接复用
│   ├── local_tools.py        # 自带本地工具（文本文件读写，带目录沙箱）
│   ├── session.py            # 多轮上下文（内存实现 + SQLite 落盘实现）
│   ├── hooks.py              # 扩展点加载
│   ├── runtime.py            # 消息流程 + 企微长连接 + chat 接口并存
│   ├── api_server.py         # 对外 chat HTTP 接口（POST /chat, GET /health, GET /.well-known/agent-card.json）
│   ├── agent_card.py         # Agent 名片：按配置生成对外的自我介绍
│   ├── prompt_check.py       # 提示词结构检查（给页面提个醒，不是硬错误）
│   ├── usage.py              # 用量落盘（按月一个 jsonl，配置页「用量」页读它）
│   ├── portal/               # 门户的认证原语（用户表、账号密码、令牌签名），还没有登录接口和页面
│   ├── scaffold.py           # 骨架生成
│   ├── logging_setup.py
│   ├── ui/                   # 可视化配置页面
│   │   ├── service.py        # 读写配置、探测、导入导出、技能（纯逻辑）
│   │   ├── server.py         # aiohttp 路由，只监听本机
│   │   └── static/           # 单页 HTML/CSS/JS，无构建步骤
│   └── templates/            # 脚手架模板
├── bots/                     # 你建的 Agent 放这儿，一个一个子目录
│   └── _skills/              # 共享技能文档（*.md），多个 Agent 可勾选引用
├── tools/
│   ├── wecom_probe.py        # 探企微给的用户身份（命令行版）
│   ├── mcp_probe.py          # 探 MCP 工具列表与连通性（命令行版）
│   └── smoke_wheel.py        # 打包冒烟测试：在干净环境安装 wheel 并检查能否使用
└── tests/                    # 单测
```

`bots/` 初始是空的 —— 示例 Agent 不随仓库分发，自己用配置页面建一个就行。

一进程一 Agent，各自独立部署、独立重启，互不影响：

```bash
python -m botkit serve-api bots/hr-assistant
python -m botkit serve-api bots/it-ticket
```

日志前缀带 Agent 名字，汇到一起也分得清。

---

## 整体带走 / 放进新仓库

`bot-demo/` 是自包含的，没有任何指向外部的引用，**整个目录复制走就能用**。

```bash
# 复制到别处
xcopy /E /I bot-demo D:\新位置\bot-demo      REM Windows
cp -r bot-demo /path/to/new/bot-demo         # macOS / Linux

cd bot-demo
pip install -r requirements.txt
python -m pytest                             # 确认环境没问题
```

放进新 git 仓库时注意：

- `.gitignore` 已经排除了 `.env`（含真实密钥）、`__pycache__`、`.pytest_cache`
- **`bots/*/.env` 不要提交**；`bots/*/bot.yaml`、`prompt.md`、
  `bots/_skills/*.md` 要提交 —— 它们不含密钥，是别人复现你配置的依据
- 命令都要在 `bot-demo` 目录下执行（`python -m botkit` 依赖这个 cwd）

---

## 开发

```bash
python -m pytest
```

几秒钟跑完，不需要网络也不烧 token：MCP 相关的用 SDK 的 in-memory
transport（走真实协议但不联网），LLM 相关的用假后端，
配置页面用 aiohttp 自带的测试客户端起真服务。

也可以把项目装成命令行工具：在仓库目录执行 `pip install .`，之后用 `botkit ...`
代替 `python -m botkit ...`（打包配置在 `pyproject.toml`；目前还没有发布到 PyPI，
只能从源码目录安装）。`bots/`、`.env` 等 Agent 配置仍放在你运行命令的目录里，不会随包安装。

技术前提：

- **Python 3.11+**，框架用到了 `BaseExceptionGroup`
- **MCP Python SDK 必须是 v2**（`requirements.txt` 已钉 `mcp>=2.2,<3`）。
  网上的 v1 示例代码对不上，主要差异：`streamablehttp_client` →
  `streamable_http_client`、`inputSchema` → `input_schema`、
  `isError` → `is_error`、`httpx` → `httpx2`
