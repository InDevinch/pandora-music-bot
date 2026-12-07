"""Assemble one audio album, caching file IDs for historical channel posts."""
import asyncio

from aiogram.types import InputMediaAudio


async def send_playlist(bot, store, owner_id, channel_id, rows, title, pause=1.05):
    media = []
    for row in rows:
        file_id = row['file_id']
        if not file_id:
            forwarded = await bot.forward_message(owner_id, channel_id,
                row['channel_message_id'], disable_notification=True)
            try:
                if not forwarded.audio:
                    raise ValueError('Channel post is no longer audio')
                file_id = forwarded.audio.file_id
                store.db.execute('UPDATE tracks SET file_id=? WHERE key=?', (file_id, row['key']))
                store.db.commit()
            finally:
                # Delete only the temporary message just created by this operation.
                await bot.delete_message(owner_id, forwarded.message_id)
            await asyncio.sleep(pause)
        caption = row['attribution'] or None
        if not media:
            caption = title + ("\n" + caption if caption else "")
        media.append(InputMediaAudio(media=file_id, title=row['title'],
            performer=row['artist'], caption=caption))
    if len(media) == 1:
        item = media[0]
        return [await bot.send_audio(owner_id, item.media, title=item.title,
            performer=item.performer, caption=item.caption)]
    if media:
        return await bot.send_media_group(owner_id, media)
    return []
