from ytmusic import parse_songs

RAW = [
    {
        "resultType": "song", "videoId": "ZrOKjDZOtkA", "title": "Wonderwall",
        "artists": [{"name": "Oasis", "id": "x"}], "album": {"name": "(What's the Story) Morning Glory?"},
        "duration_seconds": 278, "thumbnails": [{"url": "small"}, {"url": "big"}],
    },
    {"resultType": "song", "videoId": "ZrOKjDZOtkA", "title": "Wonderwall (dup)"},          # дубль
    {"resultType": "video", "videoId": "vid", "title": "Wonderwall (Official Video)"},     # не релиз
    {"resultType": "song", "videoId": None, "title": "No id"},                            # без id
    {
        "resultType": "song", "videoId": "abc", "title": "Song",
        "artists": [{"name": "A"}, {"name": "B"}], "album": None, "duration_seconds": None,
    },
    "garbage",
]


def test_parse_songs_filters_and_maps_fields():
    songs = parse_songs(RAW, 10)
    assert [s["id"] for s in songs] == ["ZrOKjDZOtkA", "abc"]
    first = songs[0]
    assert first["artist"] == "Oasis"
    assert first["album"] == "(What's the Story) Morning Glory?"
    assert first["duration"] == 278
    assert first["thumb"] == "big"
    assert first["source"] == "ytm"
    assert songs[1]["artist"] == "A, B" and songs[1]["album"] == "" and songs[1]["duration"] == 0


def test_parse_songs_limit_and_empty():
    assert len(parse_songs(RAW, 1)) == 1
    assert parse_songs(None, 5) == []
