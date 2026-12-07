"""Explicitly send five new recommendations to the configured owner's private chat."""
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from aiogram import Bot
from aiogram.types import Update
from pandora.bot import create_dispatcher
from pandora.config import Config
from pandora.store import Store


async def main():
    config=Config.load()
    store=Store(config.database,recover=False)
    try:
        seed=store.search(sys.argv[1] if len(sys.argv)>1 else 'No Doubt')[0]
        async with Bot(config.token) as bot:
            bot.send_media_group=AsyncMock(wraps=bot.send_media_group)
            dp=create_dispatcher(bot,config,store)
            chat={'id':config.owner_id,'type':'private'}
            update=Update.model_validate({'update_id':0,'message':{'message_id':1,
                'date':datetime.now(timezone.utc),'chat':chat,
                'from':{'id':config.owner_id,'is_bot':False,'first_name':'Owner'},
                'text':'/discover','entities':[{'type':'bot_command','offset':0,'length':9}],
                'reply_to_message':{'message_id':2,'date':datetime.now(timezone.utc),'chat':chat,
                    'audio':{'file_id':'metadata-only','file_unique_id':'metadata-only','duration':seed['duration'],
                        'title':seed['title'],'performer':seed['artist']}}}})
            await dp.feed_update(bot,update)
            print(json.dumps({'private_albums':bot.send_media_group.await_count,
                'tracks':len(bot.send_media_group.call_args.args[1]) if bot.send_media_group.await_count else 0}))
    finally:
        store.close()


if __name__=='__main__':
    asyncio.run(main())
