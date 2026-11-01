from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from yarl import URL


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="TG_",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    api_id: int | None = Field(default=None, gt=0)
    api_hash: SecretStr | None = None
    session_path: Path = Path("data/telegram/account.session")
    channels: str = ""
    database_url: SecretStr = SecretStr(
        "postgresql+asyncpg://tg_market:tg_market@localhost:5432/tg_market"
    )
    rabbitmq_url: SecretStr = SecretStr("amqp://tg_market:tg_market@127.0.0.1:5672/")
    command_timeout: float = Field(default=10, gt=0, le=120)
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8000, ge=1, le=65535)
    history_limit: int = Field(default=100, ge=0)
    reconcile_interval: int = Field(default=300, ge=0)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @field_validator("api_hash")
    @classmethod
    def validate_api_hash(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            text = value.get_secret_value()
            if len(text) != 32 or any(char not in "0123456789abcdefABCDEF" for char in text):
                raise ValueError("TG_API_HASH должен содержать 32 шестнадцатеричных символа")
        return value

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: SecretStr) -> SecretStr:
        try:
            url = make_url(value.get_secret_value())
            drivers = {"sqlite": "sqlite+aiosqlite", "postgresql": "postgresql+asyncpg"}
            driver = drivers[url.get_backend_name()]
        except (ArgumentError, ValueError, KeyError) as exc:
            raise ValueError("TG_DATABASE_URL: ожидается SQLite или PostgreSQL") from exc
        if driver == "sqlite+aiosqlite":
            if url.database in (None, "", ":memory:"):
                raise ValueError("TG_DATABASE_URL: для наблюдателя нужен файл SQLite")
            url = url.set(database=str(Path(url.database).expanduser()))
        return SecretStr(url.set(drivername=driver).render_as_string(hide_password=False))

    @field_validator("rabbitmq_url")
    @classmethod
    def validate_rabbitmq_url(cls, value: SecretStr) -> SecretStr:
        try:
            url = URL(value.get_secret_value())
            if url.scheme not in {"amqp", "amqps"} or not url.host or url.port == 0:
                raise ValueError
        except ValueError as exc:
            raise ValueError(
                "TG_RABBITMQ_URL: ожидается amqp:// или amqps:// с адресом сервера",
            ) from exc
        return value

    def telegram_credentials(self) -> tuple[int, str]:
        if self.api_id is None or self.api_hash is None:
            raise ValueError("Не указан TG_API_ID и TG_API_HASH в .env: https://my.telegram.org/apps")
        return self.api_id, self.api_hash.get_secret_value()

    def channel_refs(self) -> list[str]:
        return [value.strip() for value in self.channels.split(",") if value.strip()]


settings = Settings()
