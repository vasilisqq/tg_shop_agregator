import asyncio
import logging
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import uuid4

import pytest
from telethon.tl import types as tl
from telethon.tl.functions.channels import GetMessagesRequest
from telethon.tl.functions.messages import GetRichMessageRequest
from telethon.tl.patched import Message as TelegramMessage
from telethon.utils import get_peer_id

from worker import broker, observer
from worker.database.models import Message, Post, Publication, PublicationPhoto
from worker.repositories.publication_repo import PublicationSource
from worker.schemas.analysis import (
    ClothDescription,
    ImageAnalysis,
    TextTypeClassification,
)
from worker.schemas.image import ImageSnap, PhotoLotHint, StoredPhoto
from worker.schemas.messages import MessageSnap
from worker.schemas.queue_schemas import QueueRequest
from worker.services.pricing import PricingAnalysis
from worker.services.telegram_client_service import (
    ChannelMessages,
    TelegramClientService,
)

pytestmark = pytest.mark.asyncio

PUBLISHED_AT = datetime(2026, 11, 28, 11, tzinfo=UTC)
EDITED_AT = PUBLISHED_AT + timedelta(minutes=1)
CHANNEL = tl.Channel(id=42, title="Test", photo=tl.ChatPhotoEmpty(), date=PUBLISHED_AT)
CHANNEL_ID = get_peer_id(CHANNEL)
PEER = tl.InputPeerChannel(CHANNEL.id, access_hash=123)


def photo(photo_id):
    return tl.Photo(
        id=photo_id,
        access_hash=0,
        file_reference=b"",
        date=PUBLISHED_AT,
        sizes=[],
        dc_id=1,
    )


def message(
    message_id,
    *,
    text="",
    group=None,
    picture=None,
    rich=None,
    reply=None,
    edited=None,
    channel=CHANNEL,
):
    return TelegramMessage(
        id=message_id,
        peer_id=tl.PeerChannel(channel.id),
        date=PUBLISHED_AT,
        message=text,
        grouped_id=group,
        media=tl.MessageMediaPhoto(photo=picture) if picture is not None else None,
        rich_message=rich,
        reply_to=reply,
        edit_date=edited,
    )


def rich_message():
    empty_caption = tl.PageCaption(text=tl.TextEmpty(), credit=tl.TextEmpty())
    return tl.RichMessage(
        blocks=[
            tl.PageBlockDetails(
                title=tl.TextPlain("Куртка"),
                blocks=[
                    tl.PageBlockSlideshow(
                        items=[
                            tl.PageBlockPhoto(
                                photo_id=101,
                                caption=tl.PageCaption(
                                    text=tl.TextPlain("Размер M"), credit=tl.TextEmpty()
                                ),
                            ),
                            tl.PageBlockCover(
                                cover=tl.PageBlockPhoto(
                                    photo_id=102, caption=empty_caption
                                )
                            ),
                        ],
                        caption=empty_caption,
                    )
                ],
            ),
            tl.PageBlockParagraph(
                text=tl.TextConcat(
                    texts=[
                        tl.TextPlain("Контакт: "),
                        tl.TextBold(
                            text=tl.TextUrl(
                                text=tl.TextPlain("Написать"),
                                url="https://t.me/demo_contact",
                                webpage_id=0,
                            )
                        ),
                    ]
                )
            ),
        ],
        photos=[photo(102), tl.PhotoEmpty(id=103), photo(101)],
        documents=[],
    )


def photo_ids(images):
    return [image.photo.id for image in images]


@pytest.fixture
def repo(monkeypatch):
    session = SimpleNamespace(flush=AsyncMock())

    @asynccontextmanager
    async def get_db():
        yield session

    repository = SimpleNamespace(
        get_channel_by_id=AsyncMock(
            return_value=SimpleNamespace(
                high_watermark=None, sync_start_id=None, is_active=True
            )
        ),
        session=session,
        enable_live=AsyncMock(return_value=True),
        list_live=AsyncMock(return_value=[]),
        change_watermark=AsyncMock(),
        list_sources=AsyncMock(return_value=[]),
        find=AsyncMock(return_value=None),
        save=AsyncMock(return_value=uuid4()),
        revise=AsyncMock(),
    )
    monkeypatch.setitem(sys.modules, "worker.db", SimpleNamespace(get_db=get_db))
    monkeypatch.setattr(observer, "ChannelRepository", Mock(return_value=repository))
    monkeypatch.setattr(
        observer, "PublicationRepository", Mock(return_value=repository)
    )
    monkeypatch.setattr(observer, "PublicationService", Mock(return_value=repository))
    return repository


@pytest.fixture
def history():
    def setup(*messages):
        async def iter_messages(peer, *, reverse, offset_id, limit=None):
            for item in messages if reverse else reversed(messages):
                in_range = item.id > offset_id if reverse else item.id < offset_id
                if in_range:
                    yield item

        client = Mock(side_effect=AssertionError("Unexpected Telegram request"))
        client.get_input_entity = AsyncMock(return_value=PEER)
        client.iter_messages = Mock(side_effect=iter_messages)
        client.set_receive_updates = AsyncMock()
        client.catch_up = AsyncMock()
        service = Mock(
            get_client=Mock(return_value=client),
            download_image=AsyncMock(),
            fetch_channel_messages=AsyncMock(),
        )
        return observer.Observer(service), client

    return setup


async def test_history_emits_one_post_per_album_or_message(repo, history):
    repo.get_channel_by_id.return_value.high_watermark = 1
    subject, client = history(
        message(1, text="Уже обработано"),
        message(2, picture=photo(100)),
        message(3, group=50, text="Подпись", picture=photo(101)),
        tl.MessageService(
            id=4,
            peer_id=tl.PeerChannel(CHANNEL.id),
            date=PUBLISHED_AT,
            action=tl.MessageActionEmpty(),
        ),
        message(5, group=50, picture=photo(102)),
        message(6, group=60, picture=photo(104)),
        message(7, rich=rich_message()),
        message(8, text="Отдельный текст"),
        message(9, group=70, picture=photo(105)),
        message(10, group=70, picture=photo(106)),
    )
    subject._persist_publication = AsyncMock()

    await subject.synchronize_channel(CHANNEL)

    client.iter_messages.assert_called_once_with(PEER, reverse=True, offset_id=1)
    repo.get_channel_by_id.assert_awaited_once_with(CHANNEL_ID)
    posts = [args[2] for args, _ in subject._persist_publication.await_args_list]
    assert [[snap.id for snap in post] for post in posts] == [
        [2],
        [3, 5],
        [6],
        [7],
        [8],
        [9, 10],
    ]
    assert photo_ids(posts[0][0].images) == [100]
    assert [snap.grouped_id for snap in posts[1]] == [50, 50]
    rich_snap = posts[3][0]
    assert rich_snap.published_at == PUBLISHED_AT
    assert rich_snap.channel_id == CHANNEL_ID
    assert (
        rich_snap.text
        == "Куртка\nРазмер M\nКонтакт: Написать (https://t.me/demo_contact)"
    )
    assert photo_ids(rich_snap.images) == [101, 102]
    client.assert_not_called()


async def test_explicit_start_includes_the_earlier_members_of_the_first_album(
    repo, history
):
    subject, client = history(
        message(4, text="Пост перед альбомом"),
        message(5, group=50, picture=photo(101)),
        message(6, group=50, picture=photo(102)),
        message(7, group=50, picture=photo(103)),
        message(8, text="Следующий пост"),
    )
    subject._persist_publication = AsyncMock()

    await subject.synchronize_channel(CHANNEL, from_message_id=6)

    assert client.iter_messages.call_args_list == [
        call(PEER, reverse=True, offset_id=5),
        call(PEER, reverse=False, offset_id=6),
    ]
    posts = [args[2] for args, _ in subject._persist_publication.await_args_list]
    assert [[snap.id for snap in post] for post in posts] == [[5, 6, 7], [8]]
    assert [img for snap in posts[0] for img in photo_ids(snap.images)] == [
        101,
        102,
        103,
    ]


async def test_resume_starts_after_saved_watermark(repo, history):
    repo.get_channel_by_id.return_value.high_watermark = 1499
    subject, client = history(message(1499), message(1500))
    subject._persist_publication = AsyncMock()

    await subject.synchronize_channel(CHANNEL)

    client.iter_messages.assert_called_once_with(PEER, reverse=True, offset_id=1499)
    (processed,) = subject._persist_publication.await_args_list
    assert [snap.id for snap in processed.args[2]] == [1500]


@pytest.mark.parametrize("found_full_message", [True, False])
async def test_partial_rich_message_is_refetched_before_processing(
    repo, history, found_full_message
):
    part = tl.RichMessage(blocks=[], photos=[], documents=[], part=True)
    subject, client = history(message(1, rich=part), message(2, text="Следующий пост"))
    client.side_effect = AsyncMock(
        return_value=tl.messages.Messages(
            messages=[
                message(
                    1,
                    rich=rich_message() if found_full_message else part,
                    edited=EDITED_AT,
                )
            ],
            topics=[],
            chats=[],
            users=[],
        )
    )
    subject._persist_publication = AsyncMock()

    if found_full_message:
        await subject.synchronize_channel(CHANNEL, from_message_id=1)
        assert subject._persist_publication.await_count == 2
        first_post = subject._persist_publication.await_args_list[0].args[2]
        assert [item.id for item in first_post] == [1]
        assert photo_ids(first_post[0].images) == [101, 102]
        assert first_post[0].edit_date == EDITED_AT
    else:
        with pytest.raises(RuntimeError, match="Не получен полный Rich Message 1"):
            await subject.synchronize_channel(CHANNEL, from_message_id=1)
        subject._persist_publication.assert_not_awaited()
        repo.change_watermark.assert_not_awaited()

    assert client.call_count == 1
    (request,) = client.call_args.args
    assert isinstance(request, GetRichMessageRequest)
    assert (request.peer, request.id) == (PEER, 1)


async def test_first_empty_history_sets_watermark_to_zero(repo, history):
    subject, client = history()

    await subject.synchronize_channel(CHANNEL, from_message_id=1)

    client.iter_messages.assert_called_once_with(PEER, reverse=True, offset_id=0)
    repo.change_watermark.assert_awaited_once_with(CHANNEL_ID, 0)


async def test_empty_range_does_not_mark_the_entire_history_empty(repo, history):
    subject, client = history(message(1, text="Пост ниже границы"))

    await subject.synchronize_channel(CHANNEL, from_message_id=1500)

    client.iter_messages.assert_called_once_with(PEER, reverse=True, offset_id=1499)
    repo.change_watermark.assert_not_awaited()


async def test_watermark_does_not_advance_past_failure(repo, history, monkeypatch):
    subject, _ = history(
        message(1, picture=photo(100)),
        message(2, group=50, text="Подпись"),
        message(3, group=50, picture=photo(101)),
        message(4, text="Не должен обработаться"),
    )
    classify = AsyncMock(side_effect=RuntimeError("temporary failure"))
    monkeypatch.setattr(observer, "analyze_type", classify)

    with pytest.raises(RuntimeError, match="temporary failure"):
        await subject.synchronize_channel(CHANNEL, from_message_id=1)

    # The photo-only singleton is recorded without calling the LLM.
    repo.change_watermark.assert_awaited_once_with(CHANNEL_ID, 1)
    classify.assert_awaited_once_with("Подпись")


async def test_ignored_album_marks_the_last_id_processed(repo, history, monkeypatch):
    subject, _ = history(
        message(10, group=50, text="Не объявление", picture=photo(101)),
        message(11, group=50, picture=photo(102)),
    )
    classify = AsyncMock(return_value=TextTypeClassification(text_type="other"))
    monkeypatch.setattr(observer, "analyze_type", classify)

    await subject.synchronize_channel(CHANNEL, from_message_id=1)

    repo.change_watermark.assert_awaited_once_with(CHANNEL_ID, 11)
    subject.client_service.download_image.assert_not_awaited()


@pytest.mark.parametrize(
    ("text_type", "vision_error"),
    [
        ("cloth_description", False),
        ("multiple_clothes", False),
        ("multiple_clothes", True),
    ],
)
async def test_import_saves_cards_and_photos_before_watermark(
    text_type, vision_error, repo, history, monkeypatch, caplog
):
    subject, _ = history()
    messages = [
        MessageSnap(
            id=msg_id,
            channel_id=CHANNEL_ID,
            grouped_id=50,
            text=text,
            images=[tl.MessageMediaPhoto(photo=photo(img_id)) for img_id in photos],
            published_at=PUBLISHED_AT,
        )
        for msg_id, text, photos in [
            (5, "Куртка", [101, 102]),
            (6, None, []),
            (7, "Размер M", [103]),
        ]
    ]
    images = [
        ImageSnap(bytes=b"test", base64="data:image/jpeg;base64,dGVzdA==", image_id=i)
        for i in (101, 102, 103)
    ]
    downloads = AsyncMock(side_effect=images)
    subject.client_service.download_image = downloads
    classify = AsyncMock(return_value=TextTypeClassification(text_type=text_type))
    card = ClothDescription(
        name=None,
        description=None,
        measures="Плечи 40 см",
        size=["M"],
        price="2 000 ₽",
        sailer="@demo_contact",
        brand=None,
    )
    is_single = text_type == "cloth_description"
    cards = (
        [card]
        if is_single
        else [card, card.model_copy(update={"name": "Рубашка", "price": "€90"})]
    )
    analyze_text = AsyncMock(return_value=card if is_single else cards)
    analyze_images = AsyncMock(
        return_value=ImageAnalysis(clothes_type=7, image_numbers=[1])
    )
    match = AsyncMock(
        return_value={3: 2},
        side_effect=RuntimeError("private provider response") if vision_error else None,
    )
    monkeypatch.setattr(observer, "analyze_type", classify)
    monkeypatch.setattr(observer, "analyze_text", analyze_text)
    monkeypatch.setattr(observer, "analyze_images", analyze_images)
    monkeypatch.setattr(observer, "match_album_photos", match)
    upload = Mock(side_effect=lambda _, channel, msg, img: f"{channel}/{msg}/{img}.jpg")
    monkeypatch.setitem(sys.modules, "worker.s3", SimpleNamespace(s3_put_image=upload))
    saved = Mock()
    saved.save = AsyncMock()
    saved.attach_mock(repo.change_watermark, "change_watermark")
    publication_service = Mock(return_value=saved)
    channel_repo = Mock(return_value=repo)
    monkeypatch.setattr(observer, "PublicationService", publication_service)
    monkeypatch.setattr(observer, "ChannelRepository", channel_repo)

    await subject._persist_publication(
        CHANNEL_ID, None, messages, set(), 7, lambda: False
    )

    classify.assert_awaited_once_with("Куртка\nРазмер M")
    analyze_text.assert_awaited_once_with("Куртка\nРазмер M", text_type)
    assert downloads.await_args_list == [
        call(img) for msg in messages for img in msg.images
    ]
    if is_single:
        analyze_images.assert_awaited_once_with(images)
        match.assert_not_awaited()
    else:
        analyze_images.assert_not_awaited()
        match.assert_awaited_once_with(
            images,
            [PhotoLotHint(1, None, None, None), PhotoLotHint(2, "Рубашка", None, None)],
            {1: 1},
            [2, 3],
        )
    if vision_error:
        assert "reason=vision_unavailable error_type=RuntimeError" in caplog.text
        assert "private provider response" not in caplog.text
    upload.assert_has_calls(
        [call(b"test", CHANNEL_ID, 5, i) for i in (101, 102, 103)], any_order=True
    )
    assert publication_service.call_args == channel_repo.call_args
    assert saved.mock_calls == [
        call.save(
            messages,
            text_type,
            cards=cards,
            clothes_type=7 if is_single else None,
            photos=[
                StoredPhoto(
                    msg_id,
                    img_id,
                    f"{CHANNEL_ID}/5/{img_id}.jpg",
                    2 if img_id == 103 and not is_single and not vision_error else None,
                )
                for msg_id, img_id in [(5, 101), (5, 102), (7, 103)]
            ],
            pricing=None,
        ),
        call.change_watermark(CHANNEL_ID, 7),
    ]


@pytest.mark.parametrize("text_type", ["price", "sale", "sold", "multiple_clothes"])
async def test_saves_source_for_updates_and_empty_lot_lists(
    text_type, repo, history, monkeypatch
):
    subject, _ = history(
        message(
            10,
            text="Обновление",
            picture=photo(101),
            reply=tl.MessageReplyHeader(reply_to_msg_id=7),
        )
    )
    classify = AsyncMock(return_value=TextTypeClassification(text_type=text_type))
    extract = AsyncMock(return_value=[])
    price_extract = AsyncMock(return_value=PricingAnalysis(None))
    store = SimpleNamespace(save=AsyncMock())
    monkeypatch.setattr(observer, "analyze_type", classify)
    monkeypatch.setattr(observer, "analyze_text", extract)
    monkeypatch.setattr(observer, "analyze_pricing", price_extract)
    monkeypatch.setattr(observer, "PublicationService", Mock(return_value=store))

    await subject.synchronize_channel(CHANNEL, from_message_id=10)

    (saved,) = store.save.await_args_list
    (snap,), saved_type = saved.args
    assert (snap.id, snap.text, snap.reply_to_message_id, snap.published_at) == (
        10,
        "Обновление",
        7,
        PUBLISHED_AT,
    )
    assert saved_type == text_type
    is_price = text_type in ("price", "sale")
    assert saved.kwargs == {
        "cards": [],
        "clothes_type": None,
        "photos": [],
        "pricing": PricingAnalysis(None) if is_price else None,
    }
    if is_price:
        price_extract.assert_awaited_once_with(
            "Обновление",
            text_type,
            repo.get_channel_by_id.return_value,
            10,
            PUBLISHED_AT,
            reply_ids={7},
            external_reply=False,
        )
    else:
        price_extract.assert_not_awaited()
    if text_type == "multiple_clothes":
        extract.assert_awaited_once_with("Обновление", "multiple_clothes")
    else:
        extract.assert_not_awaited()
    subject.client_service.download_image.assert_not_awaited()
    repo.change_watermark.assert_awaited_once_with(CHANNEL_ID, 10)


async def test_reply_to_another_channel_is_not_a_local_target(history):
    subject, _ = history()
    item = message(
        10,
        reply=tl.MessageReplyHeader(
            reply_to_msg_id=7, reply_to_peer_id=tl.PeerChannel(99)
        ),
    )

    snap = await subject._snapshot(item, CHANNEL_ID, PEER)

    assert snap.reply_to_message_id is None
    assert snap.external_reply


async def test_incomplete_single_lot_is_not_saved_as_a_card(
    repo, history, monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger="worker.observer")
    subject, _ = history(message(10, text="Куртка без контакта"))
    classify = AsyncMock(
        return_value=TextTypeClassification(text_type="cloth_description")
    )
    extract = AsyncMock(
        return_value=ClothDescription(
            name="Куртка",
            brand=None,
            description=None,
            size=None,
            measures=None,
            price="3000",
            sailer=" ",
        )
    )
    store = SimpleNamespace(save=AsyncMock(return_value=uuid4()))
    monkeypatch.setattr(observer, "analyze_type", classify)
    monkeypatch.setattr(observer, "analyze_text", extract)
    monkeypatch.setattr(observer, "PublicationService", Mock(return_value=store))

    await subject.synchronize_channel(CHANNEL, from_message_id=10)

    (saved,) = store.save.await_args_list
    assert saved.kwargs["cards"] == []
    repo.change_watermark.assert_awaited_once_with(CHANNEL_ID, 10)
    (stored,) = [line for line in caplog.messages if "event=telegram.message " in line]
    assert f"channel_id={CHANNEL_ID}" in stored and "message_id=10" in stored
    assert "outcome=stored" in stored and "listing_reason=missing_contact" in stored
    assert "Куртка без контакта" not in caplog.text


async def test_failed_save_does_not_advance_watermark(repo, history, monkeypatch):
    subject, _ = history(message(10, text="Продано"))
    monkeypatch.setattr(
        observer,
        "analyze_type",
        AsyncMock(return_value=TextTypeClassification(text_type="sold")),
    )
    saved = SimpleNamespace(save=AsyncMock(side_effect=RuntimeError("DB error")))
    monkeypatch.setattr(observer, "PublicationService", Mock(return_value=saved))

    with pytest.raises(RuntimeError, match="DB error"):
        await subject.synchronize_channel(CHANNEL, from_message_id=10)

    repo.change_watermark.assert_not_awaited()


async def test_commit_failure_does_not_report_any_album_message_as_stored(
    repo, history, monkeypatch, caplog
):
    subject, _ = history(message(8, group=77), message(9, group=77))
    caplog.set_level(logging.DEBUG, logger="worker.observer")

    @asynccontextmanager
    async def get_db():
        yield repo.session
        if repo.save.await_count:
            raise RuntimeError("secret_commit_payload_marker")

    monkeypatch.setitem(sys.modules, "worker.db", SimpleNamespace(get_db=get_db))
    with pytest.raises(RuntimeError, match="secret_commit_payload_marker"):
        await subject.synchronize_channel(CHANNEL, from_message_id=8)

    (write,) = [
        line for line in caplog.messages if "event=telegram.publication " in line
    ]
    assert "outcome=staged action=created" in write
    failures = [line for line in caplog.messages if "event=telegram.message " in line]
    assert len(failures) == 2
    assert all(
        f"message_id={id_} grouped_id=77 outcome=failed" in line
        for id_, line in zip((8, 9), failures, strict=True)
    )
    assert "secret_commit_payload_marker" not in caplog.text


async def test_resume_checks_saved_versions_and_deletions_in_batches(repo, history):
    repo.get_channel_by_id.return_value.high_watermark = 1500
    repo.list_sources.side_effect = [
        [
            PublicationSource(10, None, {10: None}),
            PublicationSource(11, 70, {11: None, 12: EDITED_AT}),
            PublicationSource(13, None, {13: None}),
        ],
        [PublicationSource(100, 80, dict.fromkeys(range(100, 201)))],
        [],
    ]
    subject, _ = history()
    fetch = AsyncMock(
        side_effect=[
            ChannelMessages(
                {
                    11: message(11, edited=EDITED_AT),
                    12: message(12, edited=EDITED_AT),
                    13: message(13),
                },
                {10},
            ),
            ChannelMessages(deleted_ids=set(range(100, 200))),
            ChannelMessages(deleted_ids={200}),
        ]
    )
    subject.client_service.fetch_channel_messages = fetch
    subject._process_publication = AsyncMock()

    await subject.synchronize_channel(CHANNEL)

    assert fetch.await_args_list == [
        call(PEER, (10, 11, 12, 13)),
        call(PEER, tuple(range(100, 200))),
        call(PEER, (200,)),
    ]
    assert subject._process_publication.await_args_list == [
        call(subject._channels[CHANNEL_ID], ids=ids, grouped_id=group)
        for ids, group in [((10,), None), ((11, 12), 70), (tuple(range(100, 201)), 80)]
    ]
    assert repo.list_sources.await_args_list == [
        call(CHANNEL_ID, id_, limit=100) for id_ in (0, 13, 100)
    ]
    repo.change_watermark.assert_not_awaited()


async def test_failed_deletion_check_does_not_change_the_publication(repo, history):
    repo.get_channel_by_id.return_value.high_watermark = 1500
    repo.list_sources.return_value = [
        PublicationSource(100, 50, dict.fromkeys(range(100, 201)))
    ]
    subject, _ = history()
    subject.client_service.fetch_channel_messages = AsyncMock(
        side_effect=[ChannelMessages(deleted_ids=set(range(100, 200))), TimeoutError]
    )

    with pytest.raises(TimeoutError):
        await subject.synchronize_channel(CHANNEL)

    repo.revise.assert_not_awaited()


async def test_telegram_must_explicitly_report_a_message_empty():
    client = AsyncMock(
        return_value=tl.messages.Messages(
            messages=[
                tl.MessageEmpty(10, peer_id=None),
                tl.MessageEmpty(11, peer_id=tl.PeerChannel(99)),
                tl.MessageEmpty(99, peer_id=None),
                message(13),
            ],
            topics=[],
            chats=[],
            users=[],
        )
    )
    service = TelegramClientService(client)

    result = await service.fetch_channel_messages(PEER, (10, 11, 12, 13))
    assert result.deleted_ids == {10}
    assert list(result.messages) == [13]
    (request,) = client.await_args_list[0].args
    assert isinstance(request, GetMessagesRequest)
    assert request.channel == tl.InputChannel(CHANNEL.id, PEER.access_hash)
    assert request.id == [tl.InputMessageID(i) for i in (10, 11, 12, 13)]


def archived(*messages, text_type="other", posts=(), photos=()):
    first = messages[0]
    return Publication(
        id=uuid4(),
        channel_id=get_peer_id(first.peer_id),
        first_message_id=first.id,
        grouped_id=first.grouped_id,
        published_at=first.date,
        text_type=text_type,
        messages=[
            Message(
                id=m.id, text=m.raw_text or None, edit_date=m.edit_date, deleted=False
            )
            for m in messages
        ],
        posts=list(posts),
        photos=list(photos),
    )


async def wait_live(subject, channel_id=CHANNEL_ID):
    task = subject._channels[channel_id].task
    assert task is not None
    await asyncio.wait_for(asyncio.shield(task), timeout=2)


async def test_live_ignores_join_only_channel_and_stays_enabled_after_first_sync(
    repo, history
):
    subject, client = history()
    live_message = message(11)
    subject.client_service.fetch_channel_messages.return_value = ChannelMessages(
        {11: live_message}
    )
    event = tl.UpdateNewChannelMessage(live_message, pts=1, pts_count=1)
    await subject.start()
    try:
        await subject._on_update(event)
        assert not subject._channels
        repo.save.assert_not_awaited()

        async def check_tracking_before_history(peer, *, reverse, offset_id):
            assert reverse and offset_id == 9
            assert CHANNEL_ID in subject._channels
            repo.enable_live.assert_awaited_once_with(CHANNEL_ID, 10)
            for item in ():  # empty first import from an explicit start
                yield item

        client.iter_messages.side_effect = check_tracking_before_history
        await subject.synchronize_channel(CHANNEL, from_message_id=10)
        await subject._on_update(event)
        await wait_live(subject)

        assert repo.save.await_args.args[0][0].id == 11
        repo.change_watermark.assert_not_awaited()
        assert not subject._channels[CHANNEL_ID].pending
        client.set_receive_updates.assert_awaited_once_with(True)
        client.catch_up.assert_awaited_once()
    finally:
        await subject.stop()
    client.remove_event_handler.assert_called_once()


async def test_edit_during_history_does_not_block_another_channel(
    repo, history, monkeypatch
):
    other = tl.Channel(
        id=44, title="Other", photo=tl.ChatPhotoEmpty(), date=PUBLISHED_AT
    )
    other_id = get_peer_id(other)
    other_peer = tl.InputPeerChannel(other.id, 456)
    repo.list_live.return_value = [
        SimpleNamespace(
            id=other_id, username="other", sync_start_id=1, high_watermark=1
        )
    ]
    old = message(3, text="old")
    new = message(3, text="edited", edited=EDITED_AT)
    independent = message(3, channel=other)
    subject, client = history(old)

    async def entity(arg):
        return other_peer if arg == other_id else PEER

    async def fetch(peer, ids):
        assert ids == (3,)
        return ChannelMessages({3: new if peer == PEER else independent})

    client.get_input_entity.side_effect = entity
    subject.client_service.fetch_channel_messages.side_effect = fetch
    waiting, release = asyncio.Event(), asyncio.Event()

    async def classify(text):
        if text == "old":
            waiting.set()
            await release.wait()
        return TextTypeClassification(text_type="other")

    monkeypatch.setattr(observer, "analyze_type", classify)
    await subject.start()
    assert list(subject._channels) == [other_id]
    sync = asyncio.create_task(subject.synchronize_channel(CHANNEL, from_message_id=3))
    try:
        await asyncio.wait_for(waiting.wait(), timeout=2)
        await subject._on_update(tl.UpdateEditChannelMessage(new, pts=2, pts_count=1))
        await subject._on_update(
            tl.UpdateNewChannelMessage(independent, pts=3, pts_count=1)
        )
        await wait_live(subject, other_id)
        assert not sync.done()
        assert repo.save.await_args.args[0][0].channel_id == other_id

        release.set()
        await asyncio.wait_for(sync, timeout=2)
        await wait_live(subject)

        imported = [entry.args[0][0] for entry in repo.save.await_args_list]
        assert [(m.channel_id, m.text, m.edit_date) for m in imported] == [
            (other_id, "", None),
            (CHANNEL_ID, "edited", EDITED_AT),
        ]
        repo.change_watermark.assert_awaited_once_with(CHANNEL_ID, 3)
        assert not subject._channels[CHANNEL_ID].pending
    finally:
        release.set()
        await asyncio.gather(sync, return_exceptions=True)
        await subject.stop()


async def test_deleted_publication_in_buffer_is_not_resurrected(
    repo, history, monkeypatch
):
    subject, _ = history(message(1, text="first"), message(2, text="deleted"))

    async def classify(text):
        assert text == "first"
        await subject._on_update(
            tl.UpdateDeleteChannelMessages(CHANNEL.id, [2], pts=2, pts_count=1)
        )
        return TextTypeClassification(text_type="other")

    monkeypatch.setattr(observer, "analyze_type", classify)
    try:
        await subject.synchronize_channel(CHANNEL, from_message_id=1)
        await wait_live(subject)
        repo.save.assert_awaited_once()
        assert repo.save.await_args.args[0][0].id == 1
        assert repo.change_watermark.await_args_list == [
            call(CHANNEL_ID, 1),
            call(CHANNEL_ID, 2),
        ]
        subject.client_service.fetch_channel_messages.assert_not_awaited()
    finally:
        await subject.stop()


@pytest.mark.parametrize("during_commit", [False, True])
async def test_edit_at_transaction_boundary_is_retried(
    repo, history, monkeypatch, during_commit, caplog
):
    caplog.set_level(logging.INFO, logger="worker.observer")
    old, latest = message(1, text="before"), message(1, text="after", edited=EDITED_AT)
    subject, _ = history(old)
    subject.client_service.fetch_channel_messages.return_value = ChannelMessages(
        {1: latest}
    )
    monkeypatch.setattr(
        observer,
        "analyze_type",
        AsyncMock(return_value=TextTypeClassification(text_type="other")),
    )
    applied, rolled_back = [], []
    draft = None

    async def on_save(messages, *args, **kwargs):
        nonlocal draft
        draft = messages[0].text
        return uuid4()

    async def on_revise(saved, messages, *args, **kwargs):
        await on_save(messages)

    async def edit():
        await subject._on_update(
            tl.UpdateEditChannelMessage(latest, pts=2, pts_count=1)
        )

    @asynccontextmanager
    async def get_db():
        nonlocal draft
        try:
            yield repo.session
        except Exception:
            rolled_back.append(draft)
            draft = None
            raise
        else:
            if draft is not None:
                applied.append(draft)
                draft = None
                if during_commit and applied == ["before"]:
                    repo.find.return_value = archived(old)
                    await edit()

    async def flush():
        if not during_commit and draft == "before":
            await edit()

    repo.save.side_effect = on_save
    repo.revise.side_effect = on_revise
    repo.session.flush.side_effect = flush
    monkeypatch.setitem(sys.modules, "worker.db", SimpleNamespace(get_db=get_db))

    try:
        await subject.synchronize_channel(CHANNEL, from_message_id=1)
        await wait_live(subject)
        assert rolled_back == ([] if during_commit else ["before"])
        assert applied == (["before", "after"] if during_commit else ["after"])
        assert not subject._channels[CHANNEL_ID].pending
        commits = [
            line
            for line in caplog.messages
            if "event=telegram.publication " in line and "outcome=committed" in line
        ]
        assert len(commits) == (2 if during_commit else 1)
        reason = "changed_during_commit" if during_commit else "revision_changed"
        assert f"outcome=retry reason={reason}" in caplog.text
    finally:
        await subject.stop()


async def test_partial_live_album_deletion_keeps_cards_and_surviving_photo(
    repo, history, monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger="worker.observer")
    first = message(1, group=77, text="Куртка", picture=photo(91))
    second = message(2, group=77, picture=photo(92))
    repo.find.return_value = archived(
        first,
        second,
        text_type="cloth_description",
        posts=[Post(active=True)],
        photos=[
            PublicationPhoto(message_id=1, telegram_photo_id=91, s3_key="existing/91"),
            PublicationPhoto(message_id=2, telegram_photo_id=92, s3_key="existing/92"),
        ],
    )
    subject, _ = history()
    analyze = AsyncMock()
    monkeypatch.setattr(observer, "analyze_type", analyze)
    subject.client_service.fetch_channel_messages.return_value = ChannelMessages(
        {2: second}
    )
    repo.list_live.return_value = [
        SimpleNamespace(
            id=CHANNEL_ID, username="test", sync_start_id=1, high_watermark=2
        )
    ]
    await subject.start()
    try:
        await subject._on_update(
            tl.UpdateDeleteChannelMessages(CHANNEL.id, [1], pts=2, pts_count=1)
        )
        await wait_live(subject)
        repo.revise.assert_awaited_once()
        _, current, deleted, text_type = repo.revise.await_args.args
        assert [m.id for m in current] == [2]
        assert deleted == {1} and text_type == "cloth_description"
        assert repo.revise.await_args.kwargs == {
            "cards": None,
            "clothes_type": None,
            "photos": [StoredPhoto(2, 92, "existing/92")],
            "pricing": None,
        }
        analyze.assert_not_awaited()
        repo.change_watermark.assert_not_awaited()
        deleted_line, survivor = [
            line for line in caplog.messages if "event=telegram.message " in line
        ]
        assert (
            "source=live" in deleted_line
            and "message_id=1 grouped_id=77" in deleted_line
        )
        assert "outcome=deleted" in deleted_line
        assert (
            "message_id=2 grouped_id=77" in survivor
            and "reason=unchanged_snapshot" in survivor
        )
        assert "existing/92" not in caplog.text
    finally:
        await subject.stop()


async def test_live_album_revives_no_duplicate_from_late_second_member(repo, history):
    first, second = message(10, group=55), message(11, group=55)
    subject, _ = history(first, second)
    repo.list_live.return_value = [
        SimpleNamespace(
            id=CHANNEL_ID, username="test", sync_start_id=11, high_watermark=None
        )
    ]
    subject.client_service.fetch_channel_messages.side_effect = lambda _, ids: (
        ChannelMessages({i: {10: first, 11: second}[i] for i in ids})
    )
    await subject.start()
    try:
        await subject._on_update(tl.UpdateNewChannelMessage(second, pts=1, pts_count=1))
        await wait_live(subject)
        assert [m.id for m in repo.save.await_args.args[0]] == [10, 11]
        repo.find.return_value = archived(first, second)

        await subject._on_update(tl.UpdateNewChannelMessage(first, pts=2, pts_count=1))
        await wait_live(subject)
        repo.save.assert_awaited_once()
        repo.revise.assert_not_awaited()
        repo.change_watermark.assert_not_awaited()
    finally:
        await subject.stop()


@pytest.fixture
def worker_broker(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "worker.config",
        SimpleNamespace(settings=SimpleNamespace(rabbitmq_url="amqp://test.invalid")),
    )
    monkeypatch.setattr(broker, "RabbitBroker", Mock())
    worker = broker.Broker(Mock())
    worker.telegram_client.join_channel = AsyncMock(return_value=CHANNEL)
    worker.telegram_client.get_channel = AsyncMock(return_value=CHANNEL)
    return worker


async def test_join_saves_channel_without_starting_history(worker_broker, monkeypatch):
    committed = False
    session = SimpleNamespace(execute=AsyncMock())

    @asynccontextmanager
    async def get_db():
        nonlocal committed
        yield session
        session.execute.assert_awaited_once()
        committed = True

    monkeypatch.setitem(sys.modules, "worker.db", SimpleNamespace(get_db=get_db))
    observer_factory = Mock(side_effect=AssertionError("Join must not start history"))
    monkeypatch.setattr(broker, "Observer", observer_factory)

    result = await worker_broker._handle_command(
        QueueRequest(command="join", entity="test")
    )
    assert result == "Воркер успешно подписался"
    assert committed
    assert not worker_broker._sync_tasks
    observer_factory.assert_not_called()


@pytest.mark.parametrize(
    ("saved", "start_id", "hint"),
    [
        (None, 1500, "Сначала подключи канал"),
        (SimpleNamespace(is_active=False), 1500, "Сначала подключи канал"),
        (
            SimpleNamespace(is_active=True, high_watermark=None, sync_start_id=None),
            None,
            "Укажи начальный пост",
        ),
        (
            SimpleNamespace(is_active=True, high_watermark=10, sync_start_id=None),
            50,
            "без начального поста",
        ),
        (
            SimpleNamespace(is_active=True, high_watermark=None, sync_start_id=42),
            43,
            "тем же начальным ID",
        ),
    ],
)
async def test_sync_refuses_invalid_start(worker_broker, repo, saved, start_id, hint):
    repo.get_channel_by_id.return_value = saved

    result = await worker_broker._handle_command(
        QueueRequest(command="sync", entity="@test", from_message_id=start_id)
    )

    assert hint in result
    assert not worker_broker._sync_tasks


@pytest.mark.parametrize(("watermark", "start_id"), [(None, 1500), (1501, None)])
async def test_sync_runs_in_background_once_per_peer(
    worker_broker, repo, monkeypatch, watermark, start_id
):
    repo.get_channel_by_id.return_value.high_watermark = watermark
    release = asyncio.Event()

    async def synchronize(channel, *, from_message_id):
        await release.wait()

    subject = worker_broker.observer
    sync = AsyncMock(side_effect=synchronize)
    monkeypatch.setattr(subject, "synchronize_channel", sync)

    result = await worker_broker._handle_command(
        QueueRequest(command="sync", entity="@test", from_message_id=start_id)
    )
    assert result == "Синхронизация запущена."
    task = worker_broker._sync_tasks[CHANNEL_ID]

    try:
        duplicate = await worker_broker._handle_command(
            QueueRequest(command="sync", entity="@alias", from_message_id=start_id)
        )
        assert "уже запущена" in duplicate
        assert not task.done()
    finally:
        release.set()
        await task

    sync.assert_awaited_once_with(CHANNEL, from_message_id=start_id)
    assert not worker_broker._sync_tasks
