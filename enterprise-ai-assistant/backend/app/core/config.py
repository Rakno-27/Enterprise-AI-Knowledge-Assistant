import os
from typing import List, Optional
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    PROJECT_NAME: str = "Enterprise AI Assistant"
    VERSION: str = "1.0.0"
    API_V1_STR: str = "/api/v1"
    
    # Environment
    ENV: str = "development"
    DEBUG: bool = True
    
    # CORS Configuration
    CORS_ORIGINS: List[str] = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:5173",  # Vite dev port
        "http://127.0.0.1:5173",
        "http://localhost:8000",
    ]
    
    # AI / LLM & Re-ranking Configuration (Architecture §6 & §7)
    DEFAULT_MODEL: str = "gpt-4o-mini"
    FALLBACK_MODEL: str = "claude-3-5-sonnet-20241022"
    LLM_PROVIDER: str = "openai"  # Options: 'openai', 'anthropic', 'mock'
    OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "")
    ANTHROPIC_API_KEY: str = os.getenv("ANTHROPIC_API_KEY", "")
    COHERE_API_KEY: str = os.getenv("COHERE_API_KEY", "")
    COHERE_RERANK_MODEL: str = "rerank-v3.5"
    MIN_RELEVANCE_THRESHOLD: float = float(os.getenv("MIN_RELEVANCE_THRESHOLD", "0.35"))
    HYBRID_SEARCH_ALPHA: float = float(os.getenv("HYBRID_SEARCH_ALPHA", "0.7"))
    RRF_K: int = int(os.getenv("RRF_K", "60"))

    # Object Storage Configuration (AWS S3 & MinIO Dev - Architecture §6)
    S3_BUCKET_NAME: str = os.getenv("S3_BUCKET_NAME", "enterprise-ai-documents")
    S3_ENDPOINT_URL: Optional[str] = os.getenv("S3_ENDPOINT_URL", None)
    AWS_ACCESS_KEY_ID: str = os.getenv("AWS_ACCESS_KEY_ID", "minioadmin")
    AWS_SECRET_ACCESS_KEY: str = os.getenv("AWS_SECRET_ACCESS_KEY", "minioadmin")
    AWS_REGION: str = os.getenv("AWS_REGION", "us-east-1")
    
    # Database Configuration
    DATABASE_URL: str = os.getenv("DATABASE_URL", "sqlite:///./enterprise_assistant.db")
    DEFAULT_CLIENT_ID: str = os.getenv("DEFAULT_CLIENT_ID", "default-client")

    # Qdrant Vector DB Configuration
    QDRANT_HOST: str = os.getenv("QDRANT_HOST", "localhost")
    QDRANT_PORT: int = int(os.getenv("QDRANT_PORT", "6333"))
    QDRANT_COLLECTION: str = "enterprise_knowledge"
    EMBEDDING_MODEL: str = "text-embedding-3-small"

    # Auth0 & Security Configuration (Architecture §5.2)
    AUTH0_DOMAIN: str = os.getenv("AUTH0_DOMAIN", "")
    AUTH0_AUDIENCE: str = os.getenv("AUTH0_AUDIENCE", "")
    AUTH0_ALGORITHMS: List[str] = ["RS256"]
    ACCESS_TOKEN_EXPIRE_MINUTES: int = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "15"))
    REFRESH_TOKEN_EXPIRE_DAYS: int = int(os.getenv("REFRESH_TOKEN_EXPIRE_DAYS", "7"))
    PASSWORD_MIN_LENGTH: int = int(os.getenv("PASSWORD_MIN_LENGTH", "12"))
    MFA_ENFORCE_ADMIN: bool = os.getenv("MFA_ENFORCE_ADMIN", "true").lower() == "true"
    REDIS_URL: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")
    
    # Bypass / Mock Auth settings for local development
    BYPASS_AUTH: bool = os.getenv("BYPASS_AUTH", "true").lower() == "true"

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore"
    )

settings = Settings()

