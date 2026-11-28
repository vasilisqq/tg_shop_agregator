from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    TG_API_ID: str
    TG_API_HASH: str
    TG_BOT_TOKEN: str

    session_path: Path = Path("data/telegram/account.session")

    RABBITMQ_DEFAULT_USER: str
    RABBITMQ_DEFAULT_PASS: str
    RABBITMQ_HOST: str = "127.0.0.1"
    RABBITMQ_PORT: int = 5672

    POSTGRES_HOST: str
    POSTGRES_PORT: int
    POSTGRES_USER: str
    POSTRES_PASSWORD: str
    POSTGRES_DATABASE: str

    LLM_API_KEY: SecretStr
    LLM_BASE_URL: str
    LLM_MODEL: str

    VISION_API_KEY: SecretStr
    VISION_BASE_URL: str
    VISION_MODEL: str

    CATEGORY_API_KEY: SecretStr
    CATEGORY_BASE_URL: str
    CATEGORY_MODEL: str

    S3_ACCESS_KEY_ID: str
    S3_SECRET_ACCESS_KEY: str
    S3_ENDPOINT_URL: str
    S3_REGION: str
    S3_BUCKET: str
    S3_PUBLIC_BASE_URL: str
    # Publication in the buyer-facing API is opt-in, independent of subscribing.
    CATALOG_CHANNEL_IDS: list[int] = Field(default_factory=list)

    TEST_CHANNEL_USERNAME: str

    @property
    def rabbitmq_url(self):
        return (
            f"amqp://{self.RABBITMQ_DEFAULT_USER}:"
            f"{self.RABBITMQ_DEFAULT_PASS}@"
            f"{self.RABBITMQ_HOST}:{self.RABBITMQ_PORT}/"
        )

    @property
    def database_url(self):
        return (
            f"postgresql+asyncpg://{self.POSTGRES_USER}:"
            f"{self.POSTRES_PASSWORD}@"
            f"{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/"
            f"{self.POSTGRES_DATABASE}"
        )


settings = Settings()
