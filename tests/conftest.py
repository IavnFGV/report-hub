from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Mapping

import pytest
from fastapi.testclient import TestClient

from reporthub import db, tokens
from reporthub.api import create_app
from reporthub.config import Settings


def make_zip(members: Mapping[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def vd_report_zip(description: str = "", build: int = 17) -> bytes:
    """Synthetic archive in the Video Descriptor support-report layout."""
    report = {
        "format": 1,
        "created_utc": "2026-12-08T14:01:19.636533+00:00",
        "description": description,
        "app": {"version": "0.9.5", "build": build, "installation": "C:\\Programs\\VD"},
        "jobs": {"counts": {"error": 1, "done": 2}, "failed": []},
    }
    return make_zip(
        {
            "report.json": json.dumps(report),
            "manifest.json": "{}",
            "jobs/0000aaaa/job.json": json.dumps({"status": "error"}),
            "jobs/0000aaaa/run.log": "Traceback (most recent call last):\nValueError: x\n",
            "logs/app.log": "started\n",
        }
    )


def manifest(**overrides) -> str:
    data = {
        "format": 1,
        "app": "video-descriptor",
        "version": "0.9.5",
        "build": 17,
        "kind": "bug",
        "description": "synthetic",
        "created_utc": "2026-12-08T14:01:19Z",
        "contact": None,
    }
    data.update(overrides)
    return json.dumps(data)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data", max_upload_bytes=512 * 1024)


@pytest.fixture
def client(settings: Settings) -> TestClient:
    return TestClient(create_app(settings))


@pytest.fixture
def token(client: TestClient, settings: Settings) -> str:
    conn = db.connect(settings.db_path)
    try:
        return tokens.create_token(conn, "video-descriptor", "test")
    finally:
        conn.close()


@pytest.fixture
def conn(client: TestClient, settings: Settings):
    connection = db.connect(settings.db_path)
    yield connection
    connection.close()
