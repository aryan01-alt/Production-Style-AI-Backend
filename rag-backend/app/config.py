from pydantic_settings import BaseSettings, SettingsConfigDict
class Settings(BaseSettings):
    gemini_api_key: str = ""
    chat_model: str = "gemini-3.5-flash-lite"
    embedding_model: str = "gemini-embedding-001"
    chroma_dir: str = "./chroma_db"
    embed_batch_size: int = 100
    max_upload_bytes: int = 2_000_000
    gateway_url: str = ""
    gateway_api_key: str = ""
    hybrid_candidates: int = 20  
    rerank_pool: int = 12        
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
settings = Settings()