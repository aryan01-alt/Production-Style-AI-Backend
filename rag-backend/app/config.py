from pydantic_settings import BaseSettings, SettingsConfigDict
class Settings(BaseSettings):
    gemini_api_key: str = ""
    chat_model: str = "gemini-3.5-flash-lite"  # used only when GATEWAY_URL is empty
    embedding_model: str = "gemini-embedding-001"
    chroma_dir: str = "./chroma_db"
    embed_batch_size: int = 100
    max_upload_bytes: int = 50_000_000 
    embed_max_per_minute: int = 90        # texts per 60 seconds, all callers together; 0 turns pacing off
    embed_query_reserve: int = 10         # headroom kept free for questions while a document is indexing
    embed_max_retries: int = 6            # retries per batch when indexing
    embed_backoff_base_s: float = 2.0     # first retry wait; doubles each time unless the server says how long
    embed_backoff_max_s: float = 60.0
    embed_query_max_wait_s: float = 20.0 
    gateway_url: str = ""
    gateway_api_key: str = ""
    hybrid_candidates: int = 20  # how many hits each retriever (vector, BM25) contributes
    rerank_pool: int = 12        # how many fused candidates the reranker scores
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
settings = Settings()
