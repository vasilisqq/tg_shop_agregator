# Разбор объявлений Telegram

## Синхронизация канала

```text
/join @shop
/sync @shop https://t.me/shop/1500
/sync @shop
```

`/join` только подписывает воркер и сохраняет канал. Для первого `/sync` укажи ссылку на пост в этом канале или сам ID, например `1500`. Начальный пост включается в импорт; если это часть альбома, импортируется весь альбом.

После первой обработки запускай `/sync @shop` без ID: воркер продолжит после `high_watermark`. Команда запускает задачу в фоне. Для одного канала нельзя запустить две синхронизации одновременно. Если первый запуск остановился до записи курсора, повтори его с тем же начальным постом.

## Несколько лотов в одном посте

```python
from worker.llm import analyze_text, analyze_type

classification = await analyze_type(text)
if classification.text_type == "multiple_clothes":
    cards = await analyze_text(text, classification.text_type)  # list[ClothDescription]
```

Если тип уже известен, можно сразу вызвать `await analyze_text(text, "multiple_clothes")`. Для `cloth_description` по-прежнему возвращается одна карточка.

Промпты хранятся локально в `src/worker/utils/ai/imstructions.py`. Этот файл игнорируется Git и нужен для работы с API. `analyze_type` использует `CATEGORY_MODEL`, а `analyze_text` передаёт модели `LLM_MODEL` строгую JSON-схему. Для нескольких лотов это `{"items": [...]}`, где `items` — список тех же `ClothDescription`, что и при разборе одного лота. В Python `analyze_text` возвращает этот список напрямую. Каждый объект содержит `brand`, `name`, `description`, `price`, `size`, `measures` и `sailer`.

Карточки идут в порядке публикации. Проданные позиции и позиции без цены или контакта покупки пропускаются; общие данные используются только там, где они явно применимы. Если подходящих лотов нет, результат — `[]`. Ключ `size` обязателен: при неизвестном размере модель возвращает `null` (`None` в Python). Отсутствующие название, бренд, описание и замеры также передаются как `None`.

Это разбор текста. Сохранение нескольких карточек из одного сообщения и привязка фотографий к лотам в `Observer` не реализованы.

### Проверки

До перехода на `size: null` на четырёх обезличенных постах из `data.json` классификатор `upstage/solar-pro4` распознал все 4 списка. `xiaomi/mimo-v2.6-flash` вернула **2, 6, 2 и 9 карточек**: у всех 19 совпали цена, нормализованные размеры, замеры и контакт. Названия не сравнивались дословно. Дополнительные проверки подтвердили, что разные размеры, две валюты и неделимый комплект не превращают один лот в несколько, а `38*9` и `38-9*` не попадают в `size`. Все прогоны с доработками стоили около **₽0,67** по счётчикам `usage` ProxyAPI.

```bash
PYTHONPATH=src .venv/bin/python -m pytest -q tests/test_multiple_clothes.py
```

Проверка с API включается отдельно. Тесты используют локальный `data.json` и модуль `experiments.cloth_description.core_scoring` для обезличивания контактов. Провайдер и модели берутся из настроек. Прогон делает до 12 платных запросов без повторов:

```bash
RUN_LIVE_LLM_TESTS=1 PYTHONPATH=src .venv/bin/python -m pytest -q tests/test_multiple_clothes_live.py
```

## Изменение цены и акции

```python
from worker.llm import analyze_text, analyze_type

classification = await analyze_type(text)
if classification.text_type == "price":
    result = await analyze_text(text, classification.text_type)
elif classification.text_type == "sale":
    published_on = message.date.astimezone(channel_timezone).date()
    result = await analyze_text(text, classification.text_type, published_on=published_on)
```

Если тип известен, можно вызвать `analyze_text(text, "price")` или `analyze_text(text, "sale")` напрямую. Классификатор выбирает `sale` для общей акции с числовой скидкой; одного слова «сейл» или даты недостаточно. Экстрактор использует локальные `price_instruction()` и `sale_instruction()` из `src/worker/utils/ai/imstructions.py`.

- `Price`: `value` сохраняет написание суммы и валюты. `kind` — `absolute` для новой итоговой цены (в том числе просто `3000` без знака и валюты) или `delta` для изменения со знаком (например, `-1500`). Если цены или изменения нет, оба поля — `None`. Итоговая цена из изменения не вычисляется.
- `Sale`: `value` — фиксированная скидка со знаком минус (например, `-20%`), либо `None`, если известен только предел или нет единого значения. Для общей акции без ограничений `is_all=True`, для ограниченной части — `False`, для прямо не определённого или противоречивого охвата — `None`.
- `Sale.date_start` и `Sale.date_end` — независимые границы. Результат — `date` без времени или `datetime` с ним; смещение сохраняется, только если указано в посте. `published_on` — календарная дата публикации в нужном часовом поясе. От неё считаются «завтра», «до воскресенья» и ближайшие будущие даты без года. Без неё такие границы остаются `None`, если их нельзя определить из текста. Дата запуска не используется.

Результаты разбора не применяются к ценам в БД. Платные тесты используют только синтетические сообщения и делают не более 22 запросов без повторов:

```bash
PYTHONPATH=src .venv/bin/python -m pytest -q tests/test_price_sale.py
RUN_LIVE_LLM_TESTS=1 PYTHONPATH=src .venv/bin/python -m pytest -q tests/test_price_sale_live.py
```
