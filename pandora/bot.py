import asyncio
import logging
import re
import secrets
import time

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import BotCommand, CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup, Message, MessageOriginChannel, Update

from .config import Config
from .discovery import Discovery, clean_title
from .media import MediaBusy, MediaCatalog, SOURCES, audius_url, soundcloud_url
from .providers import Jamendo
from .publishing import publish, publish_queue
from .playlists import send_playlist, send_discoveries
from .recognition import AutoRecognition, RecognitionQuotaReached, RecognitionUnavailable, video_url
from .store import MOODS, Store


def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=data) for text, data in row]
        for row in rows
    ])


def main_menu():
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text='🔎 Пошук'),KeyboardButton(text='📥 Черга')],
        [KeyboardButton(text='🎧 Мікс'),KeyboardButton(text='✨ Нові пісні')],
        [KeyboardButton(text='🌙 Вайб'),KeyboardButton(text='⭐ Улюблені')],
    ],resize_keyboard=True,is_persistent=True,input_field_placeholder='Назва, виконавець або посилання')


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
    queue_lock = asyncio.Lock()
    pending_seed = None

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
            [("У чергу", f"q:{ident}"), ("У канал зараз", f"yes:{ident}"), ("Не те", f"no:{ident}")],
        ])

    async def close_draft_buttons(callback, ident):
        markup = callback.message.reply_markup
        rows = [] if not markup else [row for row in markup.inline_keyboard
            if not any(button.callback_data in {f'yes:{ident}',f'no:{ident}',f'q:{ident}'} for button in row)]
        await callback.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)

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
    @router.message(Command('menu'))
    async def welcome(message: Message):
        nonlocal pending_seed
        pending_seed = None
        await message.answer(
            "Pandora 🎧\n\n"
            "Знайди трек → послухай → додай у чергу.\n"
            "Коли захочеш — відкрий «Черга» й опублікуй усі окремими постами.\n\n"
            "«Мікс» і «Вайб» — твоя колекція.\n"
            "«Нові пісні» — до 5 схожих, яких ще немає.\n"
            "«Улюблені» — твої закріплені треки.\n\n"
            "Можна просто надіслати назву, посилання чи аудіо.\n"
            "/menu — меню · /cancel — скасувати пошук\n"
            "/status — підключення · /resolve — перевірка після збою",
            reply_markup=main_menu()
        )

    @router.message(F.text=='🔎 Пошук')
    async def search_menu(message: Message):
        nonlocal pending_seed
        pending_seed = None
        await message.answer('Що знайдемо? Напиши виконавця чи назву, скинь посилання або аудіо.',reply_markup=main_menu())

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
        nonlocal pending_seed
        pending_seed = None
        await message.answer("Очікування основи скасовано. Натисни «Не те» під потрібним треком. Підтвердження діє 24 години.")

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
    @router.message(F.text=='🎧 Мікс')
    async def channel_mix(message: Message):
        nonlocal pending_seed
        pending_seed = None
        await play_mix(message, store.mix("all"), "Мікс із твого каналу")

    def audio_seed(message):
        audio = message.audio
        if not audio:
            return None
        title = audio.title or audio.file_name or "Без назви"
        artist = audio.performer or ""
        if not artist and " - " in title:
            artist, title = title.split(" - ", 1)
        return {"artist": artist, "title": clean_title(title, artist)}

    async def run_seed(message, action, seed):
        await message.answer(f"Основа: {seed['artist']} — {clean_title(seed['title'], seed['artist'])}.")
        try:
            if action == "vibe":
                rows = await discovery.vibe_mix(seed)
                if not rows:
                    await message.answer("Не знайшов достатньо схожого в колекції. Спробуй інший трек або /discover.")
                    return
                await play_mix(message, rows, "Твій вайб · " + clean_title(seed['title'], seed['artist']))
            else:
                if mix_lock.locked() or catalog.download_lock.locked():
                    await message.answer("Ще готую попередню добірку. Спробуй трохи пізніше.")
                    return
                async with mix_lock:
                    await message.answer("Добираю 5 нових схожих. Одразу надішлю аудіоальбом — підготовка може зайняти трохи часу.")
                    tracks = await discovery.suggestions(seed, limit=10)
                    if not tracks:
                        await message.answer("У цьому напрямку поки не знайшов нових пісень, яких ще не надсилав. Спробуй іншу основу — повторювати стару добірку не буду.")
                        return
                    sent = await send_discoveries(bot, store, catalog, config.owner_id, tracks,
                        "Нові схожі · " + clean_title(seed['title'], seed['artist']))
                    if not sent:
                        await message.answer("Не вдалося отримати нові повні записи. Спробуй іншу основу.")
                        return
                    buttons = []
                    for item in sent:
                        audio = item.audio
                        ident = store.add_draft(config.owner_id, f"tg:{audio.file_unique_id}", audio.file_id,
                            audio.title or "Без назви", audio.performer or "", audio.duration)
                        buttons.append([(f"У чергу · {audio.performer or ''} — {audio.title or 'Трек'}"[:90], f"q:{ident}"),
                            ("Пропустити", f"no:{ident}")])
                    await message.answer(f"Готово: {len(sent)} нових. Вибери в чергу; /queue — опублікувати пізніше:", reply_markup=keyboard(buttons))
        except Exception:
            await message.answer("Сервіс добірок зараз не відповідає. Спробуй іншу пісню; /mix працює з колекцією.")

    async def seed_search(message, action, query):
        if not 2 <= len(query) <= 200:
            await message.answer("Напиши назву або виконавця: 2–200 символів.")
            return
        rows = [dict(r) for r in store.search(query, limit=5)]
        if not rows:
            tracks, _ = await catalog.search(query)
            rows = [{"artist":t.artist,"title":t.title} for t in tracks[:5]]
        if not rows:
            await message.answer("Не знайшов основу. Скинь аудіофайл із назвою та виконавцем або уточни запит.")
        elif len(rows) == 1:
            await run_seed(message, action, rows[0])
        else:
            await message.answer("Уточни трек-основу:", reply_markup=keyboard([
                [(f"{r['artist']} — {clean_title(r['title'],r['artist'])}"[:100], f"seed:{remember(action,r)}")] for r in rows]))

    @router.message(Command("vibe"))
    @router.message(Command("discover"))
    @router.message(F.text.in_({'🌙 Вайб','✨ Нові пісні'}))
    async def choose_seed(message: Message):
        nonlocal pending_seed
        text = message.text or message.caption or ""
        action = "discover" if text.startswith("/discover") or text=='✨ Нові пісні' else "vibe"
        pending_seed = None
        target = message if message.audio else message.reply_to_message
        if target and target.audio:
            await run_seed(message, action, audio_seed(target))
            return
        parts = text.split(maxsplit=1)
        if len(parts) > 1 and text not in {'🌙 Вайб','✨ Нові пісні'}:
            await seed_search(message, action, parts[1].strip())
            return
        pending_seed = (action, time.monotonic()+900)
        await message.answer("Напиши назву пісні або виконавця. Можна скинути аудіо / переслати трек. Або відповісти на аудіоповідомлення командою /vibe чи /discover.",
            reply_markup=keyboard([[(label, f'vibemood:{key}') for key,label in MOODS.items()]]) if action=='vibe' else None)

    @router.callback_query(F.data.startswith('vibemood:'))
    async def vibe_mood(callback: CallbackQuery):
        nonlocal pending_seed
        key = callback.data.split(':',1)[1]
        queries = {'night':'dark atmospheric alternative', 'calm':'calm acoustic chill',
                   'sad':'melancholic sad indie rock', 'energy':'energetic rock alternative'}
        if key not in queries:
            await callback.answer('Невідомий вайб.')
            return
        pending_seed = None
        await callback.answer('Шукаю цей вайб у колекції.')
        seed = {'artist':'Billie Eilish', 'title':'ocean eyes'} if key=='calm' else {'artist':'', 'title':queries[key]}
        await run_seed(callback.message, 'vibe', seed)

    @router.callback_query(F.data.startswith("seed:"))
    async def seed_choice(callback: CallbackQuery):
        choice = choices.get(callback.data.split(":",1)[1])
        if not choice or choice[0] < time.monotonic() or choice[1] not in {"vibe","discover"}:
            await callback.answer("Вибір застарів. /vibe або /discover — новий пошук.")
            return
        await callback.answer("Добираю схоже.")
        await run_seed(callback.message, choice[1], choice[2])

    async def sync_latest_pin():
        channel = await bot.get_chat(config.channel_id)
        pinned = channel.pinned_message
        if pinned and pinned.audio:
            audio = pinned.audio
            store.record(f"tg:{audio.file_unique_id}", audio.file_id, audio.title or "Без назви",
                audio.performer or "", audio.duration, pinned.message_id)
            if store.cached('latest-pin') != pinned.message_id:
                store.favorite(pinned.message_id)
                store.cache('latest-pin', pinned.message_id, seconds=31536000)

    @router.channel_post(F.pinned_message)
    async def pinned_post(message: Message):
        pinned = message.pinned_message
        if isinstance(pinned, Message) and pinned.audio:
            audio = pinned.audio
            store.record(f"tg:{audio.file_unique_id}", audio.file_id, audio.title or "Без назви",
                audio.performer or "", audio.duration, pinned.message_id)
            store.favorite(pinned.message_id)

    @router.message(Command("favorites"))
    @router.message(F.text=='⭐ Улюблені')
    async def favorites(message: Message):
        nonlocal pending_seed
        pending_seed = None
        try:
            await sync_latest_pin()
        except Exception:
            pass
        rows = store.favorites()
        if not rows:
            await message.answer("Улюблених поки немає. Закріпи аудіо в каналі або дай відповідь на пересланий пост командою /favorite.")
            return
        await message.answer(f"Улюблені · {len(rows)}. Надсилаю альбомами до 10.")
        for start in range(0,len(rows),10):
            await play_mix(message, rows[start:start+10], "Улюблені · Pandora")

    @router.message(Command("favorite", "unfavorite"))
    async def mark_favorite(message: Message):
        target = message.reply_to_message
        origin = target.forward_origin if target else None
        known = store.db.execute('SELECT channel_message_id FROM tracks WHERE file_id=? AND channel_message_id IS NOT NULL',
            (target.audio.file_id,)).fetchone() if target and target.audio else None
        if isinstance(origin, MessageOriginChannel) and origin.chat.id == config.channel_id and target.audio:
            ident = origin.message_id
            audio = target.audio
            store.record(f"tg:{audio.file_unique_id}",audio.file_id,audio.title or "Без назви",audio.performer or "",audio.duration,ident)
        elif known:
            ident = known['channel_message_id']
        else:
            await message.answer("Відповідай /favorite або /unfavorite на аудіо з колекції бота чи на пост, пересланий зі свого каналу зі збереженим джерелом.")
            return
        enabled = not message.text.startswith("/unfavorite")
        store.favorite(ident,enabled)
        await message.answer("В улюблених." if enabled else "Прибрав з улюблених бота. Закріплення каналу не змінював.")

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
        nonlocal pending_seed
        if pending_seed and pending_seed[1] > time.monotonic():
            action, _ = pending_seed
            pending_seed = None
            await run_seed(message, action, audio_seed(message))
            return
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
        seed = audio_seed(message)
        await message.answer("Взяти цей трек за основу?", reply_markup=keyboard([[
            ("Схожі з каналу", f"seed:{remember('vibe',seed)}"),
            ("5 нових схожих", f"seed:{remember('discover',seed)}")]]))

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

    async def show_queue(message, page=0, edit=False):
        send = message.edit_text if edit else message.answer
        rows = store.queued(config.owner_id)
        if not rows:
            await send("Черга порожня. Натискай «У чергу» під піснями, які хочеш опублікувати пізніше.",reply_markup=None)
            return
        size=5
        page = max(0,min(page,(len(rows)-1)//size))
        chunk = rows[page*size:page*size+size]
        ids = [r['id'] for r in rows if r['state']=='queued']
        lines = [f"Черга · {len(rows)} треків", f"Сторінка {page+1}/{(len(rows)+size-1)//size}", '']
        buttons = []
        for index,row in enumerate(chunk,page*size+1):
            label=f"{row['artist']} — {clean_title(row['title'],row['artist'])}"
            lines.append(f"{index}. {label[:160]}" + (" · перевір /resolve" if row['state']!='queued' else ''))
            if row['state']=='queued':
                buttons.append([(f"✕ {index}. {label}"[:90],f"unq:{row['id']}")])
        if ids:
            buttons.insert(0,[(f"Опублікувати всі · {len(ids)}",f"sendq:{remember('queue_batch',ids)}")])
        nav=[]
        if page: nav.append(('←',f'qpage:{page-1}'))
        if (page+1)*size<len(rows): nav.append(('→',f'qpage:{page+1}'))
        if nav: buttons.append(nav)
        lines.append("Кожна пісня піде окремим аудіопостом, у порядку додавання.")
        await send('\n'.join(lines),reply_markup=keyboard(buttons))

    @router.message(Command('queue'))
    @router.message(F.text=='📥 Черга')
    async def queue_command(message: Message):
        nonlocal pending_seed
        pending_seed = None
        await show_queue(message)

    @router.callback_query(F.data.startswith('qpage:'))
    async def queue_page(callback: CallbackQuery):
        raw=callback.data.split(':',1)[1]
        await callback.answer()
        if raw.isdecimal():
            await show_queue(callback.message,int(raw),edit=True)

    @router.callback_query(F.data.startswith('q:'))
    async def enqueue(callback: CallbackQuery):
        ident=callback.data.split(':',1)[1]
        if not store.enqueue(ident,config.owner_id):
            await callback.answer('Уже в черзі, колекції або вибір закритий.')
            return
        await callback.answer('У черзі. /queue — список і публікація.')
        await close_draft_buttons(callback,ident)

    @router.callback_query(F.data.startswith('unq:'))
    async def remove_queued(callback: CallbackQuery):
        changed=store.dequeue(callback.data.split(':',1)[1],config.owner_id)
        await callback.answer('Прибрав із черги.' if changed else 'Уже обробляється або прибрано.')
        await show_queue(callback.message,edit=True)

    @router.callback_query(F.data.startswith('sendq:'))
    async def send_queued(callback: CallbackQuery):
        choice=choices.get(callback.data.split(':',1)[1])
        if not choice or choice[0]<time.monotonic() or choice[1]!='queue_batch':
            await callback.answer('Список застарів. Відкрий /queue знову.')
            return
        if queue_lock.locked():
            await callback.answer('Уже публікую чергу. Зачекай.')
            return
        async with queue_lock:
            await callback.answer('Публікую окремими постами.')
            await callback.message.edit_reply_markup(reply_markup=None)
            sent,result=await publish_queue(bot,store,config.channel_id,config.owner_id,choice[2])
            text=f"У каналі: {sent}."
            if result=='uncertain':
                text+=' Зупинився через невідому відповідь Telegram. Перевір канал і /resolve; решта залишилась у черзі.'
            elif result!='done':
                text+=' Зупинився: Telegram не дозволив публікацію або трек потребує перевірки. Решта залишилась у /queue.'
            else:
                text+=' Чергу оброблено. Нові додані під час публікації треки залишаться на потім.'
            await callback.message.answer(text)

    @router.callback_query(F.data.startswith("no:"))
    async def reject(callback: CallbackQuery):
        ident = callback.data.split(":", 1)[1]
        draft = store.draft(ident, config.owner_id)
        if not draft or draft["state"] != "pending":
            await callback.answer("Цей вибір уже закритий.")
            return
        store.cancel(ident, config.owner_id)
        await callback.answer("Пропускаємо.")
        await close_draft_buttons(callback, ident)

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
            await close_draft_buttons(callback, callback.data.split(':',1)[1])
        if result=='published':
            store.finish_queue_item(callback.data.split(':',1)[1],config.owner_id)
        elif result=='rejected':
            store.requeue_rejected(callback.data.split(':',1)[1],config.owner_id)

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
        nonlocal last_search, recognition_busy, pending_seed
        query = message.text.strip()
        if pending_seed and pending_seed[1] > time.monotonic() and not query.startswith("/"):
            action, _ = pending_seed
            pending_seed = None
            await seed_search(message, action, query)
            return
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
                BotCommand(command="favorites", description="Улюблені із закріплень"),
                BotCommand(command="queue", description="Черга пісень у канал"),
                BotCommand(command="menu", description="Головне меню"),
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
