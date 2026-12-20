# PVE AIOps 智能监控排错系统

> 💡 **提示：这是一个全 vibe coding 项目** (本项目的代码、测试及文档均由 AI 编码助手自主生成与维护)

PVE AIOps 是一个基于大语言模型 (LLM) 和 LangGraph 的 Proxmox VE (PVE) 智能监控与故障排查系统。它包含轻量级的 PVE 节点代理端 (Agent) 和基于 Python 的中心控制端 (Controller)，实现对虚拟化平台的智能日志分析、异常检测和自动化根因诊断。

## 🎯 核心功能

1. **智能日志巡检**: 通过 Go Agent 从 PVE 节点提取 `journalctl` 日志，并在节点本地利用正则进行基础降噪过滤。
2. **中心化 AI 分析引擎**: 基于 Python FastAPI 和 LangGraph，通过大模型能力进行智能日志分析和聚合，自动区分常规系统行为与真正的故障。
3. **安全闭环诊断**: 针对异常情况，中心端可下发指令 (如 Ping、获取 S.M.A.R.T 信息、查询服务状态) 至节点，Agent 以特权沙箱安全执行，防止任意代码执行或注入。
4. **多端告警触达**: 支持通过邮件或企业微信发送分级的异常报告和每日运维总结。

## 📦 架构概览

- **Agent (节点代理端)**:
  - 采用 Go 开发，资源占用低。
  - 直接部署在 PVE 宿主机。
  - 核心模块: 日志收集 (Collector)、加密通信推送 (Pusher)、安全指令执行 (Executor)。
- **Controller (中心控制端)**:
  - 采用 Python 3.11+, 结合 FastAPI 和 LangGraph。
  - 可部署在 Debian 12 的虚拟机或容器中。
  - 核心模块: 指令校验、LangGraph 分析工作流、告警分发、定时任务调度。

## 🚀 部署指南

我们提供了完整的部署手册与自动化脚本，支持通过 Docker Compose (Controller) 和 Shell 脚本 (Agent) 快速拉起服务。

请参考详细部署文档：[部署指南 (Deployment Guide)](docs/deployment.md)

### 快速预览

1. **中心端启动**:
   配置好 `.env` 文件中的 `DB_URL`、`PSK_SECRET` 和 `LLM_API_KEY` 后，执行：
   ```bash
   docker compose up -d
   ```

2. **Agent 节点自动化部署**:
   ```bash
   chmod +x scripts/deploy_agent.sh
   ./scripts/deploy_agent.sh -h <PVE_NODE_IP> -i <NODE_ID> -c <CONTROLLER_URL> -p <YOUR_PSK>
   ```

## ⚙️ 配置说明

系统支持通过环境变量（通常位于 `.env` 文件中）和配置文件自定义各项运行参数。以下是核心配置项及其默认值：

### 中心端 (Controller) 环境配置

| 变量名 | 说明 | 默认值 |
| :--- | :--- | :--- |
| `DB_URL` | 数据库连接字符串 | `sqlite+aiosqlite:///./pve_aiops.db` |
| `PSK_SECRET` | 节点通信的预共享安全密钥 (建议务必修改) | `YOUR_SECURE_PSK_HERE` |
| `LLM_BASE_URL` | 回退通道 LLM 接口地址（首选 Zen 免费失败后使用），必须带 `/v1` | `https://api.openai.com/v1` |
| `LLM_API_KEY` | 回退通道 API 密钥，只放 `.env` | `YOUR_API_KEY_HERE` |
| `LLM_MODEL` | 回退通道使用的模型名称 | `deepseek-v3.2` |
| `LLM_TIMEOUT` | 回退通道单次请求超时（秒） | `120` |
| `LLM_ZEN_FREE_ENABLED` | 是否启用首选 OpenCode Zen 免费通道（免登录 public 凭证） | `true` |
| `LLM_ZEN_FREE_MODELS` | Zen 免费模型列表（逗号分隔，按顺序尝试） | `deepseek-v4.1-flash-free,hy4-flash-free` |
| `ZEN_FETCH_BIN` | zenfetch 二进制路径（镜像内已打包，Bun 等价 TLS 传输） | `/usr/local/bin/zenfetch` |
| `ZEN_FREE_TIMEOUT` | Zen 免费通道单次请求超时（秒） | `90` |
| `LLM_MAX_CONCURRENCY` | Zen 免费通道并发上限 | `2` |
| `LLM_ADAPTER_MODE` | 回退通道工具协议模式：`json_tools` / `native` / `plain`（Zen 通道固定 native） | `json_tools` |
| `LLM_MAX_TOKENS` | 单次 LLM 回复最大输出 token（`0` 表示不限制） | `1500` |
| `MAX_PROMPT_LOG_CHARS` | 单次分析发给 LLM 的日志摘要最大字符数（硬上限） | `12000` |
| `DAILY_TOKEN_BUDGET` | 回退通道每日 token 预算（UTC 自然日；`zen-free` 成功记录不计入），耗尽后禁用回退，Zen 免费通道仍可用；`0` 表示不限制 | `280000`（约 14k 神经元） |
| `FREQUENCY_ALERT_THRESHOLD` | 已知常规日志模板单轮出现次数达到该值仍升级 LLM；`0` 关闭 | `200` |
| `INSPECT_INTERVAL_SEC`| 定期巡检和系统日志分析的时间间隔（秒） | `3600` |
| `SMTP_SERVER` / `PORT` | 告警邮件 SMTP 服务器地址和端口 | `smtp.example.com` / `465` |
| `SMTP_USERNAME` / `PWD`| 告警邮件 SMTP 登录账号和密码 | `your_email@example.com` / `your_email_password` |
| `EMAIL_FROM` | 告警邮件的发件人地址 | `your_email@example.com` |
| `ALERT_EMAIL_TO` | 告警邮件接收人的地址 | `admin@example.com` |
| `LOG_LEVEL` | 日志级别 (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`；设为 `DEBUG` 时可详细追踪大模型调用细节及 Agent 执行步骤) | `INFO` |

### LLM 工具协议模式

`LLM_ADAPTER_MODE` 决定 Controller 如何向 LLM 表达诊断工具调用，三种模式共用同一套工具白名单、HMAC 下发与 Go Agent 沙箱：

| 模式 | 说明 | 适用端点 |
| :--- | :--- | :--- |
| `json_tools`（默认） | 不发送 `tools` / `tool_choice`，改由适配层把工具定义写进提示词，要求模型输出一行 JSON；适配层再把它翻译成标准 `tool_calls`，LangGraph 无感知 | 不支持原生 function calling 的兼容层 |
| `native` | 沿用 OpenAI 原生 `tools` / `tool_choice` 请求，响应原样透传 | DeepSeek 官方、OpenAI 等 |
| `plain` | 不发送工具、不使用 JSON 协议，只做纯文本静态分析 | 应急回滚 / 链路基线验证 |

切换模式只需改 `.env`，无需改代码。配置与实测细节见 [c2api 接入方案](docs/llm-adapter-plan.md) 与 [实施计划](docs/llm-adapter-impl-plan.md)。

### 首选 OpenCode Zen 免费通道

启用 `LLM_ZEN_FREE_ENABLED=true` 时，每次分析先按 `LLM_ZEN_FREE_MODELS` 顺序调用 OpenCode Zen 免费模型（匿名 `public` 凭证，无需账号/key），全部失败或被限流才回退到 `LLM_*` 配置（newapi / CF 等）。实现方式参考 [yetone/magpie](https://github.com/yetone/magpie)（MIT）的 opencode-zen 通道：

- 请求层由 `services/zen_free.py` 整形：OpenCode 2.4.4 的请求头/会话、`<env>` 环境块、12 个核心工具（业务工具改名为 `fn_<hash>` 并在响应中映射回来）、gzip 请求体、流式响应收集。
- 传输层由镜像内的静态二进制 `/usr/local/bin/zenfetch`（源码 `controller/tools/zenfetch`，uTLS 复刻 Bun ClientHello + HTTP/1.1 头顺序）完成，确保老 CPU（无 SSE4.2/AVX）也能运行。
- Zen 通道固定使用原生工具协议（不受 `LLM_ADAPTER_MODE` 影响）；`DAILY_TOKEN_BUDGET` 只统计回退通道消耗，免费通道不占额度。
- 免费模型由第三方限时提供，可能随时轮换、限流或下架；失败会自动回退，无需改动代码即可通过改 `LLM_ZEN_FREE_MODELS` 换模型。

> ⚠️ **数据外发提示**：日志正文会完整发送给第三方 LLM 服务，其中可能包含内网 IP、主机名、用户名。`core/log_sanitizer.py` 只过滤提示词注入串并截断长度，**不做隐私脱敏**；如有合规要求，请在接入前自行增加脱敏或改用内网端点。Zen 免费模型的数据保留/训练条款因模型而异（`deepseek-v4.1-flash-free`、`hy4-flash-free` 为 zero-retention 提供方），选模型前请留意。

### 节点端 (Agent) 配置 (`agent.yaml`)

节点端可通过配置文件或环境变量进行参数配置。环境变量优先级高于配置文件。

| 配置项 | 对应环境变量 | 说明 | 默认值 |
| :--- | :--- | :--- | :--- |
| `node_id` | `PVE_NODE_ID` | PVE 节点唯一标识 | **必填 (无默认值)** |
| `controller_url` | `PVE_CONTROLLER_URL`| 中心控制端 API 接口地址 | **必填 (无默认值)** |
| `psk_secret` | `PVE_PSK_SECRET` | 预共享安全密钥，需与中心端一致 | **必填 (无默认值)** |
| `collect_interval_sec`| `PVE_COLLECT_INTERVAL_SEC` | Agent 收集并向中心端推送日志的时间间隔（秒） | `300` |
| `filter_patterns` | 无 | 本地日志降噪正则表达式列表 | `[]` (运行时自动从中心端同步) |

## 📊 日志分析与大模型诊断记录查询

系统会自动将大语言模型（LLM）的分析报告、检测出的异常严重程度以及相关 Token 开销持久化到数据库。可以通过以下两种方式进行查询：

### 1. HTTP 接口查询（推荐）
中心端提供便捷的查询接口，便于通过浏览器、Postman 或 curl 获取诊断信息：
* **最近分析列表**（支持通过参数 `node_id` 过滤，以及 `limit` 限制返回条数，默认返回最近 20 条记录）：
  ```bash
  curl http://localhost:42791/api/v1/analysis?limit=10
  ```
* **单条分析报告详情**：
  ```bash
  curl http://localhost:42791/api/v1/analysis/{analysis_id}
  ```
* **手动触发每日运行状态汇报**（触发后会立即发送汇总昨日各节点状态、日志分析结果、API调用次数及消耗 Token 的每日报告邮件）：
  ```bash
  curl -X POST http://localhost:42791/api/v1/analysis/daily-report
  ```

### 2. 数据库直接查询
使用 `sqlite3` 命令直接查询数据库中的 `analysis_records` 表：
```bash
sqlite3 controller/pve_aiops.db "SELECT id, node_id, severity, tool_calls_count, llm_tokens_used, created_at FROM analysis_records ORDER BY created_at DESC LIMIT 5;"
```

## 🔒 安全说明

- **PSK 鉴权**: Agent 和 Controller 间的数据通信使用预共享密钥 (PSK) 进行 HMAC-SHA256 签名校验。
- **权限最小化**: Agent 运行在无登录权限的系统级账户下，并通过特化的 `sudoers` 规则，仅允许无密码执行受限的白名单系统命令。
- **沙箱隔离**: 系统具有针对 LLM 提示词注入的防御机制，所有下发指令均有严格的 Pydantic 校验和 Go 正则校验，避免越权执行。

## 🤝 贡献与反馈

欢迎提交 Issue 和 Pull Request 来完善 PVE AIOps 监控体系。

## 📄 许可证

MIT License
