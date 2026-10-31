import argparse
import asyncio
import json
import logging
import sys

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from telethon import errors, types, utils

from tg_market.config import Settings
from tg_market.db.store import Store, migrate
from tg_market.telegram.client import open_client
from tg_market.telegram.observer import Observer, telegram_call
from tg_market.telegram.references import parse_channel_reference, resolve_channel


def non_negative(value: str) -> int:
    result = int(value)
    if result < 0:
        raise argparse.ArgumentTypeError("значение должно быть неотрицательным")
    return result


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="tg-market", description="MTProto-наблюдатель каналов")
    sub = result.add_subparsers(dest="command", required=True)
    sub.add_parser("login", help="авторизовать пользовательский Telegram-аккаунт")
    sub.add_parser("channels", help="показать каналы аккаунта и их числовые ID")
    sub.add_parser("db-upgrade", help="применить миграции Alembic")
    watch = sub.add_parser("watch", help="наблюдать за каналами, сохранять историю и изменения")
    watch.add_argument(
        "channels", nargs="*", help="@username, t.me-ссылка или ID; иначе TG_CHANNELS"
    )
    watch.add_argument("--join", action="store_true", help="вступить в указанные каналы")
    watch.add_argument("--history", type=non_negative, help="первичная история в сообщениях")
    watch.add_argument(
        "--reconcile-interval", type=non_negative,
        help="интервал сверки, секунды; 0 — без таймера",
    )
    history = sub.add_parser("history", help="однократно прочитать и сохранить историю канала")
    history.add_argument("channel", help="@username, ссылка или ID")
    history.add_argument("--limit", type=non_negative, default=100)
    history.add_argument("--join", action="store_true")
    show = sub.add_parser("show", help="вывести сохраненные сообщения и результат разбора как JSON")
    show.add_argument("--channel", help="числовой ID канала из команды channels")
    show.add_argument("--limit", type=non_negative, default=20)
    show.add_argument("--include-deleted", action="store_true")
    return result


async def run(args, settings: Settings) -> None:
    logging.info("обновление миграций")
    try:
        # Ждем миграции 10 секунд
        await asyncio.wait_for(
            asyncio.to_thread(migrate, settings),
            timeout=10.0
        )
        logging.info("миграции выполнены")
    except asyncio.TimeoutError:
        logging.error("Миграции превысили лимит времени 10 сек")
        return
    except Exception:
        logging.exception("Ошибка при миграции базы данных")
        return
    logging.info("проверка сессии")
    async with open_client(settings) as client:
        me = await client.get_me()
        print(f"Сессия готова: @{me.username or 'без_username'}, user_id={me.id}")
    if args.command == "channels":
        async with open_client(settings) as client:
            async for dialog in client.iter_dialogs():
                channel = dialog.entity
                if isinstance(channel, types.Channel) and channel.broadcast:
                    print(f"{dialog.id}\t@{channel.username or '—'}\t{channel.title}")
                else:
                    print("не тот канал")
        return

    refs = []
    if args.command == "watch":
        refs = args.channels or settings.channel_refs()
        if not refs:
            raise ValueError("Укажи канал: tg-market watch @username, или заполни TG_CHANNELS")
    elif args.command == "history":
        refs = [args.channel]
    for value in refs:
        parse_channel_reference(value)
    if refs:
        settings.telegram_credentials()

    store = Store(settings)
    try:
        if args.command == "show":
            channel_id = None
            if args.channel:
                ref = parse_channel_reference(args.channel)
                if ref.kind != "id":
                    raise ValueError(
                        "Команда show принимает числовой ID, без подключения к Telegram"
                    )
                channel_id = utils.get_peer_id(types.PeerChannel(int(ref.value)))
            rows = await store.messages(channel_id=channel_id, limit=args.limit,
                                        include_deleted=args.include_deleted)
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return
        async with open_client(settings) as client:
            channels = []
            seen = set()
            for ref in refs:
                channel = await telegram_call(resolve_channel, client, ref,
                                              join=args.join, live=args.command == "watch")
                if channel.id not in seen:
                    channels.append(channel)
                    seen.add(channel.id)
                logging.info("Канал: %s (%s)", channel.title, utils.get_peer_id(channel))
            observer = Observer(client, store, channels)
            if args.command == "history":
                await observer.register_channels()
                await observer.history(channels[0], limit=args.limit)
                print("История сохранена. Результат: uv run tg-market show")
            else:
                await observer.run(
                    initial_limit=(
                        args.history if args.history is not None else settings.history_limit
                    ),
                    reconcile_interval=(
                        args.reconcile_interval if args.reconcile_interval is not None
                        else settings.reconcile_interval
                    ),
                )
    finally:
        await store.close()


def main() -> None:
    args = parser().parse_args()
    try:
        settings = Settings()
        logging.basicConfig(
            level=settings.log_level, format="%(asctime)s %(levelname)s %(message)s"
        )
        logging.getLogger("telethon").setLevel(logging.WARNING)
        asyncio.run(run(args, settings))
    except KeyboardInterrupt:
        print("\nНаблюдатель остановлен.")
    except EOFError:
        print("Для входа запусти tg-market login в интерактивном терминале.", file=sys.stderr)
        raise SystemExit(1) from None
    except errors.InviteRequestSentError:
        print("Заявка на вступление отправлена. Запусти команду после одобрения.", file=sys.stderr)
        raise SystemExit(1) from None
    except (ValidationError, ValueError, errors.RPCError, OSError, RuntimeError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    except SQLAlchemyError:
        # Exception text may contain a connection URL or parameters with post contents.
        print("Ошибка базы данных. Проверь TG_DATABASE_URL, доступ и миграции.", file=sys.stderr)
        raise SystemExit(1) from None
