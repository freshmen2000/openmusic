"""Очередь загрузок: места, оценка ожидания, лимиты, пропуск отменённых (без YouTube)."""
import asyncio
import time

import pytest

pytest.importorskip("yt_dlp")

import downloader as dl  # noqa: E402


@pytest.fixture
def fake_download(monkeypatch, tmp_path):
    calls = []

    def fake(self, video_id):
        calls.append(video_id)
        time.sleep(0.05)
        path = tmp_path / f"{video_id}.mp3"
        path.write_bytes(b"x")
        return str(path), {"duration": 100}

    monkeypatch.setattr(dl.Downloader, "_download_sync", fake)
    return calls


def test_positions_eta_and_order(fake_download):
    async def run():
        d = dl.Downloader(max_workers=1, max_queue=10, max_per_user=10)
        tasks = [await d.add_task(f"v{i}", user_id=1) for i in range(3)]
        assert [d.position(t) for t in tasks] == [1, 2, 3]
        assert d.eta(3) == 3 * d.avg_duration
        await d.start()
        results = [await t.future for t in tasks]
        await d.stop()
        return results, d

    results, d = asyncio.run(run())
    assert fake_download == ["v0", "v1", "v2"]
    assert all(r[1]["duration"] == 100 for r in results)
    assert d.pending == 0 and d.avg_duration < 1          # время загрузки измерено


def test_queue_limits():
    async def run():
        d = dl.Downloader(max_workers=1, max_queue=3, max_per_user=2)
        await d.add_task("a", user_id=1)
        await d.add_task("b", user_id=1)
        with pytest.raises(dl.UserQueueLimitError):
            await d.add_task("c", user_id=1)              # третий трек одного пользователя
        await d.add_task("c", user_id=2)
        with pytest.raises(dl.QueueFullError):
            await d.add_task("d", user_id=3)              # очередь заполнена

    asyncio.run(run())


def test_cancelled_tasks_are_skipped(fake_download):
    async def run():
        d = dl.Downloader(max_workers=1, max_queue=10, max_per_user=10)
        keep = await d.add_task("keep")
        drop = await d.add_task("drop")
        d.cancel(drop)
        assert d.position(drop) == 0 and d.pending == 1
        await d.start()
        await keep.future
        await asyncio.sleep(0.1)
        await d.stop()

    asyncio.run(run())
    assert fake_download == ["keep"]                      # отменённый не скачивался


def test_started_event_set_when_worker_takes_task(fake_download):
    async def run():
        d = dl.Downloader(max_workers=1)
        task = await d.add_task("x")
        assert not task.started.is_set()
        await d.start()
        await asyncio.wait_for(task.started.wait(), 2)
        await task.future
        await d.stop()

    asyncio.run(run())
