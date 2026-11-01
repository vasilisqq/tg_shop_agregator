import argparse
import asyncio
import logging
import sys
from pathlib import Path

from aiogram.exceptions import TelegramAPIError, TelegramUnauthorizedError
from pydantic import ValidationError

from tg_market_bot.app import run
from tg_market_bot.config import BotSettings


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        prog="tg-market-bot", description="Бот TG Market: Mini App, справка и обратная связь",
    )
    result.add_argument("--env-file", type=Path, default=Path(".env"), help="файл настроек (.env)")
    result.add_argument(
        "--check-config", action="store_true",
        help="проверить настройки без подключения к Telegram",
    )
    return result


def main() -> None:
    args = parser().parse_args()
    try:
        settings = BotSettings(_env_file=args.env_file)
    except ValidationError as exc:
        print(f"Ошибка настроек бота. Проверь TG_BOT_* в {args.env_file}:\n{exc}", file=sys.stderr)
        raise SystemExit(1) from None
    if args.check_config:
        print("Настройки бота корректны.")
        return
    logging.basicConfig(
        level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        asyncio.run(run(settings))
    except KeyboardInterrupt:
        print("\nБот остановлен.")
    except TelegramUnauthorizedError:
        print("Telegram отклонил токен бота. Проверь TG_BOT_TOKEN из @BotFather.", file=sys.stderr)
        raise SystemExit(1) from None
    except TelegramAPIError as exc:
        print(
            f"Ошибка Telegram Bot API ({type(exc).__name__}). "
            "Проверь настройки бота и доступ к api.telegram.org.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    except OSError:
        print("Не удалось запустить бота. Проверь подключение к сети.", file=sys.stderr)
        raise SystemExit(1) from None
