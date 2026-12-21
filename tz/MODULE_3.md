# ТЗ — Модуль 3: X Lists + масштабирование потока

Репозиторий: https://github.com/finztern/x_scraper

**Уже есть в main (не переписывать с нуля):**
- community timeline (GraphQL `CommunityTweetTimeline` / communityTimelineQuery)
- cursor pagination, hot/cold scheduler
- multi-account fair queue, sticky VPN (sing-box + subscription)
- Playwright login scripts (`scripts/login_accounts.py` и профили)
- DRY_RUN, sender → COLLECTOR_URL `/store_items`
- HAR только community: `HAR/1453877367030484992`, `HAR/1699807431709041070`

**Цель модуля 3:** поднять unique/s за счёт **List timeline** (основной рычаг) и удобного конфига многих целей. Community не удалять.

Язык ответов: **русский**. Файлы целиком с путями. Секреты не коммитить. Не логировать cookies / полный subscription URL.

---

## 0. Блокер: HAR

Код list **не выдумывать**. Сначала пользователь кладёт рабочий HAR:

```text
HAR/list_timeline.har
```

Как снять:
1. x.com, залогинен
2. DevTools → Network → Preserve log → фильтр `graphql`
3. Открыть **List** (не community) → скролл 20–30 с
4. Save all as HAR **with content**
5. В HAR должны быть ответы **десятки–сотни KB**, operationName вроде `ListLatestTweetsTimeline` / `ListTweetsTimeline` (имя взять из HAR, не угадывать)

Если HAR нет или в нём только JS/картинки — **остановиться** и написать, чего не хватает. Не писать list-клиент «по памяти».

---

## 1. Конфиг

`config.yaml` — секция lists (в дополнение к communities):

```yaml
lists:
  - id: "1234567890"          # numeric list id
    name: "crypto"            # optional, for logs
  - id: "..."

list_poll:
  max_pages: 3
  interval_hot_sec: 25
  interval_cold_sec: 120
  early_stop_on_no_new: true
```

`.env` (если ещё нет):

```env
LIST_MAX_PAGES=3
LIST_INTERVAL_HOT_SEC=25
LIST_INTERVAL_COLD_SEC=120
```

Community scheduler оставить. Lists — отдельная очередь целей в том же worker pool (или тот же scheduler с type=community|list).

---

## 2. Client + collector

По HAR:

1. URL GraphQL, method, query id / operationName, variables (`listId`, count, cursor).
2. Те же account headers, что community (UA, ct0, auth_token, authorization, x-client-transaction-id).
3. Парсер ответа → тот же `RawTweet` / mapper, что community (created_at, text, id, author, parent если есть).
4. Cursor bottom → page 2/3; early stop если `new=0` на странице.
5. Hot/cold per list id по тем же правилам, что community.

Файлы (ориентир, можно иначе если аккуратнее):

- `src/collectors/list_timeline.py` — parse response
- `src/client.py` — метод fetch_list_page(...)
- `src/scheduler.py` — цели type=list
- `main.py` — ротация community + list
- тесты offline на фрагменте HAR (без сети)

---

## 3. Масштаб без list (если HAR ещё не готов — можно сделать параллельно мелким коммитом)

Не блокирует list, но полезно:

1. README: как набрать 30–100 community id (откуда брать).
2. Валидация `accounts.json`: без `auth_token`+`ct0` → skip + warning, не падать всем процессом.
3. Метрики раз в 60s: `new/s`, `by_source{community,list}`, `accounts ready/cooling`, `rl_min`.

---

## 4. Mapper / Exorde item

Как community:

- `domain`: `twitter.com` или как уже принято в репо (не менять без нужды)
- `url`, `created_at` (ISO/как в гайде сети — **тот формат, что уже шлёт community**)
- `external_id`, author hash если уже есть
- фильтры age / min length / NSFW — те же

Не ломать collector schema.

---

## 5. Критерии приёмки

1. С 1+ list id и рабочим HAR: в логах `source=list` / `list=...` page=1/3…, `http=200`.
2. Cursor + early stop + hot/cold для list.
3. Community по-прежнему работает.
4. `DRY_RUN=true` пишет batch в `out/`; `false` → collector 200.
5. Без list HAR в репо — list-код не мержить «на глаз»; либо skip feature flag `LISTS_ENABLED=false`.
6. README: как снять list HAR, пример config, команды запуска.

---

## 6. Порядок работы

1. Проверить, есть ли `HAR/list_*.har`. Нет — написать пользователю шаблон «положи HAR сюда».
2. Разобрать operationName / variables / path курсора из HAR.
3. План файлов (5–10 строк).
4. Код + offline test на куске HAR.
5. Команды ручной проверки.

Не трогать: sing-box, subscription refresh, login Playwright (уже есть), fair queue (уже есть) — только вызывать.
