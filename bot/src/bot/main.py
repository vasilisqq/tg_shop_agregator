from worker.observability import EventLogger, run_cli

log = EventLogger("bot.main")


async def main() -> None:
    from broker import broker

    # This entrypoint is executed as a script, with its sibling bot.py on sys.path.
    from bot import start_bot  # pyright: ignore[reportAttributeAccessIssue]

    log.info("rabbit.publisher", outcome="connecting")
    await broker.connect()
    log.info("rabbit.publisher", outcome="ready")
    try:
        await start_bot()
    finally:
        await broker.stop()
        log.info("rabbit.publisher", outcome="stopped")


if __name__ == "__main__":
    run_cli("bot", main)
