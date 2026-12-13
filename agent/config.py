import os
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# When running locally, data lives next to the project root.
# Inside Docker the volume is mounted at /data (overridden via .env).
_DEFAULT_DATA = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # LLM — OpenRouter's OpenAI-compatible API
    llm_base_url: str = "https://openrouter.ai/api/v1"
    llm_model: str = "openai/gpt-6-luna"
    llm_api_key: str = ""
    web_fetch_allowed_hosts: str = ""
    gmail_user: str = ""
    gmail_app_password: SecretStr = SecretStr("")
    notify_email: str = ""
    reddit_private_json_url: str = ""

    # Dashboard
    dashboard_port: int = 7070

    # Daily digest
    digest_hour: int = Field(default=8, ge=0, le=23)
    llm_daily_budget_usd: float = Field(default=0.02, gt=0)
    llm_input_usd_per_million: float = Field(default=0.10, ge=0)
    llm_output_usd_per_million: float = Field(default=0.50, ge=0)

    # Data path — default to ./data/ locally, overridden to /data in Docker via .env
    db_path: str = os.path.join(_DEFAULT_DATA, "sisyphus.db")


settings = Settings()
