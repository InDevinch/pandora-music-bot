"""Assemble one audio album, caching file IDs for historical channel posts."""
import asyncio
import shutil
import tempfile
from pathlib import Path

from aiogram.types import InputMediaAudio
from aiogram.types import FSInputFile


async def send_discoveries(bot, store, catalog, owner_id, candidates, title, limit=5, progress=None):
    """Prepare automatically, then upload once as an album; cache only successful sends."""
    media, picked = [], []
    with tempfile.TemporaryDirectory(prefix='pandora-discover-') as directory:
        for candidate in candidates:
            if progress: await progress(f'Готую аудіо {len(media)+1}/{limit} · {candidate.artist} — {candidate.title}')
            key = candidate.source + ':' + candidate.id
            cached = store.media_file(key)
            try:
                if cached:
                    item = InputMediaAudio(media=cached['file_id'], title=cached['title'], performer=cached['artist'])
                else:
                    async with catalog.prepare(candidate) as (path, track):
                        destination = Path(directory) / (str(len(media)) + path.suffix)
                        shutil.copyfile(path, destination)
                        if sum(p.stat().st_size for p in Path(directory).iterdir()) > 128*1024*1024:
                            destination.unlink()
                            continue
                        item = InputMediaAudio(media=FSInputFile(destination), title=track.title, performer=track.artist, duration=track.duration)
                if not media:
                    item = item.model_copy(update={'caption':title})
                media.append(item)
                picked.append(candidate)
            except Exception:
                continue
            if len(media) >= limit:
                break
        if not media:
            return []
        if progress: await progress(f'Надсилаю альбом · {len(media)} треків…')
        if len(media) == 1:
            item = media[0]
            sent = [await bot.send_audio(owner_id, item.media, title=item.title, performer=item.performer, caption=item.caption)]
        else:
            sent = await bot.send_media_group(owner_id, media)
        for candidate, message in zip(picked, sent):
            audio = message.audio
            store.remember_recommendation(candidate, audio)
            store.cache_media(candidate.source+':'+candidate.id, audio.file_id,
                audio.title or candidate.title, audio.performer or candidate.artist, audio.duration)
        return sent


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
        sent=[await bot.send_audio(owner_id, item.media, title=item.title,
            performer=item.performer, caption=item.caption)]
    elif media:
        sent=await bot.send_media_group(owner_id, media)
    else:
        return []
    store.note_delivery([row['key'] for row in rows])
    return sent
