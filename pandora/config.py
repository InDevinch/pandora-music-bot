import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from .paths import config_path, private_directory


@dataclass(frozen=True)
class Config:
    token: str = field(repr=False)
    owner_id: int
    channel_id: int
    database: Path
    jamendo_client_id: str = field(default="", repr=False)
    audd_token: str = field(default="", repr=False)
    audd_daily_limit: int = 10
    music_sources: tuple[str, ...] = ("youtube", "soundcloud", "audius")

    @classmethod
    def load(cls) -> "Config":
        load_dotenv(dotenv_path=config_path(), override=False)
        token = os.environ.get("BOT_TOKEN", "").strip()
        owner = os.environ.get("OWNER_ID", "").strip()
        channel = os.environ.get("CHANNEL_ID", "").strip()
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,}", token):
            raise ValueError("BOT_TOKEN: потрібен токен від BotFather.")
        if not owner.isdecimal() or int(owner) <= 0:
            raise ValueError("OWNER_ID: потрібен твій числовий Telegram ID.")
        if not re.fullmatch(r"-100\d+", channel):
            raise ValueError("CHANNEL_ID: потрібен числовий ID каналу (-100…).")
        default_daily = "10" if os.environ.get("AUDD_API_TOKEN") else "30"
        daily = os.environ.get("RECOGNITION_DAILY_LIMIT", os.environ.get("AUDD_DAILY_LIMIT", default_daily)).strip()
        if not daily.isdecimal() or not 1 <= int(daily) <= 100:
            raise ValueError("AUDD_DAILY_LIMIT: потрібно число від 1 до 100.")
        sources = tuple(dict.fromkeys(s.strip().lower() for s in os.environ.get(
            "MUSIC_SOURCES", "youtube,soundcloud,audius").split(",") if s.strip()))
        if not set(sources) <= {"youtube", "soundcloud", "audius"}:
            raise ValueError("MUSIC_SOURCES: дозволені youtube,soundcloud,audius.")
        return cls(token, int(owner), int(channel),
                   Path(os.environ.get("DATABASE_PATH", str(private_directory() / "pandora.db"))),
                   os.environ.get("JAMENDO_CLIENT_ID", "").strip(),
                   os.environ.get("AUDD_API_TOKEN", "").strip(), int(daily), sources)
