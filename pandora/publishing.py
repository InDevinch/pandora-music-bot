from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter


async def publish(bot, store, channel_id, ident, owner):
    draft = store.draft(ident, owner)
    if not draft or not store.claim(ident, owner):
        return "inactive"
    try:
        sent = await bot.send_audio(
            chat_id=channel_id, audio=draft["file_id"],
            title=draft["title"], performer=draft["artist"],
            caption=draft["attribution"] or None,
        )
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
