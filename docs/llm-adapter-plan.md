# c2api 接入可行性与改造方案

> 调研日期：2026-11-04
> 目标端点：`https://c2api.teatee.kdns.fr/v1`（chat2api / OpenAI 兼容层）
> 目标项目：PVE AIOps Controller（`controller/`）
> 状态：**方案已实测验证，代码尚未修改**

---

## 0. 结论摘要

**该端点不支持原生工具调用（function calling / `tool_calls`）**，因此当前代码直接接入后，日志分析与严重度分级仍能正常工作，但三个诊断工具永远不会被执行，系统退化为"只读日志的静态分析器"。

推荐做法：**方案 A 先跑通链路 → 方案 B 补回诊断闭环**。方案 B 在 `services/llm_client.py` 内加一层「JSON 工具协议适配层」，把纯文本响应翻译成标准 `tool_calls`，LangGraph 循环、工具分发、Pydantic 白名单校验、HMAC 下发与 Go Agent 沙箱全部不用改。

> ⚠️ 文档中不包含明文密钥。所有示例使用 `$LLM_API_KEY` 环境变量，实际值只应存在于 `.env`（已受 `.gitignore` 保护）。

---

## 1. 现状：项目的 LLM 链路与工具

### 1.1 调用链

```
scheduler/tasks.py（每小时巡检，log_filter 预筛 routine 日志）
  → core/analyzer.py（LangGraph：init → analyze ⇄ execute_tools，最多 3 轮）
    → services/llm_client.py（httpx POST {LLM_BASE_URL}/chat/completions）
    → core/tool_dispatcher.py（限流 → Pydantic 校验 → HMAC-SHA256 签名 → Go Agent）
      → core/tool_validator.py（参数白名单）
  → AnalysisRecord（报告 / severity / token 落库）
  → core/alert_manager.py + services/email_service.py（分级告警）
```

`core/analyzer.py` 的分流依据只有一处：`message.get("tool_calls")`。有则进 `execute_tools` 并回到 `analyze_logs`，无则把 `content` 当作最终报告。

### 1.2 三个工具

| 工具 | 参数 | 触发条件 | 校验 |
|---|---|---|---|
| `diagnose_ping` | `target_ip` | 明确的网络错误 | 仅允许私网 IP（`10.` / `192.168.` / `172.16-31.`） |
| `diagnose_smart` | `device` | 明确的磁盘 I/O 错误 / CRITICAL | 仅 `sd[a-z]` / `nvme[0-9]n[0-9]` / `vd[a-z]` |
| `get_detailed_journal` | `service`, `lines` | 明确的服务崩溃 | `lines` 范围 1–1000，默认 100 |

约束定义在 `config/allowed_actions.py`、`core/tool_validator.py`、`config/prompts.py`。最终报告首行必须是 `SEVERITY: <INFO|WARNING|ERROR|CRITICAL>`，`analyzer.py` 逐行扫描该前缀，解析失败则回落为 `WARNING`。

### 1.3 当前 LLM 配置（`config/settings.py` / `.env.example`）

```ini
LLM_BASE_URL=https://api.openai.com/v1
LLM_API_KEY=YOUR_API_KEY_HERE
LLM_MODEL=deepseek-v3.2
LLM_TIMEOUT=120.0
```

`llm_client.chat_completion()` 会把 `tools` 与 `tool_choice: "auto"` 一起发送，并用 `httpx` 默认 UA。

---

## 2. 目标端点的能力边界（实测）

对 `https://c2api.teatee.kdns.fr` 做了 7 组探测，全部使用临时 key：

| 测试 | 结果 |
|---|---|
| `GET /v1/models` | 200，返回 `auto`、`gpt-6` 系列、`research`、`gpt-image-2` 等 |
| 普通对话 | 200 / 5.6s，标准 `chat.completion` 结构，返回 `PONG` |
| `tools` + `tool_choice:auto` | 200，**无 `tool_calls`**，`finish_reason: stop`，模型自称无法执行工具 |
| `tool_choice` 强制指定函数 | 200，依然纯文本，强制约束被忽略 |
| 流式 + `tools` | 200，无任何 `tool_calls` delta |
| `POST /v1/responses` + function 工具 | 200，`output` 只有 `message`，无 `function_call` |
| 多轮 `role:tool` 回传 | 200 但 `content` 为空（另一轮为 502），agent 循环无法闭环 |
| `{"type":"web_search"}` | 200，走联网搜索，返回正文 + `annotations.url_citation`，**仍非结构化调用** |

**代码层面的原因**（上游仓库 `chatgpt2api-p`，非本项目）：

- `services/protocol/openai_v1_chat_complete.py` 的 `TOOL_UNAVAILABLE_SYSTEM_MESSAGE`：检测到非 web_search 类工具时，会主动注入一条系统提示，让模型声明"工具不可用"。
- `completion_response()` 只构造 `role` / `content` / `annotations`，`finish_reason` 硬编码为 `stop`；`handle()` 只有图片、web_search、纯文本三条分支，没有 function calling 分支。
- `services/protocol/web_search_tool.py` 的 `WEB_SEARCH_TOOL_TYPES` 白名单仅含 `web_search` 系列；README 同样只列这些 + `image_generation`（`/v1/responses`）。

即：**是设计如此，不是偶发失败**。

---

## 3. 针对本项目的兼容性实测

用真实日志片段（`/dev/sda` READ I/O error、SMART `Reallocated_Sector_Ct` 12→42、`pve-ha-lrm` 告警、CRON 常规日志）复现项目请求体：

| # | 场景 | HTTP | 耗时 | 结果 |
|---|---|---|---|---|
| S1 | `model=deepseek-v3.2`（项目默认值） | **502** | 2.1s | 模型名不被接受 |
| S2 | httpx 默认 UA `python-httpx/0.28.1` 发 POST | 200 | 6.0s | **可用**，无需改 UA |
| S3 | 现有代码原样（原 SYSTEM_PROMPT + tools） | 200 | 21.4s | 首行 `SEVERITY: ERROR` 正确，但 `tool_calls` 恒空；报告混入 `<box>` / `<badge>` / `<text>` 等富文本标记 |
| S4 | 去掉 tools + 纯文本提示词 | 200 | 8.1s | `SEVERITY: CRITICAL`，纯文本干净 |
| S5 | JSON 伪工具协议 | 200 | 5.1s | 返回 `<escape>{"tool_calls":[...]}</escape>`，剥离标签后可解析，正确选中 `diagnose_smart(sda)` |
| S6a | 原生 `role:tool` 消息回传 | **502** | 5.1s | 第二轮回传失败 |
| S6b | 工具结果改写成 `role:user` 文本回传 | 200 | 9.3s | 正常产出最终报告，且正确引用了工具结果 |

**关键结论**：S3 说明"不改也能跑但工具失效"；S4 证明方案 A 可行；S5 + S6b 证明方案 B 的两个核心假设都成立；S6a 说明消息规范化是方案 B 的必需环节。

> 附注：Cloudflare 曾对 Python `urllib` + 6 并发返回 `403 error code: 1010`，但 httpx 默认 UA 的单发 POST 正常。项目现有的 3 次重试 + 指数退避机制足够，无需额外处理指纹。

---

## 4. 必改配置（三个方案通用）

```ini
LLM_BASE_URL=https://c2api.teatee.kdns.fr/v1   # 必须带 /v1：llm_client 会拼 /chat/completions
LLM_API_KEY=<临时 key，仅放 .env>
LLM_MODEL=auto                                  # deepseek-v3.2 会 502
LLM_TIMEOUT=120                                 # 实测 5–21s，够用
```

`LLM_BASE_URL` 少了 `/v1` 会 404；`LLM_MODEL` 用远端 `/v1/models` 里不存在的名字会 502。`auto` 已多次实测稳定。

---

## 5. 三个方案

### 方案 A：最小改动，退化为纯文本分析

**改动**

1. `.env`：三项配置按第 4 节填写。
2. `config/prompts.py`：删除"仅使用提供的工具""请调用工具""最多连续调用 3 次工具"等规则，改为"只依据给出的日志分析、不要声称调用过工具、输出纯文本且禁用 Markdown 表格与富文本标记、首行 `SEVERITY: <LEVEL>`"。
3. `core/analyzer.py`：调用 `chat_completion` 时不再传 `tools`（避免服务端注入"工具不可用"提示词）。

**得到**：日志分析、分级、落库、邮件告警全部正常。
**代价**：`diagnose_ping` / `diagnose_smart` / `get_detailed_journal` 永不执行，`AuditLog` 不再有工具记录；`tool_calls_count` 恒为 1。
**风险**：低。适合作为第一步验证链路，也适合作为方案 B 的降级路径。

### 方案 B（推荐）：LLMClient 内做 JSON 工具协议适配层

核心思路：**对外仍保持 OpenAI `chat.completion` 形态**，让 `analyzer.py` 完全感知不到后端差异。

**改动文件**

| 文件 | 改动 |
|---|---|
| `services/llm_client.py` | 新增适配层（主体工作） |
| `config/prompts.py` | 新增 `TOOL_PROTOCOL_PROMPT`（工具 schema + JSON 输出协议） |
| `core/analyzer.py` | 可选：把工具定义抽成常量供适配层序列化；其余逻辑不动 |
| `.env` | 第 4 节配置 |

`tool_dispatcher.py` / `tool_validator.py` / `allowed_actions.py` / Go Agent / 数据库模型 **零改动**。

**适配层做四件事**

1. **请求改写**
   - 不发送 `tools` 与 `tool_choice`。
   - 把 `analyze_logs` 传入的 3 个 function schema 序列化成文本，注入 system prompt（要求：要么只输出一行 JSON 工具调用，要么输出纯文本报告；常规 info/notice 日志禁止请求工具；最多 3 次）。

2. **历史消息规范化**（S6a 的修复）
   - `role:tool` → `{"role":"user","content":"[工具执行结果] <name>: <content>"}`
   - `role:assistant` 且 `content` 为空但带 `tool_calls` → 转成普通 assistant 文本，例如 `[上一步请求工具] diagnose_smart({"device":"sda"})`，避免上游收到 `content: null` 出错。
   - 其余 system / user / assistant 原样保留。

3. **响应解析**（S5 的修复）
   - 取 `choices[0].message.content`，依次剥离 `<escape>` 标签、Markdown 代码围栏，必要时截取首个 `{` 到末个 `}`，再 `json.loads`。
   - 校验结构为 `{"tool_calls":[{"name":..., "arguments":{...}}]}`，且 `name` 必须在 `ALLOWED_ACTIONS` 内。

4. **合成标准 `tool_calls`**

   ```python
   {
     "choices": [{
       "message": {
         "role": "assistant",
         "content": None,
         "tool_calls": [{
           "id": "call_<uuid>",
           "type": "function",
           "function": {
             "name": "diagnose_smart",
             "arguments": json.dumps(args, ensure_ascii=False)  # 必须是 JSON 字符串
           }
         }]
       },
       "finish_reason": "tool_calls"
     }],
     "usage": original_usage   # 原样透传，analyzer 会累加 tokens_used
   }
   ```

   这与 `analyzer.py` 读取的 `tc["function"]["name"]`、`tc["id"]`、`json.loads(func["arguments"])` 完全兼容；`route_next_step` 检查的正是刚 append 的 assistant 消息，能正确路由到 `execute_tools`。

**必须的兜底**

- JSON 解析失败 / 结构不合法 / 非法 action → 记 warning，**把原始 content 当作最终报告返回**，不要重试死循环。
- 建议加一个响应清洗函数，正则去掉 `<box>` / `<badge>` / `<text ...>` / `<Cite ...>` 等网页端组件标记（S3 实测会出现）。
- LangGraph 的 3 轮迭代上限继续生效，天然限制工具滥用。

### 方案 C：换端点或双端点混合

把 `LLM_*` 指向支持原生 `tool_calls` 的服务（DeepSeek 官方、OpenAI 等），本项目代码零改动。或做混合：常规巡检走 c2api，需要诊断时切到备用端点（需在 `settings.py` 增加第二组配置并在 `analyzer.py` 加路由逻辑）。

稳定性最好，但偏离"用上这个 API"的目标，可作为方案 B 的长期兜底。

---

## 6. 推荐落地顺序

1. **第 1 步（方案 A）**：改 `.env` 与 `prompts.py`，去掉 tools，触发一次巡检，确认 `SEVERITY` 能正确解析、报告无富文本标签、邮件告警可达。
2. **第 2 步（方案 B）**：在 `llm_client.py` 实现适配层，先只做「请求改写 + 响应解析 + 合成 tool_calls」。
3. **第 3 步**：补历史消息规范化，验证工具结果能回传并影响最终报告。
4. **第 4 步**：补降级与清洗，构造含磁盘错误的样例日志做端到端验收。

### 验收清单

- [ ] `GET /v1/models` 返回 200；`LLM_MODEL=auto` 不再 502
- [ ] 常规日志 → 报告首行 `SEVERITY: INFO/WARNING`，无 `<box>` 等标记
- [ ] 含 `blk_update_request: I/O error, dev sda` 的日志 → 触发 `diagnose_smart(sda)`
- [ ] `AuditLog` 出现对应 `TOOL_CALL` 记录，参数通过 Pydantic 白名单
- [ ] 工具结果回传后能产出最终报告，且不出现 502 / 空内容
- [ ] 非法 action 或 JSON 解析失败时降级为纯文本报告，不进入死循环
- [ ] `analysis_records.llm_tokens_used` 正常累加（usage 透传）

---

## 7. 风险与注意事项

1. **伪工具调用的稳定性**：依赖提示词约束，不是协议级保证。模型可能夹带解释文字或渲染成富文本，必须靠剥离 + 降级兜底；关键场景建议保留方案 C 作为备用端点。
2. **报告富文本污染**：该端点基于 ChatGPT 网页端逆向，输出常带 `<box>` / `<badge>` / `<row>` / `<Cite>` 组件标记，直接进邮件或数据库会很难看。提示词禁用 + 后处理清洗双保险。
3. **数据外发**：日志正文会完整发给第三方逆向服务，通常包含内网 IP、主机名、用户名。项目已有 `core/log_sanitizer.py`，接入前应确认脱敏覆盖了发给 LLM 的内容。
4. **链路稳定性**：网页逆向依赖账号池，可能限流或偶发 5xx；本项目已有 3 次重试 + 指数退避，另需保证「失败时退化为静态报告」而不阻塞巡检。
5. **缓存**：服务端对 `/v1/chat/completions` 有 60s 短缓存与 in-flight 合并；日志内容每次不同一般不会误命中，但重复测试同一日志时要注意结果可能来自缓存。
6. **版本差异**：远端 `/v1/models` 返回 `gpt-6` 等模型，与本地 fork 仓库文档（gpt-5 系列）不一致；排查问题时以实测为准。
7. **密钥管理**：临时 key 只写入 `.env`，不要提交到仓库或写进文档 / 日志。

---

## 附录：可复现的探测命令

```bash
# 连通性与模型列表
curl -sS -H "Authorization: Bearer $LLM_API_KEY" \
  https://c2api.teatee.kdns.fr/v1/models

# 纯文本基线（方案 A 的形态）
curl -sS -X POST https://c2api.teatee.kdns.fr/v1/chat/completions \
  -H "Authorization: Bearer $LLM_API_KEY" -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"Reply with exactly: PONG"}]}'

# JSON 伪工具协议（方案 B 的形态，实际提示词见 config/prompts.py）
# 期望返回：<escape>{"tool_calls":[{"name":"diagnose_smart","arguments":{"device":"sda"}}]}</escape>
```

实测脚本位于 `D:/tmp/tool_probe_curl.py`、`D:/tmp/adapter_probe.py`（临时目录，未纳入版本库）。
