from typing import Literal

from aiogram.utils.token import TokenValidationError, validate_token
from pydantic import Field, HttpUrl, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class BotSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="TG_BOT_",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    token: SecretStr
    admin_chat_id: int | None = None
    mini_app_url: HttpUrl | None = None
    api_url: HttpUrl = HttpUrl("http://127.0.0.1:8000")
    command_timeout: float = Field(default=20, gt=0, le=120)
    polling_timeout: int = Field(default=30, ge=1, le=60)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @field_validator("token")
    @classmethod
    def validate_bot_token(cls, value: SecretStr) -> SecretStr:
        try:
            validate_token(value.get_secret_value())
        except TokenValidationError:
            raise ValueError("TG_BOT_TOKEN: нужен токен бота из @BotFather") from None
        return value

    @field_validator("admin_chat_id")
    @classmethod
    def validate_admin_chat_id(cls, value: int | None) -> int | None:
        if value == 0:
            raise ValueError("TG_BOT_ADMIN_CHAT_ID не может быть нулём")
        return value

    @field_validator("mini_app_url")
    @classmethod
    def validate_mini_app_url(cls, value: HttpUrl | None) -> HttpUrl | None:
        if value is not None:
            if value.scheme != "https":
                raise ValueError("TG_BOT_MINI_APP_URL должен использовать HTTPS")
            if value.username is not None or value.password is not None:
                raise ValueError("TG_BOT_MINI_APP_URL не должен содержать логин или пароль")
        return value
