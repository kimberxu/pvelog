# 方案 B 实施计划（已实施并合并到远端 main 基线）

> 确认日期：2026-11-04
> 前置调研：`docs/llm-adapter-plan.md`
> 状态：**已在 `origin/main` (`bf56064`) 之上完成合并，离线回归 28 项全部通过**
> 交付默认：`LLM_ADAPTER_MODE=json_tools`
> 发布链路：push 到 main → `.github/workflows/build-image.yml` 自动构建并推 `ghcr.io/kimberxu/pvelog/controller:latest`

---

## 1. 目标与边界

在 `services/llm_client.py` 内加一层「JSON 工具协议适配层」，对外仍保持 OpenAI `chat.completion` 形态，使 `core/analyzer.py` 完全感知不到后端差异。同时用一个三态开关把方案 A / B / C 变成配置值。

**零改动**：`core/analyzer.py`、`core/tool_dispatcher.py`、`core/tool_validator.py`、`config/allowed_actions.py`、db 模型、Go Agent、`docker-compose.yml`。

## 2. 决策清单（设计压测结论）

| # | 决策 |
|---|---|
| 1 | `LLM_ADAPTER_MODE = native \| json_tools \| plain`，默认 `json_tools`；`plain` 作为一键回滚 |
| 2 | `SYSTEM_PROMPT` 瘦身为纯领域规则；三个模式的协议块放 `config/prompts.py`；适配层在 `.format(logs=...)` **之后**幂等追加到首条 system 消息（复制消息列表 + 哨兵标记，不新增第二条 system 消息） |
| 3 | 工具清单从 `chat_completion(tools=...)` 参数自动生成紧凑签名，单一来源仍是 `analyzer.py`；加单测断言与实测提示词形态对齐 |
| 4 | 响应严格整段 JSON 判定：剥 `<escape>` / 围栏后整体合法、顶层 `tool_calls`、name 在 `ALLOWED_ACTIONS`、arguments 为 dict；不做子串提取 |
| 5 | 单次最多 1 个工具，超额只取第一个合法项 + warning；任一 name 非法则整批 fail-closed |
| 6 | 分级降级 + 响应结构保底：文本报告原样返回；坏工具 JSON / 非法 action → 占位报告；空 content / 无 choices → 占位报告；全程不重试、不纠正 |
| 7 | 白名单网页组件标签清洗，保留内文与 Markdown；仅 `json_tools` / `plain` 启用，`native` 原样透传 |
| 8 | 历史消息折叠：丢弃带 `tool_calls` 的 assistant 消息，所有工具结果合并成单条 user 消息 + 固定收尾指令，长结果截断 |
| 9 | 轮次计数按**规范化前**带 `tool_calls` 的 assistant 消息条数；第 3 轮收紧协议为「禁止再请求工具，必须直接输出最终报告」；协议统一写「最多 2 次」 |
| 10 | 范围扩到 `scheduler/tasks.py`：落库前空报告兜底；在远端 `_inspect_node()` + `asyncio.gather` 的并行结构里做单节点隔离（`analyzer.ainvoke` 失败即 return，`gather(return_exceptions=True)` 逐项记异常），批次保留未分析以便下轮重试 |
| 11 | 本轮不做日志脱敏；`README.md` 明确写出日志正文（内网 IP / 主机名 / 用户名）会完整外发，现有 `log_sanitizer` 只防提示词注入 |
| 12 | 密钥只放用户本机 `.env`，不进仓库 / 文档 / 日志 |

## 3. 真实端点实测结论（`D:/tmp/adapter_probe_v2_results.json`）

提示词用 `ast` 解析 `analyzer.py` 真实 `tools` 字面量自动生成，系统消息按「瘦身后 `SYSTEM_PROMPT.format(logs)` + 追加协议块」拼装，即本计划的真实形态。

| 场景 | 结果 |
|---|---|
| V0 `/v1/models` | 200，含 `auto` |
| V1 / V1b 自动生成协议（httpx UA / 浏览器 UA） | 均 200，返回 `<escape>{"tool_calls":[{"name":"diagnose_smart","arguments":{"device":"sda"}}]}</escape>` |
| V2 折叠回传单条 user | 200，`SEVERITY: CRITICAL` 首行、无富文本、正确引用工具结果 |
| V3a assistant JSON + `role:tool` | **502**（复现 S6a） |
| V3b assistant JSON + 折叠 user | 200，报告正常 → **`role:tool` 是 502 的唯一原因** |
| V4 最后一轮收紧提示词 | 200，直接产出最终报告，未再请求工具 |
| V5 `plain` 模式 | 200，首行 `SEVERITY: CRITICAL`、纯文本 |
| V6 常规日志 + JSON 协议 | 200，`SEVERITY: INFO`，未误请求工具 |

附带结论：所有响应 `has_tool_calls=false`，`usage.total_tokens` 齐全可原样透传；不发送 `tools`/`tool_choice` 时 S3 的 `<box>/<badge>/<text>` 污染未复现，清洗器保留作兜底。

## 4. 改动文件

| 文件 | 改动 |
|---|---|
| `controller/services/llm_client.py` | 适配层主体：模式分派、协议块幂等注入、工具清单渲染、消息折叠规范化、严格解析与合成 `tool_calls`、白名单清洗、分级降级、轮次收紧 |
| `controller/config/prompts.py` | `SYSTEM_PROMPT` 瘦身；新增 `NATIVE_TOOLS_PROMPT` / `JSON_TOOL_PROTOCOL_PROMPT` / `PLAIN_REPORT_PROMPT` / 协议块哨兵常量 |
| `controller/config/settings.py` | 新增 `llm_adapter_mode: str = "json_tools"`；端点与模型默认值对齐 c2api；保留远端的 `smtp_timeout` |
| `controller/scheduler/tasks.py` | 新增 `build_fallback_report()` / `normalize_report()`；`_inspect_node` 内加 `analyzer.ainvoke` 失败 return、routine 报告补 `SEVERITY: INFO`、落库前走 `normalize_report`；`periodic_inspection` 改 `gather(return_exceptions=True)` 逐项记异常 |
| `.env.example`、`README.md` | 登记新配置；写实日志外发风险与三种模式说明；保留远端新增的 `SMTP_TIMEOUT` / DB_URL 注释 |
| `controller/tests/conftest.py`、`test_llm_client_adapter.py` | 新增测试基础设施与 28 项 pytest 单测 |
| `docs/llm-adapter-impl-plan.md` | 本文件 |

## 5. 单测覆盖

- 三模式请求体：`tools` / `tool_choice` 有无、协议块跨轮不重复、不修改入参消息列表
- 自动生成工具清单与实测提示词形态对齐
- 解析：`<escape>` / 围栏剥离、严格整段、非法 action 整批丢弃、多工具截断、坏 JSON / 空 content / 无 choices 降级、usage 透传
- 清洗：剥组件标签、保留 `<err>` 与 Markdown、`native` 不清洗
- 规范化：折叠成单条 user、丢弃 assistant `tool_calls`、轮次按原始 assistant 计数
- `tasks.py`：`normalize_report()` 兜底与降级；`_inspect_node()` 在 LLM 抛异常时不落库、批次保持未分析；空报告被降级并正常落库
- 真实 LangGraph 端到端：合成 `tool_calls` → `execute_tools` → 折叠回传 → 最终报告，`tokens_used` 累加
- fixture 取自 `D:/tmp/adapter_probe_results.json` 与 `D:/tmp/adapter_probe_v2_results.json` 的真实响应样本，全程不联网

## 6. 验收

**交付侧（离线）**：`pytest controller/tests/` 全绿；三模式请求 / 响应回归。

**用户侧（需 `.env` 与真实节点）**，按 `docs/llm-adapter-plan.md` 第 6 节清单：

- [ ] `LLM_MODEL=auto` 不再 502
- [ ] 常规日志 → `SEVERITY: INFO/WARNING`，报告无 `<box>` 等标记
- [ ] 含 `blk_update_request: I/O error, dev sda` 的日志 → 触发 `diagnose_smart(sda)`
- [ ] `AuditLog` 出现 `TOOL_CALL`，参数通过 Pydantic 白名单
- [ ] 工具结果回传后产出最终报告，无 502 / 空内容
- [ ] 非法 action 或坏 JSON 时降级为占位报告，不进入死循环
- [ ] `analysis_records.llm_tokens_used` 正常累加

## 6.1 实施时的补充修正

- `config/prompts.py` 保留了历史常量 `TOOL_CALL_SYSTEM_PROMPT`，因为 `core/analyzer.py` 仍导入它；原生工具规则的实际内容已迁到 `NATIVE_TOOLS_PROMPT`。
- 新增 `controller/tests/conftest.py`，使 `pytest controller/tests/` 从项目根目录执行时也能导入 `controller` 下的包。
- 生成的紧凑签名使用真实 JSON schema 的类型名（`string` / `integer`），与实测脚本 `D:/tmp/adapter_probe_v2.py` 一致；S5 手写提示词里的 `str` 只是近似写法。
- 修掉一处兜底回归：routine 日志跳过 LLM 时原本不带 `SEVERITY:` 首行，会被新增的兜底误判成 WARNING。现改为该分支直接输出 `SEVERITY: INFO`，并把落库前校验抽成可测的 `normalize_report()`。
- `tasks.py` 的单节点异常隔离收窄在 `analyzer.ainvoke()` 调用处，不改动节点内独立 session 的提交流程；异常不吞，日志批次保持未分析以便下轮重试。

## 6.2 与远端 main 的合并说明

本地工作区原 HEAD `4c131af`（2026-07-02）落后 `origin/main` `bf56064`（2026-08-13）共 7 个提交，且无本地独有提交。处理方式：

1. 先把未提交改动导出为 patch / 备份新增文件（`D:/tmp/merge-backup/`），`git stash` 保存已跟踪改动。
2. `git fetch origin` → `git merge --ff-only origin/main` 干净快进。
3. `git stash pop` 仅 `controller/scheduler/tasks.py` 冲突；其余（`.env.example`、`settings.py`、`README.md`）自动合并成功。
4. `tasks.py` 以远端版本为基线（`git checkout --ours`），按 `_inspect_node` + `asyncio.gather` 结构重新落方案 B 的补丁。

**保留的远端 8 月重构**：`_inspect_node` 每节点独立 session + 并行 gather、HTML 日报 + matplotlib 图表（`services/report_chart.py` / `send_html_email`）、WAL checkpoint / 周日 VACUUM、DB 持久化告警冷却、`api/main.py` lifespan 与优雅关闭、`Dockerfile` 锁 `python:3.11.15-slim` + Noto CJK、`pyproject.toml` 锁依赖、`controller/.dockerignore`、`docker-compose.yml` 生产版（GHCR 镜像 + healthcheck）、`.github/workflows/build-image.yml`。

**注意**：远端 `core/alert_manager.py` 已删除 `should_alert()`，改由 `_inspect_node` 直判 severity + 查 DB 冷却；本方案的降级为 WARNING 仍不会触发告警，与遗留风险 2 一致。LLM 链路（`llm_client.py` / `analyzer.py` / `prompts.py`）远端与 7 月版完全一致，适配层设计与单测无需改动。

## 7. 遗留风险

1. 已用 mock 覆盖完整 LangGraph 循环（合成 `tool_calls` → 工具执行 → 回传 → 报告），但 **HMAC 下发、Go Agent 沙箱与 `AuditLog` 落库仍需真实节点端到端验收**。
2. 坏工具 JSON 降级为 `SEVERITY: WARNING`，会静默丢一次 ERROR/CRITICAL 告警，只能靠 warning 日志发现。
3. 日志正文完整外发第三方逆向端点，本轮不做脱敏。
4. 伪工具调用依赖提示词约束，不是协议级保证；`LLM_ADAPTER_MODE=plain` 是一键回滚路径。
