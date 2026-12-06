import asyncio
import logging
import os
import random
import re
import tempfile
import time
from collections import deque
from urllib.parse import quote
from collections import defaultdict
from logging.handlers import RotatingFileHandler
from pathlib import Path

import yt_dlp
from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, StateFilter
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

import database
from backup import human_size, make_backup, rotate, verify_backup

from database import (
    add_to_history,
    add_track_to_playlist,
    add_tracks_bulk,
    create_playlist,
    create_playlist_unique,
    delete_user_data,
    delete_playlist,
    get_all_user_tracks,
    get_cached,
    get_or_create_share_code,
    get_shared_playlist,
    get_source_stats,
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
    register_user,
    remove_track_from_playlist,
    rename_playlist,
    save_cache,
)
from downloader import MAX_DURATION, Downloader, QueueFullError, TooLongError, UserQueueLimitError
from ops import AdminAlertHandler, NetworkNoiseFilter, RateLimiter
from importer import (
    MAX_IMPORT_TRACKS,
    detect_link,
    fetch_youtube_playlist_sync,
    fetch_yandex_sync,
    parse_text_list,
    rows_to_items,
)
from ocr import screenshot_rows
from tracks import (
    caption_for,
    extract_title_performer,
    fmt_duration,
    pick_best,
    pick_best_song,
    playback_plan,
    text_overlap,
)
from ytmusic import search_songs_sync
from music_api import get_similar_artists, get_similar_tracks
from recognizer import find_lyrics_url, genius_token, recognize_file, search_by_lyrics

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "2"))
MAX_FILE_SIZE = 50 * 1024 * 1024  # лимит Telegram Bot API
MAX_PLAY_TRACKS = 50  # сколько треков максимум отправлять за раз в «Воспроизвести»
VERSION = "1.9.2"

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

class RetrySession(AiohttpSession):
    """Повторяет запрос к Telegram, если соединение не установилось (запрос точно не дошёл).

    Сбои вида «Cannot connect to host api.telegram.org [Connection reset by peer]»
    на VPS случаются на секунду-другую; повтор через 1–5 с почти всегда проходит.
    Ошибки после отправки не повторяем — иначе можно продублировать сообщение.
    """

    async def make_request(self, bot, method, timeout=None):
        for attempt in range(3):
            try:
                return await super().make_request(bot, method, timeout)
            except TelegramNetworkError as e:
                if "Cannot connect to host" not in str(e) or attempt == 2:
                    raise
                logger.warning("Telegram недоступен (%s), повтор через %d с", e, 1 + 2 * attempt)
                await asyncio.sleep(1 + 2 * attempt)


bot = Bot(token=BOT_TOKEN, session=RetrySession())
dp = Dispatcher()
downloader = Downloader(
    max_workers=MAX_WORKERS,
    max_queue=int(os.getenv("MAX_QUEUE", "40")),                 # больше — «сейчас много запросов»
    max_per_user=int(os.getenv("MAX_QUEUE_PER_USER", "3")),      # чтобы один не занял всю очередь
)

# Ошибки уровня ERROR уходят админам в Telegram
alert_handler = AdminAlertHandler(throttle=600, max_per_hour=20)
alert_handler.addFilter(NetworkNoiseFilter(threshold=3, window=300))   # одиночные сетевые сбои — не тревога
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
BTN_IMPORT = "📥 Импорт плейлиста"

# Telegram отдаёт ботам файлы до 20 МБ
MAX_RECOGNIZE_FILE = 20 * 1024 * 1024

# Inline-режим: файл трека сначала загружается в служебный чат (по умолчанию —
# личка первого админа, сообщение сразу удаляется), чтобы получить file_id
STORAGE_CHAT_ID = int(os.getenv("STORAGE_CHAT_ID") or (min(ADMIN_IDS) if ADMIN_IDS else 0))
inline_limiter = RateLimiter(int(os.getenv("LIMIT_INLINE_PER_MIN", "40")), 60)

# Бэкап базы: каждую ночь копия в data/backups, раз в неделю — файл админу в Telegram
BACKUP_HOUR_UTC = int(os.getenv("BACKUP_HOUR_UTC", "1"))         # 01:00 UTC = 04:00 МСК
BACKUP_SEND = os.getenv("BACKUP_SEND", "weekly").lower()           # weekly | daily | off
BACKUP_KEEP_DAILY = int(os.getenv("BACKUP_KEEP_DAILY", "7"))
BACKUP_KEEP_WEEKLY = int(os.getenv("BACKUP_KEEP_WEEKLY", "4"))


class TooBigError(Exception):
    """Файл больше лимита Telegram (50 МБ)."""


class NewPlaylist(StatesGroup):
    name = State()


class Feedback(StatesGroup):
    text = State()


class LyricsSearch(StatesGroup):
    text = State()


class RenamePlaylist(StatesGroup):
    name = State()


class ImportPlaylist(StatesGroup):
    collect = State()   # собираем треки: скриншоты, ссылки, текст
    name = State()      # спрашиваем название плейлиста


def get_main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_PLAYLISTS), KeyboardButton(text=BTN_NEW)],
            [KeyboardButton(text=BTN_RECOMMEND), KeyboardButton(text=BTN_SHUFFLE)],
            [KeyboardButton(text=BTN_LYRICS), KeyboardButton(text=BTN_RECOGNIZE)],
            [KeyboardButton(text=BTN_IMPORT)],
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
    """🎶 название — прислать треки в чат по порядку; ⚙️ — управление плейлистом."""
    builder = InlineKeyboardBuilder()
    for pl in playlists:
        builder.button(text=f"🎶 {pl['name']}"[:60], callback_data=f"playpl:{pl['id']}:0")
        builder.button(text="⚙️", callback_data=f"editpl:{pl['id']}")
    builder.adjust(*([2] * len(playlists)))
    return builder.as_markup()


PLAYLISTS_TITLE = (
    "Ваши плейлисты. Нажмите на название — пришлю треки в чат по порядку; "
    "⚙️ — управление."
)
PLAY_HINT = "Нажмите ▶️ на первом треке — Telegram сыграет остальные по порядку."


# Метрики с момента запуска — для /stats (оценка нагрузки)
METRICS = {
    "started": time.time(),
    "downloads": 0,          # скачано с YouTube
    "download_failed": 0,
    "cache_hits": 0,         # отдано из кэша без скачивания
    "queue_rejected": 0,     # отказ: очередь переполнена
    "max_queue_seen": 0,     # самая длинная очередь с запуска
    "download_seconds": deque(maxlen=200),
}

BOT_USERNAME = ""          # заполняется при запуске (bot.me())

_playbacks: dict[int, asyncio.Task] = {}   # user_id -> текущее воспроизведение


def stop_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="⏹ Остановить", callback_data="stop")
    return builder.as_markup()


async def _send_album(message: Message, rows: list[dict]):
    """Треки из кэша: один — с кнопками, несколько — альбомом (до 10)."""
    if len(rows) == 1:
        send = lambda: send_cached_audio(message, rows[0])  # noqa: E731
    else:
        media = [InputMediaAudio(media=r["file_id"]) for r in rows]
        send = lambda: message.answer_media_group(media=media)  # noqa: E731
    try:
        await send()
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after + 1)
        await send()
    await asyncio.sleep(1)


def start_playback(message: Message, user_id: int, tracks: list, title: str,
                   offset: int = 0, next_data: str | None = None):
    """Запускает воспроизведение (предыдущее у этого пользователя останавливается).

    next_data — callback_data кнопки «Следующие N» с плейсхолдером {offset}.
    """
    old = _playbacks.pop(user_id, None)
    if old and not old.done():
        old.cancel()
    _playbacks[user_id] = asyncio.create_task(
        _playback(message, user_id, tracks, title, offset, next_data), name=f"playback-{user_id}"
    )


async def _playback(message: Message, user_id: int, tracks: list, title: str,
                    offset: int, next_data: str | None):
    """Отправляет треки строго по порядку: плеер Telegram играет аудио из чата друг за другом.

    Треки из кэша уходят сразу (альбомами), недостающие скачиваются на своём месте —
    пока играют первые треки, следующие догружаются.
    """
    chunk = tracks[offset: offset + MAX_PLAY_TRACKS]
    total = len(tracks)
    span = f"треки {offset + 1}–{offset + len(chunk)} из {total}" if total > len(chunk) else f"{total} треков"
    head = f"📤 Присылаю {title}: {span}, по порядку."
    header = await message.answer(head, reply_markup=stop_keyboard())
    failed = 0
    try:
        ids = [t["video_id"] for t in chunk]
        meta = {t["video_id"]: t for t in chunk}
        rows = {}
        for vid in ids:
            row = await get_cached(vid)
            if row:
                rows[vid] = row
        plan = playback_plan(ids, set(rows))
        to_download = sum(1 for kind, _ in plan if kind == "download")
        downloaded = 0
        for kind, vids in plan:
            if kind == "album":
                await _send_album(message, [rows[v] for v in vids])
                continue
            vid = vids[0]
            t = meta[vid]
            downloaded += 1
            if t.get("title") and t.get("performer") not in (None, "", "Unknown"):
                known_meta.setdefault(vid, (t["title"][:64], t["performer"][:64]))
            try:
                await header.edit_text(
                    f"{head}\n⬇️ Загружаю недостающие: {downloaded} из {to_download}…",
                    reply_markup=stop_keyboard(),
                )
            except Exception:
                pass
            async def on_wait(position: int, seconds: float):
                await header.edit_text(
                    f"{head}\n⏳ Загружаю {downloaded} из {to_download}: в очереди {position}-й, "
                    f"ожидание {fmt_wait(seconds)}…",
                    reply_markup=stop_keyboard(),
                )

            try:
                for attempt in range(8):   # очередь переполнена — подождать и повторить (до ~2 мин)
                    try:
                        # user_id=None: плейлист качает по одному треку, лимит «3 в очереди» не нужен
                        row, sent = await fetch_track(vid, message.chat.id, track_keyboard(vid),
                                                      user_id=None, on_wait=on_wait)
                        break
                    except QueueFullError:
                        if attempt == 7:
                            raise
                        await asyncio.sleep(15)
                if sent is None:
                    await send_cached_audio(message, row)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                failed += 1
                logger.warning("playback download failed for %s: %s", vid, e)

        try:
            await header.edit_text(head)
        except Exception:
            pass
        text = f"✅ {title}: все треки в чате. {PLAY_HINT}"
        if failed:
            text += f"\n⚠️ Не удалось загрузить треков: {failed}."
        builder = InlineKeyboardBuilder()
        next_offset = offset + len(chunk)
        if next_data and next_offset < total:
            builder.button(
                text=f"📤 Прислать следующие {min(MAX_PLAY_TRACKS, total - next_offset)}",
                callback_data=next_data.format(offset=next_offset),
            )
        await message.answer(text, reply_markup=builder.as_markup() if next_data and next_offset < total else None)
    except asyncio.CancelledError:
        try:
            await header.edit_text(f"⏹ {title}: воспроизведение остановлено.")
        except Exception:
            pass
        raise
    finally:
        if _playbacks.get(user_id) is asyncio.current_task():
            _playbacks.pop(user_id, None)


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

_SOURCE_TAG = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

WELCOME = (
    "👋 Привет! Я <b>OpenMusic</b> — помогаю найти и узнать музыку.\n\n"
    "🎤 <b>Узнаю песню</b> по голосовому или кружку — запишите 10–15 секунд, пока играет трек.\n"
    "🔤 <b>Найду по строчке</b> из текста — кнопка «По словам».\n"
    "📥 <b>Перенесу плейлист</b> из Spotify, VK, Яндекс Музыки — по скриншоту или ссылке.\n"
    "🔁 <b>Подберу похожую музыку</b> под ваш вкус.\n"
    "🔎 Или просто напишите название песни.\n\n"
    "Подробнее — /help"
)

HELP = (
    "📖 <b>Как пользоваться OpenMusic</b>\n\n"
    "<b>Узнать песню.</b> Пока играет музыка, запишите голосовое или кружок на 10–15 секунд "
    "(или пришлите аудио/видео).\n\n"
    "<b>Найти по словам.</b> «🔤 По словам» → строчка из песни.\n\n"
    "<b>Поиск.</b> Напишите название или исполнителя. Сначала — релизные версии, "
    "кнопка «📺 Клипы, лайвы, ремиксы» — остальное.\n\n"
    "<b>Под каждым треком:</b> ❤️ в «Любимое», ➕ в плейлист, 🔁 похожие треки, "
    "📝 текст песни.\n\n"
    "<b>Плейлисты.</b> «📋 Плейлисты» → нажмите на название — пришлю треки по порядку, "
    "нажмите ▶️ на первом, и Telegram сыграет остальные подряд. "
    "⚙️ — переименовать, перемешать, 🔗 поделиться ссылкой с друзьями.\n\n"
    "<b>Перенос плейлиста.</b> «📥 Импорт плейлиста» → скриншоты списка, ссылка "
    "(YouTube, Яндекс Музыка) или список текстом.\n\n"
    "<b>В любом чате:</b> напишите <code>@{bot} название</code> — и отправьте трек собеседнику.\n\n"
    "/history — недавно слушали · /feedback — написать нам · /privacy — какие данные храним"
)


@dp.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext, command: CommandObject):
    await state.clear()
    user_id = message.from_user.id
    payload = (command.args or "").strip()
    share_code = payload[3:] if payload.startswith("pl_") else None
    source = "share" if share_code else (payload if _SOURCE_TAG.match(payload) else "direct")
    is_new = await register_user(user_id, source)
    await log_activity(user_id)

    if is_new or not share_code:
        await message.answer(WELCOME, parse_mode="HTML", reply_markup=get_main_keyboard())
    if share_code:
        await show_shared_playlist(message, user_id, share_code)


@dp.message(Command("help"))
async def cmd_help(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(HELP.format(bot=BOT_USERNAME or "бот"), parse_mode="HTML",
                         reply_markup=get_main_keyboard())


PRIVACY = (
    "🔒 <b>Какие данные хранит OpenMusic</b>\n\n"
    "• ваш Telegram ID (без имени и номера телефона);\n"
    "• ваши плейлисты и историю прослушанных треков — для «Недавно слушали» и рекомендаций;\n"
    "• время действий в боте — для общей статистики;\n"
    "• откуда вы пришли (метка ссылки), если пришли по ссылке.\n\n"
    "Голосовые и скриншоты используются только для распознавания и сразу удаляются. "
    "Технические логи (ошибки, поисковые запросы) хранятся несколько дней и затем перезаписываются. "
    "Данные не продаются и не передаются третьим лицам.\n\n"
    "Удалить всё о себе — /deletemydata"
)


@dp.message(Command("privacy"))
async def cmd_privacy(message: Message):
    await message.answer(PRIVACY, parse_mode="HTML")


@dp.message(Command("deletemydata"))
async def cmd_delete_my_data(message: Message):
    builder = InlineKeyboardBuilder()
    builder.button(text="🗑 Да, удалить всё", callback_data="delme:yes")
    builder.button(text="Отмена", callback_data="delme:no")
    builder.adjust(2)
    await message.answer(
        "Удалить все ваши плейлисты, историю и статистику? Это нельзя отменить.",
        reply_markup=builder.as_markup(),
    )


@dp.callback_query(F.data.startswith("delme:"))
async def delete_my_data(callback: CallbackQuery):
    await callback.answer()
    if callback.data == "delme:no":
        await callback.message.edit_text("Ничего не удалено.")
        return
    counts = await delete_user_data(callback.from_user.id)
    await callback.message.edit_text(
        f"🗑 Удалено: плейлистов — {counts['playlists']}, записей истории — {counts['history']}. "
        "Если снова воспользуетесь ботом, данные начнут сохраняться заново."
    )


# --- Обратная связь ---

@dp.message(Command("feedback"))
async def cmd_feedback(message: Message, state: FSMContext):
    await state.set_state(Feedback.text)
    await message.answer(
        "💬 Напишите, что понравилось, что сломалось или чего не хватает — одним сообщением "
        "(или /cancel). Ответ придёт сюда же."
    )


@dp.message(StateFilter(Feedback.text), F.text)
async def feedback_entered(message: Message, state: FSMContext):
    if message.text.startswith("/"):
        return
    await state.clear()
    user = message.from_user
    who = user.full_name + (f" (@{user.username})" if user.username else "")
    text = (
        f"💬 Отзыв от {who}\nID: {user.id}\n\n{message.text[:3500]}\n\n"
        "↩️ Ответьте на это сообщение — ответ уйдёт пользователю."
    )
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text)
        except Exception as e:
            logger.warning("feedback to admin %s failed: %s", admin_id, e)
    await message.answer("Спасибо! Сообщение передано команде 🙌", reply_markup=get_main_keyboard())


_FEEDBACK_ID = re.compile(r"^ID: (\d+)$", re.M)


def feedback_user_id(text: str | None) -> int | None:
    """ID пользователя из пересланного админу отзыва."""
    m = _FEEDBACK_ID.search(text or "")
    return int(m.group(1)) if m and (text or "").startswith("💬 Отзыв от") else None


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
        builder.button(text=f"🎵 {i}. {name}"[:60], callback_data=f"dl:{t['video_id']}")
    builder.adjust(1)
    await message.answer(
        "🕘 Недавно слушали:\n\n" + "\n".join(lines)[:3800],
        reply_markup=builder.as_markup(),
    )


@dp.message(Command("backup"))
async def cmd_backup(message: Message):
    """Админ: сделать бэкап прямо сейчас и прислать файл."""
    if message.from_user.id not in ADMIN_IDS:
        return
    status = await message.answer("🗄 Делаю бэкап базы…")
    try:
        await run_backup(send_to=message.chat.id)
        await status.delete()
    except Exception as e:
        logger.exception("manual backup failed")
        await status.edit_text(f"❌ Бэкап не удался: {e}")


@dp.message(Command("stats"))
async def cmd_stats(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return
    stats = await get_stats()
    sources = await get_source_stats()
    durations = list(METRICS["download_seconds"])
    avg = sum(durations) / len(durations) if durations else 0
    uptime_h = (time.time() - METRICS["started"]) / 3600
    served = METRICS["downloads"] + METRICS["cache_hits"]
    hit_rate = METRICS["cache_hits"] / served * 100 if served else 0
    lines = [
        "📊 <b>Статистика</b>",
        f"Сегодня: {stats['today']} · за 30 дней: {stats['month']} · всего: {stats['total']}",
        "",
        "<b>Откуда пришли</b> (всего / активны 7 дн / вернулись):",
    ]
    for row in sources:
        lines.append(f"• {row['source']}: {row['users']} / {row['active7']} / {row['returned']}")
    lines += [
        "",
        f"<b>Нагрузка</b> за {uptime_h:.1f} ч работы:",
        f"Скачано: {METRICS['downloads']} (ошибок {METRICS['download_failed']}), "
        f"из кэша: {METRICS['cache_hits']} ({hit_rate:.0f}%)",
        f"Среднее скачивание: {avg:.1f} с · очередь сейчас: {downloader.pending} "
        f"(макс. {METRICS['max_queue_seen']}) · отказов из-за очереди: {METRICS['queue_rejected']}",
        f"Пропускная способность: ~{int(3600 / max(downloader.avg_duration, 1) * MAX_WORKERS)} новых треков в час",
    ]
    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("link"))
async def cmd_link(message: Message, command: CommandObject):
    """Админ: /link tiktok1 → ссылка с меткой источника для рекламы."""
    if message.from_user.id not in ADMIN_IDS:
        return
    tag = (command.args or "").strip()
    if not _SOURCE_TAG.match(tag) or tag.startswith("pl_"):
        await message.answer("Формат: /link метка (латиница, цифры, _ и -, до 64 символов), например /link tiktok_dec1")
        return
    await message.answer(
        f"🔗 Ссылка для «{tag}»:\nhttps://t.me/{BOT_USERNAME}?start={tag}\n\n"
        "Кто впервые придёт по ней, будет учтён в /stats под этой меткой.",
        disable_web_page_preview=True,
    )


@dp.message(F.text == BTN_PLAYLISTS)
async def btn_playlists(message: Message, state: FSMContext):
    await state.clear()
    await log_activity(message.from_user.id)
    playlists = await get_user_playlists(message.from_user.id)
    if not playlists:
        await message.answer("У вас пока нет плейлистов.\nНажмите «➕ Новый плейлист».")
        return
    await message.answer(PLAYLISTS_TITLE, reply_markup=playlists_keyboard(playlists))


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
    start_playback(message, user_id, tracks, "🔀 Все треки вперемешку")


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


# --- Импорт плейлиста ---

IMPORT_HELP = (
    "📥 <b>Импорт плейлиста</b>\n\n"
    "Пришлите любым способом, можно комбинировать:\n"
    "• <b>скриншоты</b> списка треков — можно несколько сразу (Spotify, VK Музыка, Apple Music, Яндекс…);\n"
    "• <b>ссылку</b> на плейлист YouTube / YouTube Music или на публичный плейлист / альбом Яндекс Музыки;\n"
    "• <b>список текстом</b>: «Исполнитель — Песня», по строке на трек.\n\n"
    "Когда всё отправите, нажмите «✅ Готово»."
)
_import_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
_import_running: set[int] = set()


def import_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="✅ Готово", callback_data="imp:done")
    builder.button(text="❌ Отмена", callback_data="imp:cancel")
    builder.adjust(2)
    return builder.as_markup()


@dp.message(Command("import"))
@dp.message(F.text == BTN_IMPORT)
async def start_import(message: Message, state: FSMContext):
    await state.set_state(ImportPlaylist.collect)
    await state.update_data(items=[], suggested=None, status_id=None)
    await message.answer(IMPORT_HELP, parse_mode="HTML", reply_markup=import_keyboard())


async def add_import_items(message: Message, state: FSMContext, items: list[dict], suggested: str | None = None):
    """Добавляет треки в собираемый список и обновляет одно сообщение-счётчик."""
    user_id = message.from_user.id
    async with _import_locks[user_id]:   # альбом скриншотов приходит параллельно
        data = await state.get_data()
        collected = data.get("items") or []
        seen = {(i.get("video_id") or i["query"]).lower() for i in collected}
        added = 0
        for item in items:
            key = (item.get("video_id") or item["query"]).lower()
            if key in seen or len(collected) >= MAX_IMPORT_TRACKS:
                continue
            seen.add(key)
            collected.append(item)
            added += 1
        update = {"items": collected}
        if suggested and not data.get("suggested"):
            update["suggested"] = suggested
        text = (
            f"📥 Собрано треков: <b>{len(collected)}</b> (+{added}).\n"
            "Можно прислать ещё или нажать «✅ Готово»."
        )
        if len(collected) >= MAX_IMPORT_TRACKS:
            text += f"\n\nДостигнут лимит: {MAX_IMPORT_TRACKS} треков за один импорт."
        status_id = data.get("status_id")
        edited = False
        if status_id:
            try:
                await bot.edit_message_text(
                    text, chat_id=message.chat.id, message_id=status_id,
                    parse_mode="HTML", reply_markup=import_keyboard(),
                )
                edited = True
            except Exception:
                pass
        if not edited:
            sent = await message.answer(text, parse_mode="HTML", reply_markup=import_keyboard())
            update["status_id"] = sent.message_id
        await state.update_data(**update)
    return added


@dp.message(StateFilter(ImportPlaylist.collect), F.photo | F.document.mime_type.startswith("image/"))
async def import_screenshot(message: Message, state: FSMContext):
    media = message.photo[-1] if message.photo else message.document
    await bot.send_chat_action(message.chat.id, "typing")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "shot"
        await bot.download(media, destination=path)
        try:
            rows = await asyncio.wait_for(asyncio.to_thread(screenshot_rows, str(path)), 90)
        except TimeoutError:
            rows = []
    items = rows_to_items(rows)
    if not items:
        await message.reply(
            "🤔 На этом скриншоте не нашёл треков. Лучше присылать скриншот самого списка, "
            "без размытия и сильного масштабирования."
        )
        return
    await add_import_items(message, state, items)


async def _fetch_link(kind: str, url: str) -> tuple[str, list[dict]]:
    func = fetch_youtube_playlist_sync if kind == "youtube" else fetch_yandex_sync
    return await asyncio.wait_for(asyncio.to_thread(func, url), 90)


@dp.message(StateFilter(ImportPlaylist.collect), F.text)
async def import_text(message: Message, state: FSMContext):
    text = message.text.strip()
    if text.startswith("/"):
        return
    link = detect_link(text)
    if link:
        kind, url = link
        if kind in ("spotify", "vk"):
            service = "Spotify" if kind == "spotify" else "VK Музыка"
            await message.answer(
                f"😔 {service} не даёт сторонним ботам читать плейлисты по ссылке.\n"
                "Пришлите <b>скриншоты</b> списка треков или список текстом — так сработает.",
                parse_mode="HTML",
            )
            return
        if kind == "other":
            await message.answer(
                "По ссылке умею только YouTube / YouTube Music и Яндекс Музыку. "
                "Для других сервисов пришлите скриншоты или список текстом."
            )
            return
        await bot.send_chat_action(message.chat.id, "typing")
        try:
            name, items = await _fetch_link(kind, url)
        except Exception as e:
            logger.warning("import link failed (%s): %s", url, e)
            hint = (
                "Проверьте, что плейлист публичный: в Яндекс Музыке — «Настройки → Публичный доступ "
                "к моей фонотеке». Ссылки вида music.yandex.ru/users/…/playlists/… и /album/… работают."
                if kind == "yandex" else "Проверьте, что плейлист открыт по ссылке."
            )
            await message.answer(f"😔 Не получилось открыть плейлист. {hint}\nИли пришлите скриншоты.")
            return
        if not items:
            await message.answer("В этом плейлисте не нашёл треков.")
            return
        await add_import_items(message, state, items, suggested=name)
        return

    items = parse_text_list(text)
    if not items:
        await message.answer("Не нашёл в сообщении треков. Формат: «Исполнитель — Песня», по строке на трек.")
        return
    await add_import_items(message, state, items)


@dp.callback_query(F.data == "imp:cancel")
async def import_cancel(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer()
    await callback.message.edit_text("Импорт отменён.")


@dp.callback_query(F.data == "imp:done")
async def import_done(callback: CallbackQuery, state: FSMContext):
    if await state.get_state() != ImportPlaylist.collect.state:
        await callback.answer("Импорт уже завершён или отменён.", show_alert=True)
        return
    data = await state.get_data()
    if not data.get("items"):
        await callback.answer("Пока ничего не собрано — пришлите скриншоты, ссылку или список.", show_alert=True)
        return
    await state.set_state(ImportPlaylist.name)
    await callback.answer()
    suggested = (data.get("suggested") or "")[:50]
    builder = InlineKeyboardBuilder()
    if suggested:   # название пришло из ссылки (плейлист YouTube / Яндекса) — можно оставить
        builder.button(text=f"Оставить «{suggested}»"[:60], callback_data="imp:name")
    await callback.message.answer(
        f"Собрано треков: {len(data['items'])}.\n✏️ Как назвать плейлист? Напишите название "
        "(до 50 символов) — под ним он будет в «📋 Плейлисты».",
        reply_markup=builder.as_markup() if suggested else None,
    )


@dp.callback_query(F.data == "imp:name")
async def import_default_name(callback: CallbackQuery, state: FSMContext):
    if await state.get_state() != ImportPlaylist.name.state:
        await callback.answer("Импорт уже завершён.", show_alert=True)
        return
    await callback.answer()
    data = await state.get_data()
    if not data.get("suggested"):
        await callback.message.answer("Напишите название плейлиста:")
        return
    await choose_import_target(callback.message, callback.from_user.id, state, data["suggested"])


@dp.message(StateFilter(ImportPlaylist.name), F.text)
async def import_name_entered(message: Message, state: FSMContext):
    name = message.text.strip()
    if not name or name.startswith("/") or len(name) > 50:
        await message.answer("Название — до 50 символов. Ещё раз:")
        return
    await choose_import_target(message, message.from_user.id, state, name)


async def choose_import_target(message: Message, user_id: int, state: FSMContext, name: str):
    """Название свободно — импортируем. Занято — спрашиваем: добавить туда, новый или другое имя."""
    existing = next((p for p in await get_user_playlists(user_id) if p["name"] == name), None)
    if not existing:
        await run_import(message, user_id, state, name)
        return
    await state.update_data(target_name=name, target_id=existing["id"])
    builder = InlineKeyboardBuilder()
    builder.button(text=f"➕ Добавить в «{name}»"[:60], callback_data="imp:merge")
    builder.button(text="🆕 Создать отдельный плейлист", callback_data="imp:new")
    builder.button(text="✏️ Другое название", callback_data="imp:rename")
    builder.adjust(1)
    await message.answer(
        f"У вас уже есть плейлист «{name}». Что сделать с новыми треками?",
        reply_markup=builder.as_markup(),
    )


@dp.callback_query(F.data.in_({"imp:merge", "imp:new", "imp:rename"}))
async def import_target_chosen(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if await state.get_state() != ImportPlaylist.name.state or not data.get("target_name"):
        await callback.answer("Импорт уже завершён.", show_alert=True)
        return
    await callback.answer()
    try:
        await callback.message.delete()
    except Exception:
        pass
    if callback.data == "imp:rename":
        await state.update_data(target_name=None, target_id=None)
        await callback.message.answer("Напишите другое название плейлиста:")
        return
    mode = "merge" if callback.data == "imp:merge" else "new"
    await run_import(callback.message, callback.from_user.id, state, data["target_name"],
                     mode=mode, target_id=data.get("target_id"))


async def find_song(item: dict) -> dict | None:
    """Ищет трек импорта: релиз в YouTube Music, иначе лучшая версия на YouTube."""
    query, artist, title = item["query"], item.get("artist") or "", item.get("title") or ""
    songs = await search_releases(query, 5)
    best = pick_best_song(songs, artist, title, MAX_DURATION) if artist and title else None
    if not best and songs and text_overlap(query, f"{songs[0]['artist']} {songs[0]['title']}") >= 0.5:
        best = songs[0]
    if best:
        return {"video_id": best["id"], "title": best["title"][:64],
                "performer": (best["artist"] or "Unknown")[:64], "duration": best["duration"]}
    try:
        results = await search_youtube(query, 3)
    except Exception:
        return None
    pick = pick_best(results, artist, title, MAX_DURATION) if artist and title else None
    if not pick:
        pick = next((r for r in results if text_overlap(query, r.get("title", "")) >= 0.5), None)
    if not pick:
        return None
    t, p = extract_title_performer(pick)
    return {"video_id": pick["id"], "title": t, "performer": p, "duration": int(pick.get("duration") or 0)}


async def run_import(message: Message, user_id: int, state: FSMContext, name: str,
                     mode: str = "new", target_id: int | None = None):
    """mode="new" — новый плейлист (имя с « (2)», если занято); "merge" — добавить в target_id."""
    data = await state.get_data()
    items = data.get("items") or []
    await state.clear()
    if user_id in _import_running:
        await message.answer("⏳ Предыдущий импорт ещё идёт, подождите.")
        return
    _import_running.add(user_id)
    await log_activity(user_id)
    total = len(items)
    status = await message.answer(f"🔎 Ищу треки: 0 из {total}…")
    results: list[dict | None] = [None] * total
    done = 0
    sem = asyncio.Semaphore(4)

    async def worker(i: int, item: dict):
        nonlocal done
        async with sem:
            if item.get("video_id"):
                results[i] = {"video_id": item["video_id"], "title": item["title"][:64],
                              "performer": (item.get("artist") or "Unknown")[:64],
                              "duration": item.get("duration") or 0}
            else:
                try:
                    results[i] = await find_song(item)
                except Exception:
                    logger.exception("import search failed for %r", item.get("query"))
            done += 1

    async def progress():
        while done < total:
            await asyncio.sleep(3)
            try:
                await status.edit_text(f"🔎 Ищу треки: {done} из {total}…")
            except Exception:
                pass

    progress_task = asyncio.create_task(progress())
    try:
        await asyncio.gather(*(worker(i, it) for i, it in enumerate(items)))
    finally:
        progress_task.cancel()
        _import_running.discard(user_id)

    found = [r for r in results if r]
    missed = [items[i]["query"] for i, r in enumerate(results) if not r]
    if not found:
        await status.edit_text("😔 Не нашёл ни одного трека. Попробуйте другой скриншот или список текстом.")
        return
    for r in found:
        if r["performer"] != "Unknown":
            known_meta[r["video_id"]] = (r["title"], r["performer"])
    target = await get_playlist(target_id, user_id) if mode == "merge" and target_id else None
    if target:
        playlist_id, final_name = target["id"], target["name"]
        added = await add_tracks_bulk(playlist_id, user_id, found)
        already = len(found) - added
        text = (f"✅ В плейлист «{final_name}» добавлено {added} треков "
                f"(найдено {len(found)} из {total}" + (f", уже были в нём: {already}" if already else "") + ").")
    else:
        playlist_id, final_name = await create_playlist_unique(user_id, name)
        added = await add_tracks_bulk(playlist_id, user_id, found)
        text = f"✅ Плейлист «{final_name}»: найдено {added} из {total} треков."
    if missed:
        shown = "\n".join(f"• {q}" for q in missed[:15])
        more = f"\n…и ещё {len(missed) - 15}" if len(missed) > 15 else ""
        text += f"\n\nНе нашлись ({len(missed)}):\n{shown}{more}"
    text += "\n\n«📤 Прислать треки» — пришлю их в чат по порядку (недостающие скачаю по ходу)."
    builder = InlineKeyboardBuilder()
    builder.button(text="📤 Прислать треки", callback_data=f"playpl:{playlist_id}:0")
    builder.button(text="⚙️ Управление", callback_data=f"editpl:{playlist_id}")
    builder.adjust(2)
    try:
        await status.delete()
    except Exception:
        pass
    await message.answer(text[:4000], reply_markup=builder.as_markup())


@dp.message(F.photo)
async def photo_hint(message: Message):
    await message.answer(
        "Это скриншот плейлиста? Нажмите «📥 Импорт плейлиста» и пришлите его ещё раз — "
        "я соберу из него плейлист."
    )


@dp.message(StateFilter(RenamePlaylist.name), F.text)
async def rename_entered(message: Message, state: FSMContext):
    name = message.text.strip()
    if not name or name.startswith("/") or len(name) > 50:
        await message.answer("Название — до 50 символов. Ещё раз или /cancel:")
        return
    data = await state.get_data()
    result = await rename_playlist(data.get("playlist_id", 0), message.from_user.id, name)
    if result == "exists":
        await message.answer("Плейлист с таким названием уже есть. Другое название:")
        return
    await state.clear()
    if result == "ok":
        await message.answer(f"✏️ Готово: «{name}».", reply_markup=get_main_keyboard())
    else:
        await message.answer("Плейлист не найден.", reply_markup=get_main_keyboard())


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


@dp.message(F.reply_to_message & F.text & F.from_user.id.in_(ADMIN_IDS))
async def admin_reply(message: Message):
    target = feedback_user_id(message.reply_to_message.text)
    if target is None:
        if not message.text.startswith("/"):
            await handle_search(message, message.from_user.id, message.text)
        return
    try:
        await bot.send_message(target, f"💬 Ответ от команды OpenMusic:\n\n{message.text}")
        await message.reply("✅ Ответ отправлен.")
    except Exception as e:
        await message.reply(f"❌ Не удалось отправить: {e}")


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
    """⚙️ Управление: играть, перемешать, переименовать, удалить, убрать треки."""
    user_id = callback.from_user.id
    pl = await get_playlist(playlist_id, user_id)
    if not pl:
        await callback.answer("Плейлист не найден.", show_alert=True)
        return
    tracks = await get_playlist_tracks(playlist_id, user_id)

    builder = InlineKeyboardBuilder()
    rows = []
    if tracks:
        builder.button(text="📤 Прислать треки", callback_data=f"playpl:{playlist_id}:0")
        builder.button(text="🔀 Вперемешку", callback_data=f"shufpl:{playlist_id}")
        rows.append(2)
    if tracks:
        builder.button(text="🔗 Поделиться", callback_data=f"share:{playlist_id}")
        rows.append(1)
    builder.button(text="✏️ Переименовать", callback_data=f"renpl:{playlist_id}")
    builder.button(text="🗑 Удалить", callback_data=f"delpl:{playlist_id}")
    rows.append(2)
    if tracks:
        text = f"⚙️ «{pl['name']}», {len(tracks)} треков. Нажмите ❌ у трека, чтобы убрать его:\n\n"
        for i, t in enumerate(tracks[:40], 1):
            text += f"{i}. {t['performer']} — {t['title']}\n"
            builder.button(text=f"❌ {i}. {t['title'][:30]}", callback_data=f"rmtrack:{playlist_id}:{t['video_id']}")
            rows.append(1)
        if len(tracks) > 40:
            text += f"…и ещё {len(tracks) - 40}\n"
    else:
        text = f"⚙️ Плейлист «{pl['name']}» пуст."
    builder.button(text="◀️ Назад к списку", callback_data="back_to_playlists")
    rows.append(1)
    builder.adjust(*rows)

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
        await callback.message.edit_text(PLAYLISTS_TITLE, reply_markup=playlists_keyboard(playlists))
    await callback.answer()


@dp.callback_query(F.data.startswith("playpl:"))
async def play_playlist(callback: CallbackQuery):
    """playpl:<id>[:<offset>] — играть плейлист с начала (или со смещения) по порядку."""
    parts = callback.data.split(":")
    playlist_id = int(parts[1])
    offset = int(parts[2]) if len(parts) > 2 else 0
    user_id = callback.from_user.id
    pl = await get_playlist(playlist_id, user_id)
    tracks = await get_playlist_tracks(playlist_id, user_id) if pl else []
    if not tracks:
        await callback.answer("Плейлист пуст или не найден.", show_alert=True)
        return
    await callback.answer("📤 Присылаю треки")
    await log_activity(user_id)
    start_playback(callback.message, user_id, tracks, f"«{pl['name']}»", offset,
                   next_data=f"playpl:{playlist_id}:{{offset}}")


@dp.callback_query(F.data.startswith("shufpl:"))
async def shuffle_playlist(callback: CallbackQuery):
    playlist_id = int(callback.data.split(":")[1])
    user_id = callback.from_user.id
    pl = await get_playlist(playlist_id, user_id)
    tracks = await get_playlist_tracks(playlist_id, user_id) if pl else []
    if not tracks:
        await callback.answer("Плейлист пуст или не найден.", show_alert=True)
        return
    await callback.answer("🔀 Перемешиваю")
    random.shuffle(tracks)
    start_playback(callback.message, user_id, tracks, f"🔀 «{pl['name']}» вперемешку")


@dp.callback_query(F.data.startswith("share:"))
async def share_playlist(callback: CallbackQuery):
    playlist_id = int(callback.data.split(":")[1])
    pl = await get_playlist(playlist_id, callback.from_user.id)
    code = await get_or_create_share_code(playlist_id, callback.from_user.id) if pl else None
    if not code or not BOT_USERNAME:
        await callback.answer("Не получилось создать ссылку.", show_alert=True)
        return
    await callback.answer()
    link = f"https://t.me/{BOT_USERNAME}?start=pl_{code}"
    share_url = "https://t.me/share/url?url={}&text={}".format(
        quote(link), quote(f"Послушай мой плейлист «{pl['name']}» 🎧")
    )
    builder = InlineKeyboardBuilder()
    builder.button(text="📤 Отправить другу", url=share_url)
    await callback.message.answer(
        f"🔗 Ссылка на плейлист «{pl['name']}»:\n{link}\n\n"
        "Кто откроет — сможет получить треки и сохранить плейлист себе. Изменения в плейлисте "
        "видны по той же ссылке.",
        reply_markup=builder.as_markup(),
        disable_web_page_preview=True,
    )


async def show_shared_playlist(message: Message, user_id: int, code: str):
    shared = await get_shared_playlist(code)
    if not shared or not shared["tracks"]:
        await message.answer("😔 Плейлист по этой ссылке удалён или пуст.")
        return
    tracks = shared["tracks"]
    lines = "\n".join(f"{i}. {caption_for(t['title'] or '?', t['performer'] or 'Unknown')}"
                      for i, t in enumerate(tracks[:10], 1))
    more = f"\n…и ещё {len(tracks) - 10}" if len(tracks) > 10 else ""
    builder = InlineKeyboardBuilder()
    builder.button(text="📤 Прислать треки", callback_data=f"shpl:{code}:0")
    if shared["owner_id"] != user_id:
        builder.button(text="💾 Сохранить себе", callback_data=f"shsave:{code}")
    builder.adjust(2)
    await message.answer(
        f"🎧 Плейлист «{shared['name']}» — {len(tracks)} треков:\n\n{lines}{more}",
        reply_markup=builder.as_markup(),
    )


@dp.callback_query(F.data.startswith("shpl:"))
async def play_shared(callback: CallbackQuery):
    _, code, offset = (callback.data.split(":") + ["0"])[:3]
    shared = await get_shared_playlist(code)
    if not shared or not shared["tracks"]:
        await callback.answer("Плейлист удалён или пуст.", show_alert=True)
        return
    await callback.answer("📤 Присылаю треки")
    await log_activity(callback.from_user.id)
    start_playback(callback.message, callback.from_user.id, shared["tracks"], f"«{shared['name']}»",
                   int(offset), next_data=f"shpl:{code}:{{offset}}")


@dp.callback_query(F.data.startswith("shsave:"))
async def save_shared(callback: CallbackQuery):
    code = callback.data.split(":", 1)[1]
    shared = await get_shared_playlist(code)
    if not shared or not shared["tracks"]:
        await callback.answer("Плейлист удалён или пуст.", show_alert=True)
        return
    user_id = callback.from_user.id
    playlist_id, name = await create_playlist_unique(user_id, shared["name"])
    added = await add_tracks_bulk(playlist_id, user_id, shared["tracks"])
    await callback.answer("💾 Сохранено")
    builder = InlineKeyboardBuilder()
    builder.button(text="📤 Прислать треки", callback_data=f"playpl:{playlist_id}:0")
    builder.button(text="⚙️ Управление", callback_data=f"editpl:{playlist_id}")
    await callback.message.answer(f"💾 Плейлист «{name}» ({added} треков) теперь у вас в «📋 Плейлисты».",
                                  reply_markup=builder.as_markup())


@dp.callback_query(F.data == "stop")
async def stop_playback(callback: CallbackQuery):
    task = _playbacks.pop(callback.from_user.id, None)
    if task and not task.done():
        task.cancel()
        await callback.answer("⏹ Остановлено")
    else:
        await callback.answer("Сейчас ничего не играет.")


@dp.callback_query(F.data.startswith("delpl:"))
async def delete_pl_confirm(callback: CallbackQuery):
    playlist_id = int(callback.data.split(":")[1])
    pl = await get_playlist(playlist_id, callback.from_user.id)
    if not pl:
        await callback.answer("Плейлист не найден.", show_alert=True)
        return
    builder = InlineKeyboardBuilder()
    builder.button(text="🗑 Да, удалить", callback_data=f"delok:{playlist_id}")
    builder.button(text="Отмена", callback_data=f"editpl:{playlist_id}")
    builder.adjust(2)
    await callback.message.edit_text(f"Удалить плейлист «{pl['name']}»?", reply_markup=builder.as_markup())
    await callback.answer()


@dp.callback_query(F.data.startswith("delok:"))
async def delete_pl(callback: CallbackQuery):
    playlist_id = int(callback.data.split(":")[1])
    if await delete_playlist(playlist_id, callback.from_user.id):
        await back_to_playlists(callback)   # он же отвечает на callback
    else:
        await callback.answer("Не удалось удалить.", show_alert=True)


@dp.callback_query(F.data.startswith("renpl:"))
async def rename_start(callback: CallbackQuery, state: FSMContext):
    playlist_id = int(callback.data.split(":")[1])
    pl = await get_playlist(playlist_id, callback.from_user.id)
    if not pl:
        await callback.answer("Плейлист не найден.", show_alert=True)
        return
    await state.set_state(RenamePlaylist.name)
    await state.update_data(playlist_id=playlist_id)
    await callback.answer()
    await callback.message.answer(f"Новое название для «{pl['name']}» (до 50 символов, или /cancel):")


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


def fmt_wait(seconds: float) -> str:
    if seconds < 60:
        return "меньше минуты"
    return f"~{round(seconds / 60)} мин"


async def fetch_track(video_id: str, chat_id: int, reply_markup=None, user_id: int | None = None,
                      on_wait=None) -> tuple[dict, Message | None]:
    """Скачивает трек и отправляет его в chat_id, сохраняет file_id в кэш.

    Возвращает (запись кэша, отправленное сообщение). Если трек уже в кэше
    (например, его только что скачал другой пользователь) — ничего не отправляет
    и возвращает (запись, None). Ошибки: TooLongError, TooBigError, TimeoutError,
    yt_dlp DownloadError, QueueFullError, UserQueueLimitError.

    on_wait(место, секунды) — вызывается, пока трек ждёт своей очереди.
    Таймаут DOWNLOAD_TIMEOUT считается от начала скачивания, а не от постановки в очередь.
    """
    lock = _video_locks[video_id]
    file_path = None
    extra_files: list[str] = []  # обложки, которые надо удалить
    try:
        async with lock:
            cached = await get_cached(video_id)
            if cached:
                return cached, None

            try:
                task = await downloader.add_task(video_id, user_id)
            except (QueueFullError, UserQueueLimitError) as e:
                if isinstance(e, QueueFullError):
                    METRICS["queue_rejected"] += 1
                raise
            METRICS["max_queue_seen"] = max(METRICS["max_queue_seen"], downloader.pending)
            try:
                last_pos = None
                while not task.started.is_set():
                    pos = downloader.position(task)
                    if on_wait and pos and pos != last_pos:
                        last_pos = pos
                        try:
                            await on_wait(pos, downloader.eta(pos))
                        except Exception:
                            pass
                    try:
                        await asyncio.wait_for(task.started.wait(), 5)
                    except TimeoutError:
                        pass
                started = time.monotonic()
                file_path, info = await asyncio.wait_for(task.future, DOWNLOAD_TIMEOUT)
            except asyncio.CancelledError:
                downloader.cancel(task)   # больше не ждём — пусть очередь не тратит на него время
                raise
            except Exception:
                METRICS["download_failed"] += 1
                raise
            METRICS["downloads"] += 1
            METRICS["download_seconds"].append(time.monotonic() - started)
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
    if isinstance(error, QueueFullError):
        return "🔥 Сейчас очень много запросов — бот скачивает треки по очереди. Попробуйте через пару минут."
    if isinstance(error, UserQueueLimitError):
        return "⏳ У вас уже несколько треков в очереди — дождитесь их, и можно заказывать ещё."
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
        METRICS["cache_hits"] += 1
        await send_cached_audio(message, cached)
        await add_to_history(user_id, video_id, cached["title"], cached["performer"])
        return True

    if await rate_limited(message, user_id, download_limiter, "загрузок"):
        return None

    status_msg = await message.answer("⏳ Скачиваю трек...")

    async def on_wait(position: int, seconds: float):
        await status_msg.edit_text(
            f"⏳ Трек в очереди: вы {position}-й, ожидание {fmt_wait(seconds)}. "
            "Пока ждёте — можно пользоваться ботом дальше."
        )

    try:
        cached, sent = await fetch_track(video_id, message.chat.id, track_keyboard(video_id),
                                         user_id=user_id, on_wait=on_wait)
        if sent is None:  # успел скачать кто-то другой
            await send_cached_audio(message, cached)
        await add_to_history(user_id, video_id, cached["title"], cached["performer"])
        try:
            await status_msg.delete()
        except Exception:
            pass
        return True
    except Exception as e:
        if isinstance(e, (TooLongError, TooBigError, QueueFullError, UserQueueLimitError)):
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
        async def on_wait(position: int, seconds: float):
            await bot.edit_message_text(
                inline_message_id=msg_id,
                text=f"⏳ Трек в очереди: {position}-й, ожидание {fmt_wait(seconds)}…",
                reply_markup=_loading_keyboard(),
            )

        cached, sent = await fetch_track(video_id, STORAGE_CHAT_ID, user_id=user_id, on_wait=on_wait)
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
        if not isinstance(e, (TooLongError, TooBigError, TimeoutError, QueueFullError, UserQueueLimitError)):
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


def backup_dir() -> Path:
    return Path(database.DB_PATH).parent / "backups"


async def run_backup(send_to: int | None = None) -> Path:
    """Копия базы → проверка → ротация; при send_to — файл в Telegram."""
    path = await asyncio.to_thread(make_backup, database.DB_PATH, str(backup_dir()))
    stats = await asyncio.to_thread(verify_backup, str(path))
    removed = await asyncio.to_thread(rotate, str(backup_dir()), BACKUP_KEEP_DAILY, BACKUP_KEEP_WEEKLY)
    logger.info("backup %s ok: %s, removed %d old", path.name, stats, len(removed))
    if send_to:
        caption = (
            f"🗄 Бэкап OpenMusic {path.name[6:16]}\n"
            f"Плейлистов: {stats['playlists']}, треков в них: {stats['tracks']}\n"
            f"Треков в кэше: {stats['cached']}, пользователей: {stats['users']}\n"
            f"Размер: {human_size(stats['size'])}. Проверка целостности пройдена ✅\n\n"
            "Восстановление — DEPLOY.md, раздел «Бэкапы»."
        )
        await bot.send_document(
            send_to, FSInputFile(path, filename=f"openmusic-{path.name}"),
            caption=caption, disable_notification=True,
        )
    return path


_background: set[asyncio.Task] = set()


async def backup_scheduler():
    """Каждый день в BACKUP_HOUR_UTC: бэкап; по понедельникам (или ежедневно) — файл первому админу."""
    from datetime import datetime, timedelta, timezone

    # Сразу после запуска — бэкап, если за сегодня его ещё нет (например, после деплоя)
    today = datetime.now(timezone.utc).date().isoformat()
    if not (backup_dir() / f"cache-{today}.db.gz").exists():
        try:
            await run_backup()
        except Exception:
            logger.exception("Стартовый бэкап базы не удался")

    while True:
        now = datetime.now(timezone.utc)
        run_at = now.replace(hour=BACKUP_HOUR_UTC, minute=0, second=0, microsecond=0)
        if run_at <= now:
            run_at += timedelta(days=1)
        await asyncio.sleep((run_at - now).total_seconds())
        send = BACKUP_SEND == "daily" or (BACKUP_SEND == "weekly" and run_at.weekday() == 0)
        try:
            await run_backup(send_to=min(ADMIN_IDS) if send and ADMIN_IDS else None)
        except Exception:
            logger.exception("Ночной бэкап базы не удался")   # ERROR → оповещение админу


async def cleanup_limiters():
    while True:
        await asyncio.sleep(600)
        for limiter in (download_limiter, recognize_limiter, search_limiter, inline_limiter):
            limiter.cleanup()


BOT_COMMANDS = [
    BotCommand(command="start", description="Главное меню"),
    BotCommand(command="help", description="Как пользоваться"),
    BotCommand(command="history", description="Недавно слушали"),
    BotCommand(command="import", description="Перенести плейлист (скриншоты, ссылка, текст)"),
    BotCommand(command="feedback", description="Написать нам"),
    BotCommand(command="privacy", description="Какие данные храним"),
    BotCommand(command="cancel", description="Отменить ввод"),
]


async def setup_bot_profile():
    """Меню команд и описание бота в профиле. Ошибки не критичны."""
    try:
        await bot.set_my_commands(BOT_COMMANDS)
        await bot.set_my_short_description(
            "Узнаю песню по записи или строчке из текста, перенесу плейлист, подберу похожую музыку."
        )
        await bot.set_my_description(
            "🎤 Запишите голосовое, пока играет музыка, — узнаю песню.\n"
            "🔤 Помните только слова? Найду по строчке из текста.\n"
            "📥 Перенесу плейлист из Spotify, VK, Яндекс Музыки — по скриншоту или ссылке.\n"
            "🔁 Подберу похожую музыку под ваш вкус.\n"
            "📋 Плейлисты, ❤️ любимое, 🔗 делитесь плейлистами с друзьями."
        )
    except Exception:
        logger.warning("Не удалось обновить профиль бота", exc_info=True)


HEARTBEAT_FILE = Path(os.getenv("HEARTBEAT_FILE") or Path(os.getenv("DB_PATH", "data/cache.db")).parent / "heartbeat")
HEALTHCHECK_URL = os.getenv("HEALTHCHECK_URL", "").strip()          # например, https://hc-ping.com/<uuid>
HEALTHCHECK_INTERVAL = int(os.getenv("HEALTHCHECK_INTERVAL", "300"))


async def health_ok() -> bool:
    """База отвечает и воркеры загрузок живы."""
    try:
        await get_cached("__healthcheck__")
    except Exception:
        logger.exception("healthcheck: база не отвечает")
        return False
    return downloader.healthy


async def heartbeat():
    """Раз в минуту — файл data/heartbeat (Docker HEALTHCHECK); раз в HEALTHCHECK_INTERVAL — пинг
    внешнего монитора (healthchecks.io и т. п.): если пинги прекратятся, он сам пришлёт тревогу."""
    import aiohttp

    last_ping = 0.0
    while True:
        ok = await health_ok()
        if ok:
            try:
                HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
                HEARTBEAT_FILE.write_text(str(int(time.time())))
            except OSError as e:
                logger.warning("heartbeat file: %s", e)
        if HEALTHCHECK_URL and (time.monotonic() - last_ping >= HEALTHCHECK_INTERVAL or not ok):
            url = HEALTHCHECK_URL if ok else HEALTHCHECK_URL.rstrip("/") + "/fail"
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                    async with session.get(url) as resp:
                        resp.raise_for_status()
                last_ping = time.monotonic()
            except Exception as e:
                logger.warning("healthcheck ping failed: %s", e)
        await asyncio.sleep(60)


async def main():
    global BOT_USERNAME
    await init_db()
    await setup_bot_profile()
    try:
        BOT_USERNAME = (await bot.me()).username or ""
    except Exception:
        logger.warning("Не удалось получить имя бота", exc_info=True)
    if ADMIN_IDS:
        alert_handler.start(notify_admins)
        await notify_admins(f"✅ OpenMusic v{VERSION} запущен")
    # Держим ссылки на фоновые задачи, иначе сборщик мусора может их удалить
    _background.update({
        asyncio.create_task(cleanup_limiters(), name="limiters-cleanup"),
        asyncio.create_task(backup_scheduler(), name="backup-scheduler"),
    })
    await downloader.start()
    _background.add(asyncio.create_task(heartbeat(), name="heartbeat"))
    logger.info("Bot starting polling...")
    try:
        await dp.start_polling(bot)
    finally:
        await downloader.stop()
        await alert_handler.stop()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
