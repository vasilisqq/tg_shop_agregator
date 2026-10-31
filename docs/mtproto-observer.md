# MTProto-наблюдатель: запуск и устройство

Первый исполняемый этап проекта: пользовательская сессия Telethon, наблюдение за выбранными вещательными каналами, журнал событий и начальный разбор текста.

## Настройка

Нужны Python 3.12+, uv, PostgreSQL и `api_id`/`api_hash` с [my.telegram.org/apps](https://my.telegram.org/apps).

```bash
uv sync
cp .env.example .env
```

Заполни `.env`:

```dotenv
TG_API_ID=123456
TG_API_HASH=0123456789abcdef0123456789abcdef
TG_DATABASE_URL=postgresql+asyncpg://tg_market:tg_market@localhost:5432/tg_market
TG_CHANNELS=@channel_username,-1001234567890
```

Значения API выше — пример формата. Телефон, одноразовый код и 2FA запрашиваются командой `login`. `.env`, данные и файлы сессии исключены из Git.

### PostgreSQL через Docker Compose

```bash
docker compose up -d --wait postgres
uv run tg-market db-upgrade
```

`compose.yaml` создает БД `tg_market` с локальным пользователем/паролем `tg_market`. Порт доступен на `127.0.0.1:5432`, данные находятся в Docker volume `postgres_data`.

### PostgreSQL без Docker

Если сервер уже работает, создай в нем базу/пользователя и укажи их в `TG_DATABASE_URL`. При наличии только установленных утилит PostgreSQL можно создать отдельный локальный кластер из корня проекта:

```bash
mkdir -p data/postgres
initdb -D data/postgres -U tg_market --encoding=UTF8 --auth=scram-sha-256 --pwprompt
pg_ctl -D data/postgres -l data/postgres/server.log \
  -o "-h 127.0.0.1 -k \"$PWD/data/postgres\"" -w start
createdb -h 127.0.0.1 -U tg_market tg_market
```

Пароль, заданный в `initdb`, укажи в `TG_DATABASE_URL`. Примени миграции: `uv run tg-market db-upgrade`.

Повторный запуск использует тот же `data/postgres`; `initdb` и `createdb` выполняются только при первоначальной настройке. Остановка кластера:

```bash
pg_ctl -D data/postgres -m fast -w stop
```

## Авторизация и выбор канала

```bash
uv run tg-market login
uv run tg-market channels
```

`channels` выводит числовой ID, username и название каналов аккаунта. Одна сессия используется одним процессом Telethon одновременно; для просмотра БД командой `show` подключение к Telegram не требуется.

| Ввод | Что выбирается |
| --- | --- |
| `@channel_username` или `channel_username` | Публичный канал |
| `https://t.me/channel_username` | Публичный канал |
| `https://t.me/channel_username/123` | Канал, содержащий пост |
| `https://t.me/s/channel_username/123` | Канал из публичного preview |
| `-1001234567890` или `1234567890` | Канал по marked ID или MTProto ID |
| `https://t.me/c/1234567890/123` | Закрытый канал, доступный аккаунту |
| `https://t.me/+hash` или `https://t.me/joinchat/hash` | Канал по приглашению |

Для числового ID нужен известный сессии `access_hash`: клиент ищет канал в диалогах аккаунта. Если канал еще неизвестен, используй публичный username либо приглашение. Для live-событий нужна подписка; `--join` разрешает вступление. При приглашении с одобрением заявки повтори запуск после ее принятия.

## Команды

```bash
# Несколько каналов
uv run tg-market watch @first_channel 'https://t.me/second_channel'

# Каналы из TG_CHANNELS
uv run tg-market watch

# Первичная история и интервал сверки
uv run tg-market watch @channel_username --history 200 --reconcile-interval 300

# Авторизация по приглашению и вступление
uv run tg-market watch --join 'https://t.me/+invite_hash'

# Однократная выгрузка истории
uv run tg-market history @channel_username --limit 50

# Сохраненные сообщения в JSON
uv run tg-market show --channel -1001234567890 --limit 20 --include-deleted
```

`watch`, `history` и `show` автоматически применяют миграции. Отдельно доступны `uv run tg-market db-upgrade` и `uv run alembic upgrade head`.

Остановка наблюдателя — `Ctrl+C`.

## История, правки и удаления

- При первом `watch` загружаются последние `TG_HISTORY_LIMIT` сообщений, по умолчанию 100. Компоненты альбома считаются отдельными сообщениями. `--history 0` начинает наблюдение с текущей границы истории.
- При повторном запуске читается весь диапазон после успешно сохраненной границы синхронизации. Первоначальный лимит уже не обрезает восстановление.
- Каждые `TG_RECONCILE_INTERVAL` секунд, по умолчанию 300, дочитываются новые сообщения и повторно проверяются сохраненные неудаленные сообщения. Это обнаруживает правки и удаления, пропущенные во время отключения. `0` отключает периодический таймер, сохраняя сверку при запуске.
- Live-события применяются сразу. При неоднозначном порядке быстрых правок выполняется повторное чтение сообщения.
- Удаление сохраняет tombstone: запоздалый снимок не восстанавливает удаленный пост. Сбой доступа к каналу не считается удалением его сообщений.
- Ограничения `FLOOD_WAIT` соблюдаются ожиданием. Сессия автоматически переподключается при временном разрыве связи; при завершении команды с ошибкой ее можно запустить повторно.

## Что сохраняется

В PostgreSQL находятся три таблицы:

- `telegram_channels`: ID, название, username, граница успешно прочитанной истории.
- `telegram_messages`: текущее состояние по паре `(channel_id, message_id)`, ревизия, признак удаления, исходный JSON и нормализованные поля.
- `telegram_events`: журнал полученных снимков/удалений и результат их применения. Повтор live-события не создает новую ревизию, одинаковые повторные чтения не раздувают журнал.

Нормализованные поля включают текст, даты, ссылку на пост, `grouped_id` альбома, peer/ID сообщения-родителя, подпись автора, просмотры Telegram и метаданные фото/документов. Большие идентификаторы в JSON представлены строками.

Начальный разбор текста возвращает:

- `price_candidates`: явно указанные суммы с валютой, сумма в минимальных денежных единицах строкой; например, `2 500 ₽` → `"250000"`, `"RUB"`.
- `contact_candidates`, `mentioned_user_ids`, `telegram_links`: username, именованные упоминания и ссылки, включая скрытые ссылки Telegram entities.
- `price_on_request`: сигнал «цена в ЛС»/«цена по запросу».
- `availability_signal`: `sold`, `available`, `reserved`, `ambiguous` или `unspecified`.
- `review_reasons`: несколько цен/контактов, неоднозначная валюта/формат суммы или статус. Символ `$` без уточнения валюты остается неоднозначным.

Это кандидаты для следующего этапа обработки. Альбомы пока связаны через `grouped_id`, фото представлены метаданными, ответы — peer/ID-связями внутри наблюдаемых каналов. Объединение в товары, загрузка изображений, AI, обработка обсуждений, Bot API и Mini App описаны в [ТЗ](README.md) и относятся к следующим этапам.

## Проверки разработчика

```bash
uv run ruff check .
uv run pytest -q
```

Обычный запуск тестов использует временные SQLite-файлы. Для проверки того же набора на PostgreSQL:

```bash
uv run pytest -q --postgres-url 'postgresql+asyncpg://tg_market:tg_market@localhost:5432/postgres'
```

Этот тестовый пользователь должен иметь право `CREATEDB`: тесты создают базы с уникальным префиксом `tg_market_test_` и удаляют их после проверки. Авторизация Telegram и сетевые запросы к Telegram в этих тестах заменены локальными объектами; проверка реального канала начинается после `login`.
