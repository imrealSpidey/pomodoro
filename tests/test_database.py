from pathlib import Path
import pytest

from db.database import Database


@pytest.mark.asyncio
async def test_database_crud_and_jtc_permissions(tmp_path: Path):
    db = Database(tmp_path / "test.db")
    await db.connect()
    try:
        gs = await db.get_guild_settings(1001)
        assert gs["timezone"] == "Asia/Kolkata"
        assert gs["day_reset_hour"] == 4

        room = await db.create_room(
            channel_id=5001,
            guild_id=1001,
            room_name="Rahul's Study",
            is_temporary=True,
            owner_id=42,
            is_locked=True,
        )
        assert room["focus_mins"] == 50
        assert room["break_mins"] == 10
        assert room["is_locked"] == 1

        await db.set_room_allowed_users(5001, [101, 102])
        assert sorted(await db.get_room_allowed_users(5001)) == [101, 102]

        # Deleting the room cascades room_allowed_users cleanly
        await db.delete_room(5001)
        assert await db.get_room(5001) is None
        assert await db.get_room_allowed_users(5001) == []
    finally:
        await db.close()
