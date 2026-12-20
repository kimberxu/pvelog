from pydantic_settings import BaseSettings
from typing import List

class Settings(BaseSettings):
    db_url: str = "sqlite+aiosqlite:///./pve_aiops.db"
    psk_secret: str = "YOUR_SECURE_PSK_HERE"
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = "YOUR_API_KEY_HERE"  # 实际值只应存在于 .env
    llm_model: str = "deepseek-v3.2"
    llm_timeout: float = 120.0
    # native: 原生 tool_calls；json_tools: JSON 伪工具协议；plain: 纯文本静态分析
    # LLM_ADAPTER_MODE 仍作用于回退通道；Zen 免费通道固定使用 OpenAI 原生 tools 协议
    llm_adapter_mode: str = "json_tools"
    # 首选 OpenCode Zen 免费通道（参考 Magpie：免登录 public 凭证直连；失败自动回退到上面的 LLM_* 配置）
    llm_zen_free_enabled: bool = True
    # 逗号分隔的 Zen 免费模型，按顺序尝试；空字符串等于关闭该通道
    llm_zen_free_models: str = "deepseek-v4.1-flash-free,hy4-flash-free"
    # zenfetch 二进制（随镜像打包，Bun 等价 TLS 指纹传输）
    zen_fetch_bin: str = "/usr/local/bin/zenfetch"
    # Zen 免费通道单次请求超时（秒）
    zen_free_timeout: float = 90.0
    # 同时进行的 Zen 免费请求上限，避免触发免费层并发限制
    llm_max_concurrency: int = 2
    # 单次 LLM 回复最大输出 token（0 表示不传 max_tokens，由上游默认）
    llm_max_tokens: int = 1500
    # 单次分析发给 LLM 的日志摘要最大字符数（硬上限，超出截断）
    max_prompt_log_chars: int = 12000
    # 每日 token 预算（按 UTC 自然日累计 analysis_records.llm_tokens_used；0 表示不限制）
    # 280000 ≈ 14k 神经元（按实测 135493 tokens ≈ 6.72k 神经元换算，约两个 CF 免费号 20k 的 70%）
    daily_token_budget: int = 280000
    # 已知常规模板单轮出现次数达到该阈值时升级给 LLM（0 表示关闭频率升级）
    frequency_alert_threshold: int = 200
    inspect_interval_sec: int = 3600
    log_level: str = "INFO"

    # Agent Config
    filter_patterns: List[str] = ["pam_unix", "session opened for user", "CRON"]

    # SMTP Config
    smtp_server: str = "smtp.example.com"
    smtp_port: int = 465
    smtp_username: str = "your_email@example.com"
    smtp_password: str = "your_email_password"
    email_from: str = "your_email@example.com"
    alert_email_to: str = "admin@example.com"
    smtp_timeout: float = 10.0

    class Config:
        env_file = ".env"

settings = Settings()
