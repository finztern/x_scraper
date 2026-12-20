# ТЗ — Модуль 1: каркас x_parser + Community collector

Репозиторий: https://github.com/finztern/x_scraper  
HAR (рабочие): `HAR/1453877367030484992`, `HAR/1699807431709041070`  
Цель модуля: крутить community-ленты через GraphQL, забирать свежие посты и слать сырые/минимально смапленные объекты на `COLLECTOR_URL` (`http://ip:9000/store_items`).

Язык ответов: русский.  
Коммиты: осмысленные, на английском.  
Пушить в main (или ветку `module-1`, если так удобнее) и в конце выдать инструкцию по запуску.

---

## 1. Структура проекта

```text
x_parser/
├── README.md
├── requirements.txt
├── .env.example
├── config.yaml
├── main.py
├── accounts/
│   └── accounts.example.json
├── nodes.txt.example
├── src/
│   ├── __init__.py
│   ├── config.py
│   ├── models.py
│   ├── account_manager.py
│   ├── proxy_sandbox.py   # parse nodes + generate sing-box config + sticky bind
│   ├── client.py
│   ├── collectors/
│   │   ├── __init__.py
│   │   └── community.py
│   ├── mapper.py          # минимальный маппинг (модуль 1)
│   └── sender.py
├── scripts/
│   └── gen_singbox_config.py  # optional CLI
└── tests/
    └── test_smoke.py
```

HAR-файлы остаются в корне репо `HAR/` (уже есть) — парсер их не читает в рантайме, только как справочник для разработки.

---

## 2. Зависимости (`requirements.txt`)

```text
curl_cffi>=0.6.0
pydantic>=2.0
pyyaml>=6.0
python-dotenv>=1.0
orjson>=3.9
```

Python 3.11+.

---

## 3. Конфиг

### `.env.example`

```env
COLLECTOR_URL=http://127.0.0.1:9000/store_items
REQUEST_TIMEOUT=20
MAX_CONCURRENCY=20
ACCOUNT_COOLDOWN_SEC=8
MAX_FAILS_BEFORE_DISABLE=8
TARGET_ITEMS_PER_SEC=10
DRY_RUN=false
LOG_LEVEL=INFO
```

### `config.yaml`

```yaml
targets:
  communities:
    - id: "1453877367030484992"
      name: "Design Sphere"
      enabled: true
      priority: 1
    - id: "1699807431709041070"
      name: "Software Engineering"
      enabled: true
      priority: 2

filters:
  max_age_seconds: 86400
  min_text_len: 7
  skip_empty_text: true
  # NSFW: в community попадается 18+ — отбрасывать по простым эвристикам текста
  nsfw_keywords:
    - "onlyfans"
    - "porn"
    - "xxx"
    - "nsfw"
```

### `accounts/accounts.example.json`

```json
[
  {
    "id": "acc_001",
    "username": "optional",
    "cookies": [
      {"name": "auth_token", "value": "...", "domain": ".x.com"},
      {"name": "ct0", "value": "...", "domain": ".x.com"}
    ],
    "user_agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36",
    "proxy": null,
    "enabled": true
  }
]
```

Куки — экспорт Cookie Editor (JSON). Минимум нужны `auth_token` и `ct0` (csrf).

---

## 4. Реальный endpoint из HAR (обязательно использовать)

```text
GET https://api.x.com/graphql/P78_SJOXwOx1vcm9KYoSKA/communityTimelineQuery
```

### Query params

- `variables` — JSON:

```json
{
  "communityId": "1453877367030484992",
  "count": 20,
  "cursor": null
}
```

(остальные `__relay_internal__pv__...` из HAR можно скопировать как в рабочем запросе — не выдумывать с нуля; взять из `HAR/1453877367030484992`)

- `features` — как в HAR (длинный JSON flags). Вынести в константу `COMMUNITY_TIMELINE_FEATURES` / файл, не хардкодить в каждой строке.

### Обязательные заголовки

| Header | Откуда |
|--------|--------|
| `authorization` | Bearer из сессии (часто `Bearer AAAA...` гостевой/app token; при логине может отличаться — брать из HAR/аккаунта) |
| `x-csrf-token` | = cookie `ct0` |
| `cookie` | строка кук аккаунта |
| `x-twitter-auth-type` | `OAuth2Session` |
| `x-twitter-active-user` | `yes` |
| `x-client-transaction-id` | случайная base64-подобная строка на запрос (как в HAR) |
| `user-agent` | из аккаунта |
| `content-type` | `application/json` |

Клиент: **curl_cffi** с `impersonate="chrome"`.

---

## 5. Разбор ответа (из HAR)

Путь к записям:

```text
data.community_results_by_rest_id.result.community_timeline.timeline.instructions
  → элемент с entries (TimelineAddEntries)
  → entries[]
```

Для каждого entry типа timeline item:

```text
content.itemContent.tweet_results.result
```

Поля твита (не выдумывать, только из JSON):

| Что нужно | Где в JSON |
|-----------|------------|
| id | `rest_id` |
| text | `details.full_text` |
| created_at_ms | `details.created_at_ms` |
| lang | `legacy.lang` |
| conversation_id | `legacy.conversation_id_str` |
| screen_name | `core.user_results.result.core.screen_name` |
| user rest_id | `core.user_results.result.rest_id` |
| urls / media | `legacy.entities`, `url_entities`, `media_entities2` |

Пропускать entry без `tweet_results` / без текста.

Cursor для пагинации: в entries часто есть `cursor-bottom` / `TimelineTimelineCursor` — сохранить для следующих запросов (в модуле 1 достаточно первой страницы + опционально 1–2 cursor-страницы).

---

## 6. Модули — ответственность

### `account_manager.py`
- загрузка `accounts/accounts.json`
- round-robin / LRU
- cooldown после использования (`ACCOUNT_COOLDOWN_SEC`)
- `fail_count` → disable при `MAX_FAILS_BEFORE_DISABLE`
- метод `mark_ok` / `mark_fail`

### `client.py`
- сборка cookie-строки и headers
- `fetch_community_timeline(community_id, cursor=None) -> dict`
- обработка HTTP 429 / 403 / 401: проброс исключения наверх для mark_fail

### `collectors/community.py`
- цикл по enabled communities из config
- вызов client
- парсинг entries → список raw tweet dict (унифицированная внутренняя структура)

### `mapper.py` (минимум для модуля 1)
Смапить в объект, который понимает твой collector на `:9000`. Минимум полей (все значения только из ответа X):

```python
{
  "domain": "x.com",
  "url": f"https://x.com/{screen_name}/status/{rest_id}",
  "external_id": str(rest_id),
  "external_parent_id": str(rest_id),  # top-level: self-ref по правилам X в гайде Exorde
  "created_at": iso_from_ms(created_at_ms),  # UTC Z
  "username": screen_name,
  "author": sha1_hex(user_rest_id or screen_name),
  "language": lang or "und",
  "raw_content": text_with_links,  # full_text + " -- " + absolute urls
  "title": None,
  "source": "community:<id>",
  "collected_at": now_utc_z()
}
```

- `created_at` только из `created_at_ms`, формат `2026-12-20T12:34:56Z`
- ссылки: вытащить expanded_url из entities/media, дописать в `raw_content` через ` -- `
- NSFW-эвристика: если сработало — drop
- пустой текст / короче `min_text_len` — drop
- старше `max_age_seconds` — drop

Полный analysis/embedding **не делать** в модуле 1 (это пайплайн на :9000 / bpipe).

### `sender.py`
- POST JSON-массива айтемов на `COLLECTOR_URL`
- заголовок `Content-Type: application/json`
- логировать status, count, body при ошибке
- `DRY_RUN=true` → писать батч в `out/dry_run_*.json`, не слать

### `main.py`
- asyncio
- семафор `MAX_CONCURRENCY`
- бесконечный цикл: выбрать community → аккаунт → fetch → map → send
- метрики в лог: items/sec (скользящее), ok/fail аккаунтов, HTTP ошибки
- корректный shutdown по SIGINT

---



---

## 6b. Прокси / VPN: 600 нод VLESS + Hysteria2, sticky на аккаунт

У оператора ~600 VPN-нод (VLESS и Hysteria2). Каждый **аккаунт жёстко привязан к одной ноде** (sticky). Ротация нод между аккаунтами запрещена в рантайме — только переназначение при добавлении/удалении аккаунтов.

### Формат нод (`nodes.txt`)

Одна ссылка на строку (как есть из панели):

```text
vless://uuid@host:443?security=tls&type=ws&path=%2F&host=example.com&sni=example.com#node-001
hysteria2://password@host:443?sni=example.com#node-002
```


### Подписка VPN из URL (base64)

Парсер **сам** скачивает список нод:

1. В `.env`:
```env
VPN_SUBSCRIPTION_URL=https://example.com/sub?token=...
VPN_SUBSCRIPTION_REFRESH_SEC=3600
NODES_FILE=nodes.txt
```

2. При старте (и раз в `VPN_SUBSCRIPTION_REFRESH_SEC`):
   - GET `VPN_SUBSCRIPTION_URL` (обычный HTTP, без прокси)
   - тело = base64 (стандартная VPN-подписка)
   - decode → текст, разбить по строкам
   - оставить только строки `vless://...` и `hysteria2://...` (и `hy2://...` если встретится)
   - сохранить снимок в `NODES_FILE` (atomsрно: write temp + rename)
   - дальше тот же пайплайн: parse nodes → sing-box config → sticky bind

3. Если URL не задан — читать только локальный `NODES_FILE` (как раньше).

4. Ошибки скачивания:
   - при старте: если есть старый `NODES_FILE` — использовать его и залогировать warning
   - если файла нет — fail fast с понятной ошибкой

5. Не логировать полный URL подписки с токеном (маскировать query).


### Архитектура (sing-box)

1. Модуль `src/proxy_sandbox.py` (или `scripts/gen_singbox_config.py`):
   - читает `nodes.txt`
   - генерирует конфиг **sing-box**
   - для каждой ноды — отдельный локальный inbound:
     - `socks5://127.0.0.1:12XXX` (порт = база + index)
   - outbound = соответствующий VLESS или Hysteria2
2. Запуск sandbox:
   - `sing-box run -c singbox-runtime.json`
   - либо docker-compose сервис `proxy_sandbox`
3. При старте парсера `account_manager`:
   - загружает аккаунты и список живых local socks портов
   - если у аккаунта нет `proxy` — **назначает свободную ноду навсегда** и **записывает** в `accounts/accounts.json` поле:
     ```json
     "proxy": "socks5://127.0.0.1:12001",
     "node_tag": "node-001"
     ```
   - при следующих запусках использует уже сохранённую привязку
4. `client.py` всегда ходит **только** через `account.proxy` (curl_cffi `proxy=`).
5. Если нода/порт мёртв:
   - `mark_fail` аккаунту
   - **не** перекидывать на другую ноду автоматически (sticky). Можно флаг `REBIND_ON_DEAD_NODE=false` по умолчанию; `true` — только вручную/явной опцией.

### `.env` дополнение

```env
VPN_SUBSCRIPTION_URL=
VPN_SUBSCRIPTION_REFRESH_SEC=3600
NODES_FILE=nodes.txt
SINGBOX_CONFIG=singbox-runtime.json
PROXY_BASE_PORT=12000
SINGBOX_ENABLED=true
REBIND_ON_DEAD_NODE=false
```

### `accounts.json` после биндинга

```json
{
  "id": "acc_001",
  "cookies": [ ... ],
  "user_agent": "...",
  "proxy": "socks5://127.0.0.1:12001",
  "node_tag": "node-001",
  "enabled": true
}
```

### Требования к реализации в модуле 1

- [ ] Скачивание подписки `VPN_SUBSCRIPTION_URL` (base64) → `nodes.txt`
- [ ] Парсер `nodes.txt` (vless:// и hysteria2://)
- [ ] Генерация sing-box config (outbounds + socks inbounds 1:1)
- [ ] Sticky bind account → local socks port, persist в accounts.json
- [ ] client использует только proxy аккаунта
- [ ] В README: как запустить sing-box sandbox, как проверить `curl --socks5 127.0.0.1:12001 https://api.ipify.org`
- [ ] Если `SINGBOX_ENABLED=false` — можно указать готовый `proxy` вручную в accounts.json (для теста без sandbox)

Не тащить mihomo в модуль 1, если хватает sing-box. Hysteria2 и VLESS должны оба поддерживаться в генераторе конфига.


## 7. Чего НЕ делать в модуле 1

- List / User timeline / replies (нет рабочих HAR)
- Playwright / Selenium
- Перевод, YAKE, embedding, classification
- Прямая заливка в `upload.exorde.network` (только `:9000/store_items`)
- Выдумывание metadata
- Хранение паролей (только cookies)

---

## 8. Критерии приёмки

1. При валидных cookies из `accounts/accounts.json` парсер без падений крутит Design Sphere.
2. В логах: account id, community id, получено N, отправлено M, HTTP code.
3. На `COLLECTOR_URL` доходят объекты с реальными `external_id` / `url` / `created_at` / `raw_content`.
4. Мёртвые cookies → fail_count → disable, остальные аккаунты продолжают.
5. `DRY_RUN=true` сохраняет батчи на диск.
6. README: как положить cookies, заполнить `.env`, запустить, проверить store_items.

---

## 9. Справка по HAR

Разбор ответа и headers смотреть в:
- `HAR/1453877367030484992` (Design Sphere)
- `HAR/1699807431709041070` (Software Engineering)

Response в HAR base64-encoded JSON.  
Главная операция: `P78_SJOXwOx1vcm9KYoSKA/communityTimelineQuery`.

---

## 10. После сдачи модуля 1

Напиши:
1. Команды установки и запуска
2. Пример лога успешного цикла
3. Пример одного JSON-айтема на выходе mapper
4. Что нужно от пользователя для теста (cookies file)

Дальше отдельным ТЗ: List/User collectors, replies, более полный mapping под схему Exorde.
