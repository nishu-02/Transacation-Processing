import os
from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    DATABASE_URL: str = os.getenv(
        "DATABASE_URL", "postgresql://postgres:postgres@db:5432/transactions_db"
    )
    REDIS_URL: str = os.getenv("REDIS_URL", "redis://redis:6379/0")
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "mock")
    UPLOAD_DIR: str = os.getenv("UPLOAD_DIR", "/uploads")

    class Config:
        env_file = ".env"
        extra = "ignore"

settings = Settings()
