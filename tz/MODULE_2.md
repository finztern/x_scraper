# ТЗ — Модуль 2: масштаб community (cursor, multi-account, scheduling)

Репозиторий: https://github.com/finztern/x_scraper  
Модуль 1 **уже работает**. Не переписывать с нуля. Только расширять.

Цель модуля 2: стабильно поднимать **unique items/sec** с community-источников при N аккаунтах и пагинации.

---

## 0. Почему в коллектор «не попало» (факт с модуля 1)

При `DRY_RUN=true` sender **намеренно не** шлёт на `COLLECTOR_URL`, а пишет файлы в `out/dry_run_*.json`.

Чтобы слать в коллектор:

```bash
# в .env
DRY_RUN=false
COLLECTOR_URL=http://<ip>:9000/store_items
```

Проверка: в логах должно быть `collector=http...` / HTTP от collector, а не `collector=out/...`.

Модуль 2 это поведение не меняет.

---

## 1. Что уже есть (не ломать)

- `VPN_SUBSCRIPTION_URL` → base64 → `nodes.txt`
- sing-box sandbox, sticky account → socks port
- `communityTimelineQuery` (`P78_SJOXwOx1vcm9KYoSKA`)
- mapper + фильтры (age, short_text, nsfw, replies drop)
- in-memory дедуп `new=`
- DRY_RUN → `out/`
- sender → `COLLECTOR_URL`

---

## 2. Задачи модуля 2

### 2.1 Пагинация community (cursor)

Сейчас по сути первая страница (~20 постов).

Нужно:

1. Из ответа `communityTimelineQuery` доставать **bottom cursor** (entry типа cursor / `TimelineTimelineCursor`, value для следующего запроса).
2. В `variables` следующего запроса передавать `"cursor": "<value>"` вместо `null`.
3. На один «визит» community:
   - страница 1 (cursor=null)
   - затем до `COMMUNITY_MAX_PAGES` (env, default **3**) пока cursor есть и пока есть `new` items
4. Если страница вернула 0 new — **ранний stop** (не жечь лимит впустую).
5. Логировать: `page=1/3 cursor=yes fetched=20 new=5` и т.д.

Код: в основном `src/collectors/community.py` + `src/client.py` + цикл в `main.py`.

### 2.2 Multi-account parallelism

1. `MAX_WORKERS` (env, default min(accounts_enabled, 8)) — параллельные asyncio-задачи.
2. Каждый worker:
   - берёт аккаунт через `account_manager` (LRU + cooldown)
   - берёт community из планировщика
   - fetch (с пагинацией) → map → send
3. Не использовать один и тот же аккаунт двумя workers сразу (lock/lease в account_manager).
4. Sticky proxy без изменений.

### 2.3 Scheduling community

Проблема модуля 1: 2 community вычитываются за минуту, дальше `new=0`.

Сделать простой планировщик `src/scheduler.py`:

- Список enabled communities из `config.yaml`
- Поля состояния per community: `last_fetch_ts`, `last_new_count`, `next_due_ts`
- Политика:
  - если `last_new_count > 0` → следующий заход через `COMMUNITY_INTERVAL_HOT_SEC` (default 30)
  - если `last_new_count == 0` → через `COMMUNITY_INTERVAL_COLD_SEC` (default 120)
  - priority из config учитывается при выборе due community
- Метод `acquire_next() -> community | None` (thread/async safe)

В `config.yaml` добавить 10–30 community id (пользователь допишет сам). В примере оставить 2 текущих + 3–5 закомментированных/placeholder с пояснением «добавь id».

### 2.4 Метрики

Расширить периодический лог (раз в 60s):

```text
metrics: new/sec(60s)=X.XX target=T | fetch_ok fetch_fail | collector_ok collector_fail
  drops: short_text=.. too_old=.. nsfw=.. reply=.. dup=..
  top communities by new(60s): Design Sphere=12, SE=5, ...
  accounts_enabled=A/B
```

Опционально: счётчик `rl_remaining` уже есть — сохранить.

### 2.5 Конфиг / env (добавить, не удалять старое)

```env
COMMUNITY_MAX_PAGES=3
COMMUNITY_INTERVAL_HOT_SEC=30
COMMUNITY_INTERVAL_COLD_SEC=120
MAX_WORKERS=8
TARGET_ITEMS_PER_SEC=15
DRY_RUN=false
COLLECTOR_URL=http://127.0.0.1:9000/store_items
```

### 2.6 Устойчивость

- 429 / 403 на аккаунте: mark_fail, cooldown; community вернуть в scheduler как due soon (не штрафовать community за бан аккаунта).
- Таймаут/сеть: mark_fail мягко, не disable с первого раза.
- Collector 5xx: retry 2 раза с backoff, затем log error; items можно не терять — опциональный локальный queue file **не обязателен** в модуле 2.

---

## 3. Чего НЕ делать в модуле 2

- List / User timeline / TweetDetail / replies (нет рабочих HAR)
- Переписывать subscription / sing-box с нуля
- Прямой upload на upload.exorde.network
- Playwright
- Analysis (embedding, sentiment, …)

---

## 4. Критерии приёмки

1. С 1 аккаунтом и 2 community: пагинация видна в логах (`page=1`, `page=2`, …), cursor работает.
2. С N≥3 аккаунтами: параллельные fetch в логах от разных `acc=`, без двойной выдачи одного аккаунта.
3. При `DRY_RUN=false` и живом collector: в логах успешные отправки, айтемы появляются в collector/store_items.
4. При `DRY_RUN=true` поведение как в модуле 1 (только `out/`).
5. После «вычитывания» community интервал увеличивается (cold), при появлении new — снова hot.
6. README: как добавить аккаунты, community id, как проверить collector, пояснение DRY_RUN.

---

## 5. Порядок работы для исполнителя (Claude)

1. Короткий план файлов (что меняешь).
2. Реализация (файлы целиком с путями).
3. Не коммитить секреты.
4. В конце: команды теста
   - `DRY_RUN=true` (регрессия)
   - `DRY_RUN=false` + COLLECTOR_URL
   - пример ожидаемых логов с `page=` и `new/sec`

Язык ответов: русский. Коммиты: english.

---

## 6. Опционально (если останется лимит токенов)

- Jitter ±20% на interval, чтобы аккаунты не били community синхронно
- Per-community `enabled` уже есть — уважать
- Запись простых stats в `out/stats.json` раз в N минут

Не блокирует приёмку.
