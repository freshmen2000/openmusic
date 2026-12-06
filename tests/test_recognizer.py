import asyncio
import shutil
import subprocess

import pytest

import recognizer


def test_find_lyrics_url_picks_matching_artist(monkeypatch):
    async def fake_search(text, limit=5):
        return [
            {"artist": "Someone", "title": "Bad Guy (Remix)", "url": "u1"},
            {"artist": "Billie Eilish", "title": "bad guy", "url": "u2"},
        ]

    monkeypatch.setattr(recognizer, "search_by_lyrics", fake_search)
    assert asyncio.run(recognizer.find_lyrics_url("Billie Eilish", "bad guy")) == "u2"


def test_find_lyrics_url_none_when_no_match(monkeypatch):
    async def fake_search(text, limit=5):
        return [{"artist": "Other", "title": "Different", "url": "u"}]

    monkeypatch.setattr(recognizer, "search_by_lyrics", fake_search)
    assert asyncio.run(recognizer.find_lyrics_url("", "nothing")) is None


def test_search_by_lyrics_without_token(monkeypatch):
    monkeypatch.delenv("GENIUS_TOKEN", raising=False)
    assert asyncio.run(recognizer.search_by_lyrics("any text")) == []


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="нужен ffmpeg")
def test_to_wav_cuts_and_resamples(tmp_path):
    src = tmp_path / "voice.ogg"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=60", "-c:a", "libopus", str(src)],
        check=True,
    )
    dst = tmp_path / "clip.wav"
    assert asyncio.run(recognizer._to_wav(src, dst))
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=channels,sample_rate",
         "-of", "csv=p=0", str(dst)],
        capture_output=True, text=True, check=True,
    ).stdout
    assert "16000,1" in probe and "30.0" in probe


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="нужен ffmpeg")
def test_to_wav_rejects_garbage(tmp_path):
    bad = tmp_path / "bad.ogg"
    bad.write_text("not audio")
    assert not asyncio.run(recognizer._to_wav(bad, tmp_path / "x.wav"))
