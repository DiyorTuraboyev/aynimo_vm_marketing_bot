"""Send -> confirm -> weekly report, with a fake Telegram bot (no network)."""
import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest

from vm_marketing_bot import handlers, media, reports
from vm_marketing_bot.captions import week_label
from vm_marketing_bot.excel import load_products
from vm_marketing_bot.sender import Sender, SendJob
from vm_marketing_bot.storage import Storage


@pytest.fixture
def app(settings, fake_bot, tmp_path, monkeypatch, jpeg_bytes):
    async def fake_fetch(self, path, attempts=3):
        return jpeg_bytes

    monkeypatch.setattr(media.ImageFetcher, "fetch", fake_fetch)
    store = Storage(tmp_path / "t.db")
    return handlers.App(settings=settings, store=store, sender=Sender(fake_bot, store, settings))


def run_send(app, template):
    result = load_products(template)
    here = 555
    job = SendJob(
        result=result, departments=["VM", "MARKETING"],
        targets={d: app.settings.target_chat(d, here) for d in ("VM", "MARKETING")},
        report_chat_id=here, started_by="Admin", week=week_label(),
    )
    asyncio.run(app.sender.run(job, None))
    return result, job


BUTTONS: list[str] = []  # label of the button after the last press


def press(app, post_id, user_id, name="User", action="done"):
    answers, edits = [], []

    class Msg:
        async def edit_caption(self, caption, reply_markup):
            edits.append(caption)
            BUTTONS.append(reply_markup.inline_keyboard[0][0].text)

        async def edit_text(self, text, reply_markup):
            edits.append(text)
            BUTTONS.append(reply_markup.inline_keyboard[0][0].text)

    async def answer(text=None, show_alert=False):
        answers.append((text, show_alert))

    callback = SimpleNamespace(
        data=f"{action}:{post_id}", from_user=SimpleNamespace(id=user_id, full_name=name),
        message=Msg(), answer=answer,
    )
    asyncio.run(handlers.cb_done(callback, app.sender.bot, app))
    return answers, edits


def test_everything_goes_to_one_group(app, template, fake_bot):
    result, job = run_send(app, template)
    assert job.sent == len(result.products)
    assert not job.failed
    chats = {chat for kind, chat, *_ in fake_bot.sent if kind == "photo"}
    assert chats == {app.settings.group_chat_id}


def test_department_teams_and_debounce(app, template):
    result, _ = run_send(app, template)
    vm_post = next(p["id"] for p in _posts(app) if p["department"] == "VM")

    answers, edits = press(app, vm_post, user_id=20, name="Marketing Ali")  # wrong team
    assert answers[0][1] is True and not edits
    assert not app.store.confirmations(vm_post)

    answers, edits = press(app, vm_post, user_id=10, name="VM Vali")
    assert "Bajardi" in edits[-1]
    answers, _ = press(app, vm_post, user_id=10, name="VM Vali")  # repeated tap: still marked once
    assert len(app.store.confirmations(vm_post)) == 1


def test_button_switches_between_done_and_not_done(app, template):
    run_send(app, template)
    post = next(p["id"] for p in _posts(app) if p["department"] == "VM")

    _, edits = press(app, post, user_id=10, name="Diyor")
    assert BUTTONS[-1] == "❌ Bajarilmadi" and "Bajardi:</b> Diyor" in edits[-1]

    _, edits = press(app, post, user_id=10, name="Diyor", action="undone")
    assert BUTTONS[-1] == "✅ Bajarildi" and "Bajardi" not in edits[-1]
    assert not app.store.confirmations(post)

    _, _ = press(app, post, user_id=10, action="undone")  # queued extra tap: stays "not done"
    assert BUTTONS[-1] == "✅ Bajarildi"

    answers, _ = press(app, post, user_id=20, action="undone")  # marketing user can't undo VM
    assert answers[0][1] is True


def test_weekly_report(app, template, fake_bot, monkeypatch):
    run_send(app, template)
    vm_post = next(p["id"] for p in _posts(app) if p["department"] == "VM")
    press(app, vm_post, user_id=10, name="VM Vali")

    # Pretend it is Sunday 18:05 of the current week.
    start, _ = reports.week_bounds(reports.now())
    sunday = start.replace(hour=18, minute=5) + timedelta(days=6)
    monkeypatch.setattr(reports, "now", lambda: sunday)

    fake_bot.sent.clear()
    asyncio.run(reports.maybe_send_weekly_report(fake_bot, app))
    texts = [s for s in fake_bot.sent if s[0] == "text"]
    docs = [s for s in fake_bot.sent if s[0] == "doc"]
    assert texts and docs
    assert texts[0][1] == app.settings.group_chat_id
    assert "VM" in texts[0][2] and "1/" in texts[0][2]

    fake_bot.sent.clear()  # second check the same day must not resend
    asyncio.run(reports.maybe_send_weekly_report(fake_bot, app))
    assert not fake_bot.sent


def test_no_report_on_other_days(app, template, fake_bot, monkeypatch):
    run_send(app, template)
    start, _ = reports.week_bounds(reports.now())
    monkeypatch.setattr(reports, "now", lambda: start.replace(hour=20))  # Monday
    fake_bot.sent.clear()
    asyncio.run(reports.maybe_send_weekly_report(fake_bot, app))
    assert not fake_bot.sent


def clear(app, bot, action):
    texts = []

    class Msg:
        async def edit_text(self, text, reply_markup=None):
            texts.append(text)

    async def answer(text=None, show_alert=False):
        pass

    callback = SimpleNamespace(data=f"clr:go:{action}", from_user=SimpleNamespace(id=1, full_name="Admin"),
                               message=Msg(), answer=answer)
    asyncio.run(handlers.cb_clear(callback, bot, app))
    return texts[-1]


def test_clear_marks(app, template, fake_bot, monkeypatch):
    monkeypatch.setattr(handlers.asyncio, "sleep", _no_sleep)
    run_send(app, template)
    vm_post = next(p["id"] for p in _posts(app) if p["department"] == "VM")
    press(app, vm_post, user_id=10, name="Diyor")
    assert app.store.confirmations(vm_post)

    fake_bot.sent.clear()
    result = clear(app, fake_bot, "marks")
    assert "1 ta belgi" in result
    assert not app.store.confirmations(vm_post)
    edits = [s for s in fake_bot.sent if s[0] == "edit"]
    assert len(edits) == 1 and "Bajardi" not in edits[0][3]  # caption restored
    assert _posts(app)  # posts are kept


def test_clear_sends(app, template, fake_bot):
    result_products, _ = run_send(app, template)
    fake_bot.sent.clear()
    result = clear(app, fake_bot, "sends")
    deleted = sum(len(s[2]) for s in fake_bot.sent if s[0] == "delete")
    assert deleted == len(result_products.products) + 2  # posts + 2 department headers
    assert "o'chirildi" in result
    assert not _posts(app)
    assert not app.store.last_runs()


def _move_runs_to_last_week(app):
    start, _ = reports.week_bounds(reports.now())
    last_week = (start - timedelta(days=5)).strftime("%Y-%m-%d %H:%M:%S")
    app.store._exec("UPDATE runs SET started_at = ?", (last_week,))


def test_monday_recap_and_cleanup(app, template, fake_bot, monkeypatch):
    from vm_marketing_bot import cleanup

    result_products, _ = run_send(app, template)
    vm_post = next(p["id"] for p in _posts(app) if p["department"] == "VM")
    press(app, vm_post, user_id=10, name="Diyor")
    _move_runs_to_last_week(app)

    start, _ = reports.week_bounds(reports.now())
    monkeypatch.setattr(cleanup, "now", lambda: start.replace(hour=8, minute=59))  # Monday 08:59
    fake_bot.sent.clear()
    asyncio.run(cleanup.maybe_monday_cleanup(fake_bot, app))
    assert not fake_bot.sent  # too early

    monkeypatch.setattr(cleanup, "now", lambda: start.replace(hour=9, minute=1))  # Monday 09:01
    asyncio.run(cleanup.maybe_monday_cleanup(fake_bot, app))
    kinds = [s[0] for s in fake_bot.sent]
    assert kinds.index("text") < kinds.index("delete")  # report first, then delete
    recap = next(s for s in fake_bot.sent if s[0] == "text")
    assert "O'tgan hafta natijasi" in recap[2] and "Diyor" in recap[2]
    assert any(s[0] == "doc" for s in fake_bot.sent)  # Excel too
    deleted = sum(len(s[2]) for s in fake_bot.sent if s[0] == "delete")
    assert deleted == len(result_products.products) + 2
    assert app.store.confirmations(vm_post)  # history is kept for reports

    fake_bot.sent.clear()  # runs once only
    asyncio.run(cleanup.maybe_monday_cleanup(fake_bot, app))
    assert not fake_bot.sent


def test_cleanup_leaves_this_week_alone(app, template, fake_bot, monkeypatch):
    from vm_marketing_bot import cleanup

    run_send(app, template)  # sent this week
    start, _ = reports.week_bounds(reports.now())
    monkeypatch.setattr(cleanup, "now", lambda: start.replace(hour=10))
    fake_bot.sent.clear()
    asyncio.run(cleanup.maybe_monday_cleanup(fake_bot, app))
    assert not any(s[0] == "delete" for s in fake_bot.sent)


def test_cleanup_warns_when_telegram_refuses(app, template, fake_bot, monkeypatch):
    from vm_marketing_bot import cleanup

    run_send(app, template)
    _move_runs_to_last_week(app)
    start, _ = reports.week_bounds(reports.now())
    monkeypatch.setattr(cleanup, "now", lambda: start.replace(hour=9, minute=30))
    monkeypatch.setattr(cleanup.asyncio, "sleep", _no_sleep)
    fake_bot.delete_fails = True
    fake_bot.sent.clear()
    asyncio.run(cleanup.maybe_monday_cleanup(fake_bot, app))
    warning = [s for s in fake_bot.sent if s[0] == "text" and "o'chirib bo'lmadi" in s[2]]
    assert warning and "Delete messages" in warning[0][2]


def test_report_has_no_duplicates_when_sent_twice(app, template, fake_bot):
    result, _ = run_send(app, template)
    first_vm = next(p["id"] for p in _posts(app) if p["department"] == "VM")
    press(app, first_vm, user_id=10, name="Diyor")  # marks the OLD copy
    run_send(app, template)  # same file sent again this week

    run_ids = [r["id"] for r in app.store.last_runs(5)]
    text, data = reports.build_report(app, run_ids, "t")
    vm_total = result.count("VM")
    assert f"1/{vm_total} bajarildi" in text  # counted once, mark kept from the old copy
    assert "Diyor — 1 ta" in text

    from io import BytesIO

    from openpyxl import load_workbook

    ws = load_workbook(BytesIO(data))["Mahsulotlar"]
    assert ws.max_row - 1 == len(result.products)  # one row per product, no duplicates


def test_clear_duplicates_keeps_newest_and_moves_marks(app, template, fake_bot, monkeypatch):
    monkeypatch.setattr(handlers.asyncio, "sleep", _no_sleep)
    result, _ = run_send(app, template)
    first_vm = next(p for p in _posts(app) if p["department"] == "VM")
    press(app, first_vm["id"], user_id=10, name="Diyor")
    run_send(app, template)

    fake_bot.sent.clear()
    text = clear(app, fake_bot, "dupes")
    assert f"{len(result.products)} ta takroriy post" in text
    deleted = sum(len(s[2]) for s in fake_bot.sent if s[0] == "delete")
    assert deleted == len(result.products) + 2  # old posts + old headers

    posts = _posts(app)
    assert len(posts) == len(result.products)
    kept = next(p for p in posts if p["model"] == first_vm["model"] and p["department"] == "VM")
    assert [c["user_name"] for c in app.store.confirmations(kept["id"])] == ["Diyor"]
    assert any(s[0] == "edit" and "Bajardi" in s[3] for s in fake_bot.sent)  # shown on the kept post


def test_report_to_group_button(app, template, fake_bot):
    run_send(app, template)
    texts = []

    class Msg:
        async def edit_text(self, text, reply_markup=None):
            texts.append(text)

    async def answer(text=None, show_alert=False):
        pass

    fake_bot.sent.clear()
    callback = SimpleNamespace(data="rgroup:0", from_user=SimpleNamespace(id=1), message=Msg(), answer=answer)
    asyncio.run(handlers.cb_report_to_group(callback, fake_bot, app))
    assert next(s for s in fake_bot.sent if s[0] == "text")[1] == app.settings.group_chat_id
    assert any(s[0] == "doc" for s in fake_bot.sent)
    assert "guruhga yuborildi" in texts[-1]


def test_report_to_me_button(app, template, fake_bot):
    run_send(app, template)
    texts = []

    class Msg:
        async def edit_text(self, text, reply_markup=None):
            texts.append(text)

    async def answer(text=None, show_alert=False):
        pass

    fake_bot.sent.clear()
    callback = SimpleNamespace(data="rme:0", from_user=SimpleNamespace(id=1), message=Msg(), answer=answer)
    asyncio.run(handlers.cb_report_to_me(callback, fake_bot, app))
    sent_to = {s[1] for s in fake_bot.sent if s[0] in ("text", "doc")}
    assert sent_to == {1}  # only the admin's private chat, nothing in the group
    assert "sizga yuborildi" in texts[-1]

    buttons = [b.callback_data for b in handlers.report_keyboard(app, 0).inline_keyboard[0]]
    assert buttons == ["rme:0", "rgroup:0"]


def test_report_counts_only_latest_file(app, template, fake_bot, tmp_path):
    """Test sends of an older/different file this week must not inflate the report."""
    from openpyxl import load_workbook

    old = tmp_path / "old.xlsx"
    wb = load_workbook(template)
    ws = wb.active
    region_col = next(c.column for c in ws[1] if c.value == "Region")
    for r in range(2, ws.max_row + 1):  # older version: different regions
        ws.cell(r, region_col).value = "Toshkent"
    ws.append(["Photo", "ESKI MAHSULOT", "X", "X", "X", "OLD00001"] + [None] * (ws.max_column - 6))
    ws.cell(ws.max_row, ws.max_column - 1).value = "VM"
    wb.save(old)

    old_result = load_products(old)
    job = SendJob(result=old_result, departments=["VM", "MARKETING"],
                  targets={"VM": -1001, "MARKETING": -1001}, report_chat_id=555,
                  started_by="Admin", week=week_label())
    asyncio.run(app.sender.run(job, None))
    old_post = next(p for p in _posts(app) if p["department"] == "VM" and p["model"] != "OLD00001")
    press(app, old_post["id"], user_id=10, name="Diyor")  # marked on the OLD copy

    current, _ = run_send(app, template)  # the real file
    runs = [r["id"] for r in app.store.last_runs(5)]
    text, _ = reports.build_report(app, runs, "t")
    assert f"/{current.count('VM')} bajarildi" in text
    assert f"/{current.count('MARKETING')} bajarildi" in text
    assert "1/" in text  # the old mark still counts for the same product


def test_flood_control_slows_down(settings, fake_bot, tmp_path):
    from vm_marketing_bot.sender import MAX_INTERVAL

    sender = Sender(fake_bot, Storage(tmp_path / "s.db"), settings)
    sender.interval = 3.0
    sender._slow_down(33)
    assert sender.interval == 4.0
    for _ in range(20):
        sender._slow_down(33)
    assert sender.interval == MAX_INTERVAL


async def _no_sleep(*_):
    return None


def _posts(app):
    return app.store._all("SELECT * FROM posts ORDER BY id")
