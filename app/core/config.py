import os
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    app_name: str = "Simplifica Social"
    llm_provider: Literal["mock", "ollama", "groq"] = "mock"
    ollama_host: str = Field(default="http://localhost:11434", min_length=1)
    ollama_model: str = Field(default="qwen3:4b", min_length=1)
    ollama_timeout_seconds: float = Field(default=120, gt=0, allow_inf_nan=False)
    groq_api_key: SecretStr | None = Field(default=None, repr=False)
    groq_model: str = Field(default="openai/gpt-oss-120b", min_length=1)
    groq_timeout_seconds: float = Field(default=30, gt=0, allow_inf_nan=False)
    session_ttl_seconds: int = Field(default=3600, gt=0)
    max_sessions: int = Field(default=1000, gt=0)
    max_messages_per_session: int = Field(default=100, ge=2)
    enable_session_inspection: bool = True
    benefits_path: Path = PROJECT_ROOT / "app/data/benefits.json"

    @model_validator(mode="after")
    def validate_groq_configuration(self) -> "Settings":
        if self.llm_provider == "groq" and (
            self.groq_api_key is None
            or not self.groq_api_key.get_secret_value().strip()
        ):
            raise ValueError("Configure GROQ_API_KEY para usar LLM_PROVIDER=groq.")
        return self


def get_settings() -> Settings:
    values = {**dotenv_values(PROJECT_ROOT / ".env"), **os.environ}
    settings = Settings.model_validate(
        {
            name: values[name.upper()]
            for name in Settings.model_fields
            if name.upper() in values
        }
    )
    if not settings.benefits_path.is_absolute():
        settings.benefits_path = PROJECT_ROOT / settings.benefits_path
    return settings
