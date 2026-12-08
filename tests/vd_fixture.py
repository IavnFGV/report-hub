"""Synthetic Video Descriptor support archive (no real user data)."""

from __future__ import annotations

import json

from conftest import make_zip

ROOT = r"C:\Users\alice\AppData\Local\VideoDescriptor"


def _frame(module: str, line: int, func: str, code: str = "x()") -> str:
    return f'  File "{ROOT}\\video_descriptor\\{module}.py", line {line}, in {func}\n    {code}\n'


def recursion_traceback(depth: int, line_shift: int = 0) -> str:
    frames = [
        '  File "<frozen runpy>", line 198, in _run_module_as_main\n',
        _frame("speech", 623 + line_shift, "<module>"),
        _frame("speech", 532 + line_shift, "run"),
        _frame("speech_devices", 266, "transcribe"),
    ]
    for _ in range(depth):
        frames.append(_frame("speech_devices", 143, "recognize"))
        frames.append(_frame("speech_devices", 189, "recover"))
    frames += [
        _frame("speech_devices", 187, "recover"),
        _frame("speech_devices", 206, "has_speech"),
        _frame("jobs", 20, "write_json"),
        _frame("atomic_file", 130, "write_json"),
        _frame("atomic_file", 116, "write_text"),
        '  File "tempfile.py", line 256, in _mkstemp_inner\n',
    ]
    deep = "\\".join(["w0001360000-0002789367"] * (depth + 1))
    # Python prints the path as repr(): every backslash doubled.
    path = f"{ROOT}\\output\\speech-abc\\{deep}\\.vad.json.q1w2e3r4.tmp".replace("\\", "\\\\")
    return (
        "15:03:51 Распознаём на GPU: 145.0–174.3 сек\n"
        "Traceback (most recent call last):\n" + "".join(frames)
        + f"FileNotFoundError: [Errno 2] No such file or directory: '{path}'\n"
    )


MOOV = (
    "Traceback (most recent call last):\n"
    + _frame("speech", 419, "run")
    + _frame("media", 43, "probe")
    + _frame("media", 30, "run", "raise RuntimeError()")
    + "RuntimeError: ffprobe: [mov,mp4,m4a,3gp,3g2,mj2 @ 000001f9aa7f04c0] moov atom not found\n"
    + f"{ROOT}\\data\\uploads\\x\\video.mp4: Invalid data found when processing input\n"
)

DISCONNECT = (
    "Exception occurred during processing of request from ('127.0.0.1', 57447)\n"
    "Traceback (most recent call last):\n"
    '  File "socketserver.py", line 697, in process_request_thread\n'
    + _frame("serve", 80, "json_response", "self.wfile.write(body)")
    + '  File "socketserver.py", line 845, in write\n'
    "ConnectionAbortedError: [WinError 10053] connection aborted by host\n"
    "----------------------------------------\n"
)

GEMINI_503 = "Не удалось создать конспект. Gemini HTTP 503: проверьте доступ, квоту и журнал сервера"
GEMINI_CONN = "Не удалось создать конспект. Gemini: ошибка соединения; готовые блоки сохранены"
OLLAMA_TIMEOUT = ("Не удалось создать конспект. HTTPConnectionPool(host='127.0.0.1', port=11434): "
                  "Read timed out. (read timeout=600)")
LMSTUDIO_DOWN = "Не удалось создать конспект. LM Studio недоступен или вернул неверный ответ."
CONTEXT = "Не удалось создать статью. Лекция не помещается в контекст выбранной модели."


def job(job_id: str, status: str = "error", error: str = "", mode: str = "audio", finished: float = 1796734889.0):
    return json.dumps({"id": job_id, "status": status, "error": error, "mode": mode,
                       "cancelled": False, "created": finished - 100, "finished": finished,
                       "video": f"{ROOT}\\data\\uploads\\{job_id}\\video.mp4"})


def vd_archive(user: str = "alice") -> bytes:
    generic = "Распознавание прервано из-за ошибки обработчика."
    members: dict[str, str] = {
        "report.json": json.dumps({"format": 1, "created_utc": "2026-12-08T14:01:19+00:00",
                                   "description": "private user text",
                                   "app": {"version": "0.9.5", "build": 17},
                                   "workspace": ROOT + "\\workspace"}),
        "config.json": json.dumps({"workspace": ROOT, "contact": "alice@example.com"}),
        "manifest.json": "{}",
        "logs/app.log": "INFO:__main__:\"GET /health HTTP/1.1\" 200 -\n",
        "logs/desktop-backend.log": DISCONNECT * 3,
        "jobs/worker.log": "",
    }
    jobs = {
        "9faadbb8cabe48f8982c0637ba7abb97": ("error", "[Errno 2] ...", recursion_traceback(3)),
        "ebcc793aac234db982799ee4582022a3": ("error", "[Errno 2] ...", recursion_traceback(4)),
        "1532bc22aaaa4bbbbccccddddeeeeffff": ("error", "[Errno 2] ...", recursion_traceback(2, line_shift=2)),
        "8d9ac40d93bb4b97aa714fa764511cd7": ("error", generic, MOOV + MOOV),
        "044dce1660bd4cde9818389c79075d0c": ("error", generic, MOOV),
        "c6ed17bf000000000000000000000001": ("error", GEMINI_503, "started\n"),
        "77f4294d000000000000000000000002": ("error", GEMINI_503, ""),
        "d9203f33000000000000000000000003": ("error", GEMINI_CONN, ""),
        "fbe452cb000000000000000000000004": ("error", OLLAMA_TIMEOUT, ""),
        "8d6080c3000000000000000000000005": ("error", LMSTUDIO_DOWN, ""),
        "eba00861000000000000000000000006": ("error", CONTEXT, ""),
        "0130e203000000000000000000000007": ("done", "", "Traceback (most recent call last):\nValueError: ignored\n"),
    }
    for job_id, (status, error, log) in jobs.items():
        members[f"jobs/{job_id}/job.json"] = job(job_id, status, error)
        members[f"jobs/{job_id}/run.log"] = log
    return make_zip({k: v.replace("alice", user) for k, v in members.items()})


def vd_single_failure(job_id: str, build: int, finished: float, user: str = "alice",
                      traceback_text: str | None = None) -> bytes:
    """A small report with one failed job (for lifecycle scenarios)."""
    members = {
        "report.json": json.dumps({"format": 1, "created_utc": "2026-12-09T10:00:00+00:00",
                                   "description": "", "app": {"version": "0.9.6", "build": build},
                                   "workspace": ROOT + "\\workspace"}),
        f"jobs/{job_id}/job.json": job(job_id, "error", "[Errno 2] ...", finished=finished),
        f"jobs/{job_id}/run.log": traceback_text or recursion_traceback(3),
    }
    return make_zip({k: v.replace("alice", user) for k, v in members.items()})
