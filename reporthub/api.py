"""HTTP intake API."""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse

from . import bundle, db, intake, tokens, ratelimit
from .config import Settings, load_settings

log = logging.getLogger("reporthub.api")

# Multipart framing and the manifest field on top of the attachment itself.
_MULTIPART_OVERHEAD = 256 * 1024


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    for directory in (settings.data_dir, settings.reports_dir, settings.tmp_dir):
        directory.mkdir(parents=True, exist_ok=True)
    db.migrate(settings.db_path)

    app = FastAPI(title="Report Hub", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    limiter = ratelimit.Limiter()

    @app.middleware("http")
    async def limit_body(request: Request, call_next):
        # Reject oversized uploads before multipart parsing spools them to disk.
        if request.method == "POST" and request.url.path == "/v1/reports":
            length = request.headers.get("content-length")
            if length is None:
                return JSONResponse({"detail": "Content-Length required"}, status_code=411)
            try:
                size = int(length)
            except ValueError:
                return JSONResponse({"detail": "bad Content-Length"}, status_code=400)
            if size > settings.max_upload_bytes + _MULTIPART_OVERHEAD:
                return JSONResponse({"detail": "upload too large"}, status_code=413)
            ip = request.headers.get("x-real-ip") or (request.client.host if request.client else "?")
            wait = limiter.check(ip)
            if wait:
                log.warning("rate limited ip=%s", ip)
                return JSONResponse({"detail": "too many reports, retry later"}, status_code=429,
                                    headers={"Retry-After": str(wait)})
        return await call_next(request)

    @app.get("/health")
    def health() -> dict:
        conn = db.connect(settings.db_path)
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        return {"status": "ok"}

    @app.post("/v1/reports", status_code=201)
    def post_report(
        authorization: str | None = Header(default=None),
        manifest: str | None = Form(default=None),
        attachment: UploadFile | None = File(default=None),
        events: str | None = Form(default=None),
        screenshots: list[UploadFile] = File(default=[]),
    ):
        token = _bearer(authorization)
        conn = db.connect(settings.db_path)
        tmp_path: Path | None = None
        try:
            app_id = tokens.resolve_app(conn, token)
            if app_id is None:
                raise HTTPException(401, "invalid token")
            if attachment is not None:
                tmp_path = _spool(attachment, settings)
            # One byte over the limit is enough for intake to refuse the picture.
            images = [s.file.read(bundle.MAX_SCREENSHOT_BYTES + 1)
                      for s in screenshots[:bundle.MAX_SCREENSHOTS + 1]]
            result = intake.accept(settings, conn, app_id, manifest, tmp_path, events, images)
        except intake.IntakeError as exc:
            raise HTTPException(exc.status, exc.message) from None
        finally:
            conn.close()
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink()
        if result.duplicate:
            log.info("duplicate report app=%s id=%s", app_id, result.report_id)
            return JSONResponse(
                {"id": result.report_id, "duplicate": True}, status_code=200
            )
        log.info("report accepted app=%s id=%s", app_id, result.report_id)
        return {"id": result.report_id, "duplicate": False}

    return app


def _bearer(authorization: str | None) -> str:
    if not authorization:
        raise HTTPException(401, "missing token", headers={"WWW-Authenticate": "Bearer"})
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        raise HTTPException(401, "expected Bearer token", headers={"WWW-Authenticate": "Bearer"})
    return value.strip()


def _spool(upload: UploadFile, settings: Settings) -> Path:
    fd, name = tempfile.mkstemp(prefix="upload-", suffix=".zip", dir=settings.tmp_dir)
    path = Path(name)
    written = 0
    try:
        with os.fdopen(fd, "wb") as out:
            while chunk := upload.file.read(1024 * 1024):
                written += len(chunk)
                if written > settings.max_upload_bytes:
                    raise HTTPException(413, "attachment too large")
                out.write(chunk)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    if written == 0:
        path.unlink()
        raise HTTPException(422, "attachment is empty")
    return path


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run(
        create_app(),
        host="0.0.0.0",
        port=int(os.environ.get("REPORT_HUB_PORT", "8080")),
        proxy_headers=True,
        forwarded_allow_ips="*",
        access_log=False,
    )

