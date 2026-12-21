# x_scraper

Exorde-oriented X (Twitter) collector. **Module 1**: community timelines via GraphQL (`communityTimelineQuery`),
HTTP only (`curl_cffi`, no browser automation), per-account sticky VPN node (sing-box), batches sent to the
collector `COLLECTOR_URL` (`/store_items`). Spec: [`tz/MODULE_1.md`](tz/MODULE_1.md). HAR references: `HAR/`.
**Module 2**: cursor pagination, parallel multi-account workers, hot/cold community scheduler, extended metrics.
Spec: [`tz/MODULE_2.md`](tz/MODULE_2.md) (see [Module 2](#module-2-pagination-workers-scheduler-metrics) below).

## Layout

```text
main.py                     asyncio workers: account lease -> scheduler community -> fetch (cursor pages) -> map -> send, SIGINT shutdown
config.yaml                 communities + filters + polling
.env.example                runtime settings (copy to .env)
accounts/accounts.example.json
nodes.txt.example
src/config.py               .env + config.yaml loading
src/models.py               pydantic models / dataclasses
src/account_manager.py      LRU rotation, cooldown, fail_count -> disable, sticky account->node binding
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
```

## Install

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

* **Workers**: `MAX_WORKERS` (empty/0 = `min(accounts_enabled, 8)`) asyncio tasks. An account is leased
  (`in_use`) for the whole visit and is never given to two workers at once; the sticky account -> node binding is unchanged.
* **Scheduler** (`src/scheduler.py`): after a visit with new items the community is due again in
  `COMMUNITY_INTERVAL_HOT_SEC` (30), with 0 new in `COMMUNITY_INTERVAL_COLD_SEC` (120), both with
  +-`COMMUNITY_INTERVAL_JITTER` (0.2) random jitter. Among due communities the lowest `priority` goes first.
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

Item format (all values from the X response; `collected_at` is our clock, `source` names the queried community):

```json
{
  "domain": "x.com",
  "url": "https://x.com/<screen_name>/status/<rest_id>",
  "external_id": "<rest_id>",
  "external_parent_id": "<rest_id>",
  "created_at": "2026-12-20T10:29:08Z",
  "username": "<screen_name>",
  "author": "<sha1 of user rest_id>",
  "language": "ja",
  "raw_content": "<text> -- <expanded link> -- <media url>",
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
* `config.yaml` `priority` (lower number = first) decides which due community is visited first (Module 2 scheduler).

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
