"""Typed settings. Every integration is optional and falls back to a local implementation."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    database_url: str = Field(default="sqlite:///./cse.db", validation_alias="CSE_DATABASE_URL")
    webhook_secret: str = Field(default="dev-secret", validation_alias="CSE_WEBHOOK_SECRET")
    user_agent: str = Field(
        default="compliance-signal-engine/0.1 (public-data work sample)",
        validation_alias="CSE_USER_AGENT",
    )
    reports_dir: str = Field(default="reports", validation_alias="CSE_REPORTS_DIR")
    warehouse_path: str = Field(
        default="warehouse/cse.duckdb", validation_alias="CSE_WAREHOUSE_PATH"
    )
    log_level: str = Field(default="INFO", validation_alias="CSE_LOG_LEVEL")

    # HTTP behaviour
    http_timeout: float = Field(default=20.0, validation_alias="CSE_HTTP_TIMEOUT")
    http_max_retries: int = Field(default=4, validation_alias="CSE_HTTP_MAX_RETRIES")
    http_concurrency_per_host: int = Field(default=4, validation_alias="CSE_HTTP_CONCURRENCY")
    http_min_interval: float = Field(default=0.1, validation_alias="CSE_HTTP_MIN_INTERVAL")
    collect_concurrency: int = Field(default=8, validation_alias="CSE_COLLECT_CONCURRENCY")

    ui_enabled: bool = Field(default=True, validation_alias="CSE_UI_ENABLED")
    # Authentication: API key (Bearer / X-API-Key) or a signed dashboard session. `false` is for
    # local development on a loopback address only (`cse serve` refuses it elsewhere).
    auth_required: bool = Field(default=True, validation_alias="CSE_AUTH_REQUIRED")
    session_hours: int = Field(default=12, validation_alias="CSE_SESSION_HOURS")
    # Static bearer token for Prometheus (/metrics only); written by `cse init-env`.
    metrics_token: str = Field(default="", validation_alias="CSE_METRICS_TOKEN")
    # Host allow-list (DNS-rebinding defence); "*" disables; `api` = compose service
    allowed_hosts: str = Field(
        default="localhost,127.0.0.1,[::1],api", validation_alias="CSE_ALLOWED_HOSTS"
    )

    # Change detection: minimum seconds between two snapshots of the same account
    snapshot_min_interval: float = Field(
        default=3600.0, validation_alias="CSE_SNAPSHOT_MIN_INTERVAL"
    )

    # Scoring
    anthropic_api_key: str = Field(default="", validation_alias="ANTHROPIC_API_KEY")
    anthropic_model: str = Field(default="claude-haiku-5-5", validation_alias="CSE_ANTHROPIC_MODEL")
    claude_cli: str = Field(default="claude", validation_alias="CSE_CLAUDE_CLI")
    claude_timeout: float = Field(default=180.0, validation_alias="CSE_CLAUDE_TIMEOUT")
    llm_top_n: int = Field(default=20, validation_alias="CSE_LLM_TOP_N")
    scorer_mode: str = Field(default="auto", validation_alias="CSE_SCORER")  # auto|rules

    # Integrations
    hubspot_token: str = Field(default="", validation_alias="HUBSPOT_TOKEN")
    slack_webhook_url: str = Field(default="", validation_alias="SLACK_WEBHOOK_URL")

    # Alerts / API
    hot_threshold: int = 70
    warm_threshold: int = 40
    error_rate_alert: float = Field(default=0.25, validation_alias="CSE_ERROR_RATE_ALERT")
    webhook_rate_limit: int = Field(default=30, validation_alias="CSE_WEBHOOK_RATE_LIMIT")
    webhook_rate_window: int = 60


@lru_cache
def get_settings() -> Settings:
    return Settings()
