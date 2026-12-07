import asyncio
import logging
import re
import secrets
import time

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import BotCommand, CallbackQuery, FSInputFile, InputMediaAudio, InlineKeyboardButton, InlineKeyboardMarkup, Message, MessageOriginChannel, Update

from .config import Config
from .discovery import Discovery, clean_title
from .media import MediaBusy, MediaCatalog, SOURCES, audius_url, soundcloud_url
from .providers import Jamendo
from .publishing import publish
from .playlists import send_playlist
from .recognition import AutoRecognition, RecognitionQuotaReached, RecognitionUnavailable, video_url
from .store import MOODS, Store


def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=data) for text, data in row]
        for row in rows
    ])


class OwnerOnly(BaseMiddleware):
    def __init__(self, config):
        self.config = config

    async def __call__(self, handler, event: Update, data):
        post = event.channel_post or event.edited_channel_post
        if post:
            if post.chat.id == self.config.channel_id and post.chat.type == "channel":
                return await handler(event, data)
            return
        message = event.message
        callback = event.callback_query
        if callback:
            message = callback.message
            user = callback.from_user
        else:
            user = message.from_user if message else None
        if (not message or not user or user.id != self.config.owner_id
                or message.chat.type != "private" or message.chat.id != self.config.owner_id):
            # Do not reveal owner, channel, filenames or configuration to strangers.
            return
        return await handler(event, data)


def create_dispatcher(bot: Bot, config: Config, store: Store) -> Dispatcher:
    dp, router = Dispatcher(), Router()
    dp.update.outer_middleware(OwnerOnly(config))
    dp.include_router(router)
    provider = Jamendo(config.jamendo_client_id)
    catalog = MediaCatalog(config.music_sources)
    recognition = AutoRecognition(config.audd_token, store, config.audd_daily_limit, catalog)
    discovery = Discovery(store)
    recognition_busy = False
    choices = {}
    last_search = 0.0
    mix_lock = asyncio.Lock()

    def remember(kind, value):
        now = time.monotonic()
        for key in list(choices):
            if choices[key][0] < now:
                del choices[key]
        while len(choices) >= 100:
            del choices[next(iter(choices))]
        key = secrets.token_urlsafe(10)
        choices[key] = (now + 900, kind, value)
        return key

    def confirmation(ident, mood=""):
        return keyboard([
            [("У канал", f"yes:{ident}"), ("Не те", f"no:{ident}")],
        ])

    async def stage(message, audio, attribution=""):
        key = f"tg:{audio.file_unique_id}"
        if store.contains(key):
            await message.answer("Уже є в колекції. Без дублів.")
            return
        ident = store.add_draft(config.owner_id, key, audio.file_id,
                                audio.title or audio.file_name or "Без назви",
                                audio.performer or "Невідомий виконавець", audio.duration, attribution)
        await message.answer("Послухай. Той самий?",
                             reply_markup=confirmation(ident))

    @router.message(CommandStart())
    @router.message(Command("help"))
    async def welcome(message: Message):
        await message.answer(
            "Pandora на зв’язку.\n\n"
            "Скинь аудіо — послухаєш і підтвердиш. У канал піде лише після «У канал».\n"
            "Напиши назву — пошукаю у своїй колекції, YouTube, SoundCloud та Audius.\n\n"
            "Скинь посилання TikTok або YouTube — спробую впізнати трек зі звуку.\n\n"
            "/mix — 10 треків із каналу\n/vibe — схожий вайб із колекції\n/discover — нові схожі пісні\n/status — стан підключення\n/cancel — скасувати через кнопку «Не те» під треком\n\n"
            "/resolve — перевірити неоднозначні публікації\n\n"
            "Вибираєш запис — готую аудіо. У канал лише після твого підтвердження."
        )

    @router.message(Command("status"))
    async def status(message: Message):
        try:
            me = await bot.get_me()
            member = await bot.get_chat_member(config.channel_id, me.id)
            ready = member.status == "administrator" and bool(member.can_post_messages)
        except Exception:
            ready = False
        await message.answer(
            f"Канал: {'готовий' if ready else 'перевір права адміністратора'}\n"
            f"У колекції: {store.count()}\n"
            f"Jamendo: {'підключено' if config.jamendo_client_id else 'не підключено'}\n"
            f"Джерела пошуку: {', '.join(SOURCES[s] for s in config.music_sources) or 'лише колекція'}\n"
            f"Розпізнавання: {'AudD + Shazam' if config.audd_token else 'Shazam, без окремого ключа'}\n"
            "Мікси беруть каталог каналу. Ручні настрої не обов’язкові."
        )

    @router.message(Command("cancel"))
    async def cancel_help(message: Message):
        await message.answer("Натисни «Не те» під потрібним треком. Підтвердження діє 24 години.")

    @router.message(Command("resolve"))
    async def unresolved(message: Message):
        rows = store.uncertain(config.owner_id)
        if not rows:
            await message.answer("Неоднозначних публікацій немає.")
        for row in rows:
            await message.answer(f"{row['artist']} — {row['title']}\nСпочатку перевір канал. Цей трек там є?",
                                 reply_markup=keyboard([[("Пост є", f"r:{row['id']}:yes"),
                                                         ("Поста немає", f"r:{row['id']}:no")]]))

    @router.callback_query(F.data.startswith("r:"))
    async def resolve(callback: CallbackQuery):
        parts = callback.data.split(":")
        if len(parts) != 3 or parts[2] not in {"yes", "no"}:
            await callback.answer("Невідомий вибір.")
            return
        posted = parts[2] == "yes"
        if not store.resolve(parts[1], config.owner_id, posted):
            await callback.answer("Уже оброблено.")
            return
        await callback.answer("Збережено.")
        await callback.message.edit_reply_markup(reply_markup=None)
        if posted:
            await callback.message.answer("Зафіксував. Повторювати не буду.")
        else:
            await callback.message.answer("Тоді можна спробувати знову. Публікувати?",
                                          reply_markup=confirmation(parts[1]))

    async def play_mix(message, rows, title):
        if not rows:
            await message.answer("У каталозі поки немає цих треків. Спочатку імпортуй історію каналу.")
            return
        if mix_lock.locked():
            await message.answer("Збираю попередній мікс. Ще трохи.")
            return
        async with mix_lock:
            await message.answer(f"{title} · {len(rows)} треків. Збираю один аудіоальбом. Службові пересилання приберу автоматично.")
            try:
                await send_playlist(bot, store, config.owner_id, config.channel_id, rows, title)
            except Exception:
                await message.answer("Не вдалося зібрати альбом. Пост міг бути видалений або Telegram тимчасово обмежив запити. Спробуй інший /mix.")

    @router.message(Command("mix"))
    async def channel_mix(message: Message):
        await play_mix(message, store.mix("all"), "Мікс із твого каналу")

    @router.message(Command("vibe"))
    @router.message(Command("discover"))
    async def choose_seed(message: Message):
        parts = message.text.split(maxsplit=1)
        rows = store.search(parts[1], limit=15) if len(parts) > 1 else store.all_tracks()
        if not rows:
            await message.answer("Спочатку потрібна колекція каналу. Зараз у каталозі немає треків.")
            return
        action = "discover" if message.text.startswith("/discover") else "vibe"
        await message.answer("Від якого треку відштовхнемось? Настрої вручну не потрібні.",
                             reply_markup=keyboard([[(f"{r['artist']} — {r['title']}"[:100],
                                 f"seed:{remember(action, dict(r))}")] for r in rows[:15]]))

    @router.callback_query(F.data.startswith("seed:"))
    async def seed_choice(callback: CallbackQuery):
        choice = choices.get(callback.data.split(":", 1)[1])
        if not choice or choice[0] < time.monotonic() or choice[1] not in {"vibe", "discover"}:
            await callback.answer("Вибір застарів. Відкрий /vibe або /discover знову.")
            return
        await callback.answer("Добираю схоже.")
        seed = choice[2]
        await callback.message.answer(f"Відштовхуюсь від {seed['artist']} — {clean_title(seed['title'], seed['artist'])}.")
        try:
            if choice[1] == "vibe":
                rows = await discovery.vibe_mix(seed)
                if not rows:
                    await callback.message.answer("У колекції поки не знайшов схожого. /mix — загальний мікс, /discover — нові рекомендації.")
                    return
                await play_mix(callback.message, rows, "Схожий вайб із твоєї колекції")
            else:
                tracks = await discovery.suggestions(seed)
                if not tracks:
                    await callback.message.answer("Нових збігів поки немає. Спробуй інший трек-основу.")
                    return
                await callback.message.answer("Ось нові схожі пісні, яких немає в каталозі. Вибери, що послухати; у канал — лише після підтвердження.",
                    reply_markup=keyboard([[(f"{t.artist} — {t.title}"[:100], f"p:{remember('media', t)}")] for t in tracks]))
        except Exception:
            await callback.message.answer("Сервіс добірок зараз не відповідає. Звичайний /mix із каналу працює.")

    @router.callback_query(F.data.startswith("mix:"))
    async def mix(callback: CallbackQuery):
        mood = callback.data.split(":", 1)[1]
        if mood not in MOODS:
            await callback.answer("Невідомий настрій.")
            return
        await callback.answer()
        rows = store.mix(mood)
        if not rows:
            await callback.message.answer("Тут поки тихо. Додай трек із цим настроєм.")
            return
        await callback.message.answer(f"{MOODS[mood]}. До десяти треків із твоєї колекції.")
        for row in rows:
            await bot.send_audio(config.owner_id, row["file_id"], caption=row["attribution"] or None)
            await asyncio.sleep(1.1)

    @router.message(F.audio)
    async def incoming(message: Message):
        origin = message.forward_origin
        if isinstance(origin, MessageOriginChannel) and origin.chat.id == config.channel_id:
            audio = message.audio
            store.record(f"tg:{audio.file_unique_id}", audio.file_id,
                         audio.title or audio.file_name or "Без назви",
                         audio.performer or "Невідомий виконавець", audio.duration,
                         origin.message_id, attribution=message.caption or "")
            await message.answer("Додав у каталог. У каналі повторювати не буду. /vibe — схожі, /discover — нові.")
            return
        await stage(message, message.audio)

    @router.callback_query(F.data.startswith("tag:"))
    async def tag(callback: CallbackQuery):
        parts = callback.data.split(":")
        choice = choices.get(parts[1]) if len(parts) == 3 else None
        if not choice or choice[0] < time.monotonic() or choice[1] != "tag":
            await callback.answer("Вибір застарів. Перешли трек ще раз.")
            return
        if store.tag(choice[2], parts[2]):
            await callback.answer("Настрій збережено.")
        else:
            await callback.answer("Невідомий настрій.")

    @router.channel_post(F.audio)
    @router.edited_channel_post(F.audio)
    async def index_channel(message: Message):
        audio = message.audio
        store.record(f"tg:{audio.file_unique_id}", audio.file_id,
                     audio.title or audio.file_name or "Без назви",
                     audio.performer or "Невідомий виконавець", audio.duration, message.message_id,
                     attribution=message.caption or "")

    @router.callback_query(F.data.startswith("p:"))
    async def pick(callback: CallbackQuery):
        key = callback.data.split(":", 1)[1]
        choice = choices.get(key)
        if not choice or choice[0] < time.monotonic():
            await callback.answer("Пошук застарів. Напиши назву ще раз.")
            return
        await callback.answer("Дістаю трек.")
        _, kind, value = choice
        if kind == "library":
            if value['file_id']:
                await bot.send_audio(config.owner_id, value["file_id"], caption=value["attribution"] or None)
            elif value['channel_message_id']:
                await bot.copy_message(config.owner_id, config.channel_id, value['channel_message_id'])
            await callback.message.answer("Можна продовжити цей вайб:", reply_markup=keyboard([
                [("Із моєї колекції", f"seed:{remember('vibe', value)}"),
                 ("Нові схожі", f"seed:{remember('discover', value)}")]]))
            return
        if kind == "media":
            cached = store.media_file(value.source + ':' + value.id)
            if cached:
                sent = await bot.send_audio(config.owner_id, cached['file_id'], title=cached['title'], performer=cached['artist'])
                await stage(callback.message, sent.audio)
                return
            if catalog.download_lock.locked():
                await callback.message.answer("Ще готую попередній трек. Дай закінчити.")
                return
            try:
                await callback.message.answer("Готую аудіо. Після цього послухаєш і вирішиш.")
                async with catalog.prepare(value) as (path, track):
                    sent = await bot.send_audio(config.owner_id, FSInputFile(path, filename="track"+path.suffix),
                                                title=track.title, performer=track.artist, duration=track.duration)
                    store.cache_media(value.source+':'+value.id, sent.audio.file_id, track.title, track.artist, track.duration)
                await stage(callback.message, sent.audio)
            except MediaBusy:
                await callback.message.answer("Ще готую попередній трек. Дай закінчити.")
            except Exception:
                await callback.message.answer("Не вдалося отримати повний запис. Спробуй інший варіант. Закриті записи, прев’ю й треки понад 15 хвилин не беру.")
            return
        if kind != "jamendo":
            return
        try:
            # Recheck permission and license at the moment of selection.
            track = await provider.get(value)
            if not track:
                await callback.message.answer("Цей запис більше не доступний для завантаження.")
                return
            sent = await bot.send_audio(config.owner_id, track.url, title=track.title,
                                        performer=track.artist, caption=track.attribution)
            await stage(callback.message, sent.audio, track.attribution)
        except Exception:
            await callback.message.answer("Джерело не віддало файл. Спробуй інший запис або скинь аудіо.")

    @router.callback_query(F.data.startswith("m:"))
    async def mood(callback: CallbackQuery):
        parts = callback.data.split(":")
        if len(parts) != 3 or not store.set_mood(parts[1], config.owner_id, parts[2]):
            await callback.answer("Цей вибір уже закритий.")
            return
        await callback.message.edit_reply_markup(reply_markup=confirmation(parts[1], parts[2]))
        await callback.answer("Настрій збережено.")

    @router.callback_query(F.data.startswith("no:"))
    async def reject(callback: CallbackQuery):
        ident = callback.data.split(":", 1)[1]
        draft = store.draft(ident, config.owner_id)
        if not draft or draft["state"] != "pending":
            await callback.answer("Цей вибір уже закритий.")
            return
        store.cancel(ident, config.owner_id)
        await callback.answer("Пропускаємо.")
        await callback.message.edit_text("Не беремо. Шукаймо далі.")

    @router.callback_query(F.data.startswith("yes:"))
    async def confirm(callback: CallbackQuery):
        await callback.answer("Перевіряю й публікую.")
        result = await publish(bot, store, config.channel_id,
                               callback.data.split(":", 1)[1], config.owner_id)
        text = {
            "published": "У каналі. Влучний вибір.",
            "inactive": "Уже оброблено, є дублікат або вибір застарів.",
            "rejected": "Telegram відхилив публікацію. Перевір права бота й спробуй ще раз.",
            "uncertain": "Відповідь загубилась. Перевір канал: трек міг опублікуватися. Автоматично не повторюю.",
        }[result]
        await callback.message.answer(text)
        if result in ("published", "uncertain"):
            await callback.message.edit_reply_markup(reply_markup=None)

    async def find_tracks(message: Message, query: str):
        local = store.search(query)
        buttons = [[(f"У колекції · {r['artist']} — {r['title']}"[:100],
                     f"p:{remember('library', dict(r))}")] for r in local]
        if local:
            await message.answer("Є у твоїй колекції — можна слухати одразу:", reply_markup=keyboard(buttons))
            buttons = []
        remote_failed = False
        tracks, failed = await catalog.search(query)
        for track in tracks:
            duration = f"{track.duration // 60}:{track.duration % 60:02}"
            buttons.append([(f"{SOURCES[track.source]} · {duration} · {track.artist} — {track.title}"[:100],
                             f"p:{remember('media', track)}")])
        if provider.client_id:
            try:
                for track in await provider.search(query):
                    buttons.append([(f"Jamendo · {track.artist} — {track.title}"[:100],
                                     f"p:{remember('jamendo', track.id)}")])
            except Exception:
                remote_failed = True
        if buttons:
            await message.answer("Ось варіанти. Вибери, що послухати.", reply_markup=keyboard(buttons))
        elif not local:
            await message.answer("Не знайшов. Можеш переслати мені готове аудіо.")
        if remote_failed:
            await message.answer("Jamendo зараз не відповідає. Пошук у своїй колекції працює.")
        if failed:
            await message.answer("Зараз не відповіли: " + ", ".join(failed) + ". Інші результати залишив.")
        if not provider.client_id and not config.music_sources:
            await message.answer("Зовнішній пошук ще не підключено. Зараз шукаю лише у твоїй колекції.")

    @router.callback_query(F.data.startswith("rec:"))
    async def select_recognized(callback: CallbackQuery):
        nonlocal last_search
        choice = choices.get(callback.data.split(":", 1)[1])
        if not choice or choice[0] < time.monotonic() or choice[1] != "recognition":
            await callback.answer("Вибір застарів. Скинь посилання ще раз.")
            return
        if time.monotonic() - last_search < 3:
            await callback.answer("Секунду. Ще шукаю.")
            return
        last_search = time.monotonic()
        await callback.answer("Шукаю запис.")
        await find_tracks(callback.message, choice[2])

    @router.message(F.text)
    async def search(message: Message):
        nonlocal last_search, recognition_busy
        query = message.text.strip()
        if query.startswith("/"):
            await message.answer("Невідома команда. /help — що я вмію.")
            return
        if time.monotonic() - last_search < 3:
            await message.answer("Секунду. Ще розбираю попередній запит.")
            return
        last_search = time.monotonic()
        if "http://" in query.lower() or "https://" in query.lower():
            urls = re.findall(r"https?://[^\s<>]+", query, flags=re.I)
            direct = urls[0].rstrip(".,!;)]}»\"'") if len(urls) == 1 else ""
            source = "soundcloud" if soundcloud_url(direct) else "audius" if audius_url(direct) else None
            url = video_url(query)
            if (not source and url and "youtube.com" in url and not config.audd_token
                    and "youtube" in config.music_sources):
                source, direct = "youtube", url
            if source:
                try:
                    track = await catalog.resolve(source, direct)
                    if track:
                        await message.answer(
                            f"{track.artist} — {track.title}\nПідготувати аудіо самого запису?",
                            reply_markup=keyboard([[("Послухати", f"p:{remember('media', track)}")]]))
                    else:
                        await message.answer("Цей запис недоступний для повного аудіо або джерело вимкнене. Спробуй назву пісні.")
                except Exception:
                    await message.answer("Не вдалося відкрити запис. Спробуй пошук за назвою.")
                return
            if not url:
                await message.answer("Скинь одне пряме HTTPS-посилання на відео TikTok або YouTube.")
                return
            if recognition_busy:
                await message.answer("Ще слухаю попереднє відео. Дай закінчити.")
                return
            recognition_busy = True
            try:
                await message.answer("Слухаю уривок. Шукаю трек.")
                matches = await recognition.recognize(url)
                if not matches:
                    await message.answer("Не впізнав. Спробуй інший момент відео або напиши слова, які почув. Точну назву вигадувати не буду.")
                elif len(matches) == 1:
                    match = matches[0]
                    await message.answer(f"Схоже, це {match.artist} — {match.title}.\nШукаю аудіозапис для перевірки.")
                    await find_tracks(message, match.query)
                else:
                    await message.answer("Упізнав кілька треків. Який шукаємо?", reply_markup=keyboard([
                        [(f"{m.artist} — {m.title}"[:100], f"rec:{remember('recognition', m.query)}")]
                        for m in matches
                    ]))
            except RecognitionQuotaReached:
                await message.answer("На сьогодні ліміт розпізнавання вичерпано. Скинь готове аудіо або напиши назву.")
            except RecognitionUnavailable:
                await message.answer("Не вдалося послухати відео. Воно може бути недоступне або сервіс не відповідає. Спробуй пізніше.")
            finally:
                recognition_busy = False
            return
        if not 2 <= len(query) <= 200:
            await message.answer("Дай назву або виконавця: від 2 до 200 символів.")
            return
        await find_tracks(message, query)

    @router.message()
    async def unsupported(message: Message):
        await message.answer("Скинь аудіотрек, назву або посилання на відео TikTok / YouTube.")

    @dp.errors()
    async def safe_error(event):
        # No exception text, Update repr, request URL or traceback: these can contain secrets.
        logging.getLogger("pandora").error("Operation failed; private details suppressed")
        return True

    return dp


async def run():
    config = Config.load()
    store = Store(config.database)
    try:
        async with Bot(config.token) as bot:
            me = await bot.get_me()
            channel = await bot.get_chat(config.channel_id)
            member = await bot.get_chat_member(config.channel_id, me.id)
            if channel.type != "channel" or member.status != "administrator" or not member.can_post_messages:
                raise ValueError("Додай бота адміністратором каналу з правом публікації.")
            # Refuse to remove an existing webhook silently; it may belong to another deployment.
            if (await bot.get_webhook_info()).url:
                raise ValueError("У бота вже є webhook. Вимкни попередній запуск перед polling.")
            await bot.set_my_commands([
                BotCommand(command="start", description="Почати"),
                BotCommand(command="mix", description="10 пісень із каналу"),
                BotCommand(command="vibe", description="Схожий вайб із каналу"),
                BotCommand(command="discover", description="Нові схожі пісні"),
                BotCommand(command="status", description="Стан підключення"),
                BotCommand(command="resolve", description="Перевірити публікації після збою"),
                BotCommand(command="help", description="Що я вмію"),
            ])
            print(f"Pandora готова: @{me.username}. Для зупинки натисни Ctrl+C.", flush=True)
            await create_dispatcher(bot, config, store).start_polling(
                bot, allowed_updates=["message", "callback_query", "channel_post", "edited_channel_post"])
    finally:
        store.close()
