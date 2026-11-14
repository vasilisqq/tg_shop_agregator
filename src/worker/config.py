from pydantic_settings import BaseSettings, SettingsConfigDict
from pathlib import Path

class Settings(BaseSettings):

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True
    )

    TG_API_ID: str
    TG_API_HASH: str
    TG_BOT_TOKEN: str

    session_path: Path = Path("data/telegram/account.session")

    RABBITMQ_DEFAULT_USER: str
    RABBITMQ_DEFAULT_PASS: str
    RABBITMQ_HOST: str = "127.0.0.1"
    RABBITMQ_PORT: int = 5672

    @property
    def rabbitmq_url(self):
        return (
            f"amqp://{self.RABBITMQ_DEFAULT_USER}:"
            f"{self.RABBITMQ_DEFAULT_PASS}@"
            f"{self.RABBITMQ_HOST}:{self.RABBITMQ_PORT}/"
        )

settings = Settings()    