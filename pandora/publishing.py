from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
import asyncio


async def publish(bot, store, channel_id, ident, owner, wait_rate_limit=False):
    draft = store.draft(ident, owner)
    if not draft or not store.claim(ident, owner):
        return "inactive"
    try:
        for attempt in range(4):
            try:
                sent = await bot.send_audio(
                    chat_id=channel_id, audio=draft["file_id"],
                    title=draft["title"], performer=draft["artist"],
                    caption=draft["attribution"] or None,
                )
                break
            except TelegramRetryAfter as limited:
                # Telegram explicitly rejected this attempt; unlike a timeout it is safe to retry.
                if not wait_rate_limit or attempt==3 or limited.retry_after>120:
                    raise
                await asyncio.sleep(max(0,limited.retry_after)+0.5)
    except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter):
        # Explicit Telegram rejection: publication did not succeed and can be retried.
        store.state(ident, "pending")
        return "rejected"
    except Exception:
        # A timeout may occur AFTER a successful post. Require manual inspection.
        store.state(ident, "uncertain")
        return "uncertain"
    try:
        audio = sent.audio
        store.record(draft["key"], audio.file_id, draft["title"], draft["artist"],
                     draft["duration"], sent.message_id, draft["mood"], draft["attribution"])
        store.state(ident, "published")
    except Exception:
        store.state(ident, "uncertain")
        return "uncertain"
    return "published"


async def publish_queue(bot, store, channel_id, owner, ids, pause=3.1, progress=None):
    """Only the reviewed snapshot; stop on failure, never retry ambiguous sends."""
    sent = 0
    for ident in ids:
        draft = store.draft(ident, owner)
        if not draft or draft['state'] != 'queued':
            continue
        result = await publish(bot, store, channel_id, ident, owner, wait_rate_limit=True)
        if result == 'published':
            sent += 1
            store.finish_queue_item(ident, owner)
        elif result == 'inactive' and store.contains(draft['key']):
            store.state(ident, 'cancelled')
            store.finish_queue_item(ident, owner)
        else:
            store.requeue_rejected(ident, owner)
            return sent, result
        if progress:
            try:
                await progress(sent,len(ids))
            except Exception:
                pass  # A failed status update must not repeat or stop accepted posts.
        await asyncio.sleep(pause)
    return sent, 'done'
