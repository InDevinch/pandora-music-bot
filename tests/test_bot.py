import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.types import Message, Update

from pandora.bot import create_dispatcher
from pandora.config import Config
from pandora.store import Store


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        if False:
            yield b""

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if method.__api_method__ in {"answerCallbackQuery", "editMessageReplyMarkup"}:
            return True
        return Message.model_validate({
            "message_id": len(self.calls) + 100, "date": datetime.now(timezone.utc),
            "chat": {"id": method.chat_id, "type": "channel" if method.chat_id < 0 else "private"},
            "text": getattr(method, "text", None),
            "audio": {"file_id": "file-id", "file_unique_id": "unique", "duration": 60,
                      "title": "Song", "performer": "Artist"} if method.__api_method__ == "sendAudio" else None,
        }, context={"bot": bot})


class BotFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "db.sqlite")
        self.session = FakeSession()
        token = "123456" + ":" + "TEST_ONLY_NOT_A_REAL_BOT_TOKEN_1234"
        self.bot = Bot(token, session=self.session)
        self.config = Config(token, 42, -10012345, Path("unused"))
        self.dp = create_dispatcher(self.bot, self.config, self.store)
        self.next_update = 1

    async def asyncTearDown(self):
        await self.bot.session.close()
        self.store.close()
        self.tmp.cleanup()

    def message(self, owner=42):
        return {"message_id": 5, "date": datetime.now(timezone.utc),
                "chat": {"id": owner, "type": "private"},
                "from": {"id": owner, "is_bot": False, "first_name": "Owner"},
                "audio": {"file_id": "file-id", "file_unique_id": "unique", "duration": 60,
                          "title": "Song", "performer": "Artist"}}

    async def feed(self, **data):
        update = Update.model_validate({"update_id": self.next_update, **data})
        self.next_update += 1
        await self.dp.feed_update(self.bot, update)

    def publications(self):
        return [m for m in self.session.calls if m.__api_method__ == "sendAudio" and m.chat_id < 0]

    async def test_audio_requires_confirmation_and_button_replay_does_not_duplicate(self):
        await self.feed(message=self.message())
        self.assertEqual(self.publications(), [])
        prompt = self.session.calls[-1]
        data = prompt.reply_markup.inline_keyboard[0][0].callback_data
        callback = {"id": "click1", "from": {"id": 42, "is_bot": False, "first_name": "Owner"},
                    "chat_instance": "instance", "data": data,
                    "message": {"message_id": 101, "date": datetime.now(timezone.utc),
                                "chat": {"id": 42, "type": "private"}, "text": "Confirm"}}
        await self.feed(callback_query=callback)
        callback["id"] = "click2"
        await self.feed(callback_query=callback)
        self.assertEqual(len(self.publications()), 1)
        self.assertEqual(self.store.count(), 1)
        self.assertIsNone(self.publications()[0].caption)

    async def test_forward_from_own_channel_indexes_without_reposting(self):
        message = self.message()
        message["forward_origin"] = {"type": "channel", "date": datetime.now(timezone.utc),
                                     "chat": {"id": -10012345, "type": "channel", "title": "Pandora"},
                                     "message_id": 50}
        await self.feed(message=message)
        self.assertEqual(self.publications(), [])
        self.assertEqual(self.store.count(), 1)
        self.assertEqual(self.store.search("Song")[0]["channel_message_id"], 50)

    async def test_stranger_cannot_create_draft_or_trigger_outbound_requests(self):
        await self.feed(message=self.message(owner=99))
        self.assertEqual(self.session.calls, [])
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM drafts").fetchone()[0], 0)
