import asyncio

import pytest

import database as db


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    asyncio.run(db.init_db())


def run(coro):
    return asyncio.run(coro)


def test_playlist_ownership_is_enforced():
    run(db.create_playlist(1, "mine"))
    pid = run(db.get_user_playlists(1))[0]["id"]
    assert run(db.add_track_to_playlist(pid, 1, "v1", "t", "p", 10)) == "added"
    assert run(db.add_track_to_playlist(pid, 1, "v1", "t", "p", 10)) == "exists"
    assert run(db.add_track_to_playlist(pid, 2, "v2", "t", "p", 10)) == "forbidden"
    assert run(db.get_playlist_tracks(pid, 2)) == []
    assert run(db.remove_track_from_playlist(pid, 2, "v1")) is False


def test_delete_playlist_cascades():
    run(db.create_playlist(1, "pl"))
    pid = run(db.get_user_playlists(1))[0]["id"]
    run(db.add_track_to_playlist(pid, 1, "v1", "t", "p", 10))
    assert run(db.delete_playlist(pid, 1))

    async def count():
        async with db.connect() as conn:
            async with conn.execute("SELECT COUNT(*) FROM playlist_tracks") as c:
                return (await c.fetchone())[0]

    assert run(count()) == 0


def test_favorites_playlist_created_once():
    a = run(db.get_or_create_playlist(1, "❤️ Любимое"))
    b = run(db.get_or_create_playlist(1, "❤️ Любимое"))
    assert a == b
    run(db.add_track_to_playlist(a, 1, "v1", "t", "p", 1))
    assert run(db.is_track_in_playlist(a, "v1"))
    assert not run(db.is_track_in_playlist(a, "v2"))


def test_recent_history_unique_and_fresh_first():
    for vid, title in [("a", "A1"), ("b", "B"), ("a", "A2"), ("c", "C")]:
        run(db.add_to_history(1, vid, title, "P"))
    items = run(db.get_recent_history(1))
    assert [(i["video_id"], i["title"]) for i in items] == [("c", "C"), ("a", "A2"), ("b", "B")]


def test_init_db_is_idempotent():
    run(db.init_db())
    run(db.init_db())


def test_create_playlist_unique_and_bulk_add():
    pid1, name1 = run(db.create_playlist_unique(1, "Импорт"))
    pid2, name2 = run(db.create_playlist_unique(1, "Импорт"))
    assert (name1, name2) == ("Импорт", "Импорт (2)") and pid1 != pid2
    tracks = [{"video_id": f"v{i}", "title": "t", "performer": "p", "duration": 1} for i in range(3)]
    assert run(db.add_tracks_bulk(pid1, 1, tracks + tracks[:1])) == 3   # дубль не добавился
    assert run(db.add_tracks_bulk(pid1, 2, tracks)) == 0                # чужой плейлист
    assert len(run(db.get_playlist_tracks(pid1, 1))) == 3


def test_rename_playlist():
    run(db.create_playlist(1, "old"))
    run(db.create_playlist(1, "taken"))
    pid = next(p["id"] for p in run(db.get_user_playlists(1)) if p["name"] == "old")
    assert run(db.rename_playlist(pid, 1, "taken")) == "exists"
    assert run(db.rename_playlist(pid, 2, "new")) == "forbidden"
    assert run(db.rename_playlist(pid, 1, "new")) == "ok"
    assert {p["name"] for p in run(db.get_user_playlists(1))} == {"new", "taken"}


def test_register_user_first_touch_and_source_stats():
    assert run(db.register_user(1, "tiktok1")) is True
    assert run(db.register_user(1, "ads")) is False          # источник фиксируется при первом входе
    run(db.log_activity(1))
    run(db.log_activity(2))                                   # пришёл без метки → direct
    stats = {r["source"]: r for r in run(db.get_source_stats())}
    assert stats["tiktok1"]["users"] == 1 and stats["tiktok1"]["active7"] == 1
    assert stats["direct"]["users"] == 1
    assert stats["tiktok1"]["returned"] == 0                  # в другой день ещё не возвращался


def test_share_playlist_code_and_copy():
    run(db.create_playlist(1, "Мой"))
    pid = run(db.get_user_playlists(1))[0]["id"]
    run(db.add_track_to_playlist(pid, 1, "v1", "t1", "p1", 100))
    run(db.add_track_to_playlist(pid, 1, "v2", "t2", "p2", 200))
    code = run(db.get_or_create_share_code(pid, 1))
    assert code and len(code) == 8
    assert run(db.get_or_create_share_code(pid, 1)) == code   # одна ссылка на плейлист
    assert run(db.get_or_create_share_code(pid, 2)) is None   # чужой плейлист не расшарить
    shared = run(db.get_shared_playlist(code))
    assert shared["name"] == "Мой" and shared["owner_id"] == 1
    assert [t["video_id"] for t in shared["tracks"]] == ["v1", "v2"]
    assert run(db.get_shared_playlist("nope")) is None
    run(db.delete_playlist(pid, 1))
    assert run(db.get_shared_playlist(code)) is None          # ссылка умирает вместе с плейлистом


def test_delete_user_data():
    run(db.register_user(5, "x"))
    run(db.create_playlist(5, "a"))
    run(db.add_to_history(5, "v", "t", "p"))
    run(db.log_activity(5))
    counts = run(db.delete_user_data(5))
    assert counts["playlists"] == 1 and counts["history"] == 1 and counts["users"] == 1
    assert run(db.get_user_playlists(5)) == []
    assert run(db.get_recent_history(5)) == []
