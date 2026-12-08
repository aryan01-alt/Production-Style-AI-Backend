from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    gemini_api_key: str
    chat_model: str = "gemini-3.5-flash-lite" 
    embedding_model: str = "gemini-embedding-001"
    chroma_dir: str = "./chroma_db"
    embed_batch_size: int = 100
    gateway_url: str = ""       # empty = call Gemini directly (old behaviour)
    gateway_api_key: str = ""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


BASE_DIR = Path(__file__).resolve().parent.parent

settings = Settings()