"""Multi-source search and bounded, isolated audio preparation."""
import asyncio
import ipaddress
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urljoin

from aiohttp import ClientSession, ClientTimeout, TCPConnector
from aiohttp.resolver import DefaultResolver

MAX_AUDIO = 48_000_000
MAX_DURATION = 900
SOURCES = {"youtube": "YouTube", "soundcloud": "SoundCloud", "audius": "Audius"}


class MediaUnavailable(Exception):
    pass


class MediaBusy(Exception):
    pass


@dataclass(frozen=True)
class Candidate:
    source: str
    id: str
    title: str
    artist: str
    duration: int
    url: str


def soundcloud_url(raw):
    try:
        p = urlsplit(raw)
        if (p.scheme != "https" or p.hostname not in {"soundcloud.com", "www.soundcloud.com"}
                or p.username or p.password or p.port not in (None, 443)
                or not re.fullmatch(r"/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/?", p.path)
                or p.path.split("/")[1] in {"discover", "search", "charts", "you", "settings"}
                or p.path.split("/")[2] == "sets"):
            return None
        return "https://soundcloud.com" + p.path.rstrip("/")
    except (TypeError, ValueError, IndexError):
        return None


def audius_url(raw):
    try:
        p = urlsplit(raw)
        if (p.scheme != "https" or p.hostname not in {"audius.co", "www.audius.co"}
                or p.username or p.password or p.port not in (None, 443)
                or not re.fullmatch(r"/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/?", p.path)
                or p.path.split("/")[1] in {"playlists", "explore", "search", "settings"}):
            return None
        return "https://audius.co" + p.path.rstrip("/")
    except (TypeError, ValueError, IndexError):
        return None


def parse_entry(source, row):
    if not isinstance(row, dict) or source not in {"youtube", "soundcloud"}:
        return None
    title = row.get("track") or row.get("title")
    duration = row.get("duration")
    if (not isinstance(title, str) or not title.strip() or row.get("is_live")
            or row.get("live_status") in {"is_live", "is_upcoming", "post_live"}
            or row.get("has_drm") or (row.get("age_limit") or 0) >= 18
            or row.get("availability") in {"private", "premium_only", "subscriber_only", "needs_auth"}
            or not isinstance(duration, (int, float)) or not 0 < duration <= MAX_DURATION):
        return None
    ident = str(row.get("id", ""))
    formats = row.get("formats") or []
    if source == "soundcloud" and formats and all("preview" in str(f.get("format_id", "")) for f in formats):
        return None
    if source == "youtube":
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", ident):
            return None
        url = "https://www.youtube.com/watch?v=" + ident
    else:
        url = soundcloud_url(row.get("webpage_url") or row.get("url") or "")
        if not ident.isdecimal() or not url:
            return None
    artist = row.get("artist") or row.get("uploader") or row.get("channel") or "Невідомий виконавець"
    return Candidate(source, ident, title.strip()[:200], str(artist)[:200], int(duration), url)


def parse_audius(row):
    if not isinstance(row, dict):
        return None
    download = row.get("download") if isinstance(row.get("download"), dict) else {}
    downloadable = row.get("is_downloadable", row.get("downloadable", download.get("is_downloadable")))
    if (downloadable is not True or download.get("requires_follow")
            or row.get("is_download_gated") or row.get("download_conditions")
            or row.get("is_delete") or row.get("is_unlisted")):
        return None
    ident, title = str(row.get("id", "")), row.get("title")
    duration = row.get("duration")
    if (not re.fullmatch(r"[A-Za-z0-9]{3,32}", ident) or not isinstance(title, str) or not title.strip()
            or not isinstance(duration, (int, float)) or not 0 < duration <= MAX_DURATION):
        return None
    artist = (row.get("user") or {}).get("name", "Невідомий виконавець")
    return Candidate("audius", ident, title[:200], str(artist)[:200], int(duration),
                     f"https://api.audius.co/v1/tracks/{ident}/download?app_name=PandoraMusicBot")


def child_environment():
    # Downloaders and JS engines do not inherit bot/provider/GitHub/cloud secrets.
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR",
               "HOME", "USERPROFILE", "LOCALAPPDATA", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    result = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    result["PYTHONIOENCODING"] = "utf-8"
    return result


async def run_process(args, *, cwd=None, timeout=45, folder=None):
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = await asyncio.create_subprocess_exec(
        *map(str, args), cwd=cwd, env=child_environment(),
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, creationflags=flags, start_new_session=os.name != "nt",
    )

    async def capture():
        output = bytearray()
        while chunk := await proc.stdout.read(65536):
            output.extend(chunk)
            if len(output) > 2_000_000:
                raise MediaUnavailable()
        return bytes(output)

    async def disk_limit():
        while True:
            if folder:
                sizes = []
                for path in Path(folder).iterdir():
                    try:
                        if path.is_file():
                            sizes.append(path.stat().st_size)
                    except FileNotFoundError:
                        pass  # Downloader may atomically rename a completed .part file.
                if any(size > MAX_AUDIO for size in sizes) or sum(sizes) > 96_000_000:
                    raise MediaUnavailable()
            await asyncio.sleep(0.2)

    capture_task = asyncio.create_task(capture())
    monitor_task = asyncio.create_task(disk_limit())
    wait_task = asyncio.create_task(proc.wait())
    try:
        async with asyncio.timeout(timeout):
            pending = {capture_task, monitor_task, wait_task}
            while wait_task in pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            output = await capture_task
            result = await wait_task
        if result != 0:
            raise MediaUnavailable()
        return output
    except asyncio.CancelledError:
        raise
    except Exception:
        raise MediaUnavailable() from None
    finally:
        if proc.returncode is None:
            if os.name == "nt":
                killer = await asyncio.create_subprocess_exec(
                    "taskkill", "/PID", str(proc.pid), "/T", "/F",
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, creationflags=flags)
                try:
                    await asyncio.wait_for(killer.wait(), timeout=5)
                except TimeoutError:
                    killer.kill()
                    await killer.wait()
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
        for task in (capture_task, monitor_task, wait_task):
            task.cancel()
        await asyncio.gather(capture_task, monitor_task, wait_task, return_exceptions=True)


def downloader_command():
    return [sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-plugin-dirs",
            "--no-remote-components", "--no-cache-dir", "--no-playlist", "--no-warnings",
            "--no-progress", "--no-cookies", "--no-cookies-from-browser", "--proxy", "",
            "--socket-timeout", "12", "--retries", "1", "--extractor-retries", "1",
            "--xff", "never", "--age-limit", "17", "--js-runtimes", "node"]


class PublicResolver(DefaultResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        rows = await super().resolve(host, port, family)
        if not rows or any(not ipaddress.ip_address(r["host"]).is_global
                           or ipaddress.ip_address(r["host"]).is_multicast for r in rows):
            raise MediaUnavailable()
        return rows


class MediaCatalog:
    def __init__(self, sources=("youtube", "soundcloud", "audius")):
        self.sources = sources
        self.download_lock = asyncio.Lock()
        self.search_slots = asyncio.Semaphore(2)
        self.metadata = {}
        self.search_cache = {}

    def remember_metadata(self, source, data):
        self.metadata = {key: value for key, value in self.metadata.items() if value[0] > time.monotonic()}
        if len(self.metadata) >= 32:
            self.metadata.pop(next(iter(self.metadata)))
        self.metadata[(source, str(data.get("id", "")))] = (time.monotonic() + 180, data)

    async def _extract_search(self, source, query):
        prefix = "ytsearch5:" if source == "youtube" else "scsearch5:"
        async with self.search_slots:
            raw = await run_process(downloader_command() + ["--flat-playlist", "--dump-single-json", "--", prefix + query[:200]])
        data = json.loads(raw)
        return [t for row in data.get("entries", []) if (t := parse_entry(source, row))][:5]

    async def _audius(self, path, **params):
        async with ClientSession(timeout=ClientTimeout(total=20), trust_env=False) as session:
            async with session.get("https://api.audius.co/v1/" + path,
                                   params={"app_name": "PandoraMusicBot", **params}, allow_redirects=False) as response:
                response.raise_for_status()
                return (await response.json())["data"]

    async def _audius_search(self, query):
        rows = await self._audius("tracks/search", query=query[:200], limit=100, only_downloadable="true")
        return [t for row in rows if (t := parse_audius(row))][:5]

    async def resolve(self, source, url):
        if source not in self.sources:
            return None
        if source == "audius":
            canonical = audius_url(url)
            if not canonical:
                return None
            return parse_audius(await self._audius("resolve", url=canonical))
        if source == "youtube":
            ident = parse_qs(urlsplit(url).query).get("v", [""])[0]
            if not re.fullmatch(r"[A-Za-z0-9_-]{11}", ident):
                return None
            url = "https://www.youtube.com/watch?v=" + ident
        elif source == "soundcloud":
            url = soundcloud_url(url)
            if not url:
                return None
        else:
            return None
        raw = await run_process(downloader_command() + ["--skip-download", "--dump-single-json", "--", url], timeout=40)
        data = json.loads(raw)
        self.remember_metadata(source, data)
        return parse_entry(source, data)

    async def search(self, query, on_result=None):
        key=' '.join(query.casefold().split())
        cached=self.search_cache.get(key)
        if cached and cached[0]>time.monotonic():
            tracks=list(cached[1])
            if on_result:
                for source in self.sources:
                    await on_result(source,[t for t in tracks if t.source==source])
            return tracks,[]
        async def fetch(source):
            try:
                async with asyncio.timeout(20):
                    items=await (self._audius_search(query) if source=='audius' else self._extract_search(source,query))
                return source,items,None
            except Exception:
                return source,[],SOURCES[source]
        jobs=[asyncio.create_task(fetch(source)) for source in self.sources]
        tracks,failed=[],[]
        try:
            for future in asyncio.as_completed(jobs):
                source,items,error=await future
                if error: failed.append(error)
                else:
                    tracks.extend(items)
                    if on_result:
                        try: await on_result(source,items)
                        except Exception: pass
        finally:
            for job in jobs: job.cancel()
            await asyncio.gather(*jobs,return_exceptions=True)
        if not failed:
            self.search_cache={k:v for k,v in self.search_cache.items() if v[0]>time.monotonic()}
            if len(self.search_cache)>=32: self.search_cache.pop(next(iter(self.search_cache)))
            self.search_cache[key]=(time.monotonic()+180,list(tracks))
        return tracks,failed

    async def _download_audius(self, track, destination):
        # Recheck public download permission immediately before downloading.
        current = parse_audius(await self._audius("tracks/" + track.id))
        if not current:
            raise MediaUnavailable()
        url = current.url
        async with ClientSession(connector=TCPConnector(resolver=PublicResolver(), use_dns_cache=False),
                                 timeout=ClientTimeout(total=90), trust_env=False) as session:
            for _ in range(5):
                p = urlsplit(url)
                if p.scheme != "https" or not p.hostname or p.username or p.password or p.port not in (None, 443):
                    raise MediaUnavailable()
                try:
                    address = ipaddress.ip_address(p.hostname)
                except ValueError:
                    address = None
                if address and (not address.is_global or address.is_multicast):
                    raise MediaUnavailable()
                async with session.get(url, allow_redirects=False) as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        url = urljoin(url, response.headers.get("Location", ""))
                        continue
                    response.raise_for_status()
                    if response.content_length and response.content_length > MAX_AUDIO:
                        raise MediaUnavailable()
                    size = 0
                    with destination.open("wb") as output:
                        async for chunk in response.content.iter_chunked(65536):
                            size += len(chunk)
                            if size > MAX_AUDIO:
                                raise MediaUnavailable()
                            output.write(chunk)
                    if size == 0:
                        raise MediaUnavailable()
                    return current
        raise MediaUnavailable()

    @asynccontextmanager
    async def prepare(self, track):
        if self.download_lock.locked():
            raise MediaBusy()
        async with self.download_lock:
            # TemporaryDirectory cleans only the directory this operation created.
            with tempfile.TemporaryDirectory(prefix="pandora-audio-") as folder:
                folder = Path(folder)
                if track.source == "audius":
                    if not re.fullmatch(r"[A-Za-z0-9]{3,32}", track.id):
                        raise MediaUnavailable()
                    source = folder / "source.audio"
                    current = await self._download_audius(track, source)
                else:
                    # Rebuild URLs from validated IDs / canonical paths, not arbitrary callback text.
                    if track.source == "youtube" and re.fullmatch(r"[A-Za-z0-9_-]{11}", track.id):
                        url = "https://www.youtube.com/watch?v=" + track.id
                    elif track.source == "soundcloud" and soundcloud_url(track.url):
                        url = soundcloud_url(track.url)
                    else:
                        raise MediaUnavailable()
                    cached = self.metadata.get((track.source, track.id))
                    info_args = []
                    if cached and cached[0] > time.monotonic():
                        info_file = folder / "info.json"
                        info_file.write_text(json.dumps(cached[1]), encoding="utf-8")
                        info_args = ["--load-info-json", str(info_file)]
                    raw = await run_process(downloader_command() + [
                        "--no-simulate", "--dump-single-json",
                        "--format", "bestaudio[ext=m4a][format_id!*=preview]/bestaudio[ext=mp3][format_id!*=preview]/bestaudio[format_id!*=preview]/best[height<=480][format_id!*=preview]", "--max-filesize", str(MAX_AUDIO),
                        "--match-filters", "!is_live & duration>0 & duration<=900",
                        "--abort-on-unavailable-fragments", "--output", str(folder / "source.%(ext)s"),
                        *info_args, "--", *([] if info_args else [url]),
                    ], timeout=120, folder=folder)
                    current = parse_entry(track.source, json.loads(raw))
                    if not current:
                        raise MediaUnavailable()
                    files = [p for p in folder.glob("source.*") if p.suffix not in {".part", ".ytdl"}]
                    if len(files) != 1 or not 0 < files[0].stat().st_size <= MAX_AUDIO:
                        raise MediaUnavailable()
                    source = files[0]
                from mutagen import File
                if source.suffix.lower() in {".mp3", ".m4a"}:
                    audio = File(source)
                    if audio and abs(audio.info.length - current.duration) <= max(4, current.duration * 0.06):
                        yield source, current
                        return
                import imageio_ffmpeg
                destination = folder / "track.mp3"
                await run_process([
                    imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error",
                    "-protocol_whitelist", "file,pipe", "-format_whitelist", "mp3,mov,matroska,webm,ogg,wav,flac,aac",
                    "-i", source, "-vn", "-map_metadata", "-1",
                    "-codec:a", "libmp3lame", "-b:a", "192k", "-t", str(MAX_DURATION),
                    "-fs", str(MAX_AUDIO), "-metadata", "title=" + current.title,
                    "-metadata", "artist=" + current.artist, destination,
                ], timeout=90, folder=folder)
                if not destination.is_file() or not 0 < destination.stat().st_size <= MAX_AUDIO:
                    raise MediaUnavailable()
                from mutagen.mp3 import MP3
                # Do not present a 30-second preview or a truncated download as a full recording.
                if abs(MP3(destination).info.length - current.duration) > max(4, current.duration * 0.06):
                    raise MediaUnavailable()
                yield destination, current

    @asynccontextmanager
    async def sample(self, url):
        from .recognition import video_url
        canonical = video_url(url)
        if not canonical:
            raise MediaUnavailable()
        with tempfile.TemporaryDirectory(prefix="pandora-sample-") as directory:
            folder = Path(directory)
            await run_process(downloader_command() + [
                "--format", "bestaudio/best[height<=480]", "--max-filesize", str(MAX_AUDIO),
                "--match-filters", "!is_live & duration>0 & duration<=900",
                "--output", str(folder / "clip.%(ext)s"), "--", canonical,
            ], timeout=65, folder=folder)
            files = [p for p in folder.glob("clip.*") if p.suffix not in {".part", ".ytdl"}]
            if len(files) != 1:
                raise MediaUnavailable()
            import imageio_ffmpeg
            sample = folder / "sample.wav"
            await run_process([imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error",
                               "-protocol_whitelist", "file,pipe", "-i", files[0], "-vn", "-t", "12",
                               "-ac", "1", "-ar", "16000", "-f", "wav", sample], timeout=20, folder=folder)
            yield sample
