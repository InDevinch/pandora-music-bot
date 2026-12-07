"""Recognize public social-video audio without running downloaders on the host."""
import asyncio
import hashlib
import json
import re
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from aiohttp import ClientSession, ClientTimeout


class RecognitionUnavailable(Exception):
    pass


class RecognitionQuotaReached(Exception):
    pass


def video_url(text: str) -> str | None:
    """Allow one known video URL, strip trackers, reject credentials and redirects."""
    urls = re.findall(r"https?://[^\s<>]+", text, flags=re.I)
    if len(urls) != 1:
        return None
    raw = urls[0].rstrip(".,!;)]}»\"'")
    if len(raw) > 2048 or re.search(r"[\x00-\x20\\]", raw):
        return None
    try:
        p = urlsplit(raw)
        if p.scheme.lower() != "https" or p.username or p.password or p.port not in (None, 443):
            return None
        host, path = (p.hostname or "").lower(), p.path
        q = parse_qs(p.query)
        if host in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}:
            if host == "youtu.be":
                ident = path.lstrip("/")
            elif path == "/watch":
                values = q.get("v", [])
                ident = values[0] if len(values) == 1 else ""
            else:
                match = re.fullmatch(r"/(?:shorts|embed)/([A-Za-z0-9_-]{11})/?", path)
                ident = match[1] if match else ""
            if not re.fullmatch(r"[A-Za-z0-9_-]{11}", ident):
                return None
            params = {"v": ident}
            # Retain a bounded timestamp so recognition starts where the user linked.
            stamp = q.get("t", q.get("start", [""]))[0]
            if stamp and re.fullmatch(r"(?:\d{1,2}h)?(?:\d{1,3}m)?\d{1,5}s?|\d{1,6}", stamp):
                params["t"] = stamp
            return "https://www.youtube.com/watch?" + urlencode(params)
        if host in {"www.tiktok.com", "tiktok.com", "m.tiktok.com"}:
            if not re.fullmatch(r"/@[A-Za-z0-9_.-]{1,64}/video/\d{10,25}/?|/t/[A-Za-z0-9_-]{4,64}/?", path):
                return None
        elif host in {"vm.tiktok.com", "vt.tiktok.com"}:
            if not re.fullmatch(r"/[A-Za-z0-9_-]{4,64}/?", path):
                return None
        else:
            return None
        return urlunsplit(("https", host, path, "", ""))
    except (ValueError, IndexError):
        return None


@dataclass(frozen=True)
class Match:
    artist: str
    title: str
    score: int

    @property
    def query(self):
        return f"{self.artist} {self.title}"[:200]


def matches_from_response(data) -> list[Match]:
    if not isinstance(data, dict) or data.get("status") != "success":
        raise RecognitionUnavailable()
    result = data.get("result")
    if result is None:
        return []
    if not isinstance(result, list):
        raise RecognitionUnavailable()
    found = {}
    for chunk in result[:3]:
        if not isinstance(chunk, dict):
            continue
        songs = chunk.get("songs", [])
        if not isinstance(songs, list):
            continue
        for row in songs[:20]:
            if not isinstance(row, dict):
                continue
            artist, title, score = row.get("artist"), row.get("title"), row.get("score", 0)
            if not isinstance(artist, str) or not isinstance(title, str) or not artist.strip() or not title.strip():
                continue
            if not isinstance(score, (int, float)) or not 70 <= score <= 100:
                continue
            match = Match(artist.strip()[:200], title.strip()[:200], int(score))
            key = (match.artist.casefold(), match.title.casefold())
            if key not in found or found[key].score < match.score:
                found[key] = match
    return sorted(found.values(), key=lambda m: m.score, reverse=True)[:5]


class AudD:
    def __init__(self, token, store, daily_limit=10):
        self.token, self.store, self.daily_limit = token, store, daily_limit
        self.lock = asyncio.Lock()
        store.db.executescript("""
          CREATE TABLE IF NOT EXISTS recognition_usage (day TEXT PRIMARY KEY, used INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS recognition_cache (key TEXT PRIMARY KEY, matches TEXT NOT NULL, expires INTEGER NOT NULL);
        """)

    @property
    def enabled(self):
        return bool(self.token)

    async def _identify(self, url):
        return matches_from_response(await self._request(url))

    async def _request(self, url):
        # The provider fetches the public video. No local arbitrary URL fetching,
        # cookies, subprocesses, media binaries, or Telegram token are involved.
        async with ClientSession(timeout=ClientTimeout(total=90), trust_env=False) as session:
            async with session.post("https://enterprise.audd.io/", data={
                "api_token": self.token, "url": url,
                "limit": "3", "skip": "4", "every": "1", "use_timecode": "true",
            }, allow_redirects=False) as response:
                if response.status != 200:
                    raise RecognitionUnavailable()
                # Bound the response, including for an unexpectedly large error body.
                raw = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    raw.extend(chunk)
                    if len(raw) > 1_000_000:
                        raise RecognitionUnavailable()
                return json.loads(raw)

    async def recognize(self, url):
        if not self.enabled or video_url(url) != url:
            raise RecognitionUnavailable()
        async with self.lock:
            now = int(time.time())
            db = self.store.db
            db.execute("DELETE FROM recognition_cache WHERE expires<?", (now,))
            day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            db.execute("DELETE FROM recognition_usage WHERE day<?", (day,))
            key = hashlib.sha256(url.encode()).hexdigest()
            cached = db.execute("SELECT matches FROM recognition_cache WHERE key=?", (key,)).fetchone()
            if cached:
                db.commit()
                return [Match(**row) for row in json.loads(cached[0])]
            # Reserve before network I/O; errors may still have consumed provider credits.
            db.execute("INSERT OR IGNORE INTO recognition_usage VALUES (?,0)", (day,))
            changed = db.execute("UPDATE recognition_usage SET used=used+1 WHERE day=? AND used<?",
                                 (day, self.daily_limit)).rowcount
            db.commit()
            if not changed:
                raise RecognitionQuotaReached()
            try:
                matches = await self._identify(url)
            except (RecognitionUnavailable, asyncio.CancelledError):
                raise
            except Exception:
                raise RecognitionUnavailable() from None
            # No source URL, audio or API token in the cache. Negative results expire sooner.
            db.execute("INSERT OR REPLACE INTO recognition_cache VALUES (?,?,?)", (
                key, json.dumps([asdict(m) for m in matches]), now + (86400 * 7 if matches else 600)))
            db.execute("""DELETE FROM recognition_cache WHERE key IN (
              SELECT key FROM recognition_cache ORDER BY expires DESC LIMIT -1 OFFSET 500)""")
            db.commit()
            return matches


class AutoRecognition(AudD):
    def __init__(self, token, store, daily_limit=10, catalog=None):
        super().__init__(token, store, daily_limit)
        self.catalog = catalog

    @property
    def enabled(self):
        return True

    async def _identify(self, url):
        if self.token:
            try:
                return await super()._identify(url)
            except Exception:
                pass
        from shazamio import Shazam, HTTPClient
        from aiohttp_retry import ExponentialRetry
        async with self.catalog.sample(url) as sample:
            async with HTTPClient(retry_options=ExponentialRetry(attempts=1)) as client:
                async with asyncio.timeout(25):
                    data = await Shazam(http_client=client).recognize(sample)
        track = data.get("track", {})
        artist, title = track.get("subtitle"), track.get("title")
        if not artist or not title:
            return []
        # Shazam exposes a match, not a calibrated percentage confidence.
        return [Match(str(artist)[:200], str(title)[:200], 0)]
