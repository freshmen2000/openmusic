"""Распознавание списка треков на скриншоте (Tesseract OCR, русский + английский).

1. Pillow: оттенки серого, тёмная тема → инверсия, увеличение мелкого текста.
2. Tesseract: слова с координатами → строки.
3. group_rows: строки, стоящие вплотную (название + исполнитель), объединяются в трек;
   между треками расстояние больше — по нему и делим.
"""
import logging
from statistics import median

logger = logging.getLogger(__name__)

MIN_CONFIDENCE = 35


def preprocess(path: str):
    from PIL import Image, ImageOps, ImageStat

    img = Image.open(path)
    img = ImageOps.exif_transpose(img).convert("L")
    if ImageStat.Stat(img).mean[0] < 110:   # тёмная тема: Tesseract любит тёмный текст на светлом
        img = ImageOps.invert(img)
    if img.width < 1400:                     # скриншоты телефона: мелкий шрифт
        scale = 1400 / img.width
        img = img.resize((int(img.width * scale), int(img.height * scale)), Image.LANCZOS)
    return ImageOps.autocontrast(img)


def ocr_lines(path: str) -> list[dict]:
    """Строки текста: [{text, top, bottom, height, left}] сверху вниз.

    Tesseract в режиме «разреженный текст» (--psm 11) находит слова в любом месте —
    обложки и значки рядом с названиями не сбивают ему разметку, как в режиме колонки.
    В строки слова собираем сами — по вертикальному положению.
    """
    import pytesseract

    img = preprocess(path)
    data = pytesseract.image_to_data(
        img, lang="rus+eng", config="--psm 11", output_type=pytesseract.Output.DICT
    )
    words = []
    for i, word in enumerate(data["text"]):
        word = (word or "").strip()
        try:
            conf = float(data["conf"][i])
        except (TypeError, ValueError):
            conf = -1
        if word and conf >= MIN_CONFIDENCE:
            words.append({
                "text": word, "top": data["top"][i], "height": data["height"][i], "left": data["left"][i],
            })
    return words_to_lines(words)


def words_to_lines(words: list[dict]) -> list[dict]:
    """Слова с координатами → строки: слово в строке, если его центр по вертикали внутри строки."""
    lines: list[dict] = []
    for w in sorted(words, key=lambda w: w["top"] + w["height"] / 2):
        center = w["top"] + w["height"] / 2
        for line in reversed(lines[-3:]):
            if line["top"] <= center <= line["bottom"]:
                line["words"].append(w)
                line["top"] = min(line["top"], w["top"])
                line["bottom"] = max(line["bottom"], w["top"] + w["height"])
                break
        else:
            lines.append({"words": [w], "top": w["top"], "bottom": w["top"] + w["height"]})

    result = []
    for line in lines:
        ws = sorted(line["words"], key=lambda w: w["left"])
        result.append({
            "text": " ".join(w["text"] for w in ws),
            "top": line["top"],
            "bottom": line["bottom"],
            "height": median(w["height"] for w in ws),
            "left": ws[0]["left"],
        })
    result.sort(key=lambda l: l["top"])
    return result


def group_rows(lines: list[dict]) -> list[list[str]]:
    """Группирует строки в треки по вертикальным промежуткам.

    Внутри трека (название → исполнитель) промежуток маленький, между треками — большой.
    Порог — середина между «малыми» и «большими» промежутками (1D k-means на 2 кластера).
    """
    if not lines:
        return []
    lines = sorted(lines, key=lambda l: l["top"])
    if len(lines) < 3:
        return [[l["text"]] for l in lines]

    gaps = [max(0, b["top"] - a["bottom"]) for a, b in zip(lines, lines[1:])]
    typical_height = median(l["height"] for l in lines) or 1
    # Огромные промежутки (до панели навигации, пустое место) — всегда граница трека,
    # и в подбор порога их не берём, иначе они «перетягивают» порог и треки слипаются
    huge = 3 * typical_height
    usable = [g for g in gaps if g <= huge] or [0]
    lo, hi = min(usable), max(usable)
    if hi - lo < 0.35 * typical_height:
        if any(g > huge for g in gaps):
            return _split(lines, gaps, huge)
        # все промежутки одинаковые — каждая строка отдельный трек
        return [[l["text"]] for l in lines]

    threshold = (lo + hi) / 2
    for _ in range(10):
        small = [g for g in usable if g <= threshold] or [lo]
        large = [g for g in usable if g > threshold] or [hi]
        new = (sum(small) / len(small) + sum(large) / len(large)) / 2
        if abs(new - threshold) < 0.5:
            break
        threshold = new

    return _split(lines, gaps, threshold)


def _split(lines: list[dict], gaps: list[float], threshold: float) -> list[list[str]]:
    rows, current = [], [lines[0]["text"]]
    for gap, line in zip(gaps, lines[1:]):
        if gap > threshold or len(current) >= 3:
            rows.append(current)
            current = [line["text"]]
        else:
            current.append(line["text"])
    rows.append(current)
    return rows


def screenshot_rows(path: str) -> list[list[str]]:
    """Скриншот → строки, сгруппированные по трекам. Ошибки OCR — пустой список."""
    try:
        return group_rows(ocr_lines(path))
    except Exception:
        logger.exception("OCR failed for %s", path)
        return []
