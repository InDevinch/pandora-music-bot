"""Private local state stays outside a synced source checkout on Windows."""
import os
from pathlib import Path


def private_directory() -> Path:
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "PandoraMusicBot"
    return Path.home() / ".local" / "share" / "pandora-music-bot"


def config_path() -> Path:
    explicit = os.environ.get("PANDORA_ENV_FILE")
    if explicit:
        return Path(explicit).expanduser()
    private = private_directory() / "config.env"
    # Preserve existing installs without creating or copying any credentials.
    if private.is_file() or not Path(".env").is_file():
        return private
    return Path(".env")
