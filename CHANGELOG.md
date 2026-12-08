# Changelog

## 2026-12-08 — этап 1: каркас

- Конверт v1 (`reporthub/envelope.py`): строгая проверка manifest; для
  `video-descriptor` конверт строится из `report.json` архива, если manifest
  не прислан.
- Intake API (`POST /v1/reports`, `GET /health`): Bearer-токен приложения,
  лимит тела (Content-Length обязателен, 20 МБ), проверка архива до
  сохранения, идемпотентность — тот же архив от того же приложения
  возвращает существующий id (`200`, `duplicate: true`).
- SQLite-схема v1: `apps`, `app_tokens` (только SHA-256), `reports`, `jobs`
  (очередь; intake ставит задачу `parse`).
- Безопасная распаковка: лимиты числа файлов, размера, коэффициента сжатия,
  глубины и длины пути; запрет `..`, абсолютных путей, symlink, шифрования,
  дублей; при извлечении проверяются фактические размеры.
- CLI: `python -m reporthub token create|list|revoke`, загрузчик
  `python -m reporthub.upload` (только stdlib).
- Dockerfile (`SECURITY_REFRESH`, healthcheck) и compose по контракту
  infra-vps; `docker-compose.local.yml` для локального запуска.
- Проверено: 31 тест; локальный `docker compose up` принял синтетический
  отчёт VD, повтор — дубль, неверный токен — 401. Реальный архив проходит
  лимиты (135 файлов, 3,5 МБ) и даёт конверт 0.9.5 / build 17.
