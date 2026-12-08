import asyncio
import json
import os
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import AsyncMock, patch

from mutagen.mp3 import MP3

from pandora.media import (
    Candidate, MAX_DURATION, MediaCatalog, MediaUnavailable, PublicResolver,
    audius_url, child_environment, parse_audius, parse_entry, run_process, soundcloud_url,
)


class MediaParserTests(unittest.TestCase):
    def row(self, **extra):
        return {"id": "AbCdEf12345", "title": "Song", "duration": 180, "uploader": "Artist", **extra}

    def test_search_results_reject_streams_private_drm_previews_and_excessive_length(self):
        self.assertIsNotNone(parse_entry("youtube", self.row()))
        for values in [{"is_live": True}, {"live_status": "is_upcoming"}, {"has_drm": True},
                       {"age_limit": 18}, {"availability": "needs_auth"}, {"duration": MAX_DURATION + 1},
                       {"duration": None}, {"id": "../../file"}]:
            self.assertIsNone(parse_entry("youtube", self.row(**values)))
        self.assertIsNone(parse_entry("soundcloud", self.row(id="123", webpage_url="https://soundcloud.com/artist/song",
                                                              formats=[{"format_id": "hls_mp3_preview"}])))

    def test_known_soundcloud_url_becomes_canonical_without_trackers(self):
        self.assertEqual(soundcloud_url("https://www.soundcloud.com/artist/song?si=tracker"),
                         "https://soundcloud.com/artist/song")
        for url in ["https://soundcloud.com.evil.example/artist/song", "https://user:pass@soundcloud.com/artist/song",
                    "https://soundcloud.com/artist/sets/playlist", "https://soundcloud.com:8080/artist/song",
                    "https://127.0.0.1/artist/song"]:
            self.assertIsNone(soundcloud_url(url))

    def test_audius_requires_public_unrestricted_download(self):
        row = {"id": "D7KyD", "title": "Song", "duration": 60, "user": {"name": "Artist"},
               "is_downloadable": True, "is_download_gated": False}
        self.assertIsNotNone(parse_audius(row))
        for extra in [{"is_downloadable": False}, {"is_download_gated": True},
                      {"download_conditions": {"purchase": True}}, {"is_delete": True}, {"duration": 0}]:
            self.assertIsNone(parse_audius({**row, **extra}))
        self.assertIsNone(audius_url("https://audius.co.evil.example/user/song"))
        self.assertEqual(audius_url("https://audius.co/user/song?track=1"), "https://audius.co/user/song")

    def test_children_do_not_receive_bot_or_provider_credentials(self):
        with patch.dict(os.environ, {"BOT_TOKEN": "fake", "AUDD_API_TOKEN": "fake", "GH_TOKEN": "fake",
                                     "AWS_SECRET_ACCESS_KEY": "fake", "PATH": "safe-path"}):
            env = child_environment()
        self.assertEqual(env["PATH"], "safe-path")
        self.assertFalse(set(env) & {"BOT_TOKEN", "AUDD_API_TOKEN", "GH_TOKEN", "AWS_SECRET_ACCESS_KEY"})


class MediaAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_streams_fast_source_before_slow_source_and_caches_results(self):
        catalog=MediaCatalog(('youtube','soundcloud'))
        slow_release=asyncio.Event()
        fast=Candidate('youtube','abcdefghijk','Fast','Artist',60,'')
        slow=Candidate('soundcloud','123','Slow','Artist',60,'')
        async def extract(source,query):
            if source=='soundcloud': await slow_release.wait()
            return [fast if source=='youtube' else slow]
        catalog._extract_search=AsyncMock(side_effect=extract)
        observed=[]
        async def receive(source,tracks):
            observed.append(source)
            if source=='youtube':
                self.assertFalse(slow_release.is_set())
                slow_release.set()
        rows,failed=await catalog.search('A song',on_result=receive)
        self.assertEqual(observed,['youtube','soundcloud'])
        self.assertEqual(failed,[])
        await catalog.search('a SONG')
        self.assertEqual(catalog._extract_search.await_count,2)

    async def test_cancelled_search_cancels_each_source_worker(self):
        catalog=MediaCatalog(('youtube','soundcloud'))
        started=asyncio.Event();closed=[]
        async def extract(source,query):
            started.set()
            try: await asyncio.Event().wait()
            finally: closed.append(source)
        catalog._extract_search=extract
        task=asyncio.create_task(catalog.search('Song'))
        await started.wait();await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        self.assertCountEqual(closed,['youtube','soundcloud'])
    async def test_one_failed_search_does_not_hide_other_sources(self):
        catalog = MediaCatalog()
        track = Candidate("soundcloud", "123", "Song", "Artist", 60, "https://soundcloud.com/artist/song")
        async def extract(source, query):
            if source == "youtube":
                raise MediaUnavailable()
            return [track]
        catalog._extract_search = AsyncMock(side_effect=extract)
        catalog._audius_search = AsyncMock(return_value=[])
        tracks, failed = await catalog.search("Song")
        self.assertEqual(tracks, [track])
        self.assertEqual(failed, ["YouTube"])

    async def test_private_dns_resolution_is_rejected(self):
        with patch("aiohttp.resolver.DefaultResolver.resolve", new=AsyncMock(return_value=[{"host": "127.0.0.1"}])):
            resolver = PublicResolver()
            try:
                with self.assertRaises(MediaUnavailable):
                    await resolver.resolve("example.test")
            finally:
                await resolver.close()

    async def test_process_timeout_terminates_worker(self):
        with self.assertRaises(MediaUnavailable):
            await run_process([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.1)

    async def test_process_output_is_bounded(self):
        with self.assertRaises(MediaUnavailable):
            await run_process([sys.executable, "-c", "import sys; sys.stdout.write('x'*2100000)"], timeout=5)

    async def test_actual_mp3_conversion_and_temporary_cleanup_without_network(self):
        await self.convert_case(metadata_duration=1, should_succeed=True)

    async def test_short_preview_is_not_accepted_as_full_recording(self):
        await self.convert_case(metadata_duration=180, should_succeed=False)

    async def convert_case(self, metadata_duration, should_succeed):
        catalog = MediaCatalog()
        track = Candidate("youtube", "AbCdEf12345", "Song", "Artist", metadata_duration,
                          "https://www.youtube.com/watch?v=AbCdEf12345")
        real_run = run_process
        async def fake_download(args, **kwargs):
            if "--output" in args:
                with wave.open(str(Path(kwargs["folder"]) / "source.wav"), "wb") as wav:
                    wav.setnchannels(1)
                    wav.setsampwidth(2)
                    wav.setframerate(8000)
                    wav.writeframes(b"\x00\x00" * 8000)
                return json.dumps({"id": track.id, "title": "Song", "uploader": "Artist",
                                   "duration": metadata_duration}).encode()
            return await real_run(args, **kwargs)
        with patch("pandora.media.run_process", side_effect=fake_download):
            if should_succeed:
                async with catalog.prepare(track) as (path, result):
                    self.assertGreater(path.stat().st_size, 0)
                    self.assertAlmostEqual(MP3(path).info.length, 1, delta=0.3)
                    self.assertEqual(result.title, "Song")
                    saved = path
                self.assertFalse(saved.exists())
            else:
                with self.assertRaises(MediaUnavailable):
                    async with catalog.prepare(track):
                        self.fail("preview accepted as full song")
