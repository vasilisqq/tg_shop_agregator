from pathlib import Path

from pydantic import SecretStr

from worker.settings import DatabaseSettings, RabbitSettings


class Settings(DatabaseSettings, RabbitSettings):
    TG_API_ID: str
    TG_API_HASH: str

    session_path: Path = Path("data/telegram/account.session")
    TG_INTERACTIVE_LOGIN: bool = True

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
    TEST_CHANNEL_USERNAME: str = ""


settings = Settings.from_env()
