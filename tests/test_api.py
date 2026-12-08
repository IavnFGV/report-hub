from __future__ import annotations

import json

from conftest import make_zip, manifest, vd_report_zip
from reporthub import db, tokens


def post(client, token, manifest_text=None, attachment=None, **kw):
    data = {"manifest": manifest_text} if manifest_text is not None else {}
    files = {"attachment": ("r.zip", attachment, "application/zip")} if attachment else None
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.post("/v1/reports", data=data, files=files, headers=headers, **kw)


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_migrate_is_idempotent(settings, client):
    assert db.migrate(settings.db_path) == len(db.MIGRATIONS)


def test_requires_token(client):
    assert post(client, None, manifest()).status_code == 401
    assert post(client, "rh_wrong", manifest()).status_code == 401


def test_revoked_token(client, token, conn):
    token_id = tokens.list_tokens(conn)[0]["id"]
    tokens.revoke_token(conn, token_id)
    assert post(client, token, manifest()).status_code == 401


def test_manifest_only(client, token, conn, settings):
    resp = post(client, token, manifest(kind="feedback"))
    assert resp.status_code == 201, resp.text
    report_id = resp.json()["id"]
    row = conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
    assert row["kind"] == "feedback" and row["envelope_source"] == "client"
    assert row["attachment_sha256"] is None
    job = conn.execute("SELECT * FROM jobs WHERE report_id = ?", (report_id,)).fetchone()
    assert job["kind"] == "parse" and job["status"] == "pending"


def test_manifest_and_attachment(client, token, conn, settings):
    resp = post(client, token, manifest(), make_zip({"a.txt": "hi"}))
    assert resp.status_code == 201, resp.text
    report_id = resp.json()["id"]
    assert (settings.reports_dir / report_id / "attachment.zip").is_file()
    assert list(settings.tmp_dir.iterdir()) == []


def test_vd_archive_without_manifest(client, token, conn):
    resp = post(client, token, attachment=vd_report_zip(description="user text"))
    assert resp.status_code == 201, resp.text
    row = conn.execute("SELECT * FROM reports WHERE id = ?", (resp.json()["id"],)).fetchone()
    assert (row["app_version"], row["app_build"], row["envelope_source"]) == ("0.9.5", 17, "derived")
    assert json.loads(row["envelope_json"])["description"] == "user text"


def test_duplicate_archive_returns_existing(client, token, conn):
    archive_bytes = vd_report_zip()
    first = post(client, token, attachment=archive_bytes)
    second = post(client, token, attachment=archive_bytes)
    assert first.status_code == 201 and second.status_code == 200
    assert second.json() == {"id": first.json()["id"], "duplicate": True}
    assert conn.execute("SELECT COUNT(*) FROM reports").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1


def test_manifest_required_for_unknown_format(client, settings):
    conn = db.connect(settings.db_path)
    other = tokens.create_token(conn, "englishbot")
    conn.close()
    resp = post(client, other, attachment=make_zip({"a.txt": "x"}))
    assert resp.status_code == 422
    assert "manifest is required" in resp.json()["detail"]


def test_app_mismatch(client, token):
    resp = post(client, token, manifest(app="englishbot"))
    assert resp.status_code == 403


def test_invalid_manifest(client, token):
    assert post(client, token, "not json").status_code == 422
    assert post(client, token, manifest(kind="other")).status_code == 422
    assert post(client, token, manifest(format=2)).status_code == 422
    assert post(client, token, manifest(created_utc="2026-12-08T14:01:19")).status_code == 422
    assert post(client, token, manifest(description="x" * 20_001)).status_code == 422


def test_empty_request(client, token):
    assert post(client, token).status_code in (400, 422)


def test_bad_archive_rejected_and_not_stored(client, token, conn, settings):
    resp = post(client, token, manifest(), b"definitely not a zip")
    assert resp.status_code == 422
    assert conn.execute("SELECT COUNT(*) FROM reports").fetchone()[0] == 0
    assert list(settings.tmp_dir.iterdir()) == []
    assert list(settings.reports_dir.iterdir()) == []


def test_upload_too_large(client, token, settings):
    big = b"x" * (settings.max_upload_bytes + 300 * 1024)
    resp = post(client, token, manifest(), big)
    assert resp.status_code == 413


def test_attachment_over_limit_within_overhead(client, token, settings):
    big = b"x" * (settings.max_upload_bytes + 10)
    resp = post(client, token, manifest(), big)
    assert resp.status_code == 413
    assert list(settings.tmp_dir.iterdir()) == []


def test_rate_limit_per_ip_and_total():
    from reporthub.ratelimit import Limiter

    now = [0.0]
    lim = Limiter(per_ip_hour=2, total_hour=3, clock=lambda: now[0])
    assert lim.check("a") == 0 and lim.check("a") == 0
    assert lim.check("a") > 0          # third from the same address
    assert lim.check("b") == 0
    assert lim.check("c") > 0          # total per hour reached
    now[0] = 3601
    assert lim.check("a") == 0         # window slid


def test_rate_limited_upload_gets_429(client, token, monkeypatch):
    limiter_hits = []
    for _ in range(21):
        r = client.post("/v1/reports", headers={"Authorization": f"Bearer {token}", "X-Real-IP": "9.9.9.9"},
                        files={"attachment": ("r.zip", b"PK\x05\x06" + b"\0" * 18)})
        limiter_hits.append(r.status_code)
    assert limiter_hits[-1] == 429 and 429 not in limiter_hits[:20]
