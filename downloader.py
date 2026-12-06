import asyncio
import logging
import math
import os
import time
from collections import deque
from pathlib import Path

import yt_dlp
from yt_dlp.utils import match_filter_func

logger = logging.getLogger(__name__)

DOWNLOADS_DIR = Path(os.getenv("DOWNLOADS_DIR", "downloads"))
DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)

IMAGE_EXTS = {".jpg", ".jpeg", ".webp", ".png"}

# При 192 kbps лимит Telegram 50 МБ ≈ 35 минут. Берём с запасом.
MAX_DURATION = int(os.getenv("MAX_DURATION", "1800"))


class TooLongError(Exception):
    """Видео длиннее MAX_DURATION или это прямой эфир."""


class QueueFullError(Exception):
    """Очередь загрузок переполнена — сейчас слишком много запросов."""


class UserQueueLimitError(Exception):
    """У пользователя уже слишком много треков в очереди."""


class DownloadTask:
    def __init__(self, video_id: str, user_id: int | None = None):
        self.video_id = video_id
        self.user_id = user_id
        self.future: asyncio.Future = asyncio.get_running_loop().create_future()
        self.started = asyncio.Event()      # воркер взял задачу в работу
        self.enqueued_at = time.monotonic()


class Downloader:
    """Асинхронная очередь загрузок с ограничением числа воркеров.

    Честная очередь: у каждой задачи есть место в очереди и примерное время ожидания;
    задачи, которых уже никто не ждёт (отменённые), пропускаются; длина очереди
    и число задач одного пользователя ограничены.
    """

    def __init__(self, max_workers: int = 2, max_queue: int = 40, max_per_user: int = 3):
        self.max_workers = max_workers
        self.max_queue = max_queue
        self.max_per_user = max_per_user
        self.queue: asyncio.Queue = asyncio.Queue()
        self._waiting: list[DownloadTask] = []           # ещё не начатые, по порядку
        self._durations: deque[float] = deque(maxlen=50)  # сколько длится одна загрузка
        self.active = 0
        self._workers: list[asyncio.Task] = []
        self._running = False

    async def start(self):
        if self._running:
            return
        self._running = True
        for i in range(self.max_workers):
            self._workers.append(
                asyncio.create_task(self._worker(i), name=f"downloader-{i}")
            )
        logger.info("Downloader started with %s workers", self.max_workers)

    async def stop(self):
        self._running = False
        for _ in self._workers:
            await self.queue.put(None)
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        logger.info("Downloader stopped")

    async def add_task(self, video_id: str, user_id: int | None = None) -> DownloadTask:
        """Ставит загрузку в очередь. task.future вернёт (путь к файлу, info yt-dlp).

        QueueFullError — очередь переполнена; UserQueueLimitError — у пользователя уже
        max_per_user задач в очереди.
        """
        if len(self._waiting) >= self.max_queue:
            raise QueueFullError()
        if user_id is not None and self.pending_for(user_id) >= self.max_per_user:
            raise UserQueueLimitError()
        task = DownloadTask(video_id, user_id)
        self._waiting.append(task)
        await self.queue.put(task)
        return task

    def cancel(self, task: DownloadTask):
        """Задачу больше никто не ждёт: убрать из очереди (если ещё не начата)."""
        if not task.future.done():
            task.future.cancel()
        if task in self._waiting:
            self._waiting.remove(task)

    def pending_for(self, user_id: int) -> int:
        return sum(1 for t in self._waiting if t.user_id == user_id)

    def position(self, task: DownloadTask) -> int:
        """Место в очереди (1 — следующий). 0 — уже скачивается или не в очереди."""
        try:
            return self._waiting.index(task) + 1
        except ValueError:
            return 0

    @property
    def avg_duration(self) -> float:
        return sum(self._durations) / len(self._durations) if self._durations else 15.0

    def eta(self, position: int) -> float:
        """Примерное ожидание в секундах до начала загрузки на этом месте очереди."""
        if position <= 0:
            return 0.0
        return math.ceil(position / max(1, self.max_workers)) * self.avg_duration

    @property
    def pending(self) -> int:
        return len(self._waiting)

    @property
    def healthy(self) -> bool:
        """Все воркеры загрузок работают (не упали)."""
        return self._running and bool(self._workers) and not any(t.done() for t in self._workers)

    async def _worker(self, worker_id: int):
        while self._running:
            item = await self.queue.get()
            if item is None:
                self.queue.task_done()
                break
            if item in self._waiting:
                self._waiting.remove(item)
            if item.future.cancelled():
                # Пользователь не дождался (отмена, остановка плейлиста) — не тратим время
                self.queue.task_done()
                continue
            item.started.set()
            self.active += 1
            started = time.monotonic()
            try:
                result = await asyncio.to_thread(self._download_sync, item.video_id)
                self._durations.append(time.monotonic() - started)
                if item.future.cancelled():
                    # Бот перестал ждать (таймаут) — убираем скачанное, чтобы не копилось
                    self._cleanup(result)
                elif not item.future.done():
                    item.future.set_result(result)
            except Exception as e:
                if not isinstance(e, TooLongError):
                    logger.exception("Worker %s failed for %s", worker_id, item.video_id)
                if not item.future.done():
                    item.future.set_exception(e)
            finally:
                self.active -= 1
                self.queue.task_done()

    @staticmethod
    def _cleanup(result: tuple[str, dict]):
        path, info = result
        for p in (path, (info or {}).get("_thumb_path")):
            if p and os.path.exists(p):
                os.remove(p)

    def _download_sync(self, video_id: str) -> tuple[str, dict]:
        """Один запрос к YouTube: метаданные + загрузка + ffmpeg → mp3.

        Длинные ролики и эфиры отсекаются match_filter ещё до скачивания.
        """
        ydl_opts = {
            "format": "bestaudio/best",
            "outtmpl": str(DOWNLOADS_DIR / f"{video_id}.%(ext)s"),
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "socket_timeout": 20,  # не висеть бесконечно, если YouTube не отвечает
            "retries": 3,
            "writethumbnail": True,  # обложка для плеера Telegram
            "match_filter": match_filter_func(
                f"duration <=? {MAX_DURATION} & !is_live"
            ),
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ],
        }
        url = f"https://www.youtube.com/watch?v={video_id}"
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True) or {}

        files = list(DOWNLOADS_DIR.glob(f"{video_id}.*"))
        thumbs = [p for p in files if p.suffix.lower() in IMAGE_EXTS]
        info["_thumb_path"] = str(thumbs[0]) if thumbs else None

        mp3_path = DOWNLOADS_DIR / f"{video_id}.mp3"
        if mp3_path.exists():
            return str(mp3_path), info

        candidates = [
            p for p in files
            if p.suffix != ".part" and p.suffix.lower() not in IMAGE_EXTS
        ]
        if candidates:
            return str(candidates[0]), info

        for p in thumbs:  # файла со звуком нет — обложка не нужна
            p.unlink(missing_ok=True)

        # Файла нет: либо отфильтровано по длительности, либо реальная ошибка
        duration = info.get("duration") or 0
        if info.get("is_live") or duration > MAX_DURATION:
            raise TooLongError(video_id)
        raise FileNotFoundError(f"Download failed for {video_id}")
