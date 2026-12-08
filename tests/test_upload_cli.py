from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from reporthub import upload


def test_uploader_against_live_server(tmp_path, monkeypatch, settings, token):
    """The stdlib uploader's real HTTP request is relayed into the app."""
    from fastapi.testclient import TestClient

    from reporthub.api import create_app
    from conftest import vd_report_zip

    client = TestClient(create_app(settings))
    captured: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            resp = client.post(
                "/v1/reports",
                content=body,
                headers={
                    "Content-Type": self.headers["Content-Type"],
                    "Authorization": self.headers["Authorization"],
                },
            )
            captured["status"] = resp.status_code
            self.send_response(resp.status_code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(resp.content)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        archive_path = tmp_path / "VideoDescriptor-report.zip"
        archive_path.write_bytes(vd_report_zip())
        url = f"http://127.0.0.1:{server.server_port}/v1/reports"
        monkeypatch.setenv("REPORT_HUB_TOKEN", token)
        assert upload.main(["--url", url, "--file", str(archive_path)]) == 0
        assert captured["status"] == 201
        status, payload = upload.upload(url, token, archive_path, None)
        assert status == 200 and payload["duplicate"] is True
        monkeypatch.setenv("REPORT_HUB_TOKEN", "rh_bad")
        assert upload.main(["--url", url, "--file", str(archive_path)]) == 1
    finally:
        server.shutdown()
