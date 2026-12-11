"""'✅ Bajarildi' with proof: VM = comment + photo, MARKETING = comment + ad links."""
import asyncio
import io
from types import SimpleNamespace

import pytest
from aiogram.types import MessageEntity

from vm_marketing_bot import handlers, media, proofs, reports
from vm_marketing_bot.captions import week_label
from vm_marketing_bot.excel import load_products
from vm_marketing_bot.sender import Sender, SendJob
from vm_marketing_bot.storage import Storage

from .conftest import make_settings

VM_USER = SimpleNamespace(id=10, full_name="VM Vali")
MK_USER = SimpleNamespace(id=20, full_name="Marketing Ali")


@pytest.fixture
def app(fake_bot, tmp_path, monkeypatch, jpeg_bytes, template):
    async def fake_fetch(self, path, attempts=3):
        return jpeg_bytes

    monkeypatch.setattr(media.ImageFetcher, "fetch", fake_fetch)
    monkeypatch.setattr(proofs, "ALBUM_WAIT", 0)
    settings = make_settings(tmp_path, require_proof=True)
    store = Storage(tmp_path / "t.db")
    app = handlers.App(settings=settings, store=store, sender=Sender(fake_bot, store, settings))
    job = SendJob(
        result=load_products(template), departments=["VM", "MARKETING"],
        targets={d: settings.target_chat(d, 555) for d in ("VM", "MARKETING")},
        report_chat_id=555, started_by="Admin", week=week_label(),
    )
    asyncio.run(app.sender.run(job, None))
    return app


def first_post(app, department):
    run_ids = [r["id"] for r in app.store.last_runs(10)]
    return next(p for p in app.store.posts_of_runs(run_ids) if p["department"] == department)


class Chat:
    """A private chat: collects what the bot answers."""

    def __init__(self, user):
        self.user = user
        self.answers = []

    def message(self, text=None, entities=None, photo=None, caption=None, album=None):
        async def answer(value, reply_markup=None, **_):
            self.answers.append(value)

        return SimpleNamespace(
            from_user=self.user, text=text, entities=entities, caption=caption, caption_entities=None,
            photo=[SimpleNamespace(file_id=photo)] if photo else None, media_group_id=album, answer=answer,
        )


def start(app, chat, post_id):
    asyncio.run(proofs.start_proof(chat.message(f"/start done_{post_id}"),
                                   SimpleNamespace(args=f"done_{post_id}"), app))


def send_text(app, chat, text, entities=None):
    proof = app.store.active_proof(chat.user.id)
    post = app.store.get_post(proof["post_id"])
    asyncio.run(proofs.proof_text(chat.message(text, entities), app, proof, post))


def send_photo(app, chat, file_id):
    proof = app.store.active_proof(chat.user.id)
    post = app.store.get_post(proof["post_id"])
    asyncio.run(proofs.proof_photo(chat.message(photo=file_id), app, proof, post))


def press_proof(app, user, post_id, action="send"):
    answers, edits = [], []

    async def answer(text=None, show_alert=False, **_):
        answers.append((text, show_alert))

    async def edit_text(text, **_):
        edits.append(text)

    callback = SimpleNamespace(data=f"proof:{action}:{post_id}", from_user=user,
                               message=SimpleNamespace(edit_text=edit_text), answer=answer)
    asyncio.run(proofs.cb_proof(callback, app.sender.bot, app))
    return answers, edits


def press_done(app, user, post_id, action="done"):
    answers = []

    async def answer(text=None, show_alert=False, url=None):
        answers.append((text, show_alert, url))

    async def edit_caption(**_):
        pass

    callback = SimpleNamespace(
        data=f"{action}:{post_id}", from_user=user, answer=answer,
        message=SimpleNamespace(edit_caption=edit_caption, edit_text=edit_caption),
    )
    asyncio.run(handlers.cb_done(callback, app.sender.bot, app))
    return answers


def test_done_button_opens_private_chat_and_does_not_mark(app):
    post = first_post(app, "VM")
    answers = press_done(app, VM_USER, post["id"])
    assert answers[0][2] == f"https://t.me/aynimo_test_bot?start=done_{post['id']}"
    assert not app.store.confirmations(post["id"])


def test_wrong_team_cannot_report(app):
    post = first_post(app, "VM")
    chat = Chat(MK_USER)
    start(app, chat, post["id"])
    assert "⛔" in chat.answers[0]
    assert app.store.active_proof(MK_USER.id) is None


def test_vm_needs_comment_and_photo(app, fake_bot):
    post = first_post(app, "VM")
    chat = Chat(VM_USER)
    start(app, chat, post["id"])
    assert "Rasm" in chat.answers[0]

    send_text(app, chat, "Vitrina yangilandi, manekenga kiydirildi")
    answers, _ = press_proof(app, VM_USER, post["id"])
    assert answers[0][1] is True and "rasm" in answers[0][0]  # photo still missing
    assert not app.store.confirmations(post["id"])

    send_photo(app, chat, "PH1")
    send_photo(app, chat, "PH2")
    fake_bot.sent.clear()
    answers, edits = press_proof(app, VM_USER, post["id"])
    assert "qabul qilindi" in edits[-1]
    album = [s for s in fake_bot.sent if s[0] == "album"]
    assert album and album[0][2] == ["PH1", "PH2"] and "Vitrina yangilandi" in album[0][3]
    assert [c["user_name"] for c in app.store.confirmations(post["id"])] == ["VM Vali"]
    assert any(s[0] == "edit" and "Bajardi" in s[3] for s in fake_bot.sent)  # post shows who did it
    assert app.store.active_proof(VM_USER.id) is None


def test_marketing_needs_links_and_report_has_them(app, fake_bot):
    post = first_post(app, "MARKETING")
    chat = Chat(MK_USER)
    start(app, chat, post["id"])

    send_text(app, chat, "Reklama chiqdi")
    answers, _ = press_proof(app, MK_USER, post["id"])
    assert answers[0][1] is True and "link" in answers[0][0]

    text = "Instagram: instagram.com/p/abc123"
    entity = MessageEntity(type="url", offset=11, length=len("instagram.com/p/abc123"))
    send_text(app, chat, text, [entity])
    send_text(app, chat, "https://t.me/aynimo/55")
    proof = app.store.proof(post["id"], MK_USER.id)
    assert proof["links"].split("\n") == ["instagram.com/p/abc123", "https://t.me/aynimo/55"]
    assert proof["comment"] == "Reklama chiqdi\nInstagram:"

    fake_bot.sent.clear()
    press_proof(app, MK_USER, post["id"])
    group_text = next(s for s in fake_bot.sent if s[0] == "text")
    assert "https://t.me/aynimo/55" in group_text[2] and "Marketing Ali" in group_text[2]

    run_ids = [r["id"] for r in app.store.last_runs(10)]
    _, data = reports.build_report(app, run_ids, "Test")
    from openpyxl import load_workbook

    sheet = load_workbook(io.BytesIO(data))["Mahsulotlar"]
    header = [c.value for c in sheet[1]]
    rows = [dict(zip(header, [c.value for c in r], strict=True)) for r in sheet.iter_rows(min_row=2)]
    done = [r for r in rows if r["Reklama linklari"]]
    assert len(done) == 1
    assert "instagram.com/p/abc123" in done[0]["Reklama linklari"]
    assert done[0]["Xodim izohi"].startswith("Marketing Ali: Reklama chiqdi")


def test_undo_removes_report_from_group(app, fake_bot):
    post = first_post(app, "VM")
    chat = Chat(VM_USER)
    start(app, chat, post["id"])
    send_text(app, chat, "Bajarildi")
    send_photo(app, chat, "PH1")
    press_proof(app, VM_USER, post["id"])
    proof_ids = [int(m) for m in app.store.proof(post["id"], VM_USER.id)["messages"].split(",")]

    fake_bot.sent.clear()
    press_done(app, VM_USER, post["id"], action="undone")
    assert not app.store.confirmations(post["id"])
    assert app.store.proof(post["id"], VM_USER.id) is None
    deleted = [m for s in fake_bot.sent if s[0] == "delete" for m in s[2]]
    assert deleted == proof_ids


def test_cancel_and_already_done(app):
    post = first_post(app, "VM")
    chat = Chat(VM_USER)
    start(app, chat, post["id"])
    send_text(app, chat, "izoh")
    press_proof(app, VM_USER, post["id"], action="cancel")
    assert app.store.active_proof(VM_USER.id) is None
    assert app.store.proof(post["id"], VM_USER.id) is None

    app.store.add_confirmation(post["id"], 11, "Boshqa")
    chat = Chat(VM_USER)
    start(app, chat, post["id"])
    assert "allaqachon" in chat.answers[0]


def test_old_one_tap_mode(app):
    app.settings = make_settings(app.settings.data_dir, require_proof=False)
    post = first_post(app, "VM")
    press_done(app, VM_USER, post["id"])
    assert app.store.confirmations(post["id"])
