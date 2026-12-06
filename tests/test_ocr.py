import shutil
from pathlib import Path

import pytest

from importer import rows_to_items
from ocr import group_rows


def _line(text, top, height=40):
    return {"text": text, "top": top, "bottom": top + height, "height": height, "left": 0}


def test_group_rows_splits_by_large_gaps():
    lines = [
        _line("Bohemian Rhapsody", 0), _line("Queen", 50, 30),
        _line("Группа крови", 190), _line("Кино", 240, 30),
        _line("bad guy", 380), _line("Billie Eilish", 430, 30),
    ]
    assert group_rows(lines) == [
        ["Bohemian Rhapsody", "Queen"], ["Группа крови", "Кино"], ["bad guy", "Billie Eilish"],
    ]


def test_group_rows_even_spacing_means_one_line_per_track():
    lines = [_line(f"Artist — Song {i}", i * 60) for i in range(5)]
    assert group_rows(lines) == [[f"Artist — Song {i}"] for i in range(5)]


def test_group_rows_edge_cases():
    assert group_rows([]) == []
    assert group_rows([_line("one", 0)]) == [["one"]]


FONTS = Path("/usr/share/fonts/truetype/dejavu")


def _has_rus_tesseract() -> bool:
    if not shutil.which("tesseract"):
        return False
    try:
        import pytesseract
        return "rus" in pytesseract.get_languages(config="")
    except Exception:
        return False


@pytest.mark.skipif(not (_has_rus_tesseract() and (FONTS / "DejaVuSans.ttf").exists()),
                    reason="нужны tesseract с русским языком и шрифт DejaVu")
@pytest.mark.parametrize("dark", [True, False])
def test_screenshot_end_to_end(tmp_path, dark):
    from PIL import Image, ImageDraw, ImageFont

    from ocr import screenshot_rows

    bold = ImageFont.truetype(str(FONTS / "DejaVuSans-Bold.ttf"), 44)
    reg = ImageFont.truetype(str(FONTS / "DejaVuSans.ttf"), 36)
    bg, fg, sub = ((18, 18, 18), (255, 255, 255), (170, 170, 170)) if dark else ((255,) * 3, (0,) * 3, (110,) * 3)
    img = Image.new("RGB", (1080, 1700), bg)
    d = ImageDraw.Draw(img)
    d.text((300, 20), "t2 VoLTE  57 %  16:45", font=reg, fill=fg)          # строка состояния
    d.text((180, 100), "Любимые треки", font=bold, fill=fg)               # заголовок экрана
    d.text((48, 200), "Shuffle", font=bold, fill=(30, 215, 96))
    tracks = [("Bohemian Rhapsody", "Queen"), ("Группа крови", "Кино"), ("Wonderwall", "Oasis"),
              ("Кукла колдуна", "Король и Шут")]
    y = 320
    for title, artist in tracks:
        d.rectangle((48, y, 178, y + 130), fill=(90, 60, 140))
        d.text((210, y + 18), title, font=bold, fill=fg)
        d.text((210, y + 78), artist, font=reg, fill=sub)
        d.text((930, y + 45), "3:58", font=reg, fill=sub)
        y += 190
    # нижняя панель навигации приложения
    for x, label in ((40, "Главная"), (300, "Поиск"), (520, "Моя медиатека"), (880, "Создать")):
        d.text((x, 1600), label, font=reg, fill=sub)
    path = tmp_path / "shot.png"
    img.save(path)

    queries = [i["query"].lower() for i in rows_to_items(screenshot_rows(str(path)))]
    for title, artist in tracks:
        assert any(title.lower() in q and artist.lower() in q for q in queries), (title, queries)
    # ни строка состояния, ни заголовок, ни панель навигации треками не стали
    assert len(queries) == len(tracks), queries
