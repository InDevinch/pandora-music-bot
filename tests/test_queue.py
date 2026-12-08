import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import SendAudio
from pandora.store import Store
from pandora.publishing import publish_queue


class QueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/'db'
        self.store=Store(self.path)
        self.next_id=100
        async def send(**kwargs):
            self.next_id+=1
            return SimpleNamespace(message_id=self.next_id,audio=SimpleNamespace(file_id=kwargs['audio']))
        self.bot=SimpleNamespace(send_audio=AsyncMock(side_effect=send))

    async def asyncTearDown(self):
        self.store.close();self.tmp.cleanup()

    def add(self,key):
        ident=self.store.add_draft(42,key,'file-'+key,key,'Artist',60)
        self.assertTrue(self.store.enqueue(ident,42))
        return ident

    async def test_reorder_and_selection_persist_and_partial_publication_keeps_remaining(self):
        first,second,third=[self.add(k) for k in ('one','two','three')]
        self.assertTrue(self.store.move_queued(third,42,-1))
        self.assertEqual([r['id'] for r in self.store.queued(42)],[first,third,second])
        self.assertFalse(self.store.move_queued(first,99,1))
        self.store.select_queued(third,42)
        self.store.close();self.store=Store(self.path)
        self.assertEqual(self.store.selected_queue(42),{third})
        progress=AsyncMock(side_effect=RuntimeError('status unavailable'))
        self.assertEqual(await publish_queue(self.bot,self.store,-100123,42,[third],pause=0,progress=progress),(1,'done'))
        self.assertEqual([r['id'] for r in self.store.queued(42)],[first,second])
        self.assertEqual(self.store.selected_queue(42),set())

    async def test_queue_survives_expiry_restart_and_publishes_snapshot_once_in_order(self):
        ids=[self.add('one'),self.add('two')]
        self.store.db.execute('UPDATE drafts SET expires=?',(int(time.time())-100,));self.store.db.commit()
        self.store.close();self.store=Store(self.path)
        self.assertEqual([r['id'] for r in self.store.queued(42)],ids)
        later=self.add('later')
        self.assertEqual(await publish_queue(self.bot,self.store,-100123,42,ids,pause=0),(2,'done'))
        self.assertEqual([c.kwargs['audio'] for c in self.bot.send_audio.call_args_list],['file-one','file-two'])
        self.assertEqual([r['id'] for r in self.store.queued(42)],[later])
        await publish_queue(self.bot,self.store,-100123,42,ids,pause=0)
        self.assertEqual(self.bot.send_audio.await_count,2)

    async def test_duplicate_foreign_and_removed_items_cannot_enter_or_publish(self):
        first=self.add('one')
        second=self.store.add_draft(42,'one','file-one','one','Artist',60)
        self.assertFalse(self.store.enqueue(first,42))
        self.assertFalse(self.store.enqueue(second,42))
        other=self.store.add_draft(42,'other','file-other','other','Artist',60)
        self.assertFalse(self.store.enqueue(other,99))
        self.assertFalse(self.store.dequeue(first,99))
        self.store.select_queued(first,42)
        self.assertTrue(self.store.dequeue(first,42))
        self.assertNotIn(first,self.store.selected_queue(42))
        await publish_queue(self.bot,self.store,-100123,42,[first],pause=0)
        self.bot.send_audio.assert_not_awaited()

    async def test_ambiguous_send_stops_and_requires_resolution_without_retry(self):
        ids=[self.add('one'),self.add('two')]
        self.bot.send_audio.side_effect=TimeoutError()
        self.assertEqual(await publish_queue(self.bot,self.store,-100123,42,ids,pause=0),(0,'uncertain'))
        self.assertEqual([r['state'] for r in self.store.queued(42)],['uncertain','queued'])
        await publish_queue(self.bot,self.store,-100123,42,[ids[0]],pause=0)
        self.bot.send_audio.assert_awaited_once()
        self.assertTrue(self.store.resolve(ids[0],42,False))
        self.assertEqual(self.store.draft(ids[0],42)['state'],'queued')

    async def test_explicit_rejection_keeps_current_and_remaining_in_queue(self):
        ids=[self.add('one'),self.add('two')]
        self.bot.send_audio.side_effect=TelegramBadRequest(method=SendAudio(chat_id=-100123,audio='file'),message='rejected')
        self.assertEqual(await publish_queue(self.bot,self.store,-100123,42,ids,pause=0),(0,'rejected'))
        self.assertEqual([r['state'] for r in self.store.queued(42)],['queued','queued'])

    async def test_rate_limit_waits_then_finishes_without_skipping_or_duplicate_accepted_posts(self):
        ids=[self.add('one'),self.add('two')]
        original=self.bot.send_audio.side_effect
        accepted=[]
        async def limited(**kwargs):
            if self.bot.send_audio.await_count==1:
                raise TelegramRetryAfter(method=SendAudio(chat_id=-100123,audio='file'),message='wait',retry_after=2)
            accepted.append(kwargs['audio'])
            return await original(**kwargs)
        self.bot.send_audio.side_effect=limited
        with patch('pandora.publishing.asyncio.sleep',new=AsyncMock()) as sleep:
            self.assertEqual(await publish_queue(self.bot,self.store,-100123,42,ids,pause=0),(2,'done'))
            self.assertTrue(any(call.args[0]>=2 for call in sleep.call_args_list))
        self.assertEqual(accepted,['file-one','file-two'])
        self.assertEqual(self.store.queued(42),[])
