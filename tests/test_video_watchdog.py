import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
import pytest

from db.database import Database
from services.video_watchdog import VideoWatchdog


class FakeMessage:
    def __init__(self):
        self.embeds = []

    async def edit(self, *, embed=None, **kwargs):
        if embed is not None:
            self.embeds.append(embed)


def make_fake_vc(channel_id: int, guild, name: str = "Cam Room"):
    ch = MagicMock(spec=discord.VoiceChannel)
    ch.id = channel_id
    ch.guild = guild
    ch.name = name
    ch.members = []
    ch.sent_messages = []
    ch.permissions_for = lambda member: SimpleNamespace(send_messages=True)

    async def _send(content=None, embed=None, **kwargs):
        msg = FakeMessage()
        if embed is not None:
            msg.embeds.append(embed)
        ch.sent_messages.append(msg)
        return msg

    ch.send = _send
    return ch


class FakeMember:
    def __init__(self, uid: int, guild, role_ids: list[int] | None = None, self_video: bool = False):
        self.id = uid
        self.bot = False
        self.mention = f"<@{uid}>"
        self.guild = guild
        self.roles = [SimpleNamespace(id=rid) for rid in (role_ids or [])]
        self.voice = SimpleNamespace(channel=None, self_video=self_video)
        self.moved_to = []

    async def move_to(self, target, reason=None):
        self.moved_to.append((target, reason))
        self.voice = SimpleNamespace(channel=target, self_video=self.voice.self_video)


class FakeGuild:
    def __init__(self, gid: int):
        self.id = gid
        self.me = SimpleNamespace(id=9999)
        self._members = {}

    def get_member(self, uid: int):
        return self._members.get(uid)


@pytest.mark.asyncio
async def test_video_enforced_disconnects_when_camera_off_and_cancels_when_on(tmp_path: Path):
    db = Database(tmp_path / "video.db")
    await db.connect()
    try:
        guild = FakeGuild(1)
        ch = make_fake_vc(555, guild, name="Cam Study Hall")
        non_cam_ch = make_fake_vc(556, guild, name="No-Cam Room")
        m1 = FakeMember(101, guild, self_video=False)
        m2 = FakeMember(102, guild, role_ids=[777], self_video=False)  # Exempt role
        guild._members[101] = m1
        guild._members[102] = m2

        await db.update_guild_settings(1, video_grace_secs=15, video_exempt_role_id=777)
        await db.create_room(channel_id=555, guild_id=1, room_name="Cam Study Hall", require_video=True)
        await db.create_room(channel_id=556, guild_id=1, room_name="No-Cam Room", require_video=False)

        bot = SimpleNamespace(get_channel=lambda cid: ch if cid == 555 else non_cam_ch)
        wd = VideoWatchdog(bot, db, initial_wait_secs=0)  # type: ignore[arg-type]

        # Exempt member joins with cam off -> NO task created
        m2.voice = SimpleNamespace(channel=ch, self_video=False)
        await wd.handle_voice_update(m2, SimpleNamespace(channel=None, self_video=False), m2.voice)  # type: ignore[arg-type]
        assert (1, 102) not in wd._tasks

        # Non-exempt member joins non-enforced room 556 -> NO task created
        m1.voice = SimpleNamespace(channel=non_cam_ch, self_video=False)
        await wd.handle_voice_update(m1, SimpleNamespace(channel=None, self_video=False), m1.voice)  # type: ignore[arg-type]
        assert (1, 101) not in wd._tasks

        # Non-exempt member joins enforced room 555 with cam OFF -> warning sent & task active
        m1.voice = SimpleNamespace(channel=ch, self_video=False)
        ch.members = [m1]
        await wd.handle_voice_update(m1, SimpleNamespace(channel=None, self_video=False), m1.voice)  # type: ignore[arg-type]
        await asyncio.sleep(0.05)
        assert (1, 101) in wd._tasks
        assert len(ch.sent_messages) == 1
        assert "Camera Required" in ch.sent_messages[0].embeds[0].title

        # Member turns camera ON -> task cancels and warning updates to Camera Enabled
        m1.voice = SimpleNamespace(channel=ch, self_video=True)
        await wd.handle_voice_update(
            m1,
            SimpleNamespace(channel=ch, self_video=False),  # type: ignore[arg-type]
            SimpleNamespace(channel=ch, self_video=True),   # type: ignore[arg-type]
        )
        await asyncio.sleep(0.05)
        assert (1, 101) not in wd._tasks
        assert ch.sent_messages[0].embeds[-1].title == "✅ Camera Enabled"
        assert m1.moved_to == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_video_watchdog_disconnects_after_grace(monkeypatch, tmp_path: Path):
    db = Database(tmp_path / "video_kick.db")
    await db.connect()
    try:
        guild = FakeGuild(1)
        ch = make_fake_vc(555, guild, name="Cam Hall")
        m1 = FakeMember(101, guild, self_video=False)
        guild._members[101] = m1
        await db.create_room(channel_id=555, guild_id=1, room_name="Cam Hall", require_video=True)

        bot = SimpleNamespace(get_channel=lambda cid: ch if cid == 555 else None)
        wd = VideoWatchdog(bot, db, initial_wait_secs=0)  # type: ignore[arg-type]

        real_sleep = asyncio.sleep

        async def fast_sleep(secs):
            await real_sleep(0.01)

        monkeypatch.setattr("services.video_watchdog.asyncio.sleep", fast_sleep)

        m1.voice = SimpleNamespace(channel=ch, self_video=False)
        ch.members = [m1]
        await wd.handle_voice_update(m1, SimpleNamespace(channel=None, self_video=False), m1.voice)  # type: ignore[arg-type]
        await real_sleep(0.08)

        assert len(m1.moved_to) == 1
        assert m1.moved_to[0][0] is None
        assert ch.sent_messages[0].embeds[-1].title == "📹 Disconnected (Camera Off)"
    finally:
        await db.close()
