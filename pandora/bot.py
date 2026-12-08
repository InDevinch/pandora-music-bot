import asyncio
import hashlib
import logging
import re
import secrets
import time

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import BotCommand, CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup, Message, MessageOriginChannel, Update

from .config import Config
from .discovery import Discovery, clean_title, identity
from .media import MediaBusy, MediaCatalog, SOURCES, audius_url, soundcloud_url
from .providers import Jamendo
from .publishing import publish, publish_queue
from .playlists import send_playlist, send_discoveries
from .recognition import AutoRecognition, RecognitionQuotaReached, RecognitionUnavailable, video_url
from .store import MOODS, Store
from .intents import parse_intent
from .track_info import version_labels, similar_in_library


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
        [KeyboardButton(text='🎛 Спільна основа'),KeyboardButton(text='🕰 Забуте')],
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
    jobs={}
    CANCELLED=object()

    async def run_work(message,label,work):
        if jobs:
            await message.answer('Ще виконую попередній запит. /cancel або кнопка «Скасувати» зупинить його.')
            return CANCELLED
        token=secrets.token_urlsafe(8)
        controls=keyboard([[('Скасувати',f'workcancel:{token}')]])
        status=None
        last=[label,0.0]
        async def report(text):
            if text==last[0]: return
            # Stage changes only; no per-byte network updates.
            try:
                await status.edit_text(text[:700],reply_markup=controls)
                last[:]=[text,time.monotonic()]
            except Exception:
                pass
        async def perform():
            nonlocal status
            status=await message.answer(label,reply_markup=controls)
            return await work(report)
        task=asyncio.create_task(perform())
        jobs[token]=task
        try:
            result=await task
            try: await status.edit_text('Готово.',reply_markup=None)
            except Exception: pass
            return result
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling(): raise
            try: await status.edit_text('Скасовано. Уже надіслані файли залишаться в чаті.',reply_markup=None)
            except Exception: pass
            return CANCELLED
        except Exception:
            try: await status.edit_text('Не вдалося завершити запит. Спробуй ще раз.',reply_markup=None)
            except Exception: pass
            raise
        finally:
            jobs.pop(token,None)

    @router.callback_query(F.data.startswith('workcancel:'))
    async def cancel_work(callback: CallbackQuery):
        task=jobs.get(callback.data.split(':',1)[1])
        if task: task.cancel()
        await callback.answer('Зупиняю.' if task else 'Цей запит уже завершився.')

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
        store.set_setting('last_audio_seed',{'artist':audio.performer or '',
            'title':clean_title(audio.title or audio.file_name or 'Без назви',audio.performer or '')})
        key = f"tg:{audio.file_unique_id}"
        if store.contains(key):
            await message.answer("Уже є в колекції. Без дублів.")
            return
        ident = store.add_draft(config.owner_id, key, audio.file_id,
                                audio.title or audio.file_name or "Без назви",
                                audio.performer or "Невідомий виконавець", audio.duration, attribution)
        versions=version_labels(audio.title or audio.file_name or '')
        matches=similar_in_library(audio.performer or '',audio.title or audio.file_name or '',
            list(store.all_tracks())+list(store.queued(config.owner_id)))
        text='Послухай. Той самий?'
        if versions: text+='\nВерсія: '+', '.join(versions)+'.'
        if matches:
            match=matches[0]
            text+=f"\nМожливий дубль: {match['artist']} — {match['title']}. Якщо це потрібна інша версія, можна зберегти її окремо."
        await message.answer(text,reply_markup=confirmation(ident))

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
            "«Спільна основа» — вайб кількох пісень. «Забуте» — давно не діставав із колекції.\n\n"
            "Можна просто надіслати назву, посилання чи аудіо.\n"
            "Або написати «щось схоже», «ще 5», «покажи чергу», «давно не діставав».\n"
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
        for task in list(jobs.values()): task.cancel()
        await message.answer("Пошук та очікування основи скасовано. Черга публікацій збережена.")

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

    @router.message(Command('forgotten'))
    @router.message(F.text=='🕰 Забуте')
    async def forgotten_tracks(message: Message):
        nonlocal pending_seed
        pending_seed=None
        await play_mix(message,store.forgotten(),'Давно не діставав · за історією надсилань бота')

    def audio_seed(message):
        audio = message.audio
        if not audio:
            return None
        title = audio.title or audio.file_name or "Без назви"
        artist = audio.performer or ""
        if not artist and " - " in title:
            artist, title = title.split(" - ", 1)
        return {"artist": artist, "title": clean_title(title, artist)}

    def seed_controls(seed):
        return keyboard([
            [('Схожі з каналу',f"seed:{remember('vibe',seed)}"),('5 нових схожих',f"seed:{remember('discover',seed)}")],
            [('＋ До спільної основи',f"seedadd:{remember('base',seed)}")]])

    async def show_seeds(message):
        seeds=store.setting('seed_basket',[])
        if not seeds:
            await message.answer('Основа порожня. Відповідай на аудіо «додай до основи» або натисни «До спільної основи» під треком. Можна зібрати до 5 пісень.')
            return
        buttons=[[(f"✕ {s['artist']} — {s['title']}"[:90],f"seedrm:{hashlib.sha256(identity(s['artist'],s['title']).encode()).hexdigest()[:16]}")] for s in seeds]
        buttons.append([('Мікс із каналу','blend:vibe'),('5 нових','blend:discover')])
        await message.answer('Спільна основа · '+str(len(seeds))+' пісень\nЗмішаю споріднені рекомендації цих треків.',reply_markup=keyboard(buttons))

    @router.message(Command('seeds'))
    @router.message(F.text=='🎛 Спільна основа')
    async def seed_basket(message: Message):
        nonlocal pending_seed
        pending_seed=None
        await show_seeds(message)

    @router.callback_query(F.data.startswith('seedadd:'))
    async def add_seed_button(callback: CallbackQuery):
        choice=choices.get(callback.data.split(':',1)[1])
        if not choice or choice[0]<time.monotonic() or choice[1]!='base':
            await callback.answer('Кнопка застаріла. Відповідай на аудіо «додай до основи».');return
        result=store.add_seed(choice[2])
        await callback.answer({'added':'Додав. /seeds — змішати основи.','full':'В основі вже 5 пісень. /seeds — прибрати зайве.','duplicate':'Ця пісня вже в основі.'}[result])

    @router.callback_query(F.data.startswith('seedrm:'))
    async def remove_seed(callback: CallbackQuery):
        raw=callback.data.split(':',1)[1]
        seeds=store.setting('seed_basket',[])
        seeds=[s for s in seeds if hashlib.sha256(identity(s['artist'],s['title']).encode()).hexdigest()[:16]!=raw]
        store.set_setting('seed_basket',seeds)
        await callback.answer('Список оновлено.')
        await show_seeds(callback.message)

    async def blend_seeds(message,action='discover'):
        seeds=store.setting('seed_basket',[])
        if not seeds:
            await show_seeds(message);return
        if len(seeds)==1:
            seed=seeds[0]
        else:
            seed={'artist':'Спільна основа','title':' + '.join(s['title'] for s in seeds)[:200],'seeds':seeds}
        await run_seed(message,action,seed)

    @router.callback_query(F.data.startswith('blend:'))
    async def blend_button(callback: CallbackQuery):
        action=callback.data.split(':',1)[1]
        if action not in {'vibe','discover'}:
            await callback.answer('Невідомий режим.');return
        await callback.answer('Змішую основи.')
        await blend_seeds(callback.message,action)

    async def run_seed(message, action, seed):
        await message.answer(f"Основа: {seed['artist']} — {clean_title(seed['title'], seed['artist'])}.")
        try:
            if action == "vibe":
                rows = await run_work(message,'Шукаю схожий вайб у колекції…',lambda report:discovery.vibe_mix(seed))
                if rows is CANCELLED: return
                if not rows:
                    await message.answer("Не знайшов достатньо схожого в колекції. Спробуй інший трек або /discover.")
                    return
                await play_mix(message, rows, "Твій вайб · " + clean_title(seed['title'], seed['artist']))
            else:
                if mix_lock.locked() or catalog.download_lock.locked():
                    await message.answer("Ще готую попередню добірку. Спробуй трохи пізніше.")
                    return
                async with mix_lock:
                    async def prepare_discoveries(report):
                        tracks=await discovery.suggestions(seed,limit=10)
                        if not tracks: return []
                        return await send_discoveries(bot,store,catalog,config.owner_id,tracks,
                            "Нові схожі · "+clean_title(seed['title'],seed['artist']),progress=report)
                    sent=await run_work(message,'Шукаю 5 нових схожих пісень…',prepare_discoveries)
                    if sent is CANCELLED: return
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
                    batch_id=store.save_batch(seed,sent)
                    buttons.append([('Ще 5 таких',f'more:{batch_id}')])
                    buttons.append([('Влучив',f'feedback:{batch_id}:1'),('Не мій вайб',f'feedback:{batch_id}:-1')])
                    await message.answer(f"Готово: {len(sent)} нових. Вибери в чергу; /queue — опублікувати пізніше:", reply_markup=keyboard(buttons))
        except Exception:
            await message.answer("Сервіс добірок зараз не відповідає. Спробуй іншу пісню; /mix працює з колекцією.")

    async def seed_search(message, action, query):
        if not 2 <= len(query) <= 200:
            await message.answer("Напиши назву або виконавця: 2–200 символів.")
            return
        rows = [dict(r) for r in store.search(query, limit=5)]
        if not rows:
            result=await run_work(message,'Шукаю трек-основу…',lambda report:catalog.search(query))
            if result is CANCELLED: return
            tracks,_=result
            rows = [{"artist":t.artist,"title":t.title} for t in tracks[:5]]
        if not rows:
            await message.answer("Не знайшов основу. Скинь аудіофайл із назвою та виконавцем або уточни запит.")
        elif len(rows) == 1:
            await run_seed(message, action, rows[0])
        else:
            await message.answer("Уточни трек-основу:", reply_markup=keyboard([
                [(f"{r['artist']} — {clean_title(r['title'],r['artist'])}"[:100], f"seed:{remember(action,r)}")] for r in rows]))

    @router.callback_query(F.data.startswith('more:'))
    async def more_discoveries(callback: CallbackQuery):
        batch=store.batch(callback.data.split(':',1)[1])
        if not batch:
            await callback.answer('Основа не збереглася. Скинь пісню ще раз.')
            return
        await callback.answer('Шукаю наступні 5.')
        await run_seed(callback.message,'discover',batch['seed'])

    @router.callback_query(F.data.startswith('feedback:'))
    async def rate_discoveries(callback: CallbackQuery):
        parts=callback.data.split(':')
        if len(parts)!=3 or parts[2] not in {'1','-1'} or not store.rate_batch(parts[1],int(parts[2])):
            await callback.answer('Не знайшов цю добірку.')
            return
        await callback.answer('Врахую в наступних добірках. Оцінку можна змінити.')
        markup=callback.message.reply_markup
        if markup:
            rows=[]
            for row in markup.inline_keyboard:
                if any((b.callback_data or '').startswith('feedback:'+parts[1]+':') for b in row):
                    rows.append([('✓ ' + b.text.removeprefix('✓ ') if b.callback_data==callback.data else b.text.removeprefix('✓ '),b.callback_data) for b in row])
                else:
                    rows.append([(b.text,b.callback_data) for b in row])
            # A repeated click does not add a second vote or issue an identical edit.
            updated=keyboard(rows)
            if updated!=markup:
                await callback.message.edit_reply_markup(reply_markup=updated)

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
        store.set_setting('last_audio_seed',audio_seed(message))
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
            await message.answer("Додав у каталог. У каналі повторювати не буду.",reply_markup=seed_controls(audio_seed(message)))
            return
        await stage(message, message.audio)
        seed = audio_seed(message)
        await message.answer("Взяти цей трек за основу?", reply_markup=seed_controls(seed))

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
            store.set_setting('last_audio_seed',{'artist':value['artist'],'title':value['title']})
            if value['file_id']:
                await bot.send_audio(config.owner_id, value["file_id"], caption=value["attribution"] or None)
            elif value['channel_message_id']:
                await bot.copy_message(config.owner_id, config.channel_id, value['channel_message_id'])
            store.note_delivery([value['key']])
            await callback.message.answer("Можна продовжити цей вайб:",reply_markup=seed_controls(value))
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
                async def prepare_track(report):
                    await report('Завантажую повний запис…')
                    async with catalog.prepare(value) as (path,track):
                        await report('Надсилаю аудіо в Telegram…')
                        delivered=await bot.send_audio(config.owner_id,FSInputFile(path,filename="track"+path.suffix),
                            title=track.title,performer=track.artist,duration=track.duration)
                        store.cache_media(value.source+':'+value.id,delivered.audio.file_id,track.title,track.artist,track.duration)
                        return delivered
                sent=await run_work(callback.message,'Готую аудіо…',prepare_track)
                if sent is CANCELLED: return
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
        selected=store.selected_queue(config.owner_id)
        lines = [f"Черга · {len(rows)} треків", f"Сторінка {page+1}/{(len(rows)+size-1)//size}", '']
        buttons = []
        for index,row in enumerate(chunk,page*size+1):
            label=f"{row['artist']} — {clean_title(row['title'],row['artist'])}"
            lines.append(f"{'✓ ' if row['id'] in selected else ''}{index}. {label[:160]}" + (" · перевір /resolve" if row['state']!='queued' else ''))
            if row['state']=='queued':
                buttons.append([('✓' if row['id'] in selected else 'Обрати',f"qs:{row['id']}"),
                    (f"{index}. {label}"[:70],f"qi:{row['id']}")])
        if ids:
            buttons.insert(0,[(f"Опублікувати всі · {len(ids)}",f"sendq:{remember('queue_batch',ids)}")])
            chosen=[ident for ident in ids if ident in selected]
            partial=[]
            if chosen:
                partial.append((f'Обрані · {len(chosen)}',f"sendq:{remember('queue_batch',chosen)}"))
            if len(ids)>5:
                partial.append(('Перші 5',f"sendq:{remember('queue_batch',ids[:5])}"))
            if partial: buttons.insert(1,partial)
        nav=[]
        if page: nav.append(('←',f'qpage:{page-1}'))
        if (page+1)*size<len(rows): nav.append(('→',f'qpage:{page+1}'))
        if nav: buttons.append(nav)
        lines.append("Натисни назву — прослухати, змінити порядок чи прибрати. Публікація — окремими постами.")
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

    @router.callback_query(F.data.startswith('qs:'))
    async def queue_select(callback: CallbackQuery):
        if queue_lock.locked():
            await callback.answer('Публікація триває. Дочекайся завершення.');return
        ident=callback.data.split(':',1)[1]
        changed=store.select_queued(ident,config.owner_id)
        await callback.answer('Вибір оновлено.' if changed else 'Трек уже оброблено.')
        rows=store.queued(config.owner_id)
        index=next((i for i,r in enumerate(rows) if r['id']==ident),0)
        await show_queue(callback.message,index//5,edit=True)

    async def queue_details(message,ident,edit=True):
        rows=store.queued(config.owner_id)
        index=next((i for i,r in enumerate(rows) if r['id']==ident),None)
        if index is None:
            await show_queue(message,edit=edit);return
        row=rows[index]
        buttons=[[('Послухати',f'qp:{ident}')],
                 [('↑ Раніше',f'qm:{ident}:-1'),('↓ Пізніше',f'qm:{ident}:1')],
                 [('Прибрати з черги',f'unq:{ident}')],[('← До списку',f'qpage:{index//5}')]]
        send=message.edit_text if edit else message.answer
        await send(f"{index+1}/{len(rows)} · {row['artist']} — {clean_title(row['title'],row['artist'])}",reply_markup=keyboard(buttons))

    @router.callback_query(F.data.startswith('qi:'))
    async def queue_item(callback: CallbackQuery):
        await callback.answer()
        await queue_details(callback.message,callback.data.split(':',1)[1])

    @router.callback_query(F.data.startswith('qp:'))
    async def queue_preview(callback: CallbackQuery):
        ident=callback.data.split(':',1)[1]
        row=store.draft(ident,config.owner_id)
        if not row or row['state']!='queued':
            await callback.answer('Трек уже оброблено.');return
        await callback.answer('Надсилаю для прослуховування.')
        await bot.send_audio(config.owner_id,row['file_id'],title=row['title'],performer=row['artist'])

    @router.callback_query(F.data.startswith('qm:'))
    async def queue_move(callback: CallbackQuery):
        parts=callback.data.split(':')
        if queue_lock.locked() or len(parts)!=3 or parts[2] not in {'1','-1'}:
            await callback.answer('Зараз порядок змінити не можна.');return
        changed=store.move_queued(parts[1],config.owner_id,int(parts[2]))
        await callback.answer('Порядок змінено.' if changed else 'Далі рухати немає куди.')
        if changed: await queue_details(callback.message,parts[1])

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
            await callback.message.edit_text(f'Опубліковано 0 із {len(choice[2])}. Пісні надсилаються по одній.',reply_markup=None)
            async def progress(sent,total):
                if sent%3==0 or sent==total:
                    await callback.message.edit_text(f'Опубліковано {sent} із {total}.',reply_markup=None)
            sent,result=await publish_queue(bot,store,config.channel_id,config.owner_id,choice[2],progress=progress)
            text=f"У каналі: {sent}."
            if result=='uncertain':
                text+=' Зупинився через невідому відповідь Telegram. Перевір канал і /resolve; решта залишилась у черзі.'
            elif result!='done':
                text+=' Зупинився: Telegram не дозволив публікацію або трек потребує перевірки. Решта залишилась у /queue.'
            else:
                text+=f' Залишилось у черзі: {len(store.queued(config.owner_id))}.'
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
        local=store.search(query)
        if local:
            await message.answer('Є у твоїй колекції — можна слухати одразу:',reply_markup=keyboard([
                [(f"У колекції · {r['artist']} — {r['title']}"[:100],f"p:{remember('library',dict(r))}")] for r in local]))
        shown=set()
        async def show_source(source,tracks):
            fresh=[t for t in tracks if (t.source,t.id) not in shown]
            if not fresh: return
            buttons=[]
            for track in fresh:
                versions=', '.join(version_labels(track.title))
                label=f"{SOURCES[track.source]} · {versions+' · ' if versions else ''}{track.artist} — {track.title}"
                buttons.append([(label[:100],f"p:{remember('media',track)}")])
            await message.answer('Результати пошуку — можна слухати одразу:',reply_markup=keyboard(buttons))
            shown.update((track.source,track.id) for track in fresh)
        async def search_sources(report):
            result=await catalog.search(query,on_result=show_source)
            jamendo=[]
            if provider.client_id:
                await report('Перевіряю Jamendo…')
                try:
                    async with asyncio.timeout(12): jamendo=await provider.search(query)
                except Exception: pass
            return result,jamendo
        result=await run_work(message,'Шукаю записи — показуватиму джерела по готовності…',search_sources)
        if result is CANCELLED: return
        (tracks,failed),jamendo=result
        # Also supports catalogs returning a complete cached/mock result directly.
        await show_source('',tracks)
        if jamendo:
            await message.answer('Jamendo:',reply_markup=keyboard([
                [(f"{t.artist} — {t.title}"[:100],f"p:{remember('jamendo',t.id)}")] for t in jamendo]))
        if not local and not shown and not jamendo:
            await message.answer('Не знайшов. Уточни виконавця або скинь готове аудіо.')
        if failed:
            await message.answer('Не відповіли: '+', '.join(failed)+'. Інші результати доступні.')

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
        intent=parse_intent(query)
        if intent:
            if intent.action in {'feedback_yes','feedback_no'}:
                score=1 if intent.action=='feedback_yes' else -1
                target=message.reply_to_message
                if target and target.audio:
                    seed=audio_seed(target)
                    store.rate_track(seed['artist'],seed['title'],score)
                    await message.answer('Врахував відгук про цей трек.');return
                batch_id=store.setting('last_discovery_batch')
                if batch_id and store.rate_batch(batch_id,score):
                    await message.answer('Врахував відгук про останню добірку.');return
                await message.answer('Відповідай відгуком на аудіо або оціни добірку її кнопками.');return
            if intent.action=='forgotten':
                await forgotten_tracks(message);return
            if intent.action=='seeds':
                await show_seeds(message);return
            if intent.action=='seed_add':
                target=message.reply_to_message
                if not target or not target.audio:
                    await message.answer('Відповідай «додай до основи» на аудіоповідомлення.');return
                result=store.add_seed(audio_seed(target))
                await message.answer({'added':'Додав до спільної основи. /seeds — змішати.','full':'В основі вже 5 пісень. /seeds — прибрати зайве.','duplicate':'Уже є в основі.'}[result]);return
            if intent.action=='blend':
                await blend_seeds(message);return
            if intent.action in {'discover','more'}:
                pending_seed=None
                target=message.reply_to_message
                if intent.query:
                    await seed_search(message,'discover',intent.query)
                elif target and target.audio:
                    await run_seed(message,'discover',audio_seed(target))
                else:
                    seed=store.setting('last_discovery_seed') if intent.action=='more' else store.setting('last_audio_seed') or store.setting('last_discovery_seed')
                    if seed:
                        await run_seed(message,'discover',seed)
                    else:
                        pending_seed=('discover',time.monotonic()+900)
                        await message.answer('На яку пісню орієнтуватись? Напиши назву або відповідай на аудіо.')
                return
            if intent.action=='queue':
                await queue_command(message);return
            if intent.action=='favorites':
                await favorites(message);return
            if intent.action=='mix':
                await channel_mix(message);return
            if intent.action=='cancel':
                await cancel_help(message);return
            if intent.action=='search':
                pending_seed=None
                await find_tracks(message,intent.query);return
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
                    track = await run_work(message,'Відкриваю запис…',lambda report:catalog.resolve(source,direct))
                    if track is CANCELLED: return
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
                matches = await run_work(message,'Слухаю уривок. Шукаю трек…',lambda report:recognition.recognize(url))
                if matches is CANCELLED: return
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
                BotCommand(command="seeds", description="Змішати основи кількох треків"),
                BotCommand(command="forgotten", description="Давно не діставав із колекції"),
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
