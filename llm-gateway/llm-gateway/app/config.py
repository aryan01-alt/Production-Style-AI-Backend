from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict
BASE_DIR = Path(__file__).resolve().parent.parent  # the folder that contains app/
class Settings(BaseSettings):
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    groq_api_key: str = ""
    groq_model: str = "llama-3.3-70b-versatile"
    groq_base_url: str = "https://api.groq.com/openai/v1"
    provider_order: str = "gemini,groq"
    provider_timeout_s: float = 30.0
    rag_backend_url: str = "http://127.0.0.1:8000"
    admin_token: str = "change-me"
    db_path: str = "./data/gateway.db"
    cache_ttl_s: int = 3600
    cache_max_items: int = 1000
    demo_keys_enabled: bool = False
    demo_key_ttl_hours: int = 24          
    demo_key_rpm: int = 10                
    demo_key_max_requests: int = 100      
    demo_keys_per_ip_per_day: int = 2     
    demo_keys_daily_cap: int = 200        
    demo_allow_upload: bool = True        
    demo_max_upload_bytes: int = 2_000_000
    demo_uploads_per_key: int = 3
    demo_upload_daily_cap: int = 30
    trust_cloudflare_headers: bool = False
    model_config = SettingsConfigDict(env_file=BASE_DIR / ".env", extra="ignore")
settings = Settings()