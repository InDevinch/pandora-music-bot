import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from pandora.recognition import AudD, RecognitionQuotaReached, RecognitionUnavailable, matches_from_response, video_url
from pandora.store import Store

URL = "https://www.youtube.com/watch?v=AbCdEf12345"


def response(title="Song"):
    return {"status": "success", "result": [{"songs": [
        {"artist": "Artist", "title": title, "score": 95}
    ]}]}


class VideoURLTests(unittest.TestCase):
    def test_youtube_short_share_and_timestamp_are_normalized(self):
        self.assertEqual(video_url("Оце воно https://youtu.be/AbCdEf12345?si=tracking&t=42s"), URL + "&t=42s")
        self.assertEqual(video_url("https://www.youtube.com/shorts/AbCdEf12345?feature=share"), URL)

    def test_tiktok_links_strip_tracking_and_keep_only_known_paths(self):
        self.assertEqual(video_url("https://vm.tiktok.com/ZMabc123/?utm_source=share"),
                         "https://vm.tiktok.com/ZMabc123/")
        self.assertEqual(video_url("https://www.tiktok.com/@artist/video/1234567890123456789?_t=track"),
                         "https://www.tiktok.com/@artist/video/1234567890123456789")

    def test_untrusted_urls_and_multiple_links_are_rejected(self):
        for url in ["http://youtu.be/AbCdEf12345", "https://youtube.com.evil.example/watch?v=AbCdEf12345",
                    "https://127.0.0.1/watch?v=AbCdEf12345", "https://user:pass@youtu.be/AbCdEf12345",
                    "https://youtu.be:444/AbCdEf12345", "https://tiktok.com/redirect?url=https://127.0.0.1",
                    URL + " " + URL, "https://www.youtube.com/playlist?list=abc",
                    "https://youtu.be/AbCdEf12345\\@evil.example"]:
            with self.subTest(url=url):
                self.assertIsNone(video_url(url))


class MatchTests(unittest.TestCase):
    def test_repeated_and_low_confidence_matches_are_filtered(self):
        data = response()
        data["result"].append({"songs": [{"artist": "artist", "title": "song", "score": 99},
                                           {"artist": "Other", "title": "Guess", "score": 20}]})
        matches = matches_from_response(data)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].score, 99)

    def test_no_match_is_different_from_provider_failure(self):
        self.assertEqual(matches_from_response({"status": "success", "result": None}), [])
        with self.assertRaises(RecognitionUnavailable):
            matches_from_response({"status": "error", "error": {"error_message": "sensitive"}})


class RecognitionBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "db.sqlite")
        self.service = AudD("test-only", self.store, daily_limit=1)
        self.service._request = AsyncMock(return_value=response())

    async def asyncTearDown(self):
        self.store.close()
        self.tmp.cleanup()

    async def test_cache_does_not_consume_more_credits_and_persists_restart(self):
        first = await self.service.recognize(URL)
        other = AudD("test-only", self.store, daily_limit=1)
        other._request = AsyncMock(side_effect=AssertionError("must use cache"))
        self.assertEqual(await other.recognize(URL), first)
        self.service._request.assert_awaited_once()
        self.assertEqual(self.store.db.execute("SELECT used FROM recognition_usage").fetchone()[0], 1)

    async def test_new_url_cannot_exceed_daily_budget(self):
        await self.service.recognize(URL)
        with self.assertRaises(RecognitionQuotaReached):
            await self.service.recognize(URL.replace("AbCdEf12345", "ZbCdEf12345"))
        self.service._request.assert_awaited_once()

    async def test_failed_request_is_not_retried_or_refunded(self):
        self.service._request.side_effect = TimeoutError("must not leak")
        with self.assertRaises(RecognitionUnavailable):
            await self.service.recognize(URL)
        with self.assertRaises(RecognitionQuotaReached):
            await self.service.recognize(URL)
        self.service._request.assert_awaited_once()

    async def test_disabled_service_never_contacts_provider(self):
        self.service.token = ""
        with self.assertRaises(RecognitionUnavailable):
            await self.service.recognize(URL)
        self.service._request.assert_not_awaited()
