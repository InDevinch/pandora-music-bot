import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pandora.playlists import send_playlist
from pandora.store import Store


class PlaylistTests(unittest.IsolatedAsyncioTestCase):
    async def test_imported_tracks_become_one_album_and_next_send_needs_no_forwarding(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'test.db')
            try:
                for index in range(3):
                    store.record(str(index), '', f'Song {index}', 'Artist', 60, 50+index)
                bot = SimpleNamespace(forward_message=AsyncMock(side_effect=[
                    SimpleNamespace(message_id=100+i, audio=SimpleNamespace(file_id=f'file-{i}'))
                    for i in range(3)]), delete_message=AsyncMock(), send_media_group=AsyncMock())
                await send_playlist(bot, store, 42, -100123, store.all_tracks(), 'Мій мікс', pause=0)
                self.assertEqual(bot.send_media_group.await_count, 1)
                media = bot.send_media_group.call_args.args[1]
                self.assertEqual(len(media), 3)
                self.assertEqual(media[0].caption, 'Мій мікс')
                self.assertEqual([c.args[1] for c in bot.delete_message.call_args_list], [100,101,102])
                bot.forward_message.reset_mock()
                await send_playlist(bot, store, 42, -100123, store.all_tracks(), 'Ще раз', pause=0)
                bot.forward_message.assert_not_awaited()
                self.assertEqual(bot.send_media_group.await_count, 2)
            finally:
                store.close()

    async def test_non_audio_post_is_cleaned_up_without_publishing_album(self):
        bot = SimpleNamespace(forward_message=AsyncMock(return_value=SimpleNamespace(message_id=99, audio=None)),
            delete_message=AsyncMock(), send_media_group=AsyncMock())
        with self.assertRaises(ValueError):
            await send_playlist(bot, None, 42, -100123,
                [{'file_id':'', 'channel_message_id':50}], 'Мікс', pause=0)
        bot.delete_message.assert_awaited_once_with(42,99)
        bot.send_media_group.assert_not_awaited()
