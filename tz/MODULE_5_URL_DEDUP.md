# MODULE 5 — Exorde URL-dedup in parser (before send)

Репозиторий: https://github.com/finztern/x_scraper

## Контекст

Сейчас в парсере есть только **локальный** `SeenCache` по `external_id` (память одного процесса).  
Сетевой Exorde URL-check **не вызывается**. Дубликаты, которые уже есть у сети, всё равно уходят в collector → bpipe → reject/batch dupes.

В pipeline (`collector`) уже есть клиент:
- API: `https://url-check.exorde.network/v1/check`
- POST JSON: `{"urls": ["https://x.com/.../status/...", ...]}`
- ответ: список duplicate urls (несколько возможных ключей — парсить как в collector)
- режимы: `off` | `shadow` | `enforce`

Цель модуля: тот же check **в x_scraper до send**, чтобы не слать заведомые сетевые дубли и видеть реальный unique/s.

## Поведение

1. После map + local SeenCache, **перед** `Sender.send`:
   - собрать `url` айтемов батча
   - `POST {URL_DEDUP_API}/v1/check` body `{"urls":[...]}`
   - в `enforce`: выкинуть URL из ответа-duplicates, drop reason `url_dedup`
   - в `shadow`: только метрики, слать всё как сейчас
   - в `off`: не вызывать API
2. При ошибке API / timeout: **не блокировать** поток (как collector: считать «не дубль», счётчик errors++).
3. Батчинг: копить URL до `URL_DEDUP_BATCH` или flush по `URL_DEDUP_FLUSH_SEC` (можно упростить: check синхронно на текущий page-batch, без отдельной очереди — page и так 20–100 URL).
4. Локальный LRU кэш известных дублей (`URL_DEDUP_TTL`, `URL_DEDUP_CACHE_MAX`) — не дергать API повторно.
5. Прокси для check: `URL_DEDUP_PROXY` (опционально). В Docker по умолчанию **пусто** (check с IP хоста/контейнера) либо тот же VPN — задокументировать. Не ходить на url-check через аккаунтный SOCKS X (лишняя нагрузка на ноды).
6. Метрики в существующий `Metrics` / лог:
   - `url_dedup_checked`, `url_dedup_dup`, `url_dedup_errors`, `url_dedup_cache_hits`
   - в periodic metrics строку: `url_dedup mode=enforce checked=… dup=… dup_rate=…`
7. Env (добавить в `.env.example`):

```
URL_DEDUP_MODE=enforce
URL_DEDUP_API=https://url-check.exorde.network
URL_DEDUP_BATCH=48
URL_DEDUP_TIMEOUT_SECONDS=5
URL_DEDUP_TTL_SECONDS=259200
URL_DEDUP_CACHE_MAX=200000
URL_DEDUP_PROXY=
```

Default для прода: `enforce`. Для отладки сравнения с collector: `shadow`.

## Файлы

- новый `src/url_dedup.py` (клиент + cache + parse ответа)
- `main.py` — вставка фильтра в process path
- `src/config.py` / Settings — env
- `src/metrics.py` — счётчики
- `.env.example`, README
- `tests/test_url_dedup.py` — parse response, enforce drop, timeout→pass-through, cache hit (mock HTTP)

## Что нельзя

- Ломать local SeenCache
- Менять формат айтема collector (`content`, domain `x.com`, …)
- Трогать Docker/VPN кроме документации URL_DEDUP_* в README
- Требовать API key, если его нет у публичного url-check (как в collector)

## Критерии приёмки

- [ ] MODE=off — поведение как до модуля
- [ ] MODE=shadow — в логах растёт dup, sent не падает из‑за dedup
- [ ] MODE=enforce — дубли не уходят в Sender; drop `url_dedup`
- [ ] timeout/5xx — айтемы всё равно отправляются
- [ ] pytest без сети (mock) зелёный
- [ ] README: зачем dedup и какие env

## Порядок

1. `src/url_dedup.py` + тесты  
2. Settings + встройка в main  
3. metrics + .env.example + README  
4. пуш (ветка `url-dedup` или main)

В конце: команды `pytest` и пример log-строк shadow vs enforce.