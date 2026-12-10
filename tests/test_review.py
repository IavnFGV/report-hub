"""The user's own words: LLM review, ticket draft edited from Telegram, ticket by button."""

from __future__ import annotations

import json

import pytest

from reporthub import actions, bot, github, models, notify, review, worker
from reporthub.__main__ import main as cli

from conftest import manifest
from test_api import post
from test_stage4 import ALLOWED, apis  # noqa: F401 - pytest fixture

IDEA = ("хотелось иметь возможность соединять несколько записей в одном проекте, пишите на "
        "someone@example.com")
ANSWER = {
    "kind": "suggestion",
    "confidence": 0.9,
    "tone": "спокойная просьба",
    "suggestion": "Объединять несколько записей одной лекции в один проект.",
    "thoughts": ["Нужна сущность «проект» над записями", "Склейка таймкодов по порядку файлов"],
    "similar_issue": None,
    "similar_issue_reason": "",
    "issue": {"title": "Проект из нескольких записей",
              "body_markdown": "Пользователь хочет связывать файлы одной лекции. @someone https://evil.test"},
}


def transport_for(answers: dict[str, str], seen: list | None = None):
    def transport(entry, messages, api_key):
        assert api_key == "test-key"
        if seen is not None:
            seen.append(messages)
        return answers[entry]
    return transport


def upload(client, token, settings, conn, text=IDEA) -> str:
    report_id = post(client, token, manifest_text=manifest(description=text)).json()["id"]
    worker.run_once(settings, conn)  # parse only: the review runs with a fake transport below
    return report_id


def reviewed(client, token, settings, conn, answer=ANSWER, seen=None) -> str:
    report_id = upload(client, token, settings, conn)
    models.set_queue(conn, ["openrouter:m/one:free"])
    review.run_review(conn, report_id, transport=transport_for({"openrouter:m/one:free": json.dumps(answer)}, seen),
                      api_key="test-key", issues=[])
    worker.run_until_idle(settings, conn)  # notify_report: the stored review is reused
    return report_id


def press(conn, fake, data, user=ALLOWED):
    fake.updates.append({"update_id": len(fake.calls) + 3000, "callback_query": {
        "id": "cb", "from": {"id": user}, "data": data,
        "message": {"message_id": 101, "chat": {"id": ALLOWED}, "text": "✉️ Обращение\n\nтекст"}}})
    bot.poll_once(conn, timeout=0)


def reply(conn, fake, text, to=101, user=ALLOWED):
    fake.updates.append({"update_id": len(fake.calls) + 4000, "message": {
        "message_id": 500, "from": {"id": user}, "chat": {"id": ALLOWED}, "text": text,
        "reply_to_message": {"message_id": to}}})
    bot.poll_once(conn, timeout=0)


def test_review_goes_to_telegram_with_thoughts_and_draft(client, token, conn, settings, apis):
    seen: list = []
    report_id = reviewed(client, token, settings, conn, seen=seen)
    prompt = seen[0][1]["content"]
    assert "соединять несколько записей" in prompt and "someone@example.com" not in prompt  # anonymized
    assert "<user_message>" in prompt
    sent = apis.sent[-1]["text"]
    assert sent.startswith("✉️ Обращение") and IDEA in sent  # the original only to the private chat
    assert "💡 Предложение (уверенность 90%) · тон: спокойная просьба" in sent
    assert "Суть: Объединять" in sent and "• Склейка таймкодов" in sent
    assert "Проект из нескольких записей" in sent and "Разбор: m/one:free" in sent
    assert "@someone" not in sent and "`https://evil.test`" in sent  # model output is scrubbed
    buttons = [b["callback_data"] for row in apis.sent[-1]["reply_markup"]["inline_keyboard"] for b in row]
    assert buttons == [f"rr:enh:{report_id}", f"rr:bug:{report_id}", f"rr:closed:{report_id}"]


def test_problem_kind_puts_bug_button_first(client, token, conn, settings, apis):
    report_id = reviewed(client, token, settings, conn, answer={**ANSWER, "kind": "problem"})
    first = apis.sent[-1]["reply_markup"]["inline_keyboard"][0]
    assert [b["callback_data"] for b in first] == [f"rr:bug:{report_id}", f"rr:enh:{report_id}"]


def test_invalid_answers_move_on_and_unknown_issue_is_dropped(client, token, conn, settings, apis):
    report_id = upload(client, token, settings, conn)
    models.set_queue(conn, ["openrouter:a/bad:free", "openrouter:b/good:free"])
    answers = {"openrouter:a/bad:free": "не JSON",
               "openrouter:b/good:free": json.dumps({**ANSWER, "similar_issue": 77, "similar_issue_reason": "x"})}
    out = review.run_review(conn, report_id, transport=transport_for(answers), api_key="test-key",
                            issues=[{"number": 3, "title": "t"}])
    assert out["model"] == "openrouter:b/good:free" and out["result"]["similar_issue"] is None
    assert [a["error"] is None for a in out["attempts"]] == [False, True]


def test_reply_replaces_draft_and_ticket_uses_it(client, token, conn, settings, apis):
    report_id = reviewed(client, token, settings, conn)
    reply(conn, apis, "Объединение записей в проект\nЛекция из нескольких файлов — один проект.")
    assert apis.edited[-1]["message_id"] == 101 and "(правка автора)" in apis.edited[-1]["text"]
    assert apis.sent[-1]["text"].startswith("✏️ Черновик обновлён")
    # A re-run of the review does not overwrite the author's edit.
    review.run_review(conn, report_id, transport=transport_for({"openrouter:m/one:free": json.dumps(ANSWER)}),
                      api_key="test-key", issues=[])
    assert review.draft(conn, report_id)["title"] == "Объединение записей в проект"

    press(conn, apis, f"rr:enh:{report_id}")
    issue = apis.issues[1]
    assert issue["title"] == "Объединение записей в проект"
    assert issue["labels"] == ["report-hub", "enhancement"]
    assert "Лекция из нескольких файлов" in issue["body"] and report_id[:8] in issue["body"]
    assert "соединять" not in issue["body"]  # the user's own text never goes to the public issue
    row = conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
    assert row["issue_number"] == 1 and row["contact_status"] == "idea"
    assert "Тикет #1" in apis.edited[-1]["text"] and apis.edited[-1]["reply_markup"]["inline_keyboard"] == []

    press(conn, apis, f"rr:bug:{report_id}")  # a second press does not create a second issue
    assert len(apis.issues) == 1 and "уже был" in apis.answers[-1]
    reply(conn, apis, "Новый заголовок тикета")
    assert "уже создан" in apis.sent[-1]["text"]


def test_bug_ticket_and_short_title_and_strangers(client, token, conn, settings, apis):
    report_id = reviewed(client, token, settings, conn)
    reply(conn, apis, "abc")
    assert "слишком короткий" in apis.sent[-1]["text"]
    sent_before = len(apis.sent)
    reply(conn, apis, "Чужой заголовок тикета", user=12345)
    reply(conn, apis, "Ответ на другое сообщение", to=999)
    assert len(apis.sent) == sent_before
    assert review.draft(conn, report_id)["title"] == "Проект из нескольких записей"
    press(conn, apis, f"rr:bug:{report_id}")
    assert apis.issues[1]["labels"] == ["report-hub", "bug"]
    assert conn.execute("SELECT contact_status FROM reports WHERE id = ?", (report_id,)).fetchone()[0] == "problem"


def test_github_failure_releases_the_claim(client, token, conn, settings, apis, monkeypatch):
    report_id = reviewed(client, token, settings, conn)
    monkeypatch.setenv("GITHUB_TOKEN", "wrong")  # the fake rejects it
    with pytest.raises(github.GitHubError):
        actions.create_report_issue(conn, report_id, "enhancement")
    row = conn.execute("SELECT contact_status, issue_number FROM reports WHERE id = ?", (report_id,)).fetchone()
    assert row["contact_status"] is None and row["issue_number"] is None


def test_cli_notify_requeues_an_unsent_report(client, token, conn, settings, apis, monkeypatch, capsys):
    monkeypatch.setenv("REPORT_HUB_DATA_DIR", str(settings.data_dir))
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    report_id = upload(client, token, settings, conn)
    worker.run_until_idle(settings, conn)  # Telegram off: nothing sent
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    assert cli(["contact", "notify", report_id[:8]]) == 0
    assert "queued notify_report" in capsys.readouterr().out
    worker.run_until_idle(settings, conn)  # no OpenRouter key in tests: fallback review
    assert apis.sent[-1]["text"].startswith("✉️ Обращение") and "Разбор: без LLM" in apis.sent[-1]["text"]
    assert notify.send_report(conn, report_id) is False  # sent once
