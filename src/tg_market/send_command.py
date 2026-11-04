import argparse
import asyncio
import json
import sys
from uuid import UUID, uuid4

from aio_pika.exceptions import AMQPException
from pydantic import ValidationError

from tg_market.messaging import create_broker, request_command
from tg_market.schemas import CommandMessage, CommandResult


async def send(command: CommandMessage) -> CommandResult:
    broker = create_broker()
    try:
        await broker.connect()
        return await request_command(broker, command)
    finally:
        await broker.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="Отправить команду смотрителю через RabbitMQ")
    parser.add_argument("name", nargs="?", default="ping", help="Имя команды (по умолчанию ping)")
    parser.add_argument("--payload", default="{}", help="Параметры команды: JSON-объект")
    parser.add_argument("--command-id", type=UUID, help="UUID команды для журналирования")
    args = parser.parse_args()
    try:
        command = CommandMessage(
            command_id=args.command_id or uuid4(), name=args.name, payload=json.loads(args.payload),
        )
    except (ValidationError, ValueError) as exc:
        parser.error(str(exc))

    print(f"command_id={command.command_id}", flush=True)
    try:
        result = asyncio.run(send(command))
    except TimeoutError:
        print("Ответ смотрителя не получен вовремя. Проверь, что он запущен.", file=sys.stderr)
        raise SystemExit(1) from None
    except (AMQPException, OSError, ValueError):
        print("Не удалось получить ответ смотрителя. Проверь RabbitMQ и его логи.", file=sys.stderr)
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    print(result.model_dump_json())
    if result.status == "failed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
