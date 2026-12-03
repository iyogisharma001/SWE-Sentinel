from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    github_webhook_secret: str = ""
    github_token: str = ""
    github_app_id: str = ""
    github_app_private_key: str = ""
    github_api_url: str = "https://api.github.com"
    github_app_user_agent: str = "SWE-Sentinel/0.1"
    public_base_url: str = "http://localhost:8000"
    openai_api_key: str = ""
    openai_base_url: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_temperature: float = 0.0
    llm_thinking: str = "off"
    # Context window the model is actually served with (Ollama defaults to 4096 unless
    # OLLAMA_CONTEXT_LENGTH is raised). Prompts are trimmed to fit, leaving room for the reply.
    llm_context_tokens: int = 4096
    model_pricing_per_million: str = "{}"
    sandbox_image: str = "swe-sentinel-sandbox:latest"
    sandbox_timeout_seconds: int = 90
    enable_sarif_upload: bool = False
    enable_github_writes: bool = False
    max_repair_attempts: int = 3
    max_test_repair_attempts: int = 2
    max_archive_bytes: int = 50_000_000
    database_url: str = "sqlite:///./.sentinel-work/sentinel.db"
    redis_url: str = ""
    otel_exporter_otlp_endpoint: str = ""
    sandbox_runtime: str = ""
    sandbox_source_mode: str = "bind"
    work_dir: str = ".sentinel-work"
    allowed_test_commands: str = "python -m pytest -q,npm test -- --runInBand"

    @property
    def test_commands(self) -> list[list[str]]:
        return [line.strip().split() for line in self.allowed_test_commands.split(",") if line.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
