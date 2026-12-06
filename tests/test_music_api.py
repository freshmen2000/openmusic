import asyncio
from collections import Counter

import music_api


def _track(title, artist):
    return {"title": title, "artist": {"name": artist}}


def test_pick_varied_limits_per_artist_and_excludes_source():
    tracks = [_track("bad guy", "Billie Eilish")] + [
        _track(f"s{i}", "A" if i < 5 else f"B{i}") for i in range(10)
    ]
    picked = music_api.pick_varied(tracks, "bad guy", 5)
    assert len(picked) == 5
    assert max(Counter(t["artist"] for t in picked).values()) <= 2
    assert all(t["title"] != "bad guy" for t in picked)


def test_get_similar_tracks_uses_radio(monkeypatch):
    calls = []

    async def fake_get(session, path, **params):
        calls.append(path)
        if path == "/search/track":
            return [{"artist": {"id": 42}}]
        if path == "/artist/42/radio":
            return [_track(f"t{i}", f"Artist{i}") for i in range(10)]
        return []

    monkeypatch.setattr(music_api, "_deezer_get", fake_get)
    songs = asyncio.run(music_api.get_similar_tracks("Billie Eilish", "bad guy", limit=5))
    assert len(songs) == 5
    assert calls[:2] == ["/search/track", "/artist/42/radio"]


def test_get_similar_tracks_handles_errors(monkeypatch):
    async def broken(*a, **k):
        raise RuntimeError("network down")

    monkeypatch.setattr(music_api, "_deezer_get", broken)
    assert asyncio.run(music_api.get_similar_tracks("X", "Y")) == []
