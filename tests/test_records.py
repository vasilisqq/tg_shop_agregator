from datetime import timedelta

import pytest
from telethon import types, utils

from tg_market.schemas import Message
from tg_market.telegram.records import deletion, snapshot


def test_message_schema_preserves_full_identity_in_json(channel, make_message):
    message = make_message(grouped_id=9007199254740993)
    result = snapshot(message, channel, origin="history")
    assert isinstance(result, Message)
    assert result.grouped_id == 9007199254740993
    serialized = result.model_dump(mode="json")
    assert serialized["grouped_id"] == "9007199254740993"
    restored = Message.model_validate_json(result.model_dump_json())
    assert restored.model_dump(mode="json") == serialized
    assert not {"raw", "payload", "origin", "pts", "read_started_at"} & serialized.keys()


def test_photo_metadata_and_source_reference(channel, make_message):
    message = make_message(media=types.MessageMediaPhoto(photo=types.Photo(
        id=123, access_hash=456, file_reference=b"reference", date=channel.date,
        sizes=[types.PhotoSize(type="x", w=640, h=800, size=1000)], dc_id=2,
    )))
    first = snapshot(message, channel, origin="history")
    assert first.photos[0].model_dump(mode="json") == {
        "id": "123", "sizes": [{"width": 640, "height": 800}], "url": None,
    }
    message.views = 100
    channel.username = None
    second = snapshot(message, channel, origin="reconcile")
    assert second.text == first.text
    assert second.photos == first.photos
    assert second.source_url == "https://t.me/c/1234567890/1"


def test_deletion_does_not_invent_a_telegram_timestamp():
    result = deletion(-1001234567890, 7, origin="live_delete", pts=20)
    assert result.deleted
    assert result.source_at is None
    assert result.observed_at.tzinfo is not None


def test_mismatched_message_peer_is_rejected(channel, make_message):
    with pytest.raises(ValueError, match="Peer"):
        snapshot(make_message(peer_id=types.PeerChannel(99)), channel, origin="live_new")


def test_plain_message_keeps_whitespace_unicode_and_code_block_text(channel, make_message):
    text = "  Куртка 🧥🔥\n\nЦена: 2 500 ₽\n    print('✨')\n"
    message = make_message(text=text, entities=[types.MessageEntityPre(
        offset=0, length=len(text.encode("utf-16-le")) // 2, language="plaintext",
    )])
    result = snapshot(message, channel)
    assert result.text == text
    assert result.photos == ()


@pytest.mark.parametrize("fallback", ["", "Запасное представление этого же поста"])
def test_rich_message_with_seven_photos_headings_details_and_emoji(
    channel, make_rich_message, fallback,
):
    photo_ids = (9007199254740993, 103, 107, 105, 109, 104, 108)
    caption = types.PageCaption(types.TextEmpty(), types.TextEmpty())
    photos = [types.PageBlockPhoto(photo_id, caption) for photo_id in photo_ids]
    blocks = [
        *(types.PageBlockCollage(photos[index:index + 2], caption) for index in (0, 2, 4)),
        photos[-1],
        types.PageBlockHeading1(types.TextConcat([
            types.TextBold(types.TextPlain("Куртка")), types.TextPlain(" "),
            types.TextCustomEmoji(document_id=123, alt="🔥"),
        ])),
        types.PageBlockParagraph(types.TextEmpty()),
        types.PageBlockDetails(title=types.TextPlain("Описание"), open=False, blocks=[
            types.PageBlockParagraph(types.TextConcat([
                types.TextPlain("Размер: "), types.TextItalic(types.TextPlain("M")),
            ])),
            types.PageBlockParagraph(types.TextPlain("Цена: 2 500 ₽")),
        ]),
        types.PageBlockParagraph(types.TextEmpty()),
        types.PageBlockParagraph(types.TextPlain("Состояние: отличное 🧥")),
        types.PageBlockParagraph(types.TextEmpty()),
        types.PageBlockPreformatted(
            types.TextFixed(types.TextPlain("  строка 1\n    строка 2\n")), language="plaintext",
        ),
        types.PageBlockParagraph(types.TextUrl(
            types.TextPlain("@seller"), url="https://t.me/seller", webpage_id=0,
        )),
    ]
    message = make_rich_message(21, photo_ids=photo_ids, blocks=blocks)
    message.message = fallback
    assert message.photo is None and message.media is None
    assert len(message.rich_message.blocks) == 12

    result = snapshot(message, channel)

    assert result.text == (
        "Куртка 🔥\n\nОписание\n\nРазмер: M\n\nЦена: 2 500 ₽\n\n"
        "Состояние: отличное 🧥\n\n  строка 1\n    строка 2\n\n\n@seller"
    )
    assert tuple(photo.id for photo in result.photos) == photo_ids
    assert result.photos[0].sizes[0].width == 1280
    assert all(photo.url is None for photo in result.photos)
    assert result.model_dump(mode="json")["photos"][0]["id"] == "9007199254740993"
    assert Message.model_validate_json(result.model_dump_json()).photos == result.photos


def test_rich_nested_lists_tables_and_captions_use_only_referenced_photos(
    channel, make_rich_message,
):
    empty = types.PageCaption(types.TextEmpty(), types.TextEmpty())
    cover = types.PageBlockCover(types.PageBlockPhoto(30, types.PageCaption(
        types.TextPlain("Фото"), types.TextPlain("Автор фото"),
    )))
    blocks = [
        types.PageBlockDetails(title=types.TextPlain("Детали"), blocks=[
            types.PageBlockBlockquoteBlocks(blocks=[cover], caption=types.TextPlain("Цитата")),
        ]),
        types.PageBlockList([
            types.PageListItemText(types.TextPlain("Размеры")),
            types.PageListItemBlocks([types.PageBlockOrderedList([
                types.PageListOrderedItemText(types.TextPlain("M и L"), num="1"),
                types.PageListOrderedItemBlocks([types.PageBlockSlideshow([
                    types.PageBlockPhoto(20, empty), types.PageBlockPhoto(30, empty),
                ], empty)], num="2"),
            ])]),
        ]),
        types.PageBlockTable(title=types.TextPlain("Таблица"), rows=[
            types.PageTableRow([
                types.PageTableCell(text=types.TextPlain("M")),
                types.PageTableCell(text=types.TextBold(types.TextPlain("2 500 ₽"))),
            ]),
            types.PageTableRow([
                types.PageTableCell(text=types.TextPlain("L")),
                types.PageTableCell(text=types.TextCustomEmoji(document_id=123, alt="✨")),
            ]),
        ]),
    ]
    result = snapshot(make_rich_message(photo_ids=(10, 20, 30), blocks=blocks), channel)
    assert result.text == (
        "Детали\n\nФото\n\nАвтор фото\n\nЦитата\n\nРазмеры\nM и L\n\n"
        "Таблица\n\nM\t2 500 ₽\nL\t✨"
    )
    assert [photo.id for photo in result.photos] == [30, 20]


@pytest.mark.parametrize("unavailable", [None, types.PhotoEmpty(102)])
def test_missing_rich_photo_resource_cannot_silently_save_incomplete_content(
    channel, make_rich_message, unavailable,
):
    message = make_rich_message()
    message.rich_message.photos = [
        photo for photo in message.rich_message.photos if photo.id != 102
    ]
    if unavailable is not None:
        message.rich_message.photos.append(unavailable)
    with pytest.raises(RuntimeError, match="rich_message: 102"):
        snapshot(message, channel)


def test_message_rejects_duplicate_photo_ids():
    with pytest.raises(ValueError, match="ID фотографий"):
        Message(channel_id=-1001234567890, message_id=1, photos=[{"id": 10}, {"id": 10}])


def test_reply_keeps_exact_peer_and_original_date_without_including_quoted_price(
    channel, make_message,
):
    edited_at = channel.date + timedelta(days=1)
    message = make_message(3, "Теперь 60 €", edit_date=edited_at, reply_to=types.MessageReplyHeader(
        reply_to_msg_id=2, reply_to_top_id=1, quote_text="Куртка 80 €",
    ))
    result = snapshot(message, channel)
    assert result.reply_to_message_id == 2
    assert result.reply_to_channel_id == utils.get_peer_id(channel)
    assert result.text == "Теперь 60 €"
    assert result.published_at == channel.date and result.source_at == edited_at
    assert result.model_dump(mode="json")["reply_to_channel_id"] == str(utils.get_peer_id(channel))
    message.reply_to.reply_to_peer_id = types.PeerChannel(channel.id + 1)
    assert snapshot(message, channel).reply_to_channel_id == utils.get_peer_id(
        types.PeerChannel(channel.id + 1),
    )
