"""Explicit private-owner smoke test. Never publishes in the channel."""
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from aiogram import Bot
from aiogram.types import Update
from pandora.config import Config
from pandora.bot import create_dispatcher
from pandora.store import Store


async def main():
    config=Config.load()
    store=Store(config.database,recover=False)
    try:
        async with Bot(config.token) as bot:
            bot.copy_message=AsyncMock(wraps=bot.copy_message)
            bot.send_audio=AsyncMock(wraps=bot.send_audio)
            bot.send_media_group=AsyncMock(wraps=bot.send_media_group)
            bot.forward_message=AsyncMock(wraps=bot.forward_message)
            bot.delete_message=AsyncMock(wraps=bot.delete_message)
            dp=create_dispatcher(bot,config,store)
            update=Update.model_validate({'update_id':0,'message':{'message_id':1,
                'date':datetime.now(timezone.utc),'chat':{'id':config.owner_id,'type':'private'},
                'from':{'id':config.owner_id,'is_bot':False,'first_name':'Owner'},
                'text':'/mix','entities':[{'type':'bot_command','offset':0,'length':4}]}})
            await dp.feed_update(bot,update)
            print(json.dumps({'private_audio_copies':bot.copy_message.await_count,
                'private_audio_sends':bot.send_audio.await_count,'private_albums':bot.send_media_group.await_count,
                'temporary_forwards':bot.forward_message.await_count,'temporary_deleted':bot.delete_message.await_count,
                'album_tracks':len(bot.send_media_group.call_args.args[1]) if bot.send_media_group.await_count else 0}))
    finally:
        store.close()


if __name__ == '__main__':
    asyncio.run(main())
