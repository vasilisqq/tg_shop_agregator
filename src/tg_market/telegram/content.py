from collections.abc import Iterable

from telethon import types


def plain_text(value) -> str:
    """Снять обёртки RichText, сохранив исходные символы и пробелы внутри текста."""
    if isinstance(value, str):
        return value
    if isinstance(value, types.TextConcat):
        return "".join(plain_text(part) for part in value.texts)
    if isinstance(value, types.TextCustomEmoji):
        return value.alt
    if isinstance(value, types.TextMath):
        return value.source
    # TextPlain и форматирование (bold, fixed, url, spoiler и т. д.) содержат text.
    # TextEmpty и встроенные документы TextImage не имеют текстовой замены.
    return plain_text(value.text) if hasattr(value, "text") else ""


def _join(parts: Iterable[str], separator: str = "\n\n") -> str:
    return separator.join(part for part in parts if part)


def _caption_text(caption) -> str:
    if isinstance(caption, types.PageCaption):
        return _join((plain_text(caption.text), plain_text(caption.credit)))
    return plain_text(caption)


def _blocks_text(blocks, photo_ids: list[int]) -> str:
    return _join(_block_text(block, photo_ids) for block in blocks)


def _block_text(block, photo_ids: list[int]) -> str:
    # Ресурсы rich_message.photos не упорядочены по показу. Собираем ссылки при
    # обходе блоков, включая вложенные коллажи, обложки, списки и закрытые details.
    for field in ("photo_id", "poster_photo_id", "author_photo_id"):
        photo_id = getattr(block, field, None)
        if photo_id:
            photo_ids.append(photo_id)
    if isinstance(block, types.PageBlockCover):
        return _block_text(block.cover, photo_ids)
    if isinstance(block, (types.PageBlockList, types.PageBlockOrderedList)):
        return _join((_block_text(item, photo_ids) for item in block.items), "\n")
    if isinstance(block, types.PageBlockTable):
        rows = ("\t".join(plain_text(cell.text) for cell in row.cells) for row in block.rows)
        return _join((plain_text(block.title), _join(rows, "\n")))
    if isinstance(block, types.PageBlockButtonRow):
        return _join((plain_text(button.text) for button in block.buttons), "\n")
    if isinstance(block, types.PageBlockChannel):
        return block.channel.title
    # Общие поля покрывают заголовки, абзацы, preformatted, цитаты, details,
    # подписи медиа, embed, collage/slideshow и элементы списков/related articles.
    # Заголовок идёт перед дочерними блоками, подпись — после них.
    return _join((
        plain_text(getattr(block, "title", None)),
        plain_text(getattr(block, "author", None)),
        plain_text(getattr(block, "text", None)),
        plain_text(getattr(block, "source", None)),
        plain_text(getattr(block, "description", None)),
        _blocks_text(getattr(block, "blocks", ()), photo_ids),
        _blocks_text(getattr(block, "items", ()), photo_ids),
        _blocks_text(getattr(block, "articles", ()), photo_ids),
        _caption_text(getattr(block, "caption", None)),
    ))


def photo_resources(message: types.Message) -> dict[int, types.Photo]:
    """Доступные Telegram Photo для нормализации и последующего скачивания по ID."""
    resources = message.rich_message.photos if message.rich_message is not None else [message.photo]
    return {photo.id: photo for photo in resources if isinstance(photo, types.Photo)}


def message_content(message: types.Message) -> tuple[str, tuple[types.Photo, ...]]:
    """Получить обычное содержимое либо текст и фотографии блоков rich_message."""
    resources = photo_resources(message)
    if message.rich_message is None:
        return message.message or "", tuple(resources.values())
    photo_ids: list[int] = []
    text = _blocks_text(message.rich_message.blocks, photo_ids)
    try:
        # Один ресурс может упоминаться несколько раз; сохраняем первое появление.
        photos = tuple(resources[photo_id] for photo_id in dict.fromkeys(photo_ids))
    except KeyError as exc:
        raise RuntimeError(f"Telegram не вернул фотографию rich_message: {exc.args[0]}") from exc
    # Обычное поле может служить запасным текстом, но не должно дублировать rich-блоки.
    return text or message.message or "", photos
