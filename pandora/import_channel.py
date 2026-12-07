"""Import only a Telegram Desktop JSON export matching the configured channel."""
import argparse
import json
from pathlib import Path

from .config import Config
from .discovery import clean_title
from .store import Store


def import_history(store, data, channel_id):
    exported = str(data.get("id", ""))
    expected = str(channel_id).removeprefix("-100")
    if exported not in {str(channel_id), expected}:
        raise ValueError("Export does not match the configured channel")
    count = 0
    for message in data.get("messages", []):
        if message.get("media_type") != "audio_file":
            continue
        ident = message.get("id")
        if not isinstance(ident, int) or ident <= 0:
            continue
        count += 1
        artist = str(message.get("performer") or "Невідомий виконавець")
        title = str(message.get("title") or Path(message.get("file", "")).stem or "Без назви")
        existing = store.db.execute("SELECT key FROM tracks WHERE channel_message_id=?", (ident,)).fetchone()
        if not existing:
            store.record(f"channel:{ident}", "", clean_title(title, artist), artist,
                         int(message.get("duration_seconds", 0)), ident)
        timestamp = str(message.get('date_unixtime', ''))
        if timestamp.isdecimal():
            store.db.execute("UPDATE tracks SET added=? WHERE channel_message_id=?", (int(timestamp), ident))
    store.db.commit()
    return count


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("export", type=Path)
    args = parser.parse_args()
    config = Config.load()
    store = Store(config.database, recover=False)
    try:
        data = json.loads(args.export.read_text(encoding="utf-8-sig"))
        print("Imported audio posts:", import_history(store, data, config.channel_id))
    finally:
        store.close()


if __name__ == "__main__":
    main()
