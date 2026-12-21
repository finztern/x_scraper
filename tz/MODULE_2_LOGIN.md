# ТЗ — Playwright session bootstrap (cookies, UA, fingerprints)

Репозиторий: https://github.com/finztern/x_scraper  
Парсер community уже работает. Проблема: **много аккаунтов не поднимаются**, куки часто собраны криво (не хватает ct0/auth_token, неверный UA, чужой authorization).

**Цель:** скрипт, который открывает реальный Chromium (Playwright), логинит аккаунт X и **сам** сохраняет в `accounts/accounts.json` всё нужное для `client.py`.

Два режима:
1. `assisted` (по умолчанию, надёжнее) — браузер открыт, логин/2FA делаешь ты, скрипт ждёт успех и снимает сессию.
2. `auto` — читает `login:password:2faToken`, пытается заполнить форму и TOTP сам; при капче/челлендже падает в assisted.

Язык ответов: русский. Файлы целиком с путями. Секреты не коммитить.

---

## 1. Входной файл кредов

`accounts/credentials.txt` (gitignore):

```text
# login:password:totp_secret_base32
user1@gmail.com:pass1:JBSWY3DPEHPK3PXP
user2:pass2:MFRGGZDFMZUW4===
```

- 2FA secret — **base32 seed** для TOTP (как в Google Authenticator), не 6-значный код.
- Если 2FA нет: `login:password:` или `login:password`
- Кодировка UTF-8, пустые строки и `#` игнор.

---

## 2. Выход

Обновляет/мержит `accounts/accounts.json` (gitignore). На каждый успешный логин:

```json
{
  "id": "acc_user1",
  "username": "screen_name_if_known",
  "login": "user1@gmail.com",
  "cookies": [ {"name": "...", "value": "...", "domain": ".x.com", "path": "/", ...} ],
  "user_agent": "Mozilla/5.0 ... Chrome/...",
  "authorization": "Bearer AAAA...",
  "accept_language": "en-US,en;q=0.9",
  "timezone": "America/New_York",
  "proxy": null,
  "node_tag": null,
  "enabled": true
}
```

Обязательно в cookies после логина: **`auth_token`** и **`ct0`**. Без них — считать логин провальным, не писать enabled=true.

`authorization` (Bearer): перехватить из любого request на `api.x.com` после логина (Playwright route/network listener). Если не поймали — оставить null (тогда client возьмёт `X_BEARER_TOKEN` из env, но лучше поймать).

UA: `page.evaluate(() => navigator.userAgent)` — тот же, что у браузера сессии.

Не хранить password/totp в `accounts.json`.

---

## 3. CLI

```bash
# один аккаунт, ручной логин (окно видно)
python -m scripts.login_accounts --mode assisted

# все из credentials.txt, попытка авто
python -m scripts.login_accounts --mode auto --credentials accounts/credentials.txt

# только строки 1-3
python -m scripts.login_accounts --mode auto --limit 3

# headless только для отладки auto (по умолчанию headful)
python -m scripts.login_accounts --mode auto --headed
```

Опции:
- `--credentials` default `accounts/credentials.txt`
- `--out` default `accounts/accounts.json`
- `--timeout-sec` ожидание логина в assisted (default 300)
- `--proxy socks5://127.0.0.1:12001` опционально на сессию браузера (лучше логиниться с той же ноды, что потом будет sticky — если уже есть bind)
- `--profile-dir` optional persistent context dir per login hash (ускоряет re-login)

Зависимости: `playwright`, `pyotp`. В README: `playwright install chromium`.

---

## 4. Assisted flow (обязательный, надёжный)

1. Запуск Chromium headed.
2. `goto https://x.com/i/flow/login`
3. В консоль: «Войди в аккаунт X в окне браузера. После ленты нажми Enter здесь / или жду URL home».
4. Успех = в cookies есть `auth_token` + `ct0` **или** URL похож на `https://x.com/home`.
5. Снять cookies (context.cookies для `.x.com` / `x.com`), UA, по возможности Bearer из network.
6. Merge в accounts.json по `id` (`acc_` + sanitized login).
7. Закрыть браузер. Следующий логин — новый context (чистый), если не `--profile-dir`.

---

## 5. Auto flow (best-effort)

1. Открыть login flow.
2. Заполнить username/email → Next → password.
3. Если экран 2FA: `pyotp.TOTP(secret).now()` → ввести код.
4. Ждать home / cookies до timeout (60–90s).
5. Любой challenge / captcha / «unusual activity» → **log warning** и fallback: оставить окно открытым как assisted для этой строки (не терять акк).
6. Не пытаться обходить captcha автоматически. Не использовать сторонние anti-detect патчи в этом ТЗ.

Селекторы хрупкие — вынести в константы, при падении auto не ронять весь батч: continue next credential.

---

## 6. Network: поймать Bearer

```text
context.on("request", ...)
если url содержит "api.x.com" и header authorization starts with "Bearer ":
    сохранить
```

Также можно взять из response headers если встретится — но обычно request header.

---

## 7. Проверка после записи

Скрипт в конце (или флаг `--verify`) опционально:
- через curl_cffi один `communityTimelineQuery` с сохранёнными cookies/UA/proxy
- HTTP 200 → ok
- 401/403 → enabled=false и warning «перелогинь»

Не обязательно блокировать merge при verify fail — можно писать `enabled: false` и reason.

---

## 8. Интеграция с парсером

- `account_manager` уже читает `accounts.json` — без ломки API.
- После login_accounts пользователь запускает `python main.py` как обычно.
- Sticky proxy: если в accounts уже был proxy — **не затирать** при merge (update cookies/UA/authorization only).

Merge policy:
- same id → обновить cookies, ua, authorization, username; сохранить proxy/node_tag/enabled если не сказано иное
- new id → append

---

## 9. Безопасность

- `accounts/credentials.txt`, `accounts/accounts.json`, `accounts/state.json`, profile dirs — в `.gitignore`
- не логировать password, totp, auth_token, полные cookie values (только names present: auth_token=yes ct0=yes)
- README warning: только свои аккаунты; X ToS; 2FA secret хранить локально

---

## 10. Критерии приёмки

1. `assisted`: ручной логин одного акка → в json есть auth_token, ct0, user_agent.
2. `auto`: на аккаунте без капчи заполняет login+password+(totp) и пишет json; на капче не падает всем батчом.
3. Повторный запуск merge не дублирует id.
4. Парсер с новым accounts.json делает `acc=acc_...` не только acc_001.
5. README: формат credentials, команды, playwright install, что делать при 403.

---

## 11. Порядок работы

1. План файлов.
2. Код (`scripts/login_accounts.py` + deps + gitignore + README секция).
3. Команды проверки assisted на одном аккаунте.
