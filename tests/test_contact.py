"""Reports without detected problems: a message to the author with sorting buttons."""

from __future__ import annotations

from reporthub import bot, worker
from reporthub.__main__ import main as cli

from conftest import manifest
from test_api import post
from vd_fixture import vd_archive
from test_stage4 import ALLOWED, apis  # noqa: F401 - pytest fixture


def send_message(client, token, settings, conn, text="Хочу экспорт в SRT по главам"):
    report_id = post(client, token, manifest_text=manifest(description=text)).json()["id"]
    worker.run_until_idle(settings, conn)
    return report_id


def press(conn, fake, data, user=ALLOWED):
    fake.updates.append({"update_id": len(fake.calls) + 2000, "callback_query": {
        "id": "cb", "from": {"id": user}, "data": data,
        "message": {"message_id": 101, "chat": {"id": ALLOWED}, "text": "✉️ Сообщение\n\nтекст"}}})
    bot.poll_once(conn, timeout=0)


def test_message_without_problems_goes_to_telegram_with_buttons(client, token, conn, settings, apis):
    report_id = send_message(client, token, settings, conn)
    assert len(apis.sent) == 1
    sent = apis.sent[0]
    assert "Хочу экспорт в SRT по главам" in sent["text"]
    assert "Ошибок в журналах не найдено" in sent["text"] and "0.9.5 (build 17)" in sent["text"]
    assert "Разбор: без LLM" in sent["text"] and "Черновик тикета" in sent["text"]  # no key: fallback
    buttons = [b["callback_data"] for row in sent["reply_markup"]["inline_keyboard"] for b in row]
    assert buttons == [f"rr:enh:{report_id}", f"rr:bug:{report_id}", f"rr:closed:{report_id}"]
    assert all(len(b.encode()) <= 64 for b in buttons)  # Telegram callback_data limit
    assert apis.issues == {}  # the description never goes to a public issue
    # Re-running the queue (or re-parsing) does not send it again.
    worker.run_until_idle(settings, conn)
    assert len(apis.sent) == 1


def test_sorting_buttons_set_status_and_edit_message(client, token, conn, settings, apis):
    report_id = send_message(client, token, settings, conn)
    press(conn, apis, f"rr:idea:{report_id}")
    status = conn.execute("SELECT contact_status FROM reports WHERE id = ?", (report_id,)).fetchone()[0]
    assert status == "idea"
    assert apis.edited[-1]["text"].endswith("— 💡 Отмечено как идея")
    press(conn, apis, f"rr:closed:{report_id}")
    assert conn.execute("SELECT contact_status FROM reports WHERE id = ?", (report_id,)).fetchone()[0] == "closed"


def test_sorting_buttons_reject_strangers_and_unknown(client, token, conn, settings, apis):
    report_id = send_message(client, token, settings, conn)
    press(conn, apis, f"rr:idea:{report_id}", user=12345)
    press(conn, apis, "rr:idea:0000", user=ALLOWED)
    press(conn, apis, f"rr:delete:{report_id}", user=ALLOWED)
    assert apis.answers[0] == "Нет доступа"
    assert all(a.startswith("Не получилось") for a in apis.answers[1:])
    assert conn.execute("SELECT contact_status FROM reports WHERE id = ?", (report_id,)).fetchone()[0] is None


def test_empty_description_does_not_send_a_message(client, token, conn, settings, apis):
    post(client, token, manifest_text=manifest(description="  "))
    worker.run_until_idle(settings, conn)
    assert apis.sent == []


def test_description_goes_out_even_when_logs_have_problems(client, token, conn, settings, apis):
    post(client, token, attachment=vd_archive())  # failures in the logs + a description
    worker.run_until_idle(settings, conn)
    messages = [m for m in apis.sent if m["text"].startswith("✉️")]
    assert len(messages) == 1 and "private user text" in messages[0]["text"]
    assert "В журналах:" in messages[0]["text"] and "rh:" in messages[0]["text"]
    assert any(m["text"].startswith("🐞") for m in apis.sent)  # the problem flow is unchanged


def test_long_description_is_cut_for_telegram(client, token, conn, settings, apis):
    send_message(client, token, settings, conn, text="а" * 5000)
    assert len(apis.sent[0]["text"]) < 4000 and "contact show" in apis.sent[0]["text"]


def test_cli_lists_and_shows_messages(client, token, conn, settings, apis, capsys, monkeypatch):
    monkeypatch.setenv("REPORT_HUB_DATA_DIR", str(settings.data_dir))
    report_id = send_message(client, token, settings, conn, text="Первая строка\nвторая")
    assert cli(["contact", "list"]) == 0
    listed = capsys.readouterr().out
    assert report_id[:8] in listed and "Первая строка вторая" in listed and "\tnew\t" in listed
    assert cli(["contact", "show", report_id[:8]]) == 0
    assert "Первая строка\nвторая" in capsys.readouterr().out


def test_no_telegram_keeps_the_message_unsent(client, token, conn, settings, apis, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    report_id = send_message(client, token, settings, conn)
    assert apis.sent == []
    row = conn.execute("SELECT tg_message_id FROM reports WHERE id = ?", (report_id,)).fetchone()
    assert row[0] is None

