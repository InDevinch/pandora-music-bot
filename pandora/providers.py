"""Full audio search, restricted to explicitly downloadable CC BY recordings."""
from dataclasses import dataclass
from urllib.parse import urlsplit

from aiohttp import ClientSession, ClientTimeout


@dataclass(frozen=True)
class Track:
    id: str
    title: str
    artist: str
    duration: int
    url: str
    attribution: str


def parse_track(row: dict) -> Track | None:
    license_url = str(row.get("license_ccurl", ""))
    license_parts = urlsplit(license_url)
    # Conservatively exclude NC/ND/SA licenses. Publication retains CC attribution.
    if license_parts.hostname != "creativecommons.org" or not license_parts.path.startswith("/licenses/by/"):
        return None
    url = str(row.get("audiodownload", ""))
    parts = urlsplit(url)
    host = parts.hostname or ""
    if (row.get("audiodownload_allowed") is not True or not url
            or parts.scheme != "https" or not host.endswith(".jamendo.com")
            or parts.username or parts.password or parts.port not in (None, 443)):
        return None
    ident = str(row["id"])
    if not ident.isdecimal():
        return None
    title, artist = str(row["name"])[:200], str(row["artist_name"])[:200]
    return Track(ident, title, artist, int(row.get("duration", 0)), url,
                 f"{artist} — {title}\nhttps://www.jamendo.com/track/{ident}\n"
                 f"Ліцензія: https://creativecommons.org{license_parts.path}")


class Jamendo:
    def __init__(self, client_id: str):
        self.client_id = client_id

    async def _request(self, **params):
        if not self.client_id:
            return []
        async with ClientSession(timeout=ClientTimeout(total=20), trust_env=False) as session:
            async with session.get("https://api.jamendo.com/v3.0/tracks/", params={
                "client_id": self.client_id, "format": "json", "audioformat": "mp32",
                "include": "licenses", **params,
            }) as response:
                response.raise_for_status()
                data = await response.json()
        if data.get("headers", {}).get("status") != "success":
            raise ValueError("Music provider unavailable")
        return [track for row in data.get("results", []) if (track := parse_track(row))]

    async def search(self, query):
        return (await self._request(search=query[:200], limit=40, order="relevance"))[:8]

    async def get(self, ident):
        tracks = await self._request(id=ident, limit=1)
        return tracks[0] if tracks else None
