import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from tg_market.config import settings


class Database:
    """Пул соединений и управление сессиями и транзакциями одного процесса приложения."""

    def __init__(self):
        self.engine = create_async_engine(settings.database_url.get_secret_value())

        self._sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        # Внутри процесса сериализуем записи, в том числе для SQLite без SELECT FOR UPDATE.
        self._write_lock = asyncio.Lock()
        if self.engine.dialect.name == "sqlite":
            event.listen(self.engine.sync_engine, "connect", self._configure_sqlite)

    @staticmethod
    def _configure_sqlite(connection, _record) -> None:
        # Встроенный lower SQLite знает только ASCII; поиск каталога нужен и на русском.
        connection.create_function(
            "lower", 1, lambda value: value.lower() if value is not None else None,
            deterministic=True,
        )
        # SQLite требует включать проверку внешних ключей для каждого соединения отдельно.
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    def session(self) -> AsyncSession:
        return self._sessions()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        """Зафиксировать всю операцию при успехе; откатить при ошибке или отмене задачи."""
        async with self._write_lock, self._sessions.begin() as session:
            yield session

    async def close(self) -> None:
        await self.engine.dispose()


db = Database()
