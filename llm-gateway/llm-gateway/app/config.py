from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Providers
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    groq_api_key: str = ""
    groq_model: str = "llama-3.3-70b-versatile"
    groq_base_url: str = "https://api.groq.com/openai/v1"
    provider_order: str = "gemini,groq"  # first = preferred, rest = fallbacks
    provider_timeout_s: float = 30.0

    # Gateway
    rag_backend_url: str = "http://127.0.0.1:8000"
    admin_token: str = "change-me"
    db_path: str = "./data/gateway.db"
    cache_ttl_s: int = 3600
    cache_max_items: int = 1000

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
