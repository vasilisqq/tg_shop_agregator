from functools import cache
from typing import Annotated, Self
from urllib.parse import quote

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL


class ServiceSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    @classmethod
    def from_env(cls) -> Self:
        return cls()


class DatabaseSettings(ServiceSettings):
    POSTGRES_HOST: str
    POSTGRES_PORT: int
    POSTGRES_USER: str
    POSTRES_PASSWORD: SecretStr  # Existing setting name, including the typo.
    POSTGRES_DATABASE: str

    @property
    def database_url(self) -> str:
        return URL.create(
            "postgresql+asyncpg",
            username=self.POSTGRES_USER,
            password=self.POSTRES_PASSWORD.get_secret_value(),
            host=self.POSTGRES_HOST,
            port=self.POSTGRES_PORT,
            database=self.POSTGRES_DATABASE,
        ).render_as_string(hide_password=False)


class StorefrontDatabaseSettings(DatabaseSettings):
    POSTGRES_USER: str = Field(min_length=1, validation_alias="STOREFRONT_DB_USER")
    POSTRES_PASSWORD: SecretStr = Field(
        min_length=1, validation_alias="STOREFRONT_DB_PASSWORD"
    )


class RabbitSettings(ServiceSettings):
    RABBITMQ_DEFAULT_USER: str
    RABBITMQ_DEFAULT_PASS: SecretStr
    RABBITMQ_HOST: str = "127.0.0.1"
    RABBITMQ_PORT: int = 5672

    @property
    def rabbitmq_url(self) -> str:
        user = quote(self.RABBITMQ_DEFAULT_USER, safe="")
        password = quote(self.RABBITMQ_DEFAULT_PASS.get_secret_value(), safe="")
        return f"amqp://{user}:{password}@{self.RABBITMQ_HOST}:{self.RABBITMQ_PORT}/"


class BotSettings(RabbitSettings):
    TG_BOT_TOKEN: SecretStr
    BOT_ALLOWED_USER_IDS: list[Annotated[int, Field(strict=True, gt=0)]] = Field(
        default_factory=list
    )


class CatalogSettings(ServiceSettings):
    S3_PUBLIC_BASE_URL: str = ""
    # Publication in the buyer-facing API is opt-in, independent of subscribing.
    CATALOG_CHANNEL_IDS: list[int] = Field(default_factory=list)


class PreviewStorageSettings(ServiceSettings):
    S3_ENDPOINT_URL: str
    S3_REGION: str
    S3_BUCKET: str
    S3_ACCESS_KEY_ID: SecretStr
    S3_SECRET_ACCESS_KEY: SecretStr


class StorefrontStorageSettings(PreviewStorageSettings):
    S3_ACCESS_KEY_ID: SecretStr = Field(
        min_length=1, validation_alias="STOREFRONT_S3_READ_ACCESS_KEY_ID"
    )
    S3_SECRET_ACCESS_KEY: SecretStr = Field(
        min_length=1, validation_alias="STOREFRONT_S3_READ_SECRET_ACCESS_KEY"
    )


class UsageSettings(ServiceSettings):
    MONITOR_S3_SCAN_ENABLED: bool = False
    MONITOR_S3_LIMIT_BYTES: Annotated[int, Field(gt=0, le=2**63 - 1)] | None = None
    MONITOR_PROXYAPI_BALANCE_KEY: SecretStr | None = None


@cache
def bot_settings() -> BotSettings:
    return BotSettings.from_env()


@cache
def catalog_settings() -> CatalogSettings:
    return CatalogSettings.from_env()
