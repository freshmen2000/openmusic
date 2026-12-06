import asyncio
import logging
import os
import random
import tempfile
from collections import defaultdict
from logging.handlers import RotatingFileHandler
from pathlib import Path

import yt_dlp
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    ChosenInlineResult,
    FSInputFile,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultCachedAudio,
    InputMediaAudio,
    InputTextMessageContent,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

from database import (
    add_to_history,
    add_track_to_playlist,
    create_playlist,
    delete_playlist,
    get_all_user_tracks,
    get_cached,
    get_or_create_playlist,
    get_playlist,
    get_recent_history,
    get_playlist_tracks,
    get_stats,
    get_top_artists,
    get_user_playlists,
    init_db,
    is_track_in_playlist,
    log_activity,
    remove_track_from_playlist,
    save_cache,
)
from downloader import MAX_DURATION, Downloader, TooLongError
from ops import AdminAlertHandler, RateLimiter
from tracks import caption_for, extract_title_performer, fmt_duration, pick_best, pick_best_song
from ytmusic import search_songs_sync
from music_api import get_similar_artists, get_similar_tracks
from recognizer import find_lyrics_url, genius_token, recognize_file, search_by_lyrics

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "2"))
MAX_FILE_SIZE = 50 * 1024 * 1024  # лимит Telegram Bot API
MAX_PLAY_TRACKS = 50  # сколько треков максимум отправлять за раз в «Воспроизвести»
VERSION = "1.5"

# Таймауты, чтобы бот не молчал, если YouTube завис
SEARCH_TIMEOUT = 25      # поиск на YouTube / YouTube Music, сек
DOWNLOAD_TIMEOUT = 240   # скачивание и конвертация одного трека, сек
RECOGNIZE_TIMEOUT = 45   # распознавание Shazam, сек

# Лимиты на пользователя в минуту (админы без лимитов)
download_limiter = RateLimiter(int(os.getenv("LIMIT_DOWNLOADS_PER_MIN", "10")), 60)
recognize_limiter = RateLimiter(int(os.getenv("LIMIT_RECOGNIZE_PER_MIN", "5")), 60)
search_limiter = RateLimiter(int(os.getenv("LIMIT_SEARCH_PER_MIN", "20")), 60)
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не задан в .env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# Логи в файл: переживают пересоздание контейнера при деплое
LOG_DIR = Path(os.getenv("LOG_DIR") or Path(os.getenv("DB_PATH", "data/cache.db")).parent / "logs")
try:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    _file_handler = RotatingFileHandler(
        LOG_DIR / "bot.log", maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    _file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logging.getLogger().addHandler(_file_handler)
except OSError as e:
    logger.warning("Логи в файл недоступны (%s), пишу только в stdout", e)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
downloader = Downloader(max_workers=MAX_WORKERS)

# Ошибки уровня ERROR уходят админам в Telegram
alert_handler = AdminAlertHandler(throttle=600, max_per_hour=20)
logging.getLogger().addHandler(alert_handler)


async def rate_limited(message: Message, user_id: int, limiter: RateLimiter, what: str) -> bool:
    """True — лимит превышен (пользователю уже ответили)."""
    if user_id in ADMIN_IDS:
        return False
    wait = limiter.check(user_id)
    if wait:
        await message.answer(f"⏳ Слишком много {what}. Подождите {int(wait) + 1} с.")
        return True
    return False

# Состояние в памяти (сбрасывается при рестарте — это допустимо)
search_cache: dict[int, list] = {}          # chat_id -> результаты поиска
search_source: dict[int, str] = {}          # chat_id -> "ytm" (релизы) или "yt" (обычный YouTube)
last_query: dict[int, str] = {}             # chat_id -> последний поисковый запрос
# video_id -> (название, исполнитель) из YouTube Music: точнее, чем разбор заголовка ролика
known_meta: dict[str, tuple[str, str]] = {}
last_results_message: dict[int, int] = {}   # chat_id -> id сообщения с результатами
rec_cache: dict[int, list[str]] = {}        # user_id -> последние рекомендации
found_cache: dict[int, list[str]] = {}      # user_id -> запросы «исполнитель название» из Genius/Shazam

# Блокировка на video_id: два одновременных запроса одного трека
# не качают его дважды и не удаляют файл друг у друга.
_video_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

PAGE_SIZE = 8
MAX_RESULTS = 32

BTN_PLAYLISTS = "📋 Плейлисты"
BTN_NEW = "➕ Новый плейлист"
BTN_RECOMMEND = "🎯 Рекомендации"
BTN_SHUFFLE = "🔀 Перемешать всё"
BTN_LYRICS = "🔤 По словам"
BTN_RECOGNIZE = "🎤 Узнать песню"

# Telegram отдаёт ботам файлы до 20 МБ
MAX_RECOGNIZE_FILE = 20 * 1024 * 1024

# Inline-режим: файл трека сначала загружается в служебный чат (по умолчанию —
# личка первого админа, сообщение сразу удаляется), чтобы получить file_id
STORAGE_CHAT_ID = int(os.getenv("STORAGE_CHAT_ID") or (min(ADMIN_IDS) if ADMIN_IDS else 0))
inline_limiter = RateLimiter(int(os.getenv("LIMIT_INLINE_PER_MIN", "40")), 60)


class TooBigError(Exception):
    """Файл больше лимита Telegram (50 МБ)."""


class NewPlaylist(StatesGroup):
    name = State()


class LyricsSearch(StatesGroup):
    text = State()


def get_main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_PLAYLISTS), KeyboardButton(text=BTN_NEW)],
            [KeyboardButton(text=BTN_RECOMMEND), KeyboardButton(text=BTN_SHUFFLE)],
            [KeyboardButton(text=BTN_LYRICS), KeyboardButton(text=BTN_RECOGNIZE)],
        ],
        resize_keyboard=True,
        input_field_placeholder="Название песни или исполнителя...",
    )


# --- Поиск и метаданные ---

def search_youtube_sync(query: str, limit: int = MAX_RESULTS) -> list:
    ydl_opts = {"quiet": True, "extract_flat": True, "no_warnings": True, "socket_timeout": 15}
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
        return [e for e in (info.get("entries") or []) if e and e.get("id")]


async def search_youtube(query: str, limit: int = MAX_RESULTS) -> list:
    """Обычный YouTube (клипы, лайвы, каверы). TimeoutError — если не ответил вовремя."""
    return await asyncio.wait_for(asyncio.to_thread(search_youtube_sync, query, limit), SEARCH_TIMEOUT)


def remember_meta(songs: list[dict]):
    if len(known_meta) > 5000:
        known_meta.clear()
    for s in songs:
        if s.get("source") == "ytm":
            known_meta[s["id"]] = (s["title"][:64], (s["artist"] or "Unknown")[:64])


async def search_releases(query: str, limit: int = 20) -> list[dict]:
    """Релизы из YouTube Music. Пустой список — если ничего нет или сервис недоступен."""
    try:
        songs = await asyncio.wait_for(asyncio.to_thread(search_songs_sync, query, limit), SEARCH_TIMEOUT)
    except TimeoutError:
        logger.warning("YouTube Music search timeout for %r", query)
        return []
    remember_meta(songs)
    return songs


def build_keyboard(results: list, page: int, source: str = "yt") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    start = page * PAGE_SIZE
    end = start + PAGE_SIZE
    total_pages = max(1, (len(results) + PAGE_SIZE - 1) // PAGE_SIZE)

    rows = []
    for item in results[start:end]:
        duration = item.get("duration") or 0
        title = item.get("title") or "Без названия"
        if item.get("source") == "ytm" and item.get("artist"):
            title = f"{item['artist']} — {title}"
        mark = "⛔ " if duration and duration > MAX_DURATION else ""
        text = f"{mark}{fmt_duration(duration)} | {title}"
        if len(text) > 60:
            text = text[:57] + "..."
        builder.button(text=text, callback_data=f"dl:{item['id']}")
        rows.append(1)

    nav = 0
    if page > 0:
        builder.button(text="◀", callback_data=f"page:{page - 1}")
        nav += 1
    builder.button(text=f"{page + 1}/{total_pages}", callback_data="noop")
    nav += 1
    if end < len(results):
        builder.button(text="▶", callback_data=f"page:{page + 1}")
        nav += 1

    # Переключатель источника: релизы ↔ обычный YouTube
    if source == "ytm":
        builder.button(text="📺 Клипы, лайвы, ремиксы (YouTube)", callback_data="src:yt")
    else:
        builder.button(text="🎵 Релизные версии (YouTube Music)", callback_data="src:ytm")

    builder.adjust(*rows, nav, 1)
    return builder.as_markup()


RESULTS_TITLE = {
    "ytm": "🎵 Релизы (как в Spotify и Яндекс Музыке):",
    "yt": "📺 Результаты с YouTube:",
}


# --- Вспомогательное ---

FAV_NAME = "❤️ Любимое"


def track_keyboard(video_id: str) -> InlineKeyboardMarkup:
    """Кнопки под каждым отправленным треком."""
    builder = InlineKeyboardBuilder()
    builder.button(text="❤️", callback_data=f"fav:{video_id}")
    builder.button(text="➕ В плейлист", callback_data=f"pl:{video_id}")
    builder.button(text="🔁 Похожее", callback_data=f"sim:{video_id}")
    if genius_token():
        builder.button(text="📝 Текст", callback_data=f"lyr:{video_id}")
        builder.adjust(2, 2)
    else:
        builder.adjust(2, 1)
    return builder.as_markup()


def playlists_keyboard(playlists: list) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for pl in playlists:
        builder.button(text=f"📝 {pl['name']}", callback_data=f"editpl:{pl['id']}")
        builder.button(text="🗑", callback_data=f"delpl:{pl['id']}")
    builder.adjust(2)
    return builder.as_markup()


async def send_tracks(message: Message, tracks: list) -> int:
    """Отправляет треки из кэша альбомами по 10 (меньше сообщений, нет FloodWait)."""
    cached = []
    for t in tracks[:MAX_PLAY_TRACKS]:
        c = await get_cached(t["video_id"])
        if c and c.get("file_id"):
            cached.append(c)

    for i in range(0, len(cached), 10):
        chunk = cached[i : i + 10]
        if len(chunk) == 1:
            c = chunk[0]
            send = lambda: message.answer_audio(  # noqa: E731
                audio=c["file_id"], title=c["title"],
                performer=c["performer"], duration=c["duration"],
            )
        else:
            media = [InputMediaAudio(media=c["file_id"]) for c in chunk]
            send = lambda: message.answer_media_group(media=media)  # noqa: E731
        try:
            await send()
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
            await send()
        except Exception:
            logger.exception("send_tracks failed")
        await asyncio.sleep(1)
    return len(cached)


async def handle_search(message: Message, user_id: int, query: str, source: str = "ytm"):
    """message — сообщение, в чат которого отвечаем.

    source="ytm" — сначала релизы из YouTube Music, если их нет — обычный YouTube.
    """
    query = query.strip()
    if len(query) < 2:
        await message.answer("Слишком короткий запрос.")
        return

    chat_id = message.chat.id
    if await rate_limited(message, user_id, search_limiter, "поисков"):
        return
    await log_activity(user_id)

    if chat_id in last_results_message:
        try:
            await bot.delete_message(chat_id, last_results_message.pop(chat_id))
        except Exception:
            pass

    await bot.send_chat_action(chat_id, "typing")
    results: list = []
    if source == "ytm":
        results = await search_releases(query)
        if not results:
            source = "yt"
    if source == "yt":
        try:
            results = await search_youtube(query)
        except TimeoutError:
            logger.warning("YouTube search timeout for %r", query)
            await message.answer("⏳ YouTube долго не отвечает. Попробуйте ещё раз через минуту.")
            return
        except Exception:
            logger.exception("search failed")
            await message.answer("Поиск сейчас не работает, попробуйте позже.")
            return

    if not results:
        await message.answer("Ничего не найдено.")
        return

    search_cache[chat_id] = results
    search_source[chat_id] = source
    last_query[chat_id] = query
    sent = await message.answer(RESULTS_TITLE[source], reply_markup=build_keyboard(results, 0, source))
    last_results_message[chat_id] = sent.message_id


# --- Команды и кнопки меню ---

@dp.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await log_activity(message.from_user.id)
    await message.answer(
        "Отправьте название песни или исполнителя.\n\n"
        "🔤 Не помните название? Нажмите «По словам» и напишите строчку из песни.\n"
        "🎤 Играет что-то незнакомое? Запишите голосовое или кружок на 10–15 секунд, "
        "и я узнаю трек.",
        reply_markup=get_main_keyboard(),
    )


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено.", reply_markup=get_main_keyboard())


@dp.message(Command("history"))
async def cmd_history(message: Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    await log_activity(user_id)
    items = await get_recent_history(user_id, limit=20)
    if not items:
        await message.answer("История пуста. Найдите и послушайте что-нибудь 🙂")
        return
    builder = InlineKeyboardBuilder()
    lines = []
    for i, t in enumerate(items, 1):
        name = caption_for(t["title"] or "Unknown", t["performer"] or "Unknown")
        lines.append(f"{i}. {name}")
        builder.button(text=f"▶️ {i}. {name}"[:60], callback_data=f"dl:{t['video_id']}")
    builder.adjust(1)
    await message.answer(
        "🕘 Недавно слушали:\n\n" + "\n".join(lines)[:3800],
        reply_markup=builder.as_markup(),
    )


@dp.message(Command("stats"))
async def cmd_stats(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return
    stats = await get_stats()
    await message.answer(
        f"📊 Статистика\n\n"
        f"Сегодня: {stats['today']}\n"
        f"За 30 дней: {stats['month']}\n"
        f"Всего уникальных: {stats['total']}\n"
        f"В очереди загрузок: {downloader.pending}"
    )


@dp.message(F.text == BTN_PLAYLISTS)
async def btn_playlists(message: Message, state: FSMContext):
    await state.clear()
    await log_activity(message.from_user.id)
    playlists = await get_user_playlists(message.from_user.id)
    if not playlists:
        await message.answer("У вас пока нет плейлистов.\nНажмите «➕ Новый плейлист».")
        return
    await message.answer("Ваши плейлисты:", reply_markup=playlists_keyboard(playlists))


@dp.message(F.text == BTN_NEW)
async def btn_new_playlist(message: Message, state: FSMContext):
    await state.set_state(NewPlaylist.name)
    await message.answer("Введите название нового плейлиста (или /cancel):")


@dp.message(F.text == BTN_RECOMMEND)
async def btn_recommend(message: Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    await log_activity(user_id)
    top_artists = await get_top_artists(user_id, limit=3)

    if not top_artists:
        await message.answer(
            "Пока недостаточно данных о вашем вкусе.\n"
            "Послушайте несколько треков, и я смогу что-то порекомендовать."
        )
        return
    await message.answer("Анализирую ваш вкус...")
    results = await asyncio.gather(*(get_similar_artists(a, limit=4) for a in top_artists))
    known = {a.lower() for a in top_artists}
    recommended = list(dict.fromkeys(a for lst in results for a in lst if a.lower() not in known))[:8]

    if not recommended:
        await message.answer("Не удалось найти рекомендации. Попробуйте позже.")
        return

    rec_cache[user_id] = recommended
    builder = InlineKeyboardBuilder()
    for i, artist in enumerate(recommended):
        # В callback_data только индекс: имя может не влезть в 64 байта
        builder.button(text=artist[:60], callback_data=f"rec:{i}")
    builder.adjust(1)
    await message.answer(
        "Вам может понравиться:\n\n" + "\n".join(f"• {a}" for a in recommended),
        reply_markup=builder.as_markup(),
    )


@dp.message(F.text == BTN_SHUFFLE)
async def btn_shuffle_all(message: Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    await log_activity(user_id)
    tracks = await get_all_user_tracks(user_id)
    if not tracks:
        await message.answer("В ваших плейлистах нет треков.")
        return
    random.shuffle(tracks)
    await message.answer(f"🔀 Перемешиваю {min(len(tracks), MAX_PLAY_TRACKS)} треков...")
    await send_tracks(message, tracks)
    await message.answer("✅ Готово.")


@dp.message(F.text == BTN_LYRICS)
async def btn_lyrics(message: Message, state: FSMContext):
    await state.set_state(LyricsSearch.text)
    await message.answer(
        "Напишите строчку из песни, которую помните (или /cancel).\n"
        "Чем точнее и длиннее фраза, тем лучше."
    )


@dp.message(F.text == BTN_RECOGNIZE)
async def btn_recognize(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Запишите голосовое сообщение или кружок, пока играет песня: "
        "10–15 секунд, телефон поближе к источнику звука.\n"
        "Можно прислать и аудио- или видеофайл."
    )


def remember_found(user_id: int, songs: list[dict]):
    found_cache[user_id] = [dict(s) for s in songs]


def song_query(song: dict) -> str:
    return f"{song['artist']} {song['title']}".strip()


def alt_keyboard(index: int = 0) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="🔎 Другие версии", callback_data=f"alt:{index}")
    return builder.as_markup()


def found_keyboard(user_id: int, songs: list[dict]) -> InlineKeyboardMarkup:
    """Кнопки песен, найденных по словам. Нажатие — сразу трек в чат."""
    remember_found(user_id, songs)
    builder = InlineKeyboardBuilder()
    for i, s in enumerate(songs):
        text = f"⬇️ {s['artist']} — {s['title']}" if s["artist"] else f"⬇️ {s['title']}"
        builder.button(text=text[:60], callback_data=f"found:{i}")
    builder.adjust(1)
    return builder.as_markup()


@dp.message(StateFilter(LyricsSearch.text), F.text)
async def lyrics_entered(message: Message, state: FSMContext):
    text = message.text.strip()
    if text.startswith("/"):
        return
    if len(text) < 6:
        await message.answer("Слишком короткая фраза. Напишите хотя бы несколько слов или /cancel:")
        return
    await state.clear()
    user_id = message.from_user.id
    if await rate_limited(message, user_id, search_limiter, "поисков"):
        return
    await log_activity(user_id)
    await bot.send_chat_action(message.chat.id, "typing")

    songs = await search_by_lyrics(text)
    if songs:
        await message.answer(
            "Похоже, это одна из этих песен:",
            reply_markup=found_keyboard(user_id, songs),
        )
        return

    # Genius ничего не дал (или нет токена) — пробуем YouTube: видео с текстами
    # часто находятся по строчке из песни
    if genius_token():
        await message.answer("По словам ничего не нашлось, ищу фразу на YouTube...")
    await handle_search(message, user_id, f"{text} lyrics")


@dp.message(F.voice | F.audio | F.video_note | F.video | F.document.mime_type.startswith("audio/"))
async def handle_recording(message: Message, state: FSMContext):
    await state.clear()
    media = message.voice or message.audio or message.video_note or message.video or message.document
    if media.file_size and media.file_size > MAX_RECOGNIZE_FILE:
        await message.answer("Файл больше 20 МБ, Telegram не даёт боту его скачать. Пришлите фрагмент покороче.")
        return

    user_id = message.from_user.id
    if await rate_limited(message, user_id, recognize_limiter, "распознаваний"):
        return
    await log_activity(user_id)
    status = await message.answer("🎧 Слушаю...")

    try:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "input"
            await bot.download(media, destination=src)
            song = await asyncio.wait_for(recognize_file(src), RECOGNIZE_TIMEOUT)
    except Exception:
        logger.exception("recognition error")
        await status.edit_text("❌ Сервис распознавания сейчас недоступен. Попробуйте позже.")
        return

    if not song:
        await status.edit_text(
            "🤷 Не удалось узнать песню.\n"
            "Попробуйте записать ещё раз: поближе к источнику, без разговоров, 10–15 секунд. "
            "Или нажмите «🔤 По словам»."
        )
        return

    name = f"{song['artist']} — {song['title']}" if song["artist"] else song["title"]
    remember_found(user_id, [song])
    # Кнопка «Другие версии» — на случай, если автоматически выбралась не та запись
    await status.edit_text(f"🎵 Это {name}", reply_markup=alt_keyboard(0))
    await auto_deliver(message, user_id, song_query(song), song["artist"], song["title"])


@dp.message(StateFilter(NewPlaylist.name), F.text)
async def playlist_name_entered(message: Message, state: FSMContext):
    name = message.text.strip()
    if not name or len(name) > 50 or name.startswith("/"):
        await message.answer("Некорректное название (до 50 символов). Ещё раз или /cancel:")
        return
    await state.clear()
    if await create_playlist(message.from_user.id, name):
        await message.answer(f"Плейлист «{name}» создан.", reply_markup=get_main_keyboard())
    else:
        await message.answer("Плейлист с таким названием уже существует.")


@dp.message(F.text & ~F.text.startswith("/"))
async def handle_text(message: Message):
    await handle_search(message, message.from_user.id, message.text)


# --- Callback-кнопки ---

@dp.callback_query(F.data == "noop")
async def noop(callback: CallbackQuery):
    await callback.answer()


@dp.callback_query(F.data == "noadd")
async def no_add(callback: CallbackQuery):
    await callback.answer()
    try:
        await callback.message.delete()
    except Exception:
        pass


@dp.callback_query(F.data.startswith("page:"))
async def handle_page(callback: CallbackQuery):
    chat_id = callback.message.chat.id
    results = search_cache.get(chat_id)
    if not results:
        await callback.answer("Результаты устарели. Повторите поиск.")
        return
    page = int(callback.data.split(":")[1])
    max_page = (len(results) - 1) // PAGE_SIZE
    page = min(max(page, 0), max_page)
    source = search_source.get(chat_id, "yt")
    await callback.message.edit_text(
        RESULTS_TITLE[source], reply_markup=build_keyboard(results, page, source)
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("src:"))
async def switch_source(callback: CallbackQuery):
    query = last_query.get(callback.message.chat.id)
    if not query:
        await callback.answer("Результаты устарели. Повторите поиск.")
        return
    await callback.answer()
    await handle_search(callback.message, callback.from_user.id, query, source=callback.data.split(":")[1])


@dp.callback_query(F.data.startswith("rec:"))
async def recommend_search(callback: CallbackQuery):
    await callback.answer()
    recs = rec_cache.get(callback.from_user.id) or []
    idx = int(callback.data.split(":")[1])
    if idx >= len(recs):
        await callback.message.answer("Рекомендации устарели, нажмите «🎯 Рекомендации» ещё раз.")
        return
    await handle_search(callback.message, callback.from_user.id, recs[idx])


def _found_song(callback: CallbackQuery) -> dict | None:
    found = found_cache.get(callback.from_user.id) or []
    idx = int(callback.data.split(":")[1])
    return found[idx] if idx < len(found) else None


@dp.callback_query(F.data.startswith("found:"))
async def found_download(callback: CallbackQuery):
    song = _found_song(callback)
    if not song:
        await callback.answer("Результат устарел, повторите поиск.", show_alert=True)
        return
    await callback.answer("Загружаю...")
    await auto_deliver(
        callback.message, callback.from_user.id,
        song_query(song), song["artist"], song["title"],
    )


@dp.callback_query(F.data.startswith("alt:"))
async def found_alternatives(callback: CallbackQuery):
    song = _found_song(callback)
    if not song:
        await callback.answer("Результат устарел, повторите поиск.", show_alert=True)
        return
    await callback.answer()
    await handle_search(callback.message, callback.from_user.id, song_query(song))


async def show_playlist(callback: CallbackQuery, playlist_id: int):
    user_id = callback.from_user.id
    pl = await get_playlist(playlist_id, user_id)
    if not pl:
        await callback.answer("Плейлист не найден.", show_alert=True)
        return
    tracks = await get_playlist_tracks(playlist_id, user_id)

    builder = InlineKeyboardBuilder()
    if tracks:
        text = f"«{pl['name']}» — нажмите на трек, чтобы удалить:\n\n"
        for i, t in enumerate(tracks[:40], 1):
            text += f"{i}. {t['performer']} — {t['title']}\n"
            builder.button(
                text=f"❌ {i}. {t['title'][:30]}",
                callback_data=f"rmtrack:{playlist_id}:{t['video_id']}",
            )
        builder.button(text="▶️ Воспроизвести всё", callback_data=f"playpl:{playlist_id}")
    else:
        text = f"Плейлист «{pl['name']}» пуст."
    builder.button(text="◀️ Назад к списку", callback_data="back_to_playlists")
    builder.adjust(1)

    await callback.message.edit_text(text[:4000], reply_markup=builder.as_markup())
    await callback.answer()


@dp.callback_query(F.data.startswith("editpl:"))
async def edit_playlist(callback: CallbackQuery):
    await show_playlist(callback, int(callback.data.split(":")[1]))


@dp.callback_query(F.data.startswith("rmtrack:"))
async def remove_track(callback: CallbackQuery):
    _, playlist_id, video_id = callback.data.split(":", 2)
    ok = await remove_track_from_playlist(int(playlist_id), callback.from_user.id, video_id)
    if not ok:
        await callback.answer("Не удалось удалить.", show_alert=True)
        return
    await show_playlist(callback, int(playlist_id))


@dp.callback_query(F.data == "back_to_playlists")
async def back_to_playlists(callback: CallbackQuery):
    playlists = await get_user_playlists(callback.from_user.id)
    if not playlists:
        await callback.message.edit_text("У вас нет плейлистов.")
    else:
        await callback.message.edit_text("Ваши плейлисты:", reply_markup=playlists_keyboard(playlists))
    await callback.answer()


@dp.callback_query(F.data.startswith("playpl:"))
async def play_playlist(callback: CallbackQuery):
    playlist_id = int(callback.data.split(":")[1])
    tracks = await get_playlist_tracks(playlist_id, callback.from_user.id)
    if not tracks:
        await callback.answer("Плейлист пуст или не найден.")
        return
    await callback.answer("Запускаю плейлист...")
    await callback.message.answer(f"▶️ Плейлист: {min(len(tracks), MAX_PLAY_TRACKS)} треков")
    sent = await send_tracks(callback.message, tracks)
    missing = min(len(tracks), MAX_PLAY_TRACKS) - sent
    tail = f" (не найдено в кэше: {missing})" if missing else ""
    await callback.message.answer(f"✅ Плейлист закончился{tail}.")


@dp.callback_query(F.data.startswith("delpl:"))
async def delete_pl(callback: CallbackQuery):
    playlist_id = int(callback.data.split(":")[1])
    if await delete_playlist(playlist_id, callback.from_user.id):
        await callback.message.edit_text("Плейлист удалён.")
        await callback.answer()
    else:
        await callback.answer("Не удалось удалить.", show_alert=True)


@dp.callback_query(F.data.startswith("addto:"))
async def add_to_playlist_handler(callback: CallbackQuery):
    _, playlist_id, video_id = callback.data.split(":", 2)
    cached = await get_cached(video_id)
    if not cached:
        await callback.answer("Трек не найден в кэше.")
        return
    result = await add_track_to_playlist(
        int(playlist_id), callback.from_user.id, video_id,
        cached["title"], cached["performer"], cached["duration"],
    )
    messages = {
        "added": "Добавлено в плейлист!",
        "exists": "Этот трек уже в плейлисте.",
        "forbidden": "Плейлист не найден.",
    }
    await callback.answer(messages[result])
    try:
        await callback.message.edit_reply_markup(reply_markup=track_keyboard(video_id))
    except Exception:
        pass


@dp.callback_query(F.data.startswith("fav:"))
async def toggle_favorite(callback: CallbackQuery):
    video_id = callback.data.split(":", 1)[1]
    user_id = callback.from_user.id
    cached = await get_cached(video_id)
    if not cached:
        await callback.answer("Трек не найден, отправьте его заново.", show_alert=True)
        return
    playlist_id = await get_or_create_playlist(user_id, FAV_NAME)
    if await is_track_in_playlist(playlist_id, video_id):
        await remove_track_from_playlist(playlist_id, user_id, video_id)
        await callback.answer(f"💔 Убрано из «{FAV_NAME}»")
    else:
        await add_track_to_playlist(
            playlist_id, user_id, video_id,
            cached["title"], cached["performer"], cached["duration"],
        )
        await callback.answer(f"Добавлено в «{FAV_NAME}»")


@dp.callback_query(F.data.startswith("pl:"))
async def choose_playlist(callback: CallbackQuery):
    """Заменяет кнопки трека списком плейлистов (без нового сообщения в чате)."""
    video_id = callback.data.split(":", 1)[1]
    playlists = await get_user_playlists(callback.from_user.id)
    if not playlists:
        await callback.answer(
            "У вас пока нет плейлистов. Создайте: «➕ Новый плейлист». "
            "Или нажмите ❤️, чтобы сохранить в «Любимое».",
            show_alert=True,
        )
        return
    builder = InlineKeyboardBuilder()
    for pl in playlists[:20]:
        builder.button(text=f"➕ {pl['name']}"[:60], callback_data=f"addto:{pl['id']}:{video_id}")
    builder.button(text="◀️ Назад", callback_data=f"back:{video_id}")
    builder.adjust(1)
    await callback.message.edit_reply_markup(reply_markup=builder.as_markup())
    await callback.answer()


@dp.callback_query(F.data.startswith("back:"))
async def back_to_track(callback: CallbackQuery):
    video_id = callback.data.split(":", 1)[1]
    await callback.message.edit_reply_markup(reply_markup=track_keyboard(video_id))
    await callback.answer()


@dp.callback_query(F.data.startswith("sim:"))
async def similar_tracks(callback: CallbackQuery):
    video_id = callback.data.split(":", 1)[1]
    cached = await get_cached(video_id)
    if not cached:
        await callback.answer("Трек не найден, отправьте его заново.", show_alert=True)
        return
    await callback.answer("Ищу похожее...")
    performer = cached["performer"] if cached["performer"] != "Unknown" else ""
    songs = await get_similar_tracks(performer or cached["title"], cached["title"])
    if not songs:
        await callback.message.answer("Не нашёл похожих треков 😔 Попробуйте «🎯 Рекомендации».")
        return
    await callback.message.answer(
        f"🔁 Похоже на «{caption_for(cached['title'], cached['performer'])}»:",
        reply_markup=found_keyboard(callback.from_user.id, songs),
    )


@dp.callback_query(F.data.startswith("lyr:"))
async def lyrics_link(callback: CallbackQuery):
    video_id = callback.data.split(":", 1)[1]
    cached = await get_cached(video_id)
    if not cached:
        await callback.answer("Трек не найден, отправьте его заново.", show_alert=True)
        return
    performer = cached["performer"] if cached["performer"] != "Unknown" else ""
    url = await find_lyrics_url(performer, cached["title"])
    if not url:
        await callback.answer("Текст этой песни не нашёлся на Genius.", show_alert=True)
        return
    await callback.answer()
    builder = InlineKeyboardBuilder()
    builder.button(text="📝 Открыть текст на Genius", url=url)
    await callback.message.answer(
        f"Текст: {caption_for(cached['title'], cached['performer'])}",
        reply_markup=builder.as_markup(),
    )


async def send_cached_audio(message: Message, cached: dict):
    await message.answer_audio(
        audio=cached["file_id"],
        title=cached["title"],
        performer=cached["performer"],
        duration=cached["duration"],
        caption=caption_for(cached["title"], cached["performer"]),
        reply_markup=track_keyboard(cached["video_id"]),
    )


async def make_cover(thumb_path: str | None) -> str | None:
    """Обложка для Telegram: JPEG 320×320 (требование Bot API: до 320 px и 200 КБ)."""
    if not thumb_path or not os.path.exists(thumb_path):
        return None
    cover = os.path.splitext(thumb_path)[0] + ".cover.jpg"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", thumb_path,
        "-vf", "scale=320:320:force_original_aspect_ratio=increase,crop=320:320",
        "-q:v", "5", "-frames:v", "1", cover,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.wait()
    if proc.returncode != 0 or not os.path.exists(cover) or os.path.getsize(cover) > 200_000:
        return None
    return cover


async def fetch_track(video_id: str, chat_id: int, reply_markup=None) -> tuple[dict, Message | None]:
    """Скачивает трек и отправляет его в chat_id, сохраняет file_id в кэш.

    Возвращает (запись кэша, отправленное сообщение). Если трек уже в кэше
    (например, его только что скачал другой пользователь) — ничего не отправляет
    и возвращает (запись, None). Ошибки: TooLongError, TooBigError, TimeoutError,
    yt_dlp DownloadError.
    """
    lock = _video_locks[video_id]
    file_path = None
    extra_files: list[str] = []  # обложки, которые надо удалить
    try:
        async with lock:
            cached = await get_cached(video_id)
            if cached:
                return cached, None

            file_path, info = await asyncio.wait_for(
                await downloader.add_task(video_id), DOWNLOAD_TIMEOUT
            )
            thumb = info.get("_thumb_path")
            if thumb:
                extra_files.append(thumb)
            if os.path.getsize(file_path) > MAX_FILE_SIZE:
                raise TooBigError(video_id)

            title, performer = known_meta.get(video_id) or extract_title_performer(info)
            cover = await make_cover(thumb)
            if cover:
                extra_files.append(cover)
            sent = await bot.send_audio(
                chat_id,
                audio=FSInputFile(file_path),
                thumbnail=FSInputFile(cover) if cover else None,
                title=title,
                performer=performer,
                duration=int(info.get("duration") or 0),
                caption=caption_for(title, performer),
                reply_markup=reply_markup,
                disable_notification=reply_markup is None,
            )
            await save_cache(
                video_id=video_id,
                file_id=sent.audio.file_id,
                title=title,
                performer=performer,
                duration=sent.audio.duration or 0,
            )
            return await get_cached(video_id), sent
    finally:
        for path in [file_path, *extra_files]:
            if path and os.path.exists(path):
                os.remove(path)
        if not lock.locked():
            _video_locks.pop(video_id, None)


def download_error_text(error: Exception) -> str:
    if isinstance(error, TooLongError):
        return f"❌ Слишком длинное видео или прямой эфир (лимит {MAX_DURATION // 60} мин)."
    if isinstance(error, TooBigError):
        return "❌ Файл слишком большой (лимит Telegram — 50 МБ)."
    if isinstance(error, TimeoutError):
        return "⏳ YouTube слишком долго отдаёт трек. Попробуйте ещё раз или другой вариант."
    if isinstance(error, yt_dlp.utils.DownloadError):
        return "❌ YouTube не отдал этот трек. Попробуйте другой вариант."
    return "❌ Что-то пошло не так. Попробуйте ещё раз позже."


async def deliver_track(message: Message, user_id: int, video_id: str) -> bool | None:
    """Отправляет трек в чат (из кэша или со скачиванием).

    True — отправлен, False — ошибка скачивания, None — упёрлись в лимит.
    """
    await log_activity(user_id)

    cached = await get_cached(video_id)
    if cached:
        await send_cached_audio(message, cached)
        await add_to_history(user_id, video_id, cached["title"], cached["performer"])
        return True

    if await rate_limited(message, user_id, download_limiter, "загрузок"):
        return None

    queue_note = f" (в очереди: {downloader.pending})" if downloader.pending else ""
    status_msg = await message.answer(f"⏳ Скачиваю трек...{queue_note}")
    try:
        cached, sent = await fetch_track(video_id, message.chat.id, track_keyboard(video_id))
        if sent is None:  # успел скачать кто-то другой
            await send_cached_audio(message, cached)
        await add_to_history(user_id, video_id, cached["title"], cached["performer"])
        try:
            await status_msg.delete()
        except Exception:
            pass
        return True
    except Exception as e:
        if isinstance(e, (TooLongError, TooBigError)):
            pass
        elif isinstance(e, TimeoutError):
            logger.warning("download timeout for %s", video_id)
        else:
            logger.exception("download error for %s", video_id)
        try:
            await status_msg.edit_text(download_error_text(e))
        except Exception:
            pass
    return False


@dp.callback_query(F.data.startswith("dl:"))
async def handle_download(callback: CallbackQuery):
    video_id = callback.data.split(":", 1)[1]
    cached = await get_cached(video_id)
    await callback.answer("Отправлено из кэша" if cached else "Скачиваю...")
    await deliver_track(callback.message, callback.from_user.id, video_id)


# --- Автовыбор лучшей версии для найденной песни ---


async def auto_deliver(message: Message, user_id: int, query: str, artist: str, title: str):
    """Находит песню и сразу присылает трек.

    Сначала релиз из YouTube Music (чистая студийная запись), если его нет —
    лучшая версия с обычного YouTube. Если ничего не подошло — список результатов.
    """
    await bot.send_chat_action(message.chat.id, "upload_voice")
    best = pick_best_song(await search_releases(query, 10), artist, title, MAX_DURATION)
    if not best:
        try:
            results = await search_youtube(query, 8)
        except Exception as e:
            logger.warning("auto search failed for %r: %s", query, e)
            results = []
        best = pick_best(results, artist, title, MAX_DURATION) if results else None
    if not best:
        await handle_search(message, user_id, query)
        return
    # False — не скачалось: показываем список; None — лимит: ничего не делаем
    if await deliver_track(message, user_id, best["id"]) is False:
        await handle_search(message, user_id, query)


# --- Inline-режим: @бот название — в любом чате ---

def _inline_title(item: dict) -> tuple[str, str]:
    """(название, исполнитель) для результата поиска любого источника."""
    if item.get("source") == "ytm":
        return item["title"], item.get("artist") or ""
    title, performer = extract_title_performer(item)
    return title, ("" if performer == "Unknown" else performer)


def _loading_keyboard() -> InlineKeyboardMarkup:
    # Клавиатура обязательна: без неё Telegram не пришлёт inline_message_id
    builder = InlineKeyboardBuilder()
    builder.button(text="⏳ Загружаю трек...", callback_data="noop")
    return builder.as_markup()


def build_inline_article(item: dict) -> InlineQueryResultArticle:
    """Результат inline для ещё не скачанного трека: при выборе — «⏳ Загружаю…», потом аудио."""
    vid = item["id"]
    duration = item.get("duration") or 0
    title, artist = _inline_title(item)
    name = f"{artist} — {title}" if artist else title
    details = [fmt_duration(duration)] if duration else []
    if item.get("album"):
        details.append(item["album"])
    return InlineQueryResultArticle(
        id=f"d_{vid}",
        title=name[:100],
        description=("⬇️ " + " · ".join(details))[:100],
        thumbnail_url=item.get("thumb") or f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
        input_message_content=InputTextMessageContent(message_text=f"⏳ Загружаю: {name}"[:4000]),
        reply_markup=_loading_keyboard(),
    )


@dp.inline_query()
async def inline_search(query: InlineQuery):
    text = query.query.strip()
    user_id = query.from_user.id
    results = []

    if len(text) < 2:
        # Пустой запрос — недавно слушали (только то, что уже в кэше)
        for t in await get_recent_history(user_id, limit=10):
            cached = await get_cached(t["video_id"])
            if cached:
                results.append(InlineQueryResultCachedAudio(id=f"c_{t['video_id']}", audio_file_id=cached["file_id"]))
        await query.answer(results, cache_time=10, is_personal=True)
        return

    if user_id not in ADMIN_IDS and inline_limiter.check(user_id):
        await query.answer([], cache_time=5, is_personal=True)
        return

    items = await search_releases(text, 10)
    if not items:
        try:
            items = await search_youtube(text, 10)
        except Exception as e:
            logger.warning("inline search failed for %r: %s", text, e)
            items = []

    for item in items:
        vid = item["id"]
        duration = item.get("duration") or 0
        if duration and duration > MAX_DURATION:
            continue
        cached = await get_cached(vid)
        if cached:
            results.append(InlineQueryResultCachedAudio(id=f"c_{vid}", audio_file_id=cached["file_id"]))
            continue
        if not STORAGE_CHAT_ID:
            continue  # без служебного чата загрузить новый трек в inline нельзя
        results.append(build_inline_article(item))
    await query.answer(results[:20], cache_time=60)


@dp.chosen_inline_result(F.result_id.startswith("d_"))
async def inline_chosen(chosen: ChosenInlineResult):
    """Пользователь выбрал ещё не скачанный трек: качаем и подменяем текст на аудио."""
    video_id = chosen.result_id[2:]
    msg_id = chosen.inline_message_id
    user_id = chosen.from_user.id
    if not msg_id:
        return

    if user_id not in ADMIN_IDS and download_limiter.check(user_id):
        await bot.edit_message_text(inline_message_id=msg_id, text="⏳ Слишком много загрузок. Попробуйте через минуту.")
        return
    try:
        cached, sent = await fetch_track(video_id, STORAGE_CHAT_ID)
        if sent is not None:
            try:  # file_id остаётся рабочим и после удаления служебного сообщения
                await sent.delete()
            except Exception:
                pass
        await bot.edit_message_media(
            inline_message_id=msg_id,
            media=InputMediaAudio(
                media=cached["file_id"],
                title=cached["title"],
                performer=cached["performer"],
                duration=cached["duration"],
            ),
        )
        await add_to_history(user_id, video_id, cached["title"], cached["performer"])
        await log_activity(user_id)
    except Exception as e:
        if not isinstance(e, (TooLongError, TooBigError, TimeoutError)):
            logger.exception("inline download error for %s", video_id)
        try:
            await bot.edit_message_text(inline_message_id=msg_id, text=download_error_text(e))
        except Exception:
            pass


async def notify_admins(text: str):
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text)
        except Exception as e:
            logging.getLogger("alerts").warning("Админ %s недоступен: %s", admin_id, e)


async def cleanup_limiters():
    while True:
        await asyncio.sleep(600)
        for limiter in (download_limiter, recognize_limiter, search_limiter, inline_limiter):
            limiter.cleanup()


BOT_COMMANDS = [
    BotCommand(command="start", description="Главное меню"),
    BotCommand(command="history", description="Недавно слушали"),
    BotCommand(command="cancel", description="Отменить ввод"),
]


async def setup_bot_profile():
    """Меню команд и описание бота в профиле. Ошибки не критичны."""
    try:
        await bot.set_my_commands(BOT_COMMANDS)
        await bot.set_my_short_description(
            "Найду и пришлю любую песню. Узнаю трек по записи или по строчке из текста."
        )
        await bot.set_my_description(
            "🎵 Напишите название песни или исполнителя — пришлю трек.\n"
            "🎤 Запишите голосовое, пока играет музыка, — узнаю песню.\n"
            "🔤 Помните только слова? Найду по строчке из текста.\n"
            "📋 Плейлисты, ❤️ любимое и рекомендации похожей музыки."
        )
    except Exception:
        logger.warning("Не удалось обновить профиль бота", exc_info=True)


async def main():
    await init_db()
    await setup_bot_profile()
    if ADMIN_IDS:
        alert_handler.start(notify_admins)
        await notify_admins(f"✅ OpenMusic v{VERSION} запущен")
    asyncio.create_task(cleanup_limiters(), name="limiters-cleanup")
    await downloader.start()
    logger.info("Bot starting polling...")
    try:
        await dp.start_polling(bot)
    finally:
        await downloader.stop()
        await alert_handler.stop()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
