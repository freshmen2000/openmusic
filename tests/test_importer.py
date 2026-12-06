import importer
from importer import clean_line, detect_link, is_ui_line, parse_text_list, rows_to_items, split_artist_title


def test_clean_line_strips_numbering_durations_and_ui():
    assert clean_line("3. Queen — Bohemian Rhapsody 5:55") == "Queen — Bohemian Rhapsody"
    assert clean_line("Wonderwall 4-18") == "Wonderwall"          # OCR прочитал «:» как «-»
    assert is_ui_line(clean_line("Shuffle"))
    assert clean_line("248 треков") is None or is_ui_line(clean_line("248 треков"))
    assert clean_line("1:23:45") is None
    assert clean_line("E Lose Yourself") == "Lose Yourself"       # значок explicit
    # мусор со строки состояния и навигации телефона, заголовок экрана
    assert clean_line("® --- Да (5) е") is None
    assert clean_line("Oo Q BW &") is None
    assert is_ui_line(clean_line("Недавно прослушанные"))
    # короткие, но настоящие названия остаются
    assert clean_line("Link") == "Link"
    assert clean_line("jealous(speed up)") == "jealous(speed up)"
    assert clean_line("PICK IT UP (feat. A$AP R...") == "PICK IT UP"   # обрезанная скобка убирается


def test_split_artist_title():
    assert split_artist_title("Кино — Группа крови") == ("Кино", "Группа крови")
    assert split_artist_title("Nirvana - Smells Like Teen Spirit") == ("Nirvana", "Smells Like Teen Spirit")
    assert split_artist_title("Wonderwall") == ("", "Wonderwall")


def test_parse_text_list_dedups_and_skips_noise():
    text = (
        "1. Queen — Bohemian Rhapsody\n2) Кино - Группа крови 4:45\n\nShuffle\n"
        "Wonderwall\n03 Nirvana – Smells Like Teen Spirit\nQueen — Bohemian Rhapsody"
    )
    queries = [i["query"] for i in parse_text_list(text)]
    assert queries == [
        "Queen Bohemian Rhapsody", "Кино Группа крови", "Wonderwall", "Nirvana Smells Like Teen Spirit",
    ]


def test_parse_text_list_limit(monkeypatch):
    monkeypatch.setattr(importer, "MAX_IMPORT_TRACKS", 3)
    assert len(parse_text_list("\n".join(f"Artist — Song {i}" for i in range(10)))) == 3


def test_rows_to_items_pairs_title_and_artist():
    rows = [
        ["Liked Songs", "248 songs", "Shuffle"],
        ["Bohemian Rhapsody", "5:55", "Queen"],
        ["Группа крови 4:45", "Кино"],
        ["Кино — Последний герой"],
    ]
    items = rows_to_items(rows)
    assert [(i["artist"], i["title"]) for i in items] == [
        ("Queen", "Bohemian Rhapsody"),   # строка-заголовок «Liked Songs / Shuffle» отброшена
        ("Кино", "Группа крови"),
        ("Кино", "Последний герой"),
    ]


def test_detect_link_kinds():
    assert detect_link("смотри https://music.yandex.ru/users/ivan/playlists/1003")[0] == "yandex"
    assert detect_link("https://open.spotify.com/playlist/37i9dQZF")[0] == "spotify"
    assert detect_link("https://music.youtube.com/playlist?list=PLabc-_1")[0] == "youtube"
    assert detect_link("https://www.youtube.com/watch?v=x&list=PL1")[0] == "youtube"
    assert detect_link("https://vk.com/music/playlist/1_2")[0] == "vk"
    assert detect_link("https://example.com/x")[0] == "other"
    assert detect_link("Queen — Bohemian Rhapsody") is None


def test_ui_lines_from_real_spotify_screenshot():
    # из отзыва пользователя: заголовок склеен без пробела, панель навигации с обрывками иконок
    assert is_ui_line("Любимыетреки")
    assert is_ui_line("Главная Поиск Моя медиатека Создать qJ O O (n) Q +")
    for real in ("Hold On", "The Internet", "BALD!", "JPEGMAFIA", "Барнаул", "TETZET", "Today - 2011 Remaster"):
        assert not is_ui_line(real), real


def test_rows_keep_track_named_like_ui_word():
    # трек «Home» исполнителя Daughter не должен пропасть из-за слова «home» в интерфейсе
    items = rows_to_items([["Любимыетреки"], ["Home", "Daughter"], ["Главная Поиск Моя медиатека Создать"]])
    assert [(i["title"], i["artist"]) for i in items] == [("Home", "Daughter")]


def test_clean_line_trims_cut_off_parenthesis():
    # приложение обрезало длинное название: «DIEAGAIN (The Only Way T…»
    assert clean_line("DIEAGAIN (The Only Way T") == "DIEAGAIN"
    assert clean_line("Somebody That I Used To (feat. Kimbra)") == "Somebody That I Used To (feat. Kimbra)"
    assert clean_line("(Intro") == "(Intro"          # без скобки ничего не осталось бы — не трогаем
