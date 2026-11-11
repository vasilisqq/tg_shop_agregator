# Фотографии: Cloudflare R2 / S3

При настроенном S3 смотритель скачивает фотографии из Telegram во время `/join`, загружает их в бакет и сохраняет публичные URL. Подключение реализовано через `boto3`; endpoint, регион, бакет, ключи и публичный адрес задаются в `.env`.

## 1. Что создать в Cloudflare

### Бакет

1. Открой **R2 Object Storage → Overview** в своём аккаунте Cloudflare. При первом использовании активируй R2 через **Get started**, если панель предлагает этот шаг.
2. Нажми **Create bucket**, задай имя, например `tg-market-photos`, и выбери класс **Standard**.
3. Сохрани имя бакета и его **S3 API endpoint**. Для обычного бакета адрес имеет вид `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`. Если панель показывает адрес с `/tg-market-photos` в конце, убери эту часть: имя бакета задаётся отдельно.

Для бакета с выбранной юрисдикцией скопируй именно его endpoint: например, для EU он содержит `.eu.r2.cloudflarestorage.com`. Регион SDK в R2 во всех этих случаях — `auto`.

### Ключи для приложения

1. Вернись в **R2 → Overview → Account Details → API Tokens → Manage**.
2. Выбери **Create Account API token**.
3. В **Permissions** укажи **Object Read & Write**, в области доступа выбери созданный бакет.
4. Создай токен и скопируй **Access Key ID** и **Secret Access Key**. Секрет показывается только при создании.

### Публичный адрес фотографий

Для первого запуска открой **бакет → Settings → Public Development URL → Enable**, введи `allow` и подтверди **Allow**. Скопируй полученный адрес вида `https://pub-xxxxxxxx.r2.dev`.

Для рабочего каталога подключи домен через **Settings → Custom Domains → Add**, например `photos.example.com`, и дождись статуса **Active**. Домен должен быть добавлен в тот же аккаунт Cloudflare. `r2.dev` предназначен для разработки и ограничивает частоту запросов; собственный домен также позволяет использовать кеш Cloudflare.

## 2. Что добавить в `.env`

В существующий `.env` добавь блок, подставив свои значения:

```dotenv
TG_S3_ENDPOINT_URL=https://<ACCOUNT_ID>.r2.cloudflarestorage.com
TG_S3_REGION=auto
TG_S3_BUCKET=tg-market-photos
TG_S3_ACCESS_KEY_ID=<Access Key ID>
TG_S3_SECRET_ACCESS_KEY=<Secret Access Key>
TG_S3_PUBLIC_BASE_URL=https://pub-xxxxxxxx.r2.dev
```

`TG_S3_PUBLIC_BASE_URL` — публичный адрес бакета или подключённый `https://photos.example.com`. К нему приложение добавляет ключ объекта. `TG_S3_ENDPOINT_URL` используется для подписанных запросов S3 API.

Пять значений, кроме региона, обязательны вместе. Полностью пустой блок отключает загрузку; у ещё не загруженных фотографий будет `url=None`. При частичной настройке проверка конфигурации перечислит недостающие переменные. Регион по умолчанию — `auto`; для другого S3-провайдера укажи его регион и endpoint. Ключи используются серверным процессом смотрителя.

## 3. Применить миграцию и загрузить фото

Останови прежний процесс смотрителя, установи зависимости, вручную примени миграции и запусти его заново:

```bash
uv sync
uv run alembic upgrade head
uv run tg-market
```

Миграция `d9e20a6b7134` добавляет nullable-колонку `telegram_messages.photo_url`. Она идёт после компактной схемы `c82f46a91d30`; существующие фотографии изначально получают `NULL`.

При работающих API и боте отправь:

```text
/join @username
```

Через CLI при работающем смотрителе:

```bash
uv run tg-market-command join_channel --payload '{"channel": "@username"}'
```

Для ранее добавленных каналов перезапусти смотрителя: начальная сверка загрузит доступные старые фотографии и заполнит URL, сохраняя UUID публикаций. Повторный `/join` отвечает «В канал уже войдено». Если первое подключение канала занимает много времени, увеличь `TG_HISTORY_SYNC_TIMEOUT` и `TG_BOT_HISTORY_SYNC_TIMEOUT`; таймаут бота должен быть больше таймаута API. Истечение ожидания ответа не отменяет принятую команду.

## 4. Как это работает

1. Смотритель перечитывает выбранные сообщения и проверяет ответ Telegram.
2. Для фотографии формируется ключ `channel_id/message_id/photo_id.jpg`, например `-1001234567890/42/9007199254740993.jpg`.
3. `HEAD` проверяет наличие объекта. Уже загруженное фото сразу получает URL существующего объекта.
4. Отсутствующее фото скачивается через Telethon в память. Выбирается наибольшая доступная JPEG-версия, включая случаи, когда у фото есть видео или у web preview есть отдельный документ.
5. `PUT` отправляет файл с `Content-Type: image/jpeg` и `Cache-Control: public, max-age=31536000, immutable`.
6. После успешного `PUT` или `HEAD` URL сохраняется вместе с сообщениями и публикацией. Фото доступны через `PostService.list_posts()`, `get_for_message()` и `PostPhoto.url`.

У `rich_message` несколько фотографий могут принадлежать одному `message_id`. Каждая получает собственный ключ по `photo_id`; их порядок и URL сохраняются в `telegram_message_photos`. Запись сообщения выполняется после подтверждения всех его фотографий.

Сеть работает вне транзакции БД; синхронные запросы `boto3` выполняются в потоках. При завершении процесса S3-клиент закрывается после окончания уже начатых запросов.

Сбой S3 или скачивания прерывает синхронизацию без продвижения контрольной точки. Для текущего альбома запись атомарная. RabbitMQ повторяет команду по общим правилам; завершённые загрузки используются повторно, даже если последующая запись БД не состоялась. Повторные проверки существования тоже являются запросами к R2.

URL привязан к текущему `photo_id`: правка подписи сохраняет URL, замена фото получает новый ключ. Удалённые сообщения исключаются из фотографий публикации. Уже загруженные файлы и прежние версии фото остаются в бакете; их очистка выполняется отдельно.

При переходе с `r2.dev` на свой домен измени `TG_S3_PUBLIC_BASE_URL` и перезапусти смотрителя: начальная сверка обновит сохранённые URL после проверки объектов.

## 5. Проверить результат

- В логах смотрителя появляются строки `Фотография сохранена в S3: ...`.
- В **R2 → бакет → Objects** появляются JPEG-файлы по указанным ключам.
- Открой публичный URL конкретного JPEG в браузере: должна отображаться фотография.
- Сохранённые адреса можно посмотреть SQL-запросом:

```sql
SELECT m.channel_id, m.message_id, p.photo_id, p.position, p.url
FROM telegram_messages AS m
JOIN telegram_message_photos AS p USING (channel_id, message_id)
WHERE NOT m.deleted AND p.url IS NOT NULL
ORDER BY m.observed_at DESC, m.message_id DESC, p.position
LIMIT 5;
```

Локальные проверки SDK и синхронизации:

```bash
uv run pytest -q tests/test_storage.py tests/test_observer.py tests/test_message_service.py
```

Тесты подменяют HTTP-транспорт S3 и ответы Telegram, проверяя подпись запросов, ошибки, повторы, замену фото и остановку клиента.

### CORS для Mini App

Для обычного `<img src="...">` достаточно публичного URL. Если frontend читает изображения через `fetch`, `canvas` или `<img crossorigin>`, добавь его origin в **бакет → Settings → CORS policy**:

```json
[
  {
    "AllowedOrigins": ["https://app.example.com"],
    "AllowedMethods": ["GET", "HEAD"],
    "MaxAgeSeconds": 3600
  }
]
```

Подставь адрес своего Mini App. Загрузка из Python выполняется сервером и от CORS не зависит.

Документация Cloudflare: [ключи R2](https://developers.cloudflare.com/r2/api/tokens/), [boto3](https://developers.cloudflare.com/r2/examples/aws/boto3/), [публичные бакеты](https://developers.cloudflare.com/r2/buckets/public-buckets/), [CORS](https://developers.cloudflare.com/r2/buckets/cors/).

## DBByte

Создай публичный бакет и ключ с правами чтения и записи. Для DBByte блок настроек выглядит так:

```dotenv
TG_S3_ENDPOINT_URL=https://s3.dbbyte.com
TG_S3_REGION=auto
TG_S3_BUCKET=tg-market-photos
TG_S3_ACCESS_KEY_ID=<S3 Access Key ID>
TG_S3_SECRET_ACCESS_KEY=<API Key>
TG_S3_PUBLIC_BASE_URL=https://cdn.dbbyte.com/<PUBLIC_TOKEN>/tg-market-photos
```

В `TG_S3_BUCKET` укажи slug своего бакета. Публичный базовый адрес возьми из CDN-ссылки файла в панели, убрав имя файла: в адресе должны остаться и публичный токен, и slug бакета.

CDN DBByte ожидает имя файла одним сегментом URL. `S3Storage.public_url()` кодирует слеши ключа как `%2F` для `cdn.dbbyte.com`; обычная ссылка с вложенными путями возвращает `404`.

После смены хранилища или исправления ссылок перезапусти смотрителя, чтобы начальная сверка обновила сохранённые URL фотографий.

Документация DBByte: [boto3](https://dbbyte.com/guides/use-dbbyte-with-boto3), [публичные CDN-ссылки](https://dbbyte.com/guides/s3-compatible-object-storage-with-cdn).
