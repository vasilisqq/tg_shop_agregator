from pathlib import Path
from typing import Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator, model_validator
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
    database_url: SecretStr = SecretStr(
        "postgresql+asyncpg://tg_market:tg_market@localhost:5432/tg_market"
    )
    rabbitmq_url: SecretStr = SecretStr("amqp://tg_market:tg_market@127.0.0.1:5672/")
    command_timeout: float = Field(default=10, gt=0, le=120)
    history_sync_timeout: float = Field(default=600, gt=0, le=86400)
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8000, ge=1, le=65535)
    frontend_dist: Path = Path("frontend/dist")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    s3_endpoint_url: str | None = None
    s3_region: str = Field(default="auto", min_length=1)
    s3_bucket: str | None = Field(default=None, min_length=1, max_length=63)
    s3_access_key_id: SecretStr | None = None
    s3_secret_access_key: SecretStr | None = None
    s3_public_base_url: str | None = None
    llm_api_key: SecretStr | None = None
    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_model: str = Field(default="openai/gpt-oss-20b", min_length=1, max_length=200)
    llm_timeout: float = Field(default=30, gt=0, le=120)
    llm_max_input_chars: int = Field(default=8000, ge=1, le=100_000)
    llm_max_output_tokens: int = Field(default=2048, ge=256, le=8192)
    llm_requests_per_minute: int = Field(default=2, ge=1, le=1000)
    llm_daily_request_limit: int = Field(default=100, ge=1)
    llm_debounce_seconds: float = Field(default=3, ge=0, le=300)
    llm_poll_interval: float = Field(default=2, gt=0, le=60)
    pricing_timezone: str = "Europe/Moscow"

    @field_validator("pricing_timezone")
    @classmethod
    def validate_pricing_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(
                "TG_PRICING_TIMEZONE: нужен часовой пояс IANA, например Europe/Moscow",
            ) from exc
        return value

    @field_validator("llm_base_url")
    @classmethod
    def validate_llm_url(cls, value: str) -> str:
        try:
            url = URL(value)
            if (
                url.scheme not in {"http", "https"} or not url.host or url.port == 0
                or url.user is not None or url.password is not None or url.query or url.fragment
            ):
                raise ValueError
        except ValueError as exc:
            raise ValueError("TG_LLM_BASE_URL: нужен HTTP(S) URL без пароля и параметров") from exc
        return str(url).rstrip("/")

    @field_validator("llm_api_key")
    @classmethod
    def validate_llm_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            key = value.get_secret_value().strip()
            if not key:
                raise ValueError("TG_LLM_API_KEY не должен состоять из пробелов")
            return SecretStr(key)
        return value

    @field_validator("llm_model")
    @classmethod
    def validate_llm_model(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("TG_LLM_MODEL не должен быть пустым")
        return value.strip()

    @field_validator("s3_endpoint_url", "s3_public_base_url")
    @classmethod
    def validate_s3_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            url = URL(value)
            if (
                url.scheme not in {"http", "https"} or not url.host or url.port == 0
                or url.user is not None or url.password is not None or url.query or url.fragment
            ):
                raise ValueError
        except ValueError as exc:
            raise ValueError("S3: ожидается HTTP(S) URL без пароля, query и fragment") from exc
        return str(url).rstrip("/")

    @model_validator(mode="after")
    def validate_s3_configuration(self) -> Self:
        fields = (
            "s3_endpoint_url", "s3_bucket", "s3_access_key_id",
            "s3_secret_access_key", "s3_public_base_url",
        )
        if any(getattr(self, name) is not None for name in fields):
            missing = ["TG_" + name.upper() for name in fields if not getattr(self, name)]
            if missing:
                raise ValueError("Для S3 заполни: " + ", ".join(missing))
        return self

    @property
    def s3_enabled(self) -> bool:
        return self.s3_bucket is not None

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

settings = Settings()
