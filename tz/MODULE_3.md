# ТЗ — Выжать максимум unique/s из X Communities

Репозиторий: https://github.com/finztern/x_scraper

**Уже есть (не переписывать с нуля):** community GraphQL, cursor, hot/cold scheduler, multi-account fair queue, sticky VPN/sing-box, subscription, Playwright login, DRY_RUN, sender → COLLECTOR_URL.

**Цель:** максимальный **stable unique items/s** только с **Communities** (List не делать).  
Параллельно: пайплайн **не принимает** поле `raw_content` — везде заменить на **`content`**.

Язык ответов: **русский**. Файлы целиком с путями. Секреты не коммитить.

---

`author`: сырой id, hash делает collector.

## 1. Обязательный фикс схемы: `raw_content` → `content`

1. В mapper / sender / tests / README / example JSON: поле **`content`**, не `raw_content`.
2. Значение то же: текст поста + ссылки (как сейчас собирается), без выдумок.
3. Нигде в исходящем item на collector не должно остаться ключа `raw_content`.
4. Offline/dry_run файлы тоже с `content`.
5. Критерий: один реальный POST на COLLECTOR_URL (или DRY_RUN файл) — ключ `content` есть, `raw_content` нет; collector не отваливается из‑за имени поля.

---

## 2. Масштаб целей (community pool)

### 2.1 config.yaml
- Поддержать **большой** список communities (ориентир 50–300 id, код не должен деградировать на 500).
- Поля: `id`, `name` (optional), `enabled`, `priority` (int, выше = раньше при равном due).
- Пример в конфиге: текущие 2 + комментарий «добавляй id сюда»; не обязательно заполнять 300 за пользователя.

### 2.2 Загрузка без рестарта (желательно)
- Hot-reload списка communities из `config.yaml` раз в N секунд (env `CONFIG_RELOAD_SEC`, default 60) **или** явная команда/сигнал — на усмотрение, но документировать.
- Минимум: рестарт подхватывает новый список без багов.

### 2.3 Scheduling (дожать)
Уже есть hot/cold — усилить:

| Параметр | Env / default | Смысл |
|----------|---------------|--------|
| `COMMUNITY_INTERVAL_HOT_SEC` | 20–30 | после visit с new>0 |
| `COMMUNITY_INTERVAL_COLD_SEC` | 90–180 | после new=0 |
| `COMMUNITY_MAX_PAGES` | 2–3 | cursor pages за visit |
| `COMMUNITY_EARLY_STOP` | true | new=0 на странице → stop |
| `MIN_ACCOUNT_GAP_SEC` | как есть | аккаунты не долбить |

Дополнительно:
- **Jitter** ±15–25% на interval, чтобы workers не били одни и те же community синхронно.
- При `new=0` на page 1 — **не** листать page 2/3 (экономия rate limit).
- Очередь due: priority DESC, затем next_due_ts ASC, затем last_new_count / age.

---

## 3. Параллелизм и аккаунты

1. `MAX_WORKERS = min(enabled_accounts, MAX_WORKERS_ENV)` — реально использовать **все** ready-аккаунты.
2. Fair queue уже есть: после запроса аккаунт в конец — **не ломать**.
3. Один worker = один lease аккаунта + один community visit (pages 1..max).
4. Не держать worker idle, если есть due community и ready account.
5. Метрики раз в 60s:
   ```
   new/s, sent/s, fetch_ok/fail, collector_ok/fail
   accounts ready/cooling/disabled
   communities due/hot/cold
   top communities by new(60s)
   drops: dup, too_old, short_text, nsfw, reply
   rl_remaining min/p50
   ```

Цель по продукту (ориентир, не жёсткий assert): при 10+ аккаунтах и 50+ community — удержать заметный **new/s** после прогрева (не только первый проход).

---

## 4. Дедуп и «выжатость»

1. In-memory dedup `external_id` / url — как сейчас; TTL не раздувать бесконечно (если есть seen set — ограничить размер/TTL, чтобы RAM не росла сутками).
2. Логировать `new` vs `dup` отдельно per community visit.
3. Опционально: community, у которой **K визитов подряд new=0**, уводить в **deep cold** (`COMMUNITY_INTERVAL_DEEP_COLD_SEC`, default 600) — не долбить пустые.

---

## 5. Устойчивость к лимитам X

1. 429 / низкий `rl_remaining` → удлинять gap аккаунта (уже заложено в fair queue — проверить, что работает).
2. 403/401 → fail_count, disable после порога; community вернуть в scheduler, не винить community.
3. Не ребайндить VPN sticky без флага.
4. Ошибки collector: retry 1–2 раза, лог; не падать всему процессу.

---

## 6. Чего не делать

- List / User timeline / Search / Home
- Playwright в hot path парсера
- Прямой upload на upload.exorde.network
- Выдумывать metadata
- Ломать sing-box / subscription

---

## 7. Критерии приёмки

1. Исходящие items: поле **`content`**, нет **`raw_content`**.
2. 50+ community в config — парсер стартует, scheduler крутит все enabled.
3. Early stop + hot/cold/deep-cold видны в логах.
4. Несколько аккаунтов → чередование `acc=`, gap соблюдается.
5. `DRY_RUN=true` → out/; `false` → collector принимает батчи.
6. README: как набить community id, env тюнинг, про `content`.

---

## 8. Порядок работы для Claude

1. Сначала `raw_content` → `content` (grep по репо, все вхождения).
2. План доработок scheduler/workers/metrics (кратко).
3. Код.
4. Команды проверки: DRY_RUN на 2 community, потом с большим config; пример лога visit/metrics.

Коммиты: english. Ответы: русский.
