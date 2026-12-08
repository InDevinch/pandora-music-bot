import tempfile
import asyncio
import unittest
from datetime import datetime, timezone
from pathlib import Path
from dataclasses import replace
from unittest.mock import AsyncMock, patch
from contextlib import asynccontextmanager

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.types import Message, Update

from pandora.bot import create_dispatcher
from pandora.config import Config
from pandora.store import Store
from pandora.media import Candidate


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
        self.config = Config(token, 42, -10012345, Path("unused"), music_sources=())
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

    async def test_search_cancel_button_stops_worker_without_publishing(self):
        started=asyncio.Event();closed=asyncio.Event()
        async def long_search(*args,**kwargs):
            started.set()
            try: await asyncio.Event().wait()
            finally: closed.set()
        message=self.message();message.pop('audio');message['text']='An actual song'
        with patch('pandora.bot.MediaCatalog.search',new=long_search):
            task=asyncio.create_task(self.feed(message=message))
            await asyncio.wait_for(started.wait(),2)
            cancel=next(button.callback_data for call in self.session.calls if getattr(call,'reply_markup',None)
                for row in call.reply_markup.inline_keyboard for button in row if button.callback_data.startswith('workcancel:'))
            await self.feed(callback_query={'id':'cancel-work','from':{'id':42,'is_bot':False,'first_name':'Owner'},
                'chat_instance':'instance','data':cancel,'message':{'message_id':50,
                    'date':datetime.now(timezone.utc),'chat':{'id':42,'type':'private'},'text':'Searching'}})
            await asyncio.wait_for(task,2)
        self.assertTrue(closed.is_set())
        self.assertEqual(self.publications(),[])

    async def test_conversational_discovery_uses_replied_audio_and_requests_missing_seed(self):
        message=self.message();audio=self.message();message.pop('audio')
        message.update(text='Знайди схожі на цю',reply_to_message=audio)
        with patch('pandora.bot.Discovery.suggestions',new=AsyncMock(return_value=[])) as suggested:
            await self.feed(message=message)
            self.assertEqual(suggested.call_args.args[0],{'artist':'Artist','title':'Song'})
        message.pop('reply_to_message');message['text']='шось схоже'
        self.store.set_setting('last_audio_seed',None)
        await self.feed(message=message)
        self.assertIn('На яку пісню',self.session.calls[-1].text)
        self.assertEqual(self.publications(),[])

    async def test_more_button_retains_its_own_seed_across_dispatcher_restart(self):
        batch=self.store.save_batch({'artist':'Original','title':'Base'},[])
        self.store.set_setting('last_discovery_seed',{'artist':'Other','title':'Other'})
        self.dp=create_dispatcher(self.bot,self.config,self.store)
        with patch('pandora.bot.Discovery.suggestions',new=AsyncMock(return_value=[])) as suggested:
            await self.feed(callback_query={'id':'more','from':{'id':42,'is_bot':False,'first_name':'Owner'},
                'chat_instance':'instance','data':'more:'+batch,'message':{'message_id':50,
                    'date':datetime.now(timezone.utc),'chat':{'id':42,'type':'private'},'text':'Album'}})
            self.assertEqual(suggested.call_args.args[0],{'artist':'Original','title':'Base'})

    async def test_queue_button_saves_without_posting_and_batch_button_posts_separately(self):
        ids=[self.store.add_draft(42,str(i),'file-'+str(i),'Song '+str(i),'Artist',60) for i in range(2)]
        def callback(data):
            return {'id':'click'+str(self.next_update),'from':{'id':42,'is_bot':False,'first_name':'Owner'},
                'chat_instance':'instance','data':data,'message':{'message_id':50,'date':datetime.now(timezone.utc),
                    'chat':{'id':42,'type':'private'},'text':'Music'}}
        for ident in ids: await self.feed(callback_query=callback('q:'+ident))
        self.assertEqual(self.publications(),[])
        self.dp=create_dispatcher(self.bot,self.config,self.store)
        message=self.message();message.pop('audio');message['text']='📥 Черга'
        await self.feed(message=message)
        data=self.session.calls[-1].reply_markup.inline_keyboard[0][0].callback_data
        self.assertTrue(data.startswith('sendq:'))
        with patch('pandora.publishing.asyncio.sleep',new=AsyncMock()):
            await self.feed(callback_query=callback(data))
            await self.feed(callback_query=callback(data))
        self.assertEqual(len(self.publications()),2)
        self.assertEqual(self.store.queued(42),[])
        self.assertFalse(any(c.__api_method__=='sendMediaGroup' for c in self.session.calls))

    async def test_menu_is_persistent_and_navigation_does_not_become_seed_query(self):
        message=self.message();message.pop('audio');message.update(text='/menu',entities=[{'type':'bot_command','offset':0,'length':5}])
        await self.feed(message=message)
        menu=self.session.calls[-1].reply_markup
        self.assertTrue(menu.is_persistent)
        self.assertEqual(len(menu.keyboard),4)
        message.pop('entities');message['text']='✨ Нові пісні'
        await self.feed(message=message)
        self.assertIn('Напиши назву',self.session.calls[-1].text)
        message['text']='🔎 Пошук'
        with patch('pandora.bot.Discovery.suggestions',new=AsyncMock()) as discover:
            await self.feed(message=message)
            discover.assert_not_awaited()
        self.assertIn('Що знайдемо',self.session.calls[-1].text)

    async def test_discover_waits_for_query_without_dumping_library(self):
        message = self.message(); message.pop('audio')
        message.update(text='/discover', entities=[{'type':'bot_command','offset':0,'length':9}])
        await self.feed(message=message)
        self.assertIn('Напиши назву', self.session.calls[-1].text)
        self.assertIsNone(self.session.calls[-1].reply_markup)
        self.store.record('seed','seed-file','Rare Song','Artist',60,50)
        message.pop('entities'); message['text']='Rare Song'
        with patch('pandora.bot.Discovery.suggestions',new=AsyncMock(return_value=[])) as suggested:
            await self.feed(message=message)
            self.assertEqual(suggested.call_args.args[0]['title'],'Rare Song')
        self.assertEqual(self.publications(), [])

    async def test_reply_discover_uses_audio_and_sends_batch_without_song_selection(self):
        message = self.message(); audio_message=self.message()
        message.pop('audio'); message.update(text='/discover', reply_to_message=audio_message,
            entities=[{'type':'bot_command','offset':0,'length':9}])
        sent = Message.model_validate(audio_message,context={'bot':self.bot})
        with (patch('pandora.bot.Discovery.suggestions',new=AsyncMock(return_value=[Candidate('youtube','test','New Song','New Artist',60,'')])) as suggested,
              patch('pandora.bot.send_discoveries',new=AsyncMock(return_value=[sent])) as batch):
            await self.feed(message=message)
            self.assertEqual(suggested.call_args.args[0],{'artist':'Artist','title':'Song'})
            batch.assert_awaited_once()
        self.assertEqual(self.publications(), [])
        self.assertTrue(self.session.calls[-1].reply_markup.inline_keyboard[0][0].callback_data.startswith('q:'))

    async def test_uploaded_seed_does_not_create_publication_draft_while_waiting(self):
        command=self.message(); command.pop('audio')
        command.update(text='/vibe',entities=[{'type':'bot_command','offset':0,'length':5}])
        await self.feed(message=command)
        with patch('pandora.bot.Discovery.vibe_mix',new=AsyncMock(return_value=[])) as mixed:
            await self.feed(message=self.message())
            mixed.assert_awaited_once_with({'artist':'Artist','title':'Song'})
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM drafts').fetchone()[0],0)

    async def test_pinned_audio_is_favorite_and_foreign_channel_is_ignored(self):
        pinned=self.message(); pinned['chat']={'id':-10012345,'type':'channel','title':'Pandora'}
        event={k:v for k,v in pinned.items() if k!='audio'};event['pinned_message']=pinned
        await self.feed(channel_post=event)
        self.assertEqual(len(self.store.favorites()),1)

        event['chat']={'id':-10099999,'type':'channel','title':'Other'}
        event['pinned_message']['message_id']=99
        await self.feed(channel_post=event)
        self.assertEqual(len(self.store.favorites()),1)

    async def test_confirming_one_recommendation_keeps_other_album_buttons(self):
        first=self.store.add_draft(42,'first','file-first','First','Artist',60)
        second=self.store.add_draft(42,'second','file-second','Second','Artist',60)
        rows=[[{'text':'First','callback_data':'yes:'+first},{'text':'Skip','callback_data':'no:'+first}],
              [{'text':'Second','callback_data':'yes:'+second},{'text':'Skip','callback_data':'no:'+second}]]
        await self.feed(callback_query={'id':'album-confirm','from':{'id':42,'is_bot':False,'first_name':'Owner'},
            'chat_instance':'instance','data':'yes:'+first,
            'message':{'message_id':99,'date':datetime.now(timezone.utc),'chat':{'id':42,'type':'private'},
                'text':'New music','reply_markup':{'inline_keyboard':rows}}})
        edit=self.session.calls[-1]
        self.assertEqual(edit.reply_markup.inline_keyboard[0][0].callback_data,'yes:'+second)
        self.assertEqual(len(edit.reply_markup.inline_keyboard),1)

    async def test_audio_requires_confirmation_and_button_replay_does_not_duplicate(self):
        await self.feed(message=self.message())
        self.assertEqual(self.publications(), [])
        data = next(button.callback_data for call in self.session.calls if getattr(call,'reply_markup',None) for row in call.reply_markup.inline_keyboard for button in row if button.callback_data.startswith('yes:'))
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

    async def test_video_link_is_recognized_without_command_and_never_auto_published(self):
        self.config = replace(self.config, audd_token="test-only")
        self.dp = create_dispatcher(self.bot, self.config, self.store)
        self.store.record("existing", "file-id", "Song", "Artist", 60, 50)
        message = self.message()
        message.pop("audio")
        message["text"] = "https://youtu.be/AbCdEf12345?si=tracking"
        data = {"status": "success", "result": [{"songs": [{"artist": "Artist", "title": "Song", "score": 95}]}]}
        with patch("pandora.recognition.AudD._request", new=AsyncMock(return_value=data)) as request:
            await self.feed(message=message)
            request.assert_awaited_once_with("https://www.youtube.com/watch?v=AbCdEf12345")
        self.assertEqual(self.publications(), [])
        texts = [getattr(call, "text", "") or "" for call in self.session.calls]
        self.assertTrue(any("Artist — Song" in text for text in texts))
        self.assertTrue(any(getattr(call, "reply_markup", None) for call in self.session.calls))

    async def test_missing_recognition_key_uses_keyless_recognition(self):
        message = self.message()
        message.pop("audio")
        message["text"] = "https://youtu.be/AbCdEf12345"
        with patch("pandora.recognition.AutoRecognition._identify", new=AsyncMock(return_value=[])) as request:
            await self.feed(message=message)
            request.assert_awaited_once()
        self.assertIn("Не впізнав", self.session.calls[-1].text)
        self.assertEqual(self.publications(), [])

    async def test_stranger_link_does_not_spend_recognition_credits(self):
        self.config = replace(self.config, audd_token="test-only")
        self.dp = create_dispatcher(self.bot, self.config, self.store)
        message = self.message(owner=99)
        message.pop("audio")
        message["text"] = "https://youtu.be/AbCdEf12345"
        with patch("pandora.recognition.AudD._request", new=AsyncMock()) as request:
            await self.feed(message=message)
            request.assert_not_awaited()
        self.assertEqual(self.session.calls, [])

    async def test_multi_source_selection_uploads_to_owner_without_publishing(self):
        self.config = replace(self.config, music_sources=("youtube",))
        self.dp = create_dispatcher(self.bot, self.config, self.store)
        track = Candidate("youtube", "AbCdEf12345", "Song", "Artist", 60,
                          "https://www.youtube.com/watch?v=AbCdEf12345")
        message = self.message()
        message.pop("audio")
        message["text"] = "Artist Song"
        path = Path(self.tmp.name) / "preview.mp3"
        path.write_bytes(b"test-only")
        @asynccontextmanager
        async def prepared(catalog, candidate):
            self.assertEqual(candidate, track)
            yield path, track
        with (patch("pandora.bot.MediaCatalog.search", new=AsyncMock(return_value=([track], []))),
              patch("pandora.bot.MediaCatalog.prepare", new=prepared)):
            await self.feed(message=message)
            data = self.session.calls[-1].reply_markup.inline_keyboard[0][0].callback_data
            await self.feed(callback_query={
                "id": "preview", "from": {"id": 42, "is_bot": False, "first_name": "Owner"},
                "chat_instance": "instance", "data": data,
                "message": {"message_id": 101, "date": datetime.now(timezone.utc),
                            "chat": {"id": 42, "type": "private"}, "text": "Choose"}})
            with patch("pandora.bot.MediaCatalog.prepare", side_effect=AssertionError("cached audio must not download")):
                await self.feed(callback_query={
                    "id": "cached-preview", "from": {"id": 42, "is_bot": False, "first_name": "Owner"},
                    "chat_instance": "instance", "data": data,
                    "message": {"message_id": 101, "date": datetime.now(timezone.utc),
                                "chat": {"id": 42, "type": "private"}, "text": "Choose"}})
        self.assertEqual(self.publications(), [])
        previews = [call for call in self.session.calls if call.__api_method__ == "sendAudio"]
        self.assertEqual(len(previews), 2)
        self.assertEqual(previews[1].audio, "file-id")
        self.assertEqual(previews[0].chat_id, 42)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM drafts").fetchone()[0], 2)

    async def test_direct_youtube_audio_does_not_require_recognition_key(self):
        self.config = replace(self.config, music_sources=("youtube",))
        self.dp = create_dispatcher(self.bot, self.config, self.store)
        track = Candidate("youtube", "AbCdEf12345", "Song", "Artist", 60,
                          "https://www.youtube.com/watch?v=AbCdEf12345")
        message = self.message()
        message.pop("audio")
        message["text"] = "https://youtu.be/AbCdEf12345"
        with patch("pandora.bot.MediaCatalog.resolve", new=AsyncMock(return_value=track)) as resolve:
            await self.feed(message=message)
            resolve.assert_awaited_once_with("youtube", track.url)
        self.assertIn("аудіо самого запису", self.session.calls[-1].text)
        self.assertEqual(self.publications(), [])
