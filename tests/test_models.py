"""'🗂 Modellarni ko'rish': MODEL SHOW Excel -> photo cards with Aksiyaga / Yaxshi model / Transfer."""
import asyncio
import io
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from tests.conftest import ROOT, TEMPLATE, make_settings
from tests.test_excel_and_captions import assert_valid_telegram_html, write_xlsx
from vm_marketing_bot import handlers, media, models
from vm_marketing_bot.sender import Sender
from vm_marketing_bot.storage import Storage

MODELS_TEMPLATE = ROOT / "MODEL SHOW TEMPLATE.xlsx"


@pytest.fixture
def models_template():
    if not MODELS_TEMPLATE.exists():
        pytest.skip("MODEL SHOW template not in repo")
    return MODELS_TEMPLATE


@pytest.fixture
def mapp(tmp_path, fake_bot, monkeypatch, jpeg_bytes, models_template):
    async def fake_fetch(self, path, attempts=3):
        return jpeg_bytes

    monkeypatch.setattr(media.ImageFetcher, "fetch", fake_fetch)
    models._PREFETCH.clear()
    settings = make_settings(tmp_path, models_file=models_template)
    store = Storage(tmp_path / "m.db")
    return handlers.App(settings=settings, store=store, sender=Sender(fake_bot, store, settings))


def press(app, bot, data, user_id=1, username="diyor", full_name="Diyor T"):
    answers = []

    async def answer(text=None, show_alert=False):
        answers.append(text)

    async def delete():
        bot.sent.append(("deleted",))

    callback = SimpleNamespace(
        data=data, answer=answer,
        from_user=SimpleNamespace(id=user_id, username=username, full_name=full_name),
        message=SimpleNamespace(chat=SimpleNamespace(id=user_id, type="private"), message_id=500, delete=delete),
    )
    handler = models.cb_models_excel if data.startswith("mx:") else models.cb_model_card
    asyncio.run(handler(callback, bot, app))
    return answers


def test_template_is_detected_and_parsed(models_template):
    assert models.is_models_file(models_template)
    assert not models.is_models_file(TEMPLATE)  # the weekly VM/MARKETING file is not a models file
    items = models.load_models(models_template)
    assert len(items) > 100
    assert len({models.item_key(i) for i in items}) == len(items)
    first = items[0]
    assert first["brand"] and first["model"] and first["photo"].startswith("MASTER_DATA/")
    assert "S01" in first["stores"]


def test_captions_fit_and_are_valid(models_template):
    for i, item in enumerate(models.load_models(models_template)):
        caption = models.build_caption(item, f"{i + 1}/448", limit=1024 - 60)
        assert len(caption) <= 1024 - 60
        assert_valid_telegram_html(caption)


def test_caption_shows_all_values(tmp_path):
    path = tmp_path / "m.xlsx"
    write_xlsx(path, {
        "photo": ["Photo"], "Бренд": ["BRONE"], "Категория": ["ПАРФЮМЕРИЯ"], "Подкатегория": ["ВОДА"],
        "Модель": ["AAI429"], "PRICE": [99900], "PHOTO_PATH": ["MASTER_DATA/x.jpg"], "Stock total": [7],
        "s01  Stock": [5], "s02  Stock": [2], "Sales total": [3], "s01 sales": [3], "s02 sales": [0],
        "s01 last Received date": [datetime(2026, 11, 20)], "s01 last sale date": [datetime(2026, 11, 26)],
        "lw sale qty": [1], "Season": ["Qish"],
    })
    item = models.load_models(path)[0]
    text = models.build_caption(item, "1/1", today=date(2026, 12, 4))
    for part in ("AAI429", "BRONE", "ПАРФЮМЕРИЯ", "99 900 so'm", "Qoldiq: <b>7</b>", "Sotuv: <b>3</b>",
                 "LW sotuv: <b>1</b>", "Oxirgi sotuvdan: <b>8 kun</b>", "Season: Qish",
                 "20.11(14)", "26.11(8)", "S02"):
        assert part in text, part


def test_browse_answer_and_export(mapp, fake_bot):
    asyncio.run(models.open_menu(fake_bot, mapp, 1, 1))
    menu = fake_bot.sent[-1]
    assert menu[0] == "text" and "Modellarni ko'rish" in menu[2]
    set_id = mapp.store.active_model_set()["id"]

    press(mapp, fake_bot, f"md:{set_id}:0:o")  # ▶️ Boshidan -> first card as a photo
    photo = fake_bot.sent[-1]
    assert photo[0] == "photo" and "1/" in photo[2]
    labels = [row[0].text for row in photo[3].inline_keyboard[:3]]
    assert labels == ["🔥 Aksiyaga (0)", "👍 Yaxshi model (0)", "🔄 Transfer (0)"]

    answers = press(mapp, fake_bot, f"md:{set_id}:0:y")  # answer -> saved, next model opens
    assert "Yaxshi model" in answers[0]
    assert fake_bot.sent[-1][0] == "media" and "2/" in fake_bot.sent[-1][3]
    vote = mapp.store.model_votes(set_id)[0]
    assert (vote["username"], vote["user_name"], vote["choice"]) == ("diyor", "Diyor T", "y")

    press(mapp, fake_bot, f"md:{set_id}:1:p")  # back to the first card: my answer is marked
    card = fake_bot.sent[-1]
    assert "Sizning javobingiz" in card[3]
    assert card[4].inline_keyboard[1][0].text == "✅ 👍 Yaxshi model (1)"

    press(mapp, fake_bot, f"md:{set_id}:0:a", user_id=10, username=None, full_name="Vali")  # VM staff
    press(mapp, fake_bot, f"md:{set_id}:0:y")  # same answer again = taken back
    assert [(v["user_id"], v["choice"]) for v in mapp.store.model_votes(set_id)] == [(10, "a")]

    press(mapp, fake_bot, f"mx:{set_id}")
    doc = fake_bot.sent[-1]
    assert doc[0] == "doc" and doc[2].endswith(".xlsx")
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(doc[3]))
    rows = list(wb["Javoblar"].iter_rows(values_only=True))
    assert rows[1][5] == "Aksiyaga" and rows[1][7] == "Vali"
    summary = list(wb["Modellar"].iter_rows(values_only=True))
    assert summary[1][7] == 1 and summary[1][8] == "Vali"


def test_next_unanswered_skips_answered(mapp, fake_bot):
    set_row = models.active_set(mapp)
    first = mapp.store.model_item(set_row["id"], 0)
    mapp.store.set_model_vote(set_row["id"], first["item_key"], 1, "D", "d", "t")
    press(mapp, fake_bot, f"md:{set_row['id']}:-1:u")
    assert fake_bot.sent[-1][0] == "photo" and "2/" in fake_bot.sent[-1][2]


def test_access_rules(mapp, fake_bot):
    set_id = models.active_set(mapp)["id"]
    answers = press(mapp, fake_bot, f"md:{set_id}:0:a", user_id=999)  # stranger
    assert "⛔" in answers[0] and not mapp.store.model_votes(set_id)
    answers = press(mapp, fake_bot, f"mx:{set_id}", user_id=10)  # staff can answer, not export
    assert "⛔" in answers[0]


def test_new_file_replaces_models(mapp, fake_bot, tmp_path):
    old_id = models.active_set(mapp)["id"]
    path = tmp_path / "new_models.xlsx"
    write_xlsx(path, {"Модель": ["X1", "X2"], "PHOTO_PATH": ["", ""], "Stock total": [1, 2]})
    replies = []

    async def answer(text, **_):
        replies.append(text)

    message = SimpleNamespace(answer=answer, from_user=SimpleNamespace(id=1, username="diyor", full_name="D"))
    assert asyncio.run(models.handle_upload(fake_bot, mapp, message, path))
    assert "2 ta model" in replies[0]
    new = models.active_set(mapp)
    assert new["id"] != old_id and new["count"] == 2

    answers = press(mapp, fake_bot, f"md:{old_id}:0:a")  # button under an old card
    assert "Yangi modellar fayli" in answers[0]

    # the weekly VM/MARKETING file is not taken as a models file
    assert not asyncio.run(models.handle_upload(fake_bot, mapp, message, TEMPLATE))


def test_staff_start_menu(mapp):
    replies = []

    async def answer(text, reply_markup=None):
        replies.append(reply_markup)

    staff = SimpleNamespace(from_user=SimpleNamespace(id=20), chat=SimpleNamespace(type="private"), answer=answer)
    asyncio.run(handlers.cmd_start(staff, mapp))
    assert replies[0].inline_keyboard[0][0].callback_data == "models:menu"
    admin = SimpleNamespace(from_user=SimpleNamespace(id=1), chat=SimpleNamespace(type="private"), answer=answer)
    asyncio.run(handlers.cmd_start(admin, mapp))
    assert any(r[0].callback_data == "models:menu" for r in replies[1].inline_keyboard)
