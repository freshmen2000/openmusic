import asyncio
import logging
import os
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


class DownloadTask:
    def __init__(self, video_id: str):
        self.video_id = video_id
        self.future: asyncio.Future = asyncio.get_running_loop().create_future()


class Downloader:
    """Асинхронная очередь загрузок с ограничением числа воркеров."""

    def __init__(self, max_workers: int = 2):
        self.max_workers = max_workers
        self.queue: asyncio.Queue = asyncio.Queue()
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

    async def add_task(self, video_id: str) -> asyncio.Future:
        """Future вернёт (путь к файлу, info-словарь yt-dlp)."""
        task = DownloadTask(video_id)
        await self.queue.put(task)
        return task.future

    @property
    def pending(self) -> int:
        return self.queue.qsize()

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
            try:
                result = await asyncio.to_thread(self._download_sync, item.video_id)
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
