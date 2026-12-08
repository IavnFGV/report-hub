"""Stdlib-only uploader: `python -m reporthub.upload --url ... --file report.zip`.

The token is read from REPORT_HUB_TOKEN (not argv, to keep it out of shell
history and process lists). Can be copied as a single file to any machine.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path


def build_multipart(fields: dict[str, str], files: dict[str, Path]) -> tuple[bytes, str]:
    boundary = "----reporthub" + uuid.uuid4().hex
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n'
            f"Content-Type: application/json; charset=utf-8\r\n\r\n".encode()
            + value.encode("utf-8")
            + b"\r\n"
        )
    for name, path in files.items():
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}";'
            f' filename="{path.name}"\r\nContent-Type: {ctype}\r\n\r\n'.encode()
            + path.read_bytes()
            + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def upload(url: str, token: str, attachment: Path | None, manifest: str | None) -> tuple[int, dict]:
    fields = {"manifest": manifest} if manifest is not None else {}
    files = {"attachment": attachment} if attachment is not None else {}
    body, ctype = build_multipart(fields, files)
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": ctype},
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read() or b"{}")
        except ValueError:
            payload = {"detail": exc.reason}
        return exc.code, payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Upload a report to Report Hub")
    parser.add_argument("--url", required=True, help="e.g. https://host/v1/reports")
    parser.add_argument("--file", type=Path, help="zip attachment")
    parser.add_argument("--manifest", type=Path, help="envelope v1 JSON file")
    args = parser.parse_args(argv)

    token = os.environ.get("REPORT_HUB_TOKEN")
    if not token:
        print("REPORT_HUB_TOKEN is not set", file=sys.stderr)
        return 2
    if args.file is None and args.manifest is None:
        parser.error("give --file, --manifest, or both")
    manifest = args.manifest.read_text(encoding="utf-8") if args.manifest else None
    status, payload = upload(args.url, token, args.file, manifest)
    print(json.dumps({"status": status, **payload}, ensure_ascii=False))
    return 0 if status in (200, 201) else 1


if __name__ == "__main__":
    sys.exit(main())
