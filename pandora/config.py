import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class Config:
    token: str = field(repr=False)
    owner_id: int
    channel_id: int
    database: Path
    jamendo_client_id: str = field(default="", repr=False)

    @classmethod
    def load(cls) -> "Config":
        load_dotenv(override=False)
        token = os.environ.get("BOT_TOKEN", "").strip()
        owner = os.environ.get("OWNER_ID", "").strip()
        channel = os.environ.get("CHANNEL_ID", "").strip()
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,}", token):
            raise ValueError("BOT_TOKEN: потрібен токен від BotFather.")
        if not owner.isdecimal() or int(owner) <= 0:
            raise ValueError("OWNER_ID: потрібен твій числовий Telegram ID.")
        if not re.fullmatch(r"-100\d+", channel):
            raise ValueError("CHANNEL_ID: потрібен числовий ID каналу (-100…).")
        return cls(token, int(owner), int(channel),
                   Path(os.environ.get("DATABASE_PATH", "data/pandora.db")),
                   os.environ.get("JAMENDO_CLIENT_ID", "").strip())
