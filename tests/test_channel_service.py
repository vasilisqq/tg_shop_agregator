from telethon import utils

from tg_market.db.models import Channel


async def test_metadata_refresh_preserves_sync_progress(channel_service, database, channel):
    channel_id = utils.get_peer_id(channel)
    assert await channel_service.watermark(channel_id) is None
    await channel_service.mark_synced(channel_id, 100)
    async with database.session() as session:
        first_synced_at = (await session.get(Channel, channel_id)).synced_at
    assert first_synced_at is not None

    await channel_service.register(channel_id, "Новое название", None)
    async with database.session() as session:
        row = await session.get(Channel, channel_id)
        assert row.title == "Новое название"
        assert row.username is None
        assert row.high_watermark == 100
        assert row.synced_at == first_synced_at

    # Deleting the newest posts may lower the Telegram head, but not our checkpoint.
    await channel_service.mark_synced(channel_id, 90)
    assert await channel_service.watermark(channel_id) == 100
    async with database.session() as session:
        row = await session.get(Channel, channel_id)
        assert row.synced_at >= first_synced_at
