from functools import lru_cache

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings for the single-provider LLM deployment.

    Gemini is the primary OpenAI-compatible endpoint. Groq is used only as a
    pre-first-token fallback. Credential values are never logged or returned.
    """

    model_config = SettingsConfigDict(
        env_file=".env.production",
        extra="ignore",
    )

    app_env: str = "development"
    app_name: str = "LLM QoE Lab"
    database_url: str = "postgresql+asyncpg://qoe_app:change-me@localhost:5432/llm_qoe"
    redis_url: str = "redis://localhost:6379/0"
    jwt_secret: str = "development-only-change-this-secret"
    access_token_minutes: int = 30
    cookie_secure: bool = False
    cors_origins: str = "http://localhost:5173"
    jsonl_dir: str = "./data/events"

    llm_provider: str = Field(default="gemini", validation_alias=AliasChoices("GEMINI_PROVIDER", "LLM_FALLBACK_PROVIDER"))
    llm_base_url: str = Field(
        default="https://generativelanguage.googleapis.com/v1beta/openai",
        validation_alias=AliasChoices("GEMINI_BASE_URL", "LLM_FALLBACK_BASE_URL"),
    )
    llm_model: str = Field(
        default="gemini-2.5-flash",
        validation_alias=AliasChoices("GEMINI_MODEL", "LLM_FALLBACK_MODEL"),
    )
    llm_api_key: str = Field(
        default="",
        validation_alias=AliasChoices("GEMINI_API_KEY", "GOOGLE_API_KEY", "LLM_FALLBACK_API_KEY"),
    )

    llm_fallback_provider: str = Field(
        default="groq", validation_alias=AliasChoices("GROQ_PROVIDER", "LLM_PROVIDER")
    )
    llm_fallback_base_url: str = Field(
        default="https://api.groq.com/openai/v1",
        validation_alias=AliasChoices("GROQ_BASE_URL", "LLM_BASE_URL"),
    )
    llm_fallback_model: str = Field(
        default="openai/gpt-oss-20b",
        validation_alias=AliasChoices("GROQ_MODEL", "LLM_MODEL"),
    )
    llm_fallback_api_key: str = Field(
        default="",
        validation_alias=AliasChoices("GROQ_API_KEY", "LLM_API_KEY"),
    )

    # Optional third slot for a local OpenAI-compatible endpoint (Qwen/vLLM).
    llm_local_provider: str = Field(default="openai_compatible", validation_alias=AliasChoices("LOCAL_LLM_PROVIDER"))
    llm_local_base_url: str = Field(default="http://host.docker.internal:8000/v1", validation_alias=AliasChoices("LOCAL_LLM_BASE_URL"))
    llm_local_model: str = Field(default="axteam/Qwen3.5-4B-AWQ-4bit", validation_alias=AliasChoices("LOCAL_LLM_MODEL"))
    llm_local_api_key: str = Field(default="", validation_alias=AliasChoices("LOCAL_LLM_API_KEY"))

    llm_model_repository: str = ""
    llm_model_revision: str = ""
    llm_max_model_len: int = 8192
    llm_max_num_seqs: int = 16
    vllm_version: str = "0.34.0"
    vllm_image_digest: str = ""
    temperature: float = 0.0
    top_p: float = 1.0
    inference_seed: int = 42
    inference_ca_bundle: str = ""
    gateway_control_url: str = ""
    gateway_token: str = ""
    gateway_token_file: str = "/run/gateway-token/token"
    gateway_ca_bundle: str = ""
    require_gateway: bool = False
    iperf3_server_host: str = ""
    iperf3_server_port: int = 5201
    enable_internal_iperf3_probe: bool = False
    iperf3_udp_bitrate: str = "1M"
    participant_network_iperf3_host: str = ""
    participant_network_iperf3_port: int = 5201
    participant_network_iperf3_udp_bitrate: str = "1M"
    default_model: str = "llm"
    max_prompt_chars: int = 20000

    max_output_tokens: int = 2048
    rate_limit_per_minute: int = 30
    consent_version: str = "1.0.0"
    admin_bootstrap_username: str = "admin"
    admin_bootstrap_password: str = ""

    @field_validator("llm_provider")
    @classmethod
    def validate_primary_provider(cls, value: str) -> str:
        provider = value.strip().lower()
        if provider != "gemini":
            raise ValueError("This deployment is LLM-only and requires Gemini as the primary provider")
        return provider

    @field_validator("llm_fallback_provider")
    @classmethod
    def validate_fallback_provider(cls, value: str) -> str:
        provider = value.strip().lower()
        if provider != "groq":
            raise ValueError("This deployment requires Groq as the LLM fallback provider")
        return provider

    @field_validator("jwt_secret")
    @classmethod
    def require_secret_in_production(cls, value, info):
        if info.data.get("app_env") == "production" and (
            len(value) < 48 or "change" in value.lower()
        ):
            raise ValueError("JWT_SECRET must be a unique secret of at least 48 characters in production")
        return value

    @property
    def allowed_origins(self):
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]


@lru_cache
def get_settings():
    return Settings()


settings = get_settings()
