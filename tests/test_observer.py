import asyncio
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import uuid4

import pytest
from telethon.tl import types as tl
from telethon.tl.functions.messages import GetRichMessageRequest
from telethon.utils import get_peer_id

from worker import broker, observer
from worker.schemas.analysis import ImageAnalysis, TextTypeClassification
from worker.schemas.image import ImageSnap
from worker.schemas.messages import MessageSnap
from worker.schemas.queue_schemas import QueueRequest

pytestmark = pytest.mark.asyncio

PUBLISHED_AT = datetime(2026, 11, 28, 11, tzinfo=UTC)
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


def message(message_id, *, text="", group=None, picture=None, rich=None):
    return tl.Message(
        id=message_id,
        peer_id=tl.PeerChannel(CHANNEL.id),
        date=PUBLISHED_AT,
        message=text,
        grouped_id=group,
        media=tl.MessageMediaPhoto(photo=picture) if picture is not None else None,
        rich_message=rich,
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
    @asynccontextmanager
    async def get_db():
        yield object()

    repository = SimpleNamespace(
        get_channel_by_id=AsyncMock(
            return_value=SimpleNamespace(high_watermark=None, is_active=True)
        ),
        change_watermark=AsyncMock(),
    )
    monkeypatch.setitem(sys.modules, "worker.db", SimpleNamespace(get_db=get_db))
    monkeypatch.setattr(observer, "ChannelRepository", Mock(return_value=repository))
    return repository


@pytest.fixture
def history():
    def setup(*messages):
        async def iter_messages(peer, *, reverse, offset_id):
            for item in messages if reverse else reversed(messages):
                in_range = item.id > offset_id if reverse else item.id < offset_id
                if in_range:
                    yield item

        client = Mock(side_effect=AssertionError("Unexpected Telegram request"))
        client.get_input_entity = AsyncMock(return_value=PEER)
        client.iter_messages = Mock(side_effect=iter_messages)
        service = Mock(get_client=Mock(return_value=client), download_image=AsyncMock())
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
    subject.make_post = AsyncMock()

    await subject.synchronize_channel(CHANNEL)

    client.iter_messages.assert_called_once_with(PEER, reverse=True, offset_id=1)
    repo.get_channel_by_id.assert_awaited_once_with(CHANNEL_ID)
    posts = [args[0] for args, _ in subject.make_post.await_args_list]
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
    subject.make_post = AsyncMock()

    await subject.synchronize_channel(CHANNEL, from_message_id=6)

    assert client.iter_messages.call_args_list == [
        call(PEER, reverse=True, offset_id=5),
        call(PEER, reverse=False, offset_id=6),
    ]
    posts = [args[0] for args, _ in subject.make_post.await_args_list]
    assert [[snap.id for snap in post] for post in posts] == [[5, 6, 7], [8]]
    assert [img for snap in posts[0] for img in photo_ids(snap.images)] == [
        101,
        102,
        103,
    ]


async def test_resume_starts_after_saved_watermark(repo, history):
    repo.get_channel_by_id.return_value.high_watermark = 1499
    subject, client = history(message(1499), message(1500))
    subject.make_post = AsyncMock()

    await subject.synchronize_channel(CHANNEL)

    client.iter_messages.assert_called_once_with(PEER, reverse=True, offset_id=1499)
    (processed,) = subject.make_post.await_args_list
    assert [snap.id for snap in processed.args[0]] == [1500]


@pytest.mark.parametrize("found_full_message", [True, False])
async def test_partial_rich_message_is_refetched_before_processing(
    repo, history, found_full_message
):
    part = tl.RichMessage(blocks=[], photos=[], documents=[], part=True)
    subject, client = history(message(1, rich=part), message(2, text="Следующий пост"))
    client.side_effect = AsyncMock(
        return_value=tl.messages.Messages(
            messages=[message(1, rich=rich_message() if found_full_message else part)],
            topics=[],
            chats=[],
            users=[],
        )
    )
    subject.make_post = AsyncMock()

    if found_full_message:
        await subject.synchronize_channel(CHANNEL, from_message_id=1)
        assert subject.make_post.await_count == 2
        first_post = subject.make_post.await_args_list[0].args[0]
        assert [item.id for item in first_post] == [1]
        assert photo_ids(first_post[0].images) == [101, 102]
    else:
        with pytest.raises(RuntimeError, match="Не получен полный Rich Message 1"):
            await subject.synchronize_channel(CHANNEL, from_message_id=1)
        subject.make_post.assert_not_awaited()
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

    # The photo-only singleton is intentionally skipped without calling the LLM.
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


async def test_make_post_flattens_photos_and_saves_all_ids_before_watermark(
    repo, history, monkeypatch
):
    subject, _ = history()
    messages = [
        MessageSnap(
            id=msg_id,
            channel_id=CHANNEL_ID,
            grouped_id=50,
            text=text,
            images=[tl.MessageMediaPhoto(photo=photo(img_id)) for img_id in photos],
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
    classify = AsyncMock(
        return_value=TextTypeClassification(text_type="cloth_description")
    )
    extracted = object()
    analyze_text = AsyncMock(return_value=extracted)
    analyze_images = AsyncMock(
        return_value=ImageAnalysis(clothes_type=7, image_numbers=[1])
    )
    monkeypatch.setattr(observer, "analyze_type", classify)
    monkeypatch.setattr(observer, "analyze_text", analyze_text)
    monkeypatch.setattr(observer, "analyze_images", analyze_images)
    upload = Mock()
    monkeypatch.setitem(sys.modules, "worker.s3", SimpleNamespace(s3_put_image=upload))
    post_id = uuid4()
    saved = Mock()
    saved.create_post = AsyncMock(return_value=post_id)
    saved.create_message = AsyncMock()
    saved.attach_mock(repo.change_watermark, "change_watermark")
    post_service, message_service = Mock(return_value=saved), Mock(return_value=saved)
    channel_repo = Mock(return_value=repo)
    monkeypatch.setattr(observer, "PostService", post_service)
    monkeypatch.setattr(observer, "MessageService", message_service)
    monkeypatch.setattr(observer, "ChannelRepository", channel_repo)

    await subject.make_post(messages)

    classify.assert_awaited_once_with("Куртка\nРазмер M")
    analyze_text.assert_awaited_once_with("Куртка\nРазмер M", "cloth_description")
    assert downloads.await_args_list == [
        call(img) for msg in messages for img in msg.images
    ]
    analyze_images.assert_awaited_once_with(images)
    upload.assert_has_calls(
        [call(b"test", CHANNEL_ID, 5, i) for i in (101, 102, 103)], any_order=True
    )
    assert post_service.call_args == message_service.call_args == channel_repo.call_args
    assert saved.mock_calls == [
        call.create_post(CHANNEL_ID, 7, extracted),
        call.create_message(5, CHANNEL_ID, post_id),
        call.create_message(6, CHANNEL_ID, post_id),
        call.create_message(7, CHANNEL_ID, post_id),
        call.change_watermark(CHANNEL_ID, 7),
    ]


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
            SimpleNamespace(is_active=True, high_watermark=None),
            None,
            "Укажи начальный пост",
        ),
        (
            SimpleNamespace(is_active=True, high_watermark=10),
            50,
            "без начального поста",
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

    subject = observer.Observer(worker_broker.telegram_client)
    sync = AsyncMock(side_effect=synchronize)
    monkeypatch.setattr(subject, "synchronize_channel", sync)
    monkeypatch.setattr(broker, "Observer", Mock(return_value=subject))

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
