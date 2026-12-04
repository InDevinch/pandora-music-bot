import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendAudio

from pandora.bot import OwnerOnly
from pandora.config import Config
from pandora.providers import parse_track
from pandora.publishing import publish
from pandora.store import Store


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "db.sqlite"
        self.store = Store(self.path)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def draft(self, key="unique"):
        return self.store.add_draft(42, key, "file-id", "краще промовчу", "ENLEO", 171)

    def test_owner_and_expiry_are_enforced(self):
        ident = self.draft()
        self.assertFalse(self.store.claim(ident, 99))
        self.store.db.execute("UPDATE drafts SET expires=? WHERE id=?", (int(time.time()) - 1, ident))
        self.store.db.commit()
        self.assertFalse(self.store.claim(ident, 42))
        self.assertIsNone(self.store.draft(ident, 42))

    def test_duplicate_clicks_and_duplicate_drafts_cannot_send(self):
        first, second = self.draft(), self.draft()
        self.assertTrue(self.store.claim(first, 42))
        self.assertFalse(self.store.claim(first, 42))
        self.assertFalse(self.store.claim(second, 42))

    def test_uncertain_state_survives_restart_and_blocks_duplicates(self):
        first, second = self.draft(), self.draft()
        self.store.claim(first, 42)
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.draft(first, 42)["state"], "uncertain")
        self.assertFalse(self.store.claim(second, 42))

    def test_cancelled_and_already_published_are_blocked(self):
        ident = self.draft()
        self.store.cancel(ident, 42)
        self.assertFalse(self.store.claim(ident, 42))

    def test_uncertain_needs_explicit_owner_resolution(self):
        ident = self.draft()
        self.store.claim(ident, 42)
        self.store.state(ident, "uncertain")
        self.assertFalse(self.store.resolve(ident, 99, False))
        self.assertFalse(self.store.claim(ident, 42))
        self.assertTrue(self.store.resolve(ident, 42, False))
        self.assertTrue(self.store.claim(ident, 42))
        self.store.state(ident, "uncertain")
        self.assertTrue(self.store.resolve(ident, 42, True))
        self.assertTrue(self.store.contains("unique"))
        self.assertFalse(self.store.claim(ident, 42))
        ident = self.draft("known")
        self.store.record("known", "file", "Title", "Artist", 10, 5)
        self.assertFalse(self.store.claim(ident, 42))

    def test_channel_update_keeps_mood_and_attribution(self):
        self.store.record("a", "file", "Title", "Artist", 10, 5, "night", "CC BY")
        self.store.record("a", "file2", "New title", "Artist", 10, 5)
        row = self.store.search("NEW TITLE")[0]
        self.assertEqual(row["mood"], "night")
        self.assertEqual(row["attribution"], "CC BY")
        self.assertEqual(self.store.count(), 1)

    def test_unicode_search_is_literal_not_sql(self):
        self.store.record("a", "file", "КРАЩЕ ПРОМОВЧУ", "ENLEO", 10, 5)
        self.assertEqual(len(self.store.search("краще")), 1)
        self.assertEqual(self.store.search("%' OR 1=1--"), [])


class PublicationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "db.sqlite")
        self.ident = self.store.add_draft(42, "unique", "file-id", "Title", "Artist", 60, "CC BY attribution")
        self.store.set_mood(self.ident, 42, "night")
        self.bot = SimpleNamespace(send_audio=AsyncMock(return_value=SimpleNamespace(
            audio=SimpleNamespace(file_id="file-id"), message_id=12)))

    async def asyncTearDown(self):
        self.store.close()
        self.tmp.cleanup()

    async def send(self):
        return await publish(self.bot, self.store, -10012345, self.ident, 42)

    async def test_concurrent_confirmations_publish_once_and_keep_attribution(self):
        results = await asyncio.gather(self.send(), self.send())
        self.assertCountEqual(results, ["published", "inactive"])
        self.bot.send_audio.assert_awaited_once()
        self.assertEqual(self.bot.send_audio.call_args.kwargs["caption"], "CC BY attribution")
        self.assertEqual(self.store.mix("night")[0]["channel_message_id"], 12)

    async def test_timeout_never_resends(self):
        self.bot.send_audio.side_effect = TimeoutError("sensitive payload must not escape")
        self.assertEqual(await self.send(), "uncertain")
        self.assertEqual(await self.send(), "inactive")
        self.bot.send_audio.assert_awaited_once()

    async def test_explicit_rejection_can_be_retried(self):
        self.bot.send_audio.side_effect = TelegramBadRequest(
            method=SendAudio(chat_id=-10012345, audio="file-id"), message="Forbidden")
        self.assertEqual(await self.send(), "rejected")
        self.assertEqual(self.store.draft(self.ident, 42)["state"], "pending")


class AccessTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_owner_private_chat_and_selected_channel_allowed(self):
        config = Config("not-a-real-token", 42, -10012345, Path("unused"))
        gate, handler = OwnerOnly(config), AsyncMock()
        def event(uid=42, chat=42, kind="private", post=None):
            return SimpleNamespace(channel_post=post, edited_channel_post=None,
                                   callback_query=None, message=SimpleNamespace(
                                       from_user=SimpleNamespace(id=uid), chat=SimpleNamespace(id=chat, type=kind)))
        await gate(handler, event(uid=99), {})
        await gate(handler, event(chat=-123, kind="group"), {})
        await gate(handler, event(post=SimpleNamespace(chat=SimpleNamespace(id=-100999, type="channel"))), {})
        handler.assert_not_awaited()
        await gate(handler, event(), {})
        handler.assert_awaited_once()

    async def test_forged_callback_cannot_bypass_owner_check(self):
        config = Config("not-a-real-token", 42, -10012345, Path("unused"))
        handler = AsyncMock()
        event = SimpleNamespace(channel_post=None, edited_channel_post=None, message=None,
                                callback_query=SimpleNamespace(from_user=SimpleNamespace(id=99),
                                    message=SimpleNamespace(chat=SimpleNamespace(id=42, type="private"))))
        await OwnerOnly(config)(handler, event, {})
        handler.assert_not_awaited()


class ProviderTests(unittest.TestCase):
    def row(self, **kwargs):
        return {"id": "123", "name": "Song", "artist_name": "Artist", "duration": 60,
                "license_ccurl": "http://creativecommons.org/licenses/by/3.0/",
                "audiodownload_allowed": True,
                "audiodownload": "https://prod-1.storage.jamendo.com/download/track/123/mp32/", **kwargs}

    def test_full_track_requires_download_permission_and_attribution(self):
        track = parse_track(self.row())
        self.assertIn("Artist", track.attribution)
        self.assertIn("creativecommons.org/licenses/by/3.0/", track.attribution)
        self.assertIsNone(parse_track(self.row(audiodownload_allowed=False)))

    def test_untrusted_urls_and_non_by_licenses_are_rejected(self):
        for url in ["http://prod-1.storage.jamendo.com/file", "https://127.0.0.1/file",
                    "https://jamendo.com.evil.example/file", "https://user:password@prod-1.storage.jamendo.com/file"]:
            self.assertIsNone(parse_track(self.row(audiodownload=url)))
        self.assertIsNone(parse_track(self.row(license_ccurl="https://creativecommons.org/licenses/by-nc/3.0/")))


if __name__ == "__main__":
    unittest.main()
