# ТЗ — Умная ротация аккаунтов + заголовки (fair queue)

Репозиторий: https://github.com/finztern/x_scraper  
База: модули 1–2 уже в main (community, cursor, hot/cold, sing-box, subscription).

**Цель:** N аккаунтов работают стабильно, каждый используется **как можно реже**, после запроса уходит **в конец очереди**, заголовки и rate-limit учитываются по-взрослому. Не переписывать community/scheduler с нуля — улучшить `account_manager`, `client`, цикл в `main`.

Язык ответов: русский. Файлы целиком с путями. Секреты не коммитить.

---

## 1. Проблема сейчас

- При 1 аккаунте всё ок, при многих легко:
  - один акк долбится чаще других;
  - не учитывается `x-rate-limit-remaining` / reset;
  - одинаковые/бедные headers → легче 403;
  - после 429 акк не «остывает» достаточно долго.

Нужна **fair queue + per-account state + headers hygiene**.

---

## 2. Модель аккаунта (расширить state)

Для каждого account в памяти (и при желании лёгкий persist в `accounts/state.json`, gitignore):

| Поле | Смысл |
|------|--------|
| `id` | как сейчас |
| `proxy` / `node_tag` | sticky, не менять |
| `cookies` / `ct0` / `auth_token` | как сейчас |
| `user_agent` | **свой** на аккаунт |
| `authorization` | Bearer per-account или из env fallback |
| `accept_language` | optional, default `en-US,en;q=0.9` |
| `timezone` | optional |
| `fail_count` | как сейчас |
| `enabled` | как сейчас |
| `last_used_ts` | unix float, после каждого запроса |
| `next_eligible_ts` | раньше этого ts акк **нельзя** брать |
| `rl_remaining` | из заголовка ответа, если есть |
| `rl_reset_ts` | когда лимит обновится |
| `consecutive_ok` | для мягкого восстановления |
| `cooldown_sec` | текущий персональный cooldown |

---

## 3. Fair queue (главное)

Алгоритм выдачи аккаунта (`acquire()`):

1. Из **enabled** и не locked (не занят другим worker) кандидаты с `now >= next_eligible_ts`.
2. Сортировка (приоритет):
   - меньший `last_used_ts` раньше (давно не использовался);
   - при равенстве — больший `rl_remaining` (если известен);
   - при равенстве — меньший `fail_count`.
3. Выбранный аккаунт:
   - `lease` / lock до `release()`;
   - **сразу** можно выставить provisional `next_eligible_ts = now + MIN_ACCOUNT_GAP_SEC` чтобы параллельный worker не схватил его.
4. После запроса (`release(ok/fail, response_headers)`):
   - `last_used_ts = now`
   - **всегда** уходит «в конец»: `next_eligible_ts = max(next_eligible_ts, now + gap)`
   - gap считается так (см. §4)

Итог: round-robin по факту «кто дольше всех простаивал», а не «кто первый в списке JSON».

Workers **не** крутят один и тот же acc подряд, пока есть другие ready.

---

## 4. Как считать `next_eligible_ts` (реже опрашивать)

Параметры `.env`:

```env
MIN_ACCOUNT_GAP_SEC=15
ACCOUNT_GAP_JITTER_SEC=5
RL_LOW_THRESHOLD=50
RL_CRITICAL_THRESHOLD=10
FAIL_COOLDOWN_BASE_SEC=60
FAIL_COOLDOWN_MAX_SEC=1800
MAX_FAILS_BEFORE_DISABLE=8
```

Правила после **каждого** HTTP ответа:

### Успех (2xx)
```text
gap = MIN_ACCOUNT_GAP_SEC + random(0, ACCOUNT_GAP_JITTER_SEC)
if rl_remaining is not None and rl_remaining < RL_LOW_THRESHOLD:
    gap = max(gap, 60)
if rl_remaining is not None and rl_remaining < RL_CRITICAL_THRESHOLD:
    gap = max(gap, 300)
next_eligible_ts = now + gap
fail_count не растёт; consecutive_ok += 1
```

### 429
```text
# prefer Retry-After or x-rate-limit-reset
next_eligible_ts = now + max(FAIL_COOLDOWN_BASE_SEC * 2, until_reset, 120)
fail_count += 1
```

### 401 / 403
```text
fail_count += 1
next_eligible_ts = now + min(FAIL_COOLDOWN_MAX_SEC, FAIL_COOLDOWN_BASE_SEC * 2**min(fail_count, 5))
if fail_count >= MAX_FAILS_BEFORE_DISABLE: enabled=False
```

### 5xx / сеть
```text
fail_count += 1  # мягко
next_eligible_ts = now + FAIL_COOLDOWN_BASE_SEC
```

**Важно:** community scheduler (hot/cold) остаётся. Аккаунт-gap — **дополнительный** тормоз на уровне аккаунта: даже если community due, worker ждёт ready-аккаунт.

Если **нет** ready-аккаунтов — sleep 0.5–1s и retry acquire, не жечь CPU.

---

## 5. Заголовки (client)

Каждый запрос собирает headers **только из данных аккаунта** + минимальный набор из HAR:

Обязательно:
- `authorization` — account.authorization или `X_BEARER_TOKEN`
- `x-csrf-token` — значение cookie `ct0`
- `cookie` — строка кук аккаунта
- `user-agent` — **уникальный per account** (не один на всех)
- `x-twitter-auth-type: OAuth2Session`
- `x-twitter-active-user: yes`
- `content-type: application/json`
- `accept: */*`
- `accept-language` — per account
- `x-client-transaction-id` — **новый** на каждый запрос (random 80–90 chars URL-safe/base64-like, как в HAR)
- `x-twitter-client-language: en` (или из account)

Не слать лишний fingerprint-мусор. Не шарить один и тот же `x-client-transaction-id` между запросами.

Прокси: строго `account.proxy` (sticky). Никакого direct «для скорости».

После ответа парсить если есть:
- `x-rate-limit-remaining`
- `x-rate-limit-reset`
- `x-rate-limit-limit`  
и писать в state аккаунта (логировать `rl_remaining` как сейчас).

---

## 6. Совместимость с multi-worker

- `MAX_WORKERS = min(enabled_accounts, MAX_WORKERS_ENV)`
- Lock на аккаунт: пока worker держит acc, другие его не берут
- После release аккаунт в хвосте очереди → естественная ротация
- Не запускать больше workers, чем ready-аккаунтов *имеет смысл* (можно динамически)

---

## 7. Логи

При каждом fetch (как сейчас + добавить):
```text
acc=acc_003 gap=18s rl_remaining=420 next_in=18s queue_ready=7/12
```

Раз в 60s metrics:
```text
accounts: enabled=12 disabled=2 ready=5 cooling=7
avg_gap_sec=22  rl_min=15 rl_p50=400
acquire_wait_ms_avg=...
```

---

## 8. Чего не делать

- Не переписывать community collector / mapper / sing-box
- Не добавлять list/user без HAR
- Не ребайндить proxy при ошибках (`REBIND_ON_DEAD_NODE=false`)
- Не логировать cookies / полный subscription URL

---

## 9. Критерии приёмки

1. При 5+ аккаунтах в логах видно чередование `acc=`, один и тот же не идёт два раза подряд, если другие ready.
2. После запроса аккаунт не выбирается раньше `MIN_ACCOUNT_GAP_SEC` (с jitter).
3. При низком `rl_remaining` gap увеличивается.
4. 429 → длинный cooldown, акк не долбится.
5. У каждого запроса свой `x-client-transaction-id`, UA берётся из аккаунта.
6. `DRY_RUN=true/false` и collector не сломаны.
7. README: как заполнить 10 аккаунтов, что такое gap/rl, пример логов.

---

## 10. Порядок работы

1. Краткий план (какие файлы).
2. Код целиком.
3. Команды проверки на 1 и на N аккаунтах.
