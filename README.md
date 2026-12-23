# x_scraper

Exorde-oriented X (Twitter) collector. **Module 1**: community timelines via GraphQL (`communityTimelineQuery`),
HTTP only (`curl_cffi`, no browser automation), per-account sticky VPN node (sing-box), batches sent to the
collector `COLLECTOR_URL` (`/store_items`). Spec: [`tz/MODULE_1.md`](tz/MODULE_1.md). HAR references: `HAR/`.
**Module 2**: cursor pagination, parallel multi-account workers, hot/cold community scheduler, extended metrics.
Spec: [`tz/MODULE_2.md`](tz/MODULE_2.md) (see [Module 2](#module-2-pagination-workers-scheduler-metrics) below).

## Быстрый старт (Docker, основной способ)

Нужны Docker Engine с Compose 2.24+ ([установка](https://docs.docker.com/engine/install/)). venv, `export` и ручной
запуск sing-box не нужны.

```bash
cp .env.example .env
# в .env: VPN_SUBSCRIPTION_URL, X_BEARER_TOKEN, COLLECTOR_URL, DRY_RUN; PUID/PGID = вывод `id -u` / `id -g`
cp accounts/accounts.example.json accounts/accounts.json   # вписать cookies auth_token + ct0
docker compose up -d --build
docker compose logs -f parser
```

* Два сервиса: `vpn` (sing-box 1.14.10, подписка и конфиг) и `parser` (`network_mode: service:vpn`, SOCKS на
  `127.0.0.1`). **Порты на хост не публикуются.**
* Коллектор на хосте: `COLLECTOR_URL=http://host.docker.internal:9000/store_items`. Он должен слушать `0.0.0.0`;
  при включённом firewall нужно разрешить доступ из Docker-сетей.
* Данные на хосте: `accounts/` (cookies, `state.json`), `out/` (DRY_RUN), `state/` (`nodes.txt`, `node_ports.json`,
  `singbox-runtime.json`), `config.yaml` (communities).
* Без подписки: положить ссылки vless/hysteria2 в `state/nodes.txt`.

**Переход с запуска через venv** (иначе привязка аккаунт → нода собьётся):

```bash
cp node_ports.json nodes.txt state/
```

и проверить в `.env` `COLLECTOR_URL` (не `127.0.0.1`).

### Тесты

```bash
docker compose run --rm --no-deps parser pytest -q
```

Эта команда требует **запущенный** `vpn` (после `docker compose up -d`): parser использует его сетевой namespace, и
без него Compose выдаёт `container missing`. Тесты совсем без vpn, `.env` и сети: `make test`.

### Прочее

* `DRY_RUN=true` без рабочих аккаунтов: один replay из `HAR/` в `out/`, затем parser ждёт (не перезапускается по кругу).
* `docker compose restart` перезапускает оба сервиса, привязка нод сохраняется в `state/`.
* Offline-проверка без cookies (replay из `HAR/`): `docker compose run --rm -e DRY_RUN=true parser python main.py`
  (только пока в `accounts/` нет рабочих аккаунтов; после replay остановить Ctrl+C).
* Если правка `config.yaml` не подхватилась (редактор заменил файл целиком): `docker compose restart parser`.
* Логин через Playwright (`scripts/login_account.py`) выполняется на хосте, не в Docker.

## Layout

```text
main.py                     asyncio workers: account lease -> scheduler community -> fetch (cursor pages) -> map -> send, SIGINT shutdown
config.yaml                 communities + filters + polling
.env.example                runtime settings (copy to .env)
accounts/accounts.example.json
nodes.txt.example
src/config.py               .env + config.yaml loading
src/models.py               pydantic models / dataclasses
src/account_manager.py      fair queue, per-account gap / rate-limit state / cooldown, lease lock, sticky account -> node binding
src/proxy_sandbox.py        nodes.txt (vless/hysteria2) -> sing-box config (1 local socks5 per node), stable ports
src/subscription.py         VPN_SUBSCRIPTION_URL (base64) -> nodes.txt (atomic), URL masked in logs
src/client.py               curl_cffi client, communityTimelineQuery request copied from the HAR
src/collectors/community.py response -> RawTweet list + bottom cursor
src/scheduler.py            community scheduler: hot/cold intervals, priority, one visit per community at a time
src/metrics.py              counters + 60 s windows (new/sec, drops, top communities)
src/mapper.py               RawTweet -> item + filters (age / length / NSFW)
src/sender.py               POST to COLLECTOR_URL, DRY_RUN -> out/dry_run_*.json
src/replay.py               offline DRY_RUN source: real responses recorded in HAR/
scripts/gen_singbox_config.py   optional CLI for the sing-box config
tests/test_smoke.py         offline tests (Module 1)
tests/test_module2.py       offline tests (scheduler, metrics, cursor pagination, parallel workers)
tests/test_account_rotation.py  offline tests (fair queue, gap + jitter, 429/403, rl thresholds, headers)
scripts/login_account.py   optional Playwright login: cookies + UA + fingerprint -> accounts.json
scripts/profiles_clean.py   size report / cache cleanup / orphan removal of browser profiles
src/profiles.py             helpers of both scripts (no Playwright import)
tests/test_profiles.py      offline tests (fake browser)
```

## Install without Docker (advanced)

Python 3.11+.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

## DRY_RUN without cookies (offline check)

```bash
DRY_RUN=true python main.py
```

With no usable accounts, `DRY_RUN=true` replays the real `communityTimelineQuery` responses stored in `HAR/`
through the parser and mapper (age filter off) and writes batches to `out/dry_run_*.json`. Nothing is sent anywhere.
With usable accounts, `DRY_RUN=true` makes real requests to X but still only writes files.

## Accounts / cookies

1. Log in to x.com in a browser, export cookies for `x.com` with the **Cookie Editor** extension (JSON).
2. Copy `accounts/accounts.example.json` to `accounts/accounts.json` (git-ignored) and put the exported cookies
   into the `cookies` array. Only `auth_token` and `ct0` are required; entries must have `name` and `value`.
3. `user_agent`: use the browser's UA (the example is Chrome 159 on Linux). Optional per account:
   `authorization`, `timezone`, `accept_language`.
4. **`authorization` header value** (`Bearer ...`): it is *not* in the HAR files (DevTools strips it). Copy it from
   DevTools → Network → any `api.x.com/graphql/...` request → Request Headers → `authorization`, and put it into
   `X_BEARER_TOKEN` in `.env` (or into the account's `authorization` field).

Do not commit `.env`, `accounts/accounts.json`, `nodes.txt`, `singbox-runtime.json`, `node_ports.json` (all git-ignored).

## Proxy: sing-box sandbox (VLESS + Hysteria2), sticky account -> node

* `VPN_SUBSCRIPTION_URL` in `.env` (base64 subscription). On start and every `VPN_SUBSCRIPTION_REFRESH_SEC`
  the parser downloads it (plain HTTP, no proxy), decodes, keeps `vless://`, `hysteria2://`, `hy2://` lines and
  atomically writes `NODES_FILE` (`nodes.txt`). Empty URL -> only the local `nodes.txt` is used. If a download fails
  the old `nodes.txt` is used with a warning; with no file at all the start fails. The URL is logged masked.
* From `nodes.txt` the parser writes `SINGBOX_CONFIG` (`singbox-runtime.json`): one `socks` inbound
  `127.0.0.1:<port>` per node routed to that node's outbound. Ports start at `PROXY_BASE_PORT` (12000) and are
  stored per node tag in `node_ports.json`, so a node keeps its port when the subscription is re-ordered.
  **Node tags (the `#name` part of each link) must stay stable.** Unsupported nodes (e.g. VLESS `xhttp`) are skipped
  with a warning. The generated config was checked with `sing-box check` (v1.14.10).
* An account without `proxy` gets a free live node **once** and is bound forever: `proxy` and `node_tag` are written
  to `accounts/accounts.json`. The client uses only the account's proxy (`socks5://` is sent as `socks5h://`, so DNS
  also goes through the node).
* Dead node -> `mark_fail` for the account; no automatic move (`REBIND_ON_DEAD_NODE=false`). `true` re-binds to another
  free live node and persists it.
* `SINGBOX_ENABLED=false` -> sing-box/subscription are not touched, the `proxy` from `accounts.json` is used as is
  (no proxy = direct connection, with a warning).
* The parser does not start sing-box itself and cannot hot-reload it: after the node list changes it logs a warning
  that `singbox-runtime.json` was regenerated; restart sing-box to pick up new nodes. Existing bindings stay valid.

```bash
# 1) build nodes.txt (from VPN_SUBSCRIPTION_URL) + singbox-runtime.json
python scripts/gen_singbox_config.py
# 2) start the sandbox (install sing-box >= 1.11 first)
sing-box run -c singbox-runtime.json
# 3) check a node
curl --socks5-hostname 127.0.0.1:12000 https://api.ipify.org
```

`main.py` itself repeats steps 1 (download + config) on every start; step 2 you run yourself (service, tmux, docker).

## Run

```bash
python main.py
```

Settings are in `.env` (see `.env.example`); communities/filters in `config.yaml`. Stop with Ctrl+C (in-flight
requests finish, then the process exits).

Log line per fetched page (see Module 2 for the page/cursor fields):

```text
acc=acc_001 community=1453877367030484992 page=1/3 cursor=yes fetched=20 kept=19 new=19 sent=19 http=200 collector=200 rl_remaining=495 dropped={'short_text': 1}
```

## Module 2: pagination, workers, scheduler, metrics

One **visit** = one worker, one leased account, one community: page 1 (`cursor=null`), then up to
`COMMUNITY_MAX_PAGES` (default 3) more pages by the `Bottom` cursor from the response, while a page still brings
new items. A page with 0 new items (or no cursor) stops the visit early.

* **Workers**: `MAX_WORKERS` (empty/0 = one per enabled account) asyncio tasks. An account is leased
  (`in_use`) for the whole visit and is never given to two workers at once; the sticky account -> node binding is unchanged.
* **Scheduler** (`src/scheduler.py`): after a visit with new items the community is due again in
  `COMMUNITY_INTERVAL_HOT_SEC` (25), with 0 new in `COMMUNITY_INTERVAL_COLD_SEC` (120), after
  `COMMUNITY_DEEP_COLD_AFTER` empty visits in `COMMUNITY_INTERVAL_DEEP_COLD_SEC` (600), all with
  +-`COMMUNITY_INTERVAL_JITTER` (0.2) random jitter. Among due communities the higher `priority` goes first.
  If the account fails (429/403/network) the community comes back in `COMMUNITY_RETRY_SEC` and keeps its hot/cold state.
* **Metrics** every `METRICS_INTERVAL_SEC` (60):

```text
metrics: new/sec(60s)=3.25 target=15 | fetch_ok=120 fetch_fail=2 | collector_ok=95 collector_fail=0 | http={'200': 120, '429': 2}
  drops(60s): short_text=14 too_old=40 nsfw=1 reply=3 dup=210
  top communities by new(60s): Design Sphere=120, Software Engineering=75
  accounts_enabled=5/6
```

### Add accounts

1. Copy `accounts/accounts.example.json` to `accounts/accounts.json` (git-ignored); add one object per account with
   its own `id` (e.g. `acc_002`) and Cookie-Editor `cookies` (`auth_token` + `ct0`). More accounts = more parallel workers
   (up to `MAX_WORKERS`).
2. Leave `proxy` / `node_tag` empty: each new account is bound to a free VPN node once and keeps it (see the proxy section).
3. Check: the start log shows `starting N workers, N accounts` and the page lines come from different `acc=`.

### Add communities

Add entries under `targets.communities` in `config.yaml` (`id` = the number in `https://x.com/i/communities/<id>`,
`name`, `enabled`, `priority`). Placeholders are commented out in the file; `enabled: false` skips a community.

### DRY_RUN and the collector

* `DRY_RUN=true`: nothing is sent to `COLLECTOR_URL`; batches go to `out/dry_run_*.json` (log: `collector=out/...`).
  Without usable accounts this is the offline HAR replay; with accounts it makes real requests to X.
* `DRY_RUN=false` + `COLLECTOR_URL=http://<ip>:9000/store_items`: batches are POSTed to the collector (5xx: 2 retries
  with backoff, 4xx: no retry). Log: `collector=200`, metrics: `collector_ok` grows.

```bash
# regression, no cookies needed
DRY_RUN=true python main.py

# real run
DRY_RUN=false COLLECTOR_URL=http://127.0.0.1:9000/store_items python main.py

# is the collector reachable / does it accept a batch from a dry run
curl -i -X POST "$COLLECTOR_URL" -H 'Content-Type: application/json' --data @out/dry_run_<...>.json
```

## Check that `/store_items` accepts the data

1. Produce a real batch without sending: `DRY_RUN=true python main.py` (add cookies for live data; without cookies
   you get the HAR replay). Files appear in `out/`.
2. POST one file to the collector exactly as the sender does:

   ```bash
   curl -i -X POST "$COLLECTOR_URL" -H 'Content-Type: application/json' --data @out/dry_run_<...>.json
   ```

3. Switch to `DRY_RUN=false`: the log shows `collector=200` and the collector side receives the same JSON arrays.

`author`: сырой id, hash делает collector (без id — `screen_name`).

Поля `language` в item нет: язык определяет collector пайплайна; парсер язык не детектит.

Item format (all values from the X response; `collected_at` is our clock, `source` names the queried community):

```json
{
  "domain": "x.com",
  "url": "https://x.com/<screen_name>/status/<rest_id>",
  "external_id": "<rest_id>",
  "external_parent_id": "<rest_id>",
  "created_at": "2026-12-20T10:29:08Z",
  "username": "<screen_name>",
  "author": "<user rest_id>",
  "content": "<text> -- <expanded link> -- <media url>",
  "title": null,
  "source": "community:1453877367030484992",
  "collected_at": "2026-12-20T15:05:10Z"
}
```

## Behaviour notes

* Request = HAR `communityTimelineQuery` (`P78_SJOXwOx1vcm9KYoSKA`), `variables` identical to the browser's (checked in
  tests); the HAR request has no `features` parameter, so none is sent. `x-client-transaction-id` is a random
  94-char base64 string shaped like the HAR values (not a computed token).
* Text: `details.full_text`, or the complete `note_tweet` text for long posts (`full_text` is cut at ~280 chars there).
  Links: expanded URLs from `url_entities` / `legacy.entities.urls` (or the note's entity set) and
  `media_url_https` of attached media.
* Dropped by the mapper: empty/short text, older than `max_age_seconds`, NSFW keywords, optionally
  `possibly_sensitive`, and replies (`conversation_id != rest_id`; none appear in the HAR). Dedup is in memory
  (a restart may resend recent items).
* Errors: 429 -> account backoff from `x-rate-limit-reset` (not counted as a fail); 401/403/network/proxy errors ->
  `fail_count`; X error codes 64/32/89/326 (suspended / auth / locked) disable the account immediately.
* `config.yaml` `priority` (higher number = first) decides which due community is visited first (Module 2 scheduler).

## Tests

```bash
python -m unittest discover -s tests -v
```

## HAR reference

| File | Source | Status |
|------|--------|--------|
| `HAR/1453877367030484992` | Design Sphere community | OK — has `communityTimelineQuery` |
| `HAR/1699807431709041070` | Software Engineering community | OK — has `communityTimelineQuery` |

Main endpoint: `GET https://api.x.com/graphql/P78_SJOXwOx1vcm9KYoSKA/communityTimelineQuery`, variables:
`communityId`, `count`, `cursor` + the `__relay_internal__pv__*` flags.

Still needed for later modules (capture only with the Network filter `graphql`, then Clear, scroll, export):
public List timeline, user tweets (`/<user>`), user with replies (`/<user>/with_replies`), a viral tweet thread
(`TweetDetail`). Do **not** export full-page HAR with JS/CSS/images (20–50 MB, useless).

Note: in the captured session several other endpoints returned 403 *"Your account is suspended and is not permitted
to access this feature"* (code 64) while `communityTimelineQuery` returned 200 — use healthy accounts for real runs.

## Module 3: fair account queue, gap, rate limits

Spec: [`tz/MODULE_2_ACCOUNTS.md`](tz/MODULE_2_ACCOUNTS.md). Communities / scheduler / mapper are unchanged; the account
layer got smarter.

* **Fair queue.** `acquire()` hands out the account that has been idle the longest (tie: higher
  `x-rate-limit-remaining`, then fewer fails). After **every request** (each cursor page is its own request) the account
  goes to the back of the queue. The lease (`in_use`) is the lock between workers: one account is never used by two
  workers at once.
* **Gap.** After a successful request the account is not taken for `MIN_ACCOUNT_GAP_SEC + random(0..ACCOUNT_GAP_JITTER_SEC)`.
  It is an extra brake on top of the hot/cold community scheduler: a community may be due, the worker still waits for a
  ready account (it sleeps <= 1 s per poll, no busy loop).
* **Rate limit (`rl`).** `x-rate-limit-remaining / -limit / -reset` and `Retry-After` are read from every response.
  `remaining < RL_LOW_THRESHOLD` -> gap >= `RL_LOW_GAP_SEC`; `< RL_CRITICAL_THRESHOLD` -> gap >= `RL_CRITICAL_GAP_SEC`;
  `0` -> wait until the reset time. A stale value (its reset time has passed) is ignored.
* **Failures.** 429 (or X error code 88): cooldown `max(2*FAIL_COOLDOWN_BASE_SEC, 120, Retry-After / until reset)`, the wait taken from
  the headers is capped at one 15-min window. A rate-limited account is **never disabled** because of 429s. 401/403: `min(FAIL_COOLDOWN_MAX_SEC,
  FAIL_COOLDOWN_BASE_SEC * 2**min(fails, 5))`, disabled after `MAX_FAILS_BEFORE_DISABLE` (fatal X codes disable at once).
  5xx / network / proxy: `FAIL_COOLDOWN_BASE_SEC`. Successes heal `fail_count` (3 in a row clear it).
* **Fingerprint per account.** Пустой или example-`user_agent` заменяется при загрузке на Chrome UA из пула (с подходящими `impersonate` и `accept_language`) и сохраняется в `accounts.json`; `FORCE_REGEN_UA=true` назначает всем заново (после одного запуска убрать).
* **Headers per account.** `user-agent` (+ derived `sec-ch-ua*`), `accept-language`, `x-twitter-client-language`,
  `authorization`, cookies/`ct0` come from the account; `x-client-transaction-id` is new on every request. At start the
  manager warns about accounts without a `user_agent` or sharing one. The proxy is always the account's sticky one.
* **State file.** `ACCOUNT_STATE_FILE` (`accounts/state.json`, git-ignored, no cookies inside) keeps timings, rate limits and
  `fail_count` over restarts, so a restart does not hammer accounts that were just rate limited.
* **Pages.** `PAGE_STICKY_ACCOUNT=false` (default): page 2/3 of a visit takes the next ready account (cursors are passed
  between accounts). If X turns out to reject a cursor from another account, set `true`: the visit then waits for the same
  account (the gap still applies, so it is slower).

### Fill in 10 accounts

1. In `accounts/accounts.json` add 10 objects like in `accounts/accounts.example.json`: own `id` (`acc_001`..`acc_010`), own
   cookies (`auth_token` + `ct0`) and **a different `user_agent` for each** (a real browser UA of that account).
2. Leave `proxy` / `node_tag` empty: each account is bound to a free VPN node once and forever.
3. Throughput is roughly `accounts / (MIN_ACCOUNT_GAP_SEC + jitter/2 + request time)` requests per second: 10 accounts and a
   15-20 s gap are ~0.55 requests/s. For more speed add accounts (or lower the gap carefully), not workers.
4. `MAX_WORKERS` empty = number of enabled accounts; more workers than ready accounts only wait.

### Log examples

```text
acc=acc_001 community=1453877367030484992 page=1/3 cursor=yes fetched=20 kept=19 new=19 sent=19 http=200 collector=200 rl_remaining=460 gap=18s next_in=18s queue_ready=3/5 dropped=-
acc=acc_002 community=1453877367030484992 page=2/3 cursor=yes fetched=20 kept=19 new=19 sent=19 http=200 collector=200 rl_remaining=440 gap=16s next_in=16s queue_ready=2/5 dropped=-
acc=acc_003 ...                                                                                           rl_remaining=42  gap=60s next_in=60s queue_ready=1/5   <- rl < 50: longer gap
account acc_004 fail (1/8, rate_limit): HTTP 429 rate limited | cooldown=300s                                                  <- 429: long cooldown, not hammered
accounts: enabled=5 disabled=0 ready=1 cooling=3 busy=1
  avg_gap_sec=17  rl_min=42 rl_p50=440
  acquire_wait_ms_avg=830
```

### Check on 1 and on 5+ accounts

```bash
python -m unittest discover -s tests -v                # all offline tests
```

1 account: `.env`: `MAX_WORKERS=1`, `MIN_ACCOUNT_GAP_SEC=15`; the same `acc=acc_001` repeats, consecutive lines are
>= 15 s apart (`gap=15s..20s`), and between them the worker simply waits.

5+ accounts: `DRY_RUN=true python main.py` (real requests, nothing sent to the collector). Expect `acc=` to rotate
(`acc_001, acc_002, ... acc_005, acc_001 ...`, never the same one twice in a row while `queue_ready` > 0), the same account's
lines >= `MIN_ACCOUNT_GAP_SEC` apart, and the `accounts:` block once per `METRICS_INTERVAL_SEC`. Quick view:

```bash
python main.py 2>&1 | grep -E "acc=|accounts:" | sed -E 's/ community=[0-9]+| fetched=.*http=/ http=/'
```

## Login through a browser (optional, Playwright)

The scraper itself stays HTTP-only (`curl_cffi`); Playwright is used **only** by `scripts/login_account.py` to log an
account in by hand and let the tool collect the data. `main.py` never imports it.

```bash
pip install -r requirements-login.txt
playwright install chromium            # or use an installed browser: --channel chrome
python main.py                          # once, so a new account gets its sticky VPN node (or pass --proxy / --direct)
python scripts/login_account.py --id acc_003
```

* A Chromium window opens **through the account's sticky proxy** (so the login IP is the scrape IP). You type login,
  password and 2FA yourself; nothing is automated or stored. When `auth_token` + `ct0` appear, the window closes.
* Written into `accounts/accounts.json` for that account (everything else, e.g. `proxy` / `node_tag`, is kept):
  `cookies` (x.com / twitter.com only), `user_agent`, `accept_language`, `client_language`, `timezone`,
  `impersonate` (the curl_cffi TLS profile that matches the browser's Chrome version, so UA and TLS agree),
  `fingerprint` (what the browser reported: UA data, languages, screen, viewport, cores, WebGL renderer; ~1-2 KB),
  `login_at`. Cookie values are never printed.
* The profile is reused on the next login (`profiles/<id>/`, git-ignored): same viewport / locale / timezone, usually
  still logged in. Use `--timezone` / `--locale` once to match the proxy's country.
* The fingerprint is kept so the **browser** looks the same on every re-login; the HTTP scraper sends only what the
  headers carry (UA, sec-ch-ua, language, TLS profile). Canvas / WebGL cannot be sent over plain HTTP.
* Run it while `main.py` is stopped (the scraper holds its own copy of `accounts.json` in memory).
* Re-login of a dead account (HTTP 401 / code 32): `python scripts/login_account.py --id acc_001`.

### Keeping profiles small

After every login the tool deletes caches, crash reports, GPU/shader caches and service-worker caches and starts Chromium
with a 1-byte disk cache; cookies, local storage and preferences are kept. A typical profile stays in the low tens of MB.

```bash
python scripts/profiles_clean.py                   # sizes + cache cleanup of all profiles
python scripts/profiles_clean.py --dry-run         # only show
python scripts/profiles_clean.py --prune-orphans   # delete profiles of accounts that are not in accounts.json
python scripts/profiles_clean.py --wipe acc_003    # delete one profile (cookies stay in accounts.json)
python scripts/login_account.py --id acc_003 --wipe-after   # no profile kept at all
```

`PROFILE_MAX_MB` (150) only triggers a warning.

## Тюнинг throughput (Communities)

**Как добавить communities:** в `config.yaml` → `targets.communities`, `id` = число из `https://x.com/i/communities/<id>`
(поля `name`, `enabled`, `priority` необязательны; **больший** `priority` = раньше). Список перечитывается раз в
`CONFIG_RELOAD_SEC` без рестарта. Битый или пустой файл не применяется. Фильтры и аккаунты требуют рестарта.

| Env | Default | Смысл |
|---|---|---|
| `COMMUNITY_INTERVAL_HOT_SEC` | 25 | после visit с new>0 |
| `COMMUNITY_INTERVAL_COLD_SEC` | 120 | после new=0 |
| `COMMUNITY_INTERVAL_DEEP_COLD_SEC` | 600 | после K пустых visit подряд |
| `COMMUNITY_DEEP_COLD_AFTER` | 3 | K (0 = выключено) |
| `COMMUNITY_INTERVAL_JITTER` | 0.2 | ±20% к интервалам |
| `COMMUNITY_MAX_PAGES` | 3 | страниц за visit |
| `COMMUNITY_EARLY_STOP` | true | new=0 на странице → стоп |
| `MAX_WORKERS` | 0 | 0 = по числу аккаунтов |
| `CONFIG_RELOAD_SEC` | 60 | 0 = без hot reload |
| `SEEN_MAX_SIZE` | 500000 | лимит кэша dedup |

Потолок запросов ≈ `аккаунты / (MIN_ACCOUNT_GAP_SEC + ACCOUNT_GAP_JITTER_SEC/2)`: 10 аккаунтов ≈ 0.57 запроса/с.
Если в метриках `due` постоянно большой — не хватает аккаунтов, а не communities.

Текст поста со ссылками уходит на collector в поле `content`.

## URL-dedup (Exorde url-check)

Spec: [`tz/MODULE_5_URL_DEDUP.md`](tz/MODULE_5_URL_DEDUP.md). The local `SeenCache` only knows what this process has
seen. Before `send`, the urls of each page are also checked with `POST {URL_DEDUP_API}/v1/check`, so posts the network
already has are not sent to the collector and `new/sec` shows real unique items.

| Env | Default | Meaning |
|-----|---------|---------|
| `URL_DEDUP_MODE` | `enforce` | `off` / `shadow` (count only) / `enforce` (drop, reason `url_dedup`) |
| `URL_DEDUP_API` | `https://url-check.exorde.network` | API base url, no key |
| `URL_DEDUP_BATCH` | `48` | max urls per request |
| `URL_DEDUP_TIMEOUT_SECONDS` | `5` | request timeout |
| `URL_DEDUP_TTL_SECONDS` | `259200` | lifetime of a cached duplicate |
| `URL_DEDUP_CACHE_MAX` | `200000` | LRU size |
| `URL_DEDUP_PROXY` | empty | optional proxy for the check only |

* Errors and timeouts never drop items (`errors` counter).
* Docker: with an empty `URL_DEDUP_PROXY` the request leaves from the container's own (host) IP. Account SOCKS nodes
  are never used for it.
* The check also runs with `DRY_RUN=true` and real accounts; the offline HAR replay never calls it.
* In page lines `new=` is new for this process (drives the scheduler, unchanged), `url_dup=` is what the network
  already has, `sent=` is what was sent.
