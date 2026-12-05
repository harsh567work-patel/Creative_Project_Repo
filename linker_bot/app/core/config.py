from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = "postgresql+psycopg://linker:linker@localhost:5432/linker"
    discord_token: str = ""
    discord_guild_id: int | None = None
    worker_heartbeat_ttl_seconds: int = 45

    fernet_keys: str = ""
    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = "http://localhost:8000/oauth/google/callback"
    oauth_state_ttl_seconds: int = 600

    log_level: str = "INFO"

    @field_validator("discord_guild_id", mode="before")
    @classmethod
    def _empty_str_to_none(cls, value: object) -> object:
        if value == "":
            return None
        return value

    @property
    def procrastinate_dsn(self) -> str:
        """Return a libpq-compatible PostgreSQL DSN for Procrastinate."""
        return self.database_url.replace("postgresql+psycopg://", "postgresql://", 1)

    @property
    def fernet_key_list(self) -> list[str]:
        """Return non-empty Fernet keys ordered newest-first."""
        return [key.strip() for key in self.fernet_keys.split(",") if key.strip()]


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings."""
    return Settings()
