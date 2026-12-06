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
    """Строки текста: [{text, top, bottom, height, left}] сверху вниз."""
    import pytesseract

    img = preprocess(path)
    data = pytesseract.image_to_data(
        img, lang="rus+eng", config="--psm 4", output_type=pytesseract.Output.DICT
    )
    lines: dict[tuple, dict] = {}
    for i, word in enumerate(data["text"]):
        word = (word or "").strip()
        try:
            conf = float(data["conf"][i])
        except (TypeError, ValueError):
            conf = -1
        if not word or conf < MIN_CONFIDENCE:
            continue
        key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
        top, height, left = data["top"][i], data["height"][i], data["left"][i]
        line = lines.setdefault(key, {"words": [], "top": top, "bottom": top + height, "heights": [], "left": left})
        line["words"].append((left, word))
        line["top"] = min(line["top"], top)
        line["bottom"] = max(line["bottom"], top + height)
        line["heights"].append(height)
        line["left"] = min(line["left"], left)

    result = []
    for line in lines.values():
        text = " ".join(w for _, w in sorted(line["words"]))
        result.append({
            "text": text,
            "top": line["top"],
            "bottom": line["bottom"],
            "height": median(line["heights"]),
            "left": line["left"],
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
    lo, hi = min(gaps), max(gaps)
    typical_height = median(l["height"] for l in lines) or 1
    if hi - lo < 0.35 * typical_height:
        # все промежутки одинаковые — каждая строка отдельный трек
        return [[l["text"]] for l in lines]

    threshold = (lo + hi) / 2
    for _ in range(10):
        small = [g for g in gaps if g <= threshold] or [lo]
        large = [g for g in gaps if g > threshold] or [hi]
        new = (sum(small) / len(small) + sum(large) / len(large)) / 2
        if abs(new - threshold) < 0.5:
            break
        threshold = new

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
