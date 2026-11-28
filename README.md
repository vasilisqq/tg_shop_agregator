# Разбор объявлений Telegram

## Несколько лотов в одном посте

```python
from worker.llm import analyze_text, analyze_type

classification = await analyze_type(text)
if classification.text_type == "multiple_clothes":
    cards = await analyze_text(text, classification.text_type)  # list[ClothDescription]
```

Если тип уже известен, можно сразу вызвать `await analyze_text(text, "multiple_clothes")`. Для `cloth_description` по-прежнему возвращается одна карточка.

Промпты хранятся локально в `src/worker/utils/ai/imstructions.py`. Этот файл игнорируется Git и нужен для работы с API. `analyze_type` использует `CATEGORY_MODEL`, а промпт для извлечения нескольких лотов передаётся модели `LLM_MODEL` вместе со строгой JSON-схемой `{"items": [...]}`. В Python обёртка снимается, а каждая карточка содержит `brand`, `name`, `description`, `price`, `size`, `measures` и `sailer`.

Карточки идут в порядке публикации. Проданные позиции и позиции без цены или контакта покупки пропускаются; общие данные используются только там, где они явно применимы. Если подходящих лотов нет, результат — `[]`. Неуказанные размеры — `[]`; отсутствующие название, бренд, описание и замеры — `None`.

Это разбор текста. Сохранение нескольких карточек из одного сообщения и привязка фотографий к лотам в `Observer` не реализованы.

### Проверки

На четырёх обезличенных постах из `data.json` классификатор `upstage/solar-pro4` распознал все 4 списка. `xiaomi/mimo-v2.6-flash` вернула **2, 6, 2 и 9 карточек**: у всех 19 совпали цена, нормализованные размеры, замеры и контакт. Названия не сравнивались дословно. Дополнительные проверки подтвердили, что разные размеры, две валюты и неделимый комплект не превращают один лот в несколько, а `38*9` и `38-9*` не попадают в `size`. Все прогоны с доработками стоили около **₽0,67** по счётчикам `usage` ProxyAPI.

```bash
PYTHONPATH=src .venv/bin/python -m pytest -q tests/test_multiple_clothes.py
```

Проверка с API включается отдельно. Тесты используют локальный `data.json` и модуль `experiments.cloth_description.core_scoring` для обезличивания контактов. Провайдер и модели берутся из настроек. Прогон делает до 12 платных запросов без повторов:

```bash
RUN_LIVE_LLM_TESTS=1 PYTHONPATH=src .venv/bin/python -m pytest -q tests/test_multiple_clothes_live.py
```
