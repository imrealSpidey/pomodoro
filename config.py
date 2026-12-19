from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
ASSETS_DIR = BASE_DIR / "assets"
AUDIO_DIR = ASSETS_DIR / "audio"
FONTS_DIR = ASSETS_DIR / "fonts"
SCHEMA_PATH = BASE_DIR / "db" / "schema.sql"


@dataclass(frozen=True)
class Config:
    discord_token: str
    db_path: Path
    default_timezone: str
    dev_guild_id: int | None


def load_config() -> Config:
    load_dotenv(BASE_DIR / ".env")
    token = os.getenv("DISCORD_TOKEN", "").strip()
    raw_db = os.getenv("DB_PATH", "data/study_bot.db").strip() or "data/study_bot.db"
    db_path = Path(raw_db)
    if not db_path.is_absolute():
        db_path = BASE_DIR / db_path

    tz_name = os.getenv("DEFAULT_TIMEZONE", "Asia/Kolkata").strip() or "Asia/Kolkata"
    # Validate timezone immediately so startup fails loudly on invalid config
    ZoneInfo(tz_name)

    raw_guild = os.getenv("DEV_GUILD_ID", "").strip()
    dev_guild_id = int(raw_guild) if raw_guild.isdigit() else None

    return Config(
        discord_token=token,
        db_path=db_path,
        default_timezone=tz_name,
        dev_guild_id=dev_guild_id,
    )
