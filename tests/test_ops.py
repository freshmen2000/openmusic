import asyncio
import logging
import sys

from ops import AdminAlertHandler, RateLimiter


def test_rate_limiter_window():
    rl = RateLimiter(3, 60)
    assert [rl.check("u", now=t) for t in (0, 1, 2)] == [0, 0, 0]
    assert rl.check("u", now=3) == 57          # четвёртый за минуту — ждать
    assert rl.check("u", now=61) == 0          # первый вышел из окна
    assert rl.check("other", now=3) == 0       # у другого пользователя своё окно


def test_rate_limiter_cleanup():
    rl = RateLimiter(1, 10)
    rl.check("a", now=0)
    rl.cleanup(now=100)
    assert not rl._hits


def _record(msg, name="bot"):
    try:
        1 / 0
    except ZeroDivisionError:
        exc = sys.exc_info()
    return logging.LogRecord(name, logging.ERROR, __file__, 1, msg, None, exc)


def test_alert_throttle_and_suppressed_count():
    h = AdminAlertHandler(throttle=600, max_per_hour=100)
    r = _record("download error")
    assert h.should_send(r, now=0) == (True, 0)
    assert h.should_send(r, now=10) == (False, 0)
    assert h.should_send(r, now=20) == (False, 0)
    assert h.should_send(r, now=700) == (True, 2)   # 2 пропущенных повтора


def test_alert_global_cap():
    h = AdminAlertHandler(throttle=600, max_per_hour=2)
    sent = [h.should_send(_record(f"err {i}"), now=0)[0] for i in range(4)]
    assert sent == [True, True, False, False]


def test_alert_text_contains_exception_and_counter():
    h = AdminAlertHandler()
    text = h.format_alert(_record("boom"), suppressed=3)
    assert "ZeroDivisionError" in text
    assert "ещё 3" in text
    assert len(text) <= 3900


def test_alert_flow_ignores_own_logger():
    async def run():
        sent = []

        async def send(text):
            sent.append(text)

        h = AdminAlertHandler()
        log = logging.getLogger("test.flow")
        log.addHandler(h)
        log.propagate = False
        h.start(send)
        try:
            raise ValueError("x")
        except ValueError:
            log.exception("real error")
        h.emit(_record("loop", name="alerts"))   # ошибки отправки не пересылаются
        await asyncio.sleep(0.05)
        await h.stop()
        log.removeHandler(h)
        return sent

    sent = asyncio.run(run())
    assert len(sent) == 1 and "real error" in sent[0]


def test_network_noise_filter_passes_only_bursts():
    from ops import NetworkNoiseFilter

    f = NetworkNoiseFilter(threshold=3, window=300)

    def net(msg="Failed to fetch updates - TelegramNetworkError: Cannot connect to host"):
        return logging.LogRecord("aiogram.dispatcher", logging.ERROR, __file__, 1, msg, None, None)

    assert f.filter(net(), now=0) is False        # первый сбой — молчим
    assert f.filter(net(), now=10) is False       # второй — молчим
    assert f.filter(net(), now=20) is True        # третий за 5 минут — сообщаем
    assert f.filter(_record("обычная ошибка"), now=21) is True   # остальные ошибки не трогаем
    f2 = NetworkNoiseFilter(threshold=3, window=300)
    assert [f2.filter(net(), now=t) for t in (0, 400, 800)] == [False, False, False]   # редкие сбои
