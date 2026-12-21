"""Screenshots: report-hub/screenshots/ -> the author's private chat, nowhere else."""

from __future__ import annotations

import json

import pytest

from reporthub import actions, bundle, db, notify, review, worker
from reporthub.__main__ import main as cli

from conftest import make_zip, manifest
from test_api import post
from test_stage4 import apis  # noqa: F401 - pytest fixture

PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic-png"
JPEG = b"\xff\xd8\xff\xe0" + b"synthetic-jpeg"
WEBP = b"RIFF\x10\x00\x00\x00WEBP" + b"synthetic-webp"


def report_zip(shots: dict[str, bytes], description="Кнопка уехала") -> bytes:
    members = {"report-hub/envelope.json": manifest(description=description), "report-hub/events.jsonl": ""}
    return make_zip(members | {f"report-hub/screenshots/{n}": d for n, d in shots.items()})


def send(client, token, settings, conn, shots, **kw) -> str:
    response = post(client, token, attachment=report_zip(shots, **kw))
    assert response.status_code == 201, response.text
    worker.run_until_idle(settings, conn)
    return response.json()["id"]


def row(conn, report_id):
    return conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()


def post_fields(client, token, images, **data):
    return client.post("/v1/reports", headers={"Authorization": f"Bearer {token}"}, data=data,
                       files=[("screenshots", ("private name.png", i, "image/png")) for i in images])


def test_screenshots_follow_the_report_message(client, token, conn, settings, apis):
    report_id = send(client, token, settings, conn, {"02.jpg": JPEG, "01-Иван.png": PNG, "03.webp": WEBP})
    assert len(apis.sent) == 1 and "📎 Скриншотов: 3" in apis.sent[0]["text"]
    assert [method for method, _ in apis.files] == ["sendPhoto"] * 3
    for (_, raw), image in zip(apis.files, (PNG, JPEG, WEBP)):
        assert image in raw and b'"message_id": 101' in raw
    assert "Скриншот 1 из 3".encode() in apis.files[0][1]
    assert "Иван".encode() not in apis.files[0][1]  # the client's file name is not used
    # Sent once, whatever is queued or parsed again.
    worker.enqueue(conn, "backup")
    with db.transaction(conn):
        conn.execute("UPDATE jobs SET status = 'pending' WHERE kind = 'parse' AND report_id = ?", (report_id,))
    worker.run_until_idle(settings, conn)
    assert len(apis.sent) == 1 and len(apis.files) == 3


def test_screenshot_without_words_is_a_message_too(client, token, conn, settings, apis, monkeypatch):
    monkeypatch.setattr(review, "run_review", lambda *a, **k: pytest.fail("nothing for a model to read"))
    send(client, token, settings, conn, {"1.png": PNG}, description="")
    assert "(без текста)" in apis.sent[0]["text"] and len(apis.files) == 1


def test_bad_pictures_do_not_cost_the_report(client, token, conn, settings, apis, monkeypatch):
    monkeypatch.setattr(bundle, "MAX_SCREENSHOT_BYTES", 100)
    shots = {"0.png": b"<svg onload=alert(1)>", "1.png": PNG + b"x" * 200}
    shots |= {f"{n}.png": PNG + str(n).encode() for n in range(2, 9)}
    report_id = send(client, token, settings, conn, shots)
    assert row(conn, report_id)["status"] == "parsed" and len(apis.files) == bundle.MAX_SCREENSHOTS
    warnings = " ".join(json.loads(row(conn, report_id)["parse_warnings_json"]))
    assert "not a PNG" in warnings and "larger than" in warnings and "rest ignored" in warnings


def test_refused_photo_goes_as_a_file(client, token, conn, settings, apis):
    apis.fail_files = [{"ok": False, "description": "Bad Request: PHOTO_INVALID_DIMENSIONS"}]
    send(client, token, settings, conn, {"1.png": PNG})
    assert [method for method, _ in apis.files] == ["sendPhoto", "sendDocument"]


def test_failed_screenshot_is_retried_alone(client, token, conn, settings, apis):
    apis.fail_files = [{"ok": False, "description": "x"}] * 2  # photo and document of the first picture
    send(client, token, settings, conn, {"1.png": PNG, "2.jpg": JPEG})
    assert len(apis.files) == 3 and JPEG in apis.files[2][1]
    with db.transaction(conn):
        conn.execute("UPDATE jobs SET run_after_utc = created_utc WHERE kind = 'notify_screenshot'")
    worker.run_until_idle(settings, conn)
    assert len(apis.files) == 4 and PNG in apis.files[3][1]
    assert len(apis.sent) == 1


def test_model_and_issue_get_only_the_number(client, token, conn, settings, apis):
    report_id = send(client, token, settings, conn, {"secret-name.png": PNG})
    prompt = json.dumps(review.build_messages(review.report_context(conn, report_id)), ensure_ascii=False)
    assert 'screenshots_attached\\": 1' in prompt and "secret-name" not in prompt
    actions.create_report_issue(conn, report_id, "bug")
    body = apis.issues[1]["body"]
    assert "скриншотов в хабе: 1" in body and "secret-name" not in body


def test_fields_without_an_archive(client, token, conn, settings, apis):
    text = manifest(description="")
    first = post_fields(client, token, [PNG, JPEG], manifest=text)
    assert first.status_code == 201, first.text
    assert post_fields(client, token, [PNG, JPEG], manifest=text).json()["duplicate"] is True
    worker.run_until_idle(settings, conn)
    assert len(apis.files) == 2
    names = [s["name"] for s in notify.screenshots(row(conn, first.json()["id"]))]
    assert names == ["report-hub/screenshots/01.png", "report-hub/screenshots/02.jpg"]


def test_bad_fields_are_refused(client, token, monkeypatch):
    monkeypatch.setattr(bundle, "MAX_SCREENSHOT_BYTES", 100)
    text = manifest()
    assert post_fields(client, token, [PNG]).status_code == 400
    assert post_fields(client, token, [b"GIF89a"], manifest=text).status_code == 422
    assert post_fields(client, token, [PNG + b"x" * 200], manifest=text).status_code == 422
    assert post_fields(client, token, [PNG] * 6, manifest=text).status_code == 422
    both = client.post("/v1/reports", headers={"Authorization": f"Bearer {token}"}, data={"manifest": text},
                       files=[("attachment", ("r.zip", report_zip({}), "application/zip")),
                              ("screenshots", ("1.png", PNG, "image/png"))])
    assert both.status_code == 400


def test_validate_and_contact_show(client, token, conn, settings, apis, tmp_path, capsys, monkeypatch):
    path = tmp_path / "b.zip"
    path.write_bytes(report_zip({"1.png": PNG}))
    assert cli(["validate", str(path)]) == 0 and '"screenshots": 1' in capsys.readouterr().out
    path.write_bytes(report_zip({"1.png": b"nope"}))
    assert cli(["validate", str(path)]) == 1 and "not a PNG" in capsys.readouterr().out
    monkeypatch.setenv("REPORT_HUB_DATA_DIR", str(settings.data_dir))
    report_id = send(client, token, settings, conn, {"1.png": PNG})
    assert cli(["contact", "show", report_id[:8]]) == 0
    assert "image/png" in capsys.readouterr().out
