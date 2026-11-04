from pydantic_settings import BaseSettings
from typing import List

class Settings(BaseSettings):
    db_url: str = "sqlite+aiosqlite:///./pve_aiops.db"
    psk_secret: str = "YOUR_SECURE_PSK_HERE"
    llm_base_url: str = "https://c2api.teatee.kdns.fr/v1"
    llm_api_key: str = "YOUR_API_KEY_HERE"  # 实际值只应存在于 .env
    llm_model: str = "auto"  # 远端 /v1/models 之外的模型名会返回 502
    llm_timeout: float = 120.0
    # native: 原生 tool_calls；json_tools: JSON 伪工具协议；plain: 纯文本静态分析
    llm_adapter_mode: str = "json_tools"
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
