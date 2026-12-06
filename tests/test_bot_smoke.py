"""Импорт bot.py целиком: ловит ошибки в обработчиках, импортах и типах aiogram."""
import importlib
import sys

import pytest

pytest.importorskip("aiogram")


@pytest.fixture
def bot_module(tmp_path, monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "123456:TEST_TOKEN")
    monkeypatch.setenv("ADMIN_IDS", "1")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setenv("DOWNLOADS_DIR", str(tmp_path / "downloads"))
    sys.modules.pop("bot", None)
    return importlib.import_module("bot")


def test_bot_imports_and_registers_handlers(bot_module):
    assert bot_module.dp.message.handlers
    assert bot_module.dp.callback_query.handlers
    assert bot_module.dp.inline_query.handlers
    assert bot_module.dp.chosen_inline_result.handlers
    assert (bot_module.LOG_DIR / "bot.log").exists()


def test_inline_article_for_release(bot_module):
    item = {"id": "ZrOKjDZOtkA", "title": "Wonderwall", "artist": "Oasis", "album": "Morning Glory",
            "duration": 278, "thumb": "https://example.com/t.jpg", "source": "ytm"}
    article = bot_module.build_inline_article(item)
    assert article.id == "d_ZrOKjDZOtkA"
    assert article.title == "Oasis — Wonderwall"
    assert "4:38" in article.description and "Morning Glory" in article.description
    assert article.reply_markup is not None   # без клавиатуры не придёт inline_message_id


def test_inline_article_for_youtube_video(bot_module):
    item = {"id": "abc", "title": "Queen - Bohemian Rhapsody (Official Video)", "duration": 360}
    article = bot_module.build_inline_article(item)
    assert article.title == "Queen — Bohemian Rhapsody"
    assert article.thumbnail_url.endswith("/abc/mqdefault.jpg")


def test_keyboards_callback_data_fit_limit(bot_module):
    results = [{"id": "A" * 11, "title": "t" * 100, "artist": "a" * 50, "duration": 100, "source": "ytm"}] * 20
    markups = [
        bot_module.build_keyboard(results, 1, "ytm"),
        bot_module.track_keyboard("A" * 11),
        bot_module.playlists_keyboard([{"id": 10**9, "name": "Очень длинное название плейлиста " * 3}] * 5),
        bot_module.stop_keyboard(),
    ]
    for markup in markups:
        for row in markup.inline_keyboard:
            for button in row:
                if button.callback_data:
                    assert len(button.callback_data.encode()) <= 64


def test_feedback_user_id_parsing(bot_module):
    text = "💬 Отзыв от Иван (@ivan)\nID: 543028613\n\nвсё супер\n\n↩️ Ответьте на это сообщение"
    assert bot_module.feedback_user_id(text) == 543028613
    assert bot_module.feedback_user_id("ID: 123") is None          # не отзыв — не трогаем
    assert bot_module.feedback_user_id(None) is None


def test_source_tag_validation(bot_module):
    assert bot_module._SOURCE_TAG.match("tiktok_dec-1")
    assert not bot_module._SOURCE_TAG.match("bad tag")
    assert not bot_module._SOURCE_TAG.match("x" * 65)
