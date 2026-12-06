"""Эксплуатация: лимиты запросов и оповещения админам об ошибках."""
import asyncio
import logging
import time
import traceback
from collections import defaultdict, deque
from typing import Awaitable, Callable

alerts_logger = logging.getLogger("alerts")


class RateLimiter:
    """Скользящее окно: не больше limit событий за period секунд на ключ."""

    def __init__(self, limit: int, period: float):
        self.limit = limit
        self.period = period
        self._hits: defaultdict[object, deque] = defaultdict(deque)

    def check(self, key, now: float | None = None) -> float:
        """0 — можно (событие засчитано); иначе — сколько секунд подождать."""
        now = time.monotonic() if now is None else now
        hits = self._hits[key]
        while hits and now - hits[0] >= self.period:
            hits.popleft()
        if len(hits) >= self.limit:
            return self.period - (now - hits[0])
        hits.append(now)
        return 0.0

    def cleanup(self, now: float | None = None):
        """Удаляет пустые и устаревшие окна, чтобы словарь не рос бесконечно."""
        now = time.monotonic() if now is None else now
        for key in list(self._hits):
            hits = self._hits[key]
            while hits and now - hits[0] >= self.period:
                hits.popleft()
            if not hits:
                del self._hits[key]


class AdminAlertHandler(logging.Handler):
    """Пересылает ошибки (ERROR и выше) админам в Telegram.

    Одинаковые ошибки — не чаще раза в throttle секунд (в следующем сообщении
    пишется, сколько повторов было пропущено). Всего — не больше max_per_hour.
    """

    def __init__(self, throttle: float = 600, max_per_hour: int = 20):
        super().__init__(level=logging.ERROR)
        self.throttle = throttle
        self._global = RateLimiter(max_per_hour, 3600)
        self._last: dict[str, float] = {}
        self._suppressed: defaultdict[str, int] = defaultdict(int)
        self._queue: asyncio.Queue[str] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None

    @staticmethod
    def _key(record: logging.LogRecord) -> str:
        exc = ""
        if record.exc_info and record.exc_info[0]:
            exc = record.exc_info[0].__name__
        return f"{record.name}|{record.getMessage()[:80]}|{exc}"

    def format_alert(self, record: logging.LogRecord, suppressed: int = 0) -> str:
        text = f"⚠️ {record.levelname} · {record.name}\n{record.getMessage()[:800]}"
        if record.exc_info and record.exc_info[0]:
            lines = traceback.format_exception(*record.exc_info)
            text += "\n\n" + "".join(lines[-3:])[-1500:]
        if suppressed:
            text += f"\n\n(ещё {suppressed} таких же за последние {int(self.throttle // 60)} мин)"
        return text[:3900]

    def should_send(self, record: logging.LogRecord, now: float | None = None) -> tuple[bool, int]:
        now = time.monotonic() if now is None else now
        key = self._key(record)
        last = self._last.get(key)
        if last is not None and now - last < self.throttle:
            self._suppressed[key] += 1
            return False, 0
        if self._global.check("all", now):
            self._suppressed[key] += 1
            return False, 0
        self._last[key] = now
        return True, self._suppressed.pop(key, 0)

    def emit(self, record: logging.LogRecord):
        # Ошибки самой отправки оповещений не пересылаем — иначе зациклимся
        if record.name.startswith("alerts") or self._queue is None or self._loop is None:
            return
        try:
            ok, suppressed = self.should_send(record)
            if ok:
                text = self.format_alert(record, suppressed)
                # emit может быть вызван из другого потока (yt-dlp в to_thread)
                self._loop.call_soon_threadsafe(self._queue.put_nowait, text)
        except Exception:
            self.handleError(record)

    def start(self, send: Callable[[str], Awaitable[None]]):
        """Запускает фоновую отправку. send(text) — корутина, рассылающая админам."""
        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue(maxsize=100)

        async def worker():
            while True:
                text = await self._queue.get()
                try:
                    await send(text)
                except Exception as e:
                    alerts_logger.warning("Не удалось отправить оповещение: %s", e)
                await asyncio.sleep(1)  # не упираемся в лимиты Telegram

        self._task = asyncio.create_task(worker(), name="admin-alerts")

    async def stop(self):
        if self._task:
            self._task.cancel()


class NetworkNoiseFilter(logging.Filter):
    """Не пересылает админу одиночные сетевые сбои (Telegram на секунду недоступен).

    Пропускает такую ошибку, только если за window секунд их набралось threshold —
    это уже не случайный сбой, а проблема со связью у сервера.
    """

    NAMES = ("TelegramNetworkError", "ClientConnectorError", "ServerDisconnectedError",
             "ClientOSError", "Connection reset by peer")

    def __init__(self, threshold: int = 3, window: float = 300):
        super().__init__()
        self._limiter = RateLimiter(threshold - 1, window)

    def _is_network(self, record: logging.LogRecord) -> bool:
        if record.exc_info and record.exc_info[0] and record.exc_info[0].__name__ in self.NAMES:
            return True
        message = record.getMessage()
        return any(name in message for name in self.NAMES)

    def filter(self, record: logging.LogRecord, now: float | None = None) -> bool:
        if not self._is_network(record):
            return True
        # check() возвращает 0, пока событий меньше лимита: значит, это ещё «одиночный» сбой
        return self._limiter.check("network", now) > 0
