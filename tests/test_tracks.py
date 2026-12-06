from tracks import caption_for, extract_title_performer, fmt_duration, pick_best

RESULTS = [
    {"id": "clip", "title": "Billie Eilish - bad guy (Official Music Video)", "channel": "BillieEilishVEVO", "duration": 234},
    {"id": "live", "title": "Billie Eilish - bad guy (Live at Coachella)", "channel": "Coachella", "duration": 260},
    {"id": "topic", "title": "bad guy", "channel": "Billie Eilish - Topic", "duration": 194},
    {"id": "slow", "title": "bad guy (slowed + reverb)", "channel": "x", "duration": 250},
    {"id": "hour", "title": "bad guy 10 hours", "channel": "x", "duration": 36000},
]


def test_pick_best_prefers_topic_channel():
    assert pick_best(RESULTS, "Billie Eilish", "bad guy")["id"] == "topic"


def test_pick_best_skips_live_versions():
    assert pick_best(RESULTS[:2], "Billie Eilish", "bad guy")["id"] == "clip"


def test_pick_best_cyrillic_and_cover():
    results = [
        {"id": "a", "title": "Кино - Группа крови (Official Audio)", "channel": "Кино", "duration": 290},
        {"id": "b", "title": "Группа крови кавер на гитаре", "channel": "y", "duration": 200},
    ]
    assert pick_best(results, "Кино", "Группа крови")["id"] == "a"


def test_pick_best_keeps_live_if_song_is_live():
    results = [{"id": "l", "title": "Song (Live)", "channel": "z", "duration": 200}]
    assert pick_best(results, "A", "Song (Live)")["id"] == "l"


def test_pick_best_respects_max_duration():
    results = [{"id": "long", "title": "mix", "channel": "z", "duration": 4000}]
    assert pick_best(results, "A", "mix", max_duration=1800) is None


def test_extract_title_performer_from_title():
    info = {"title": "Queen - Bohemian Rhapsody (Official Video)", "uploader": "Queen Official"}
    assert extract_title_performer(info) == ("Bohemian Rhapsody", "Queen")


def test_extract_title_performer_topic_channel():
    info = {"title": "bad guy", "channel": "Billie Eilish - Topic"}
    assert extract_title_performer(info) == ("bad guy", "Billie Eilish")


def test_helpers():
    assert fmt_duration(194) == "3:14"
    assert fmt_duration(None) == "0:00"
    assert caption_for("t", "Unknown") == "t"
    assert caption_for("t", "p") == "p — t"


# --- pick_best_song: выбор релиза из YouTube Music ---
from tracks import pick_best_song  # noqa: E402

SONGS = [
    {"id": "karaoke", "title": "Рапапам (Karaoke Version)", "artist": "Karaoke Hits", "duration": 300},
    {"id": "orig", "title": "Рапапам", "artist": "MiyaGi, Эндшпиль, 9 Грамм", "duration": 335},
    {"id": "other", "title": "Патрон", "artist": "MiyaGi", "duration": 225},
]


def test_pick_best_song_prefers_matching_artist():
    assert pick_best_song(SONGS, "MiyaGi & Эндшпиль", "Рапапам")["id"] == "orig"


def test_pick_best_song_requires_title_match():
    assert pick_best_song(SONGS, "MiyaGi", "Совсем другая песня") is None


def test_pick_best_song_ignores_punctuation_and_case():
    songs = [{"id": "x", "title": "Bad Guy", "artist": "Billie Eilish", "duration": 194}]
    assert pick_best_song(songs, "billie eilish", "bad guy!")["id"] == "x"


def test_pick_best_song_respects_duration():
    songs = [{"id": "long", "title": "Mix", "artist": "DJ", "duration": 4000}]
    assert pick_best_song(songs, "DJ", "Mix", max_duration=1800) is None


# --- playback_plan: порядок воспроизведения ---
from tracks import playback_plan  # noqa: E402


def test_playback_plan_keeps_order_and_groups_cached():
    plan = playback_plan(["a", "b", "x", "c", "y", "z", "d"], cached={"a", "b", "c", "d"})
    assert plan == [
        ("album", ["a", "b"]), ("download", ["x"]), ("album", ["c"]),
        ("download", ["y"]), ("download", ["z"]), ("album", ["d"]),
    ]
    flat = [v for _, vids in plan for v in vids]
    assert flat == ["a", "b", "x", "c", "y", "z", "d"]


def test_playback_plan_splits_albums_by_size():
    ids = [f"v{i}" for i in range(23)]
    plan = playback_plan(ids, cached=set(ids), album_size=10)
    assert [len(v) for _, v in plan] == [10, 10, 3]


def test_playback_plan_nothing_cached():
    assert playback_plan(["a", "b"], cached=set()) == [("download", ["a"]), ("download", ["b"])]
