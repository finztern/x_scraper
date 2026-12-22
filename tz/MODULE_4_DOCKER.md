# MODULE 4 — Docker: parser + VPN (sing-box)

Репозиторий: https://github.com/finztern/x_scraper  
Цель: запуск одной командой `docker compose up -d --build` без venv, без ручного экспорта env, без ручного старта sing-box.

## Архитектура (обязательно)

Два сервиса в одном compose:

1. **vpn** — sing-box  
2. **parser** — Python-парсер  

Связка сети:
- `parser` использует `network_mode: "service:vpn"`  
  → общий network namespace с vpn  
  → текущая логика sticky SOCKS на `127.0.0.1:<port>` **не ломается**  
  → на хост **не публиковать** SOCKS-порты (нет конфликтов с занятыми портами ПК)

Коллектор на хосте:
- `COLLECTOR_URL=http://host.docker.internal:9000/store_items` (или IP хоста)
- в compose у сервиса **vpn** (т.к. network_mode parser = service:vpn):
  ```yaml
  extra_hosts:
    - "host.docker.internal:host-gateway"
  ```
- Linux без Docker Desktop: `host-gateway` обязателен

Альтернатива (хуже, только если shared netns не взлетит): один контейнер, entrypoint поднимает sing-box и потом `python main.py`. Предпочтение — **два сервиса**.

## Что нельзя

- Публиковать диапазон SOCKS-портов на хост (`ports: "11000-12000:..."`) — запрещено.
- Требовать ручной `source .venv` / `export ...` для обычного запуска.
- Хардкодить занятый порт дашборда на хосте без возможности отключить publish.
- Ломать sticky account→node (NODE_PORTS_FILE + привязка аккаунта к порту).

## Файлы, которые добавить/обновить

- `Dockerfile` (parser, python:3.12-slim или аналог)
- `docker-compose.yml` (vpn + parser)
- `.dockerignore` (HAR огромные, .git, out/, __pycache__, .venv)
- `scripts/docker-entrypoint-vpn.sh` — скачать/подставить subscription → сгенерировать config → запустить sing-box
- `scripts/docker-entrypoint-parser.sh` — ждать готовности local SOCKS (или sleep/retry) → `python main.py`
- обновить `.env.example` секцией Docker
- обновить README: «быстрый старт через Docker»
- `Makefile` или короткие targets (опционально): `make up`, `make down`, `make test`, `make logs`

Sing-box образ: официальный/стабильный (например `ghcr.io/sagernet/sing-box` или уже принятый в соседних репо пользователя). Версию зафиксировать тегом, не `latest` без pin.

## Поведение VPN-контейнера

1. Читает `VPN_SUBSCRIPTION_URL` из env (как сейчас парсер тянет base64-подписку).
2. Пишет `nodes.txt` / генерирует sing-box config тем же кодом, что и сейчас (`scripts/gen_singbox_config.py` / `src/proxy_sandbox.py`), **без дублирования парсера ссылок вручную**.
3. Стартует sing-box с этим config.
4. Порты inbound SOCKS только на `127.0.0.1` внутри netns (как сейчас).
5. Persist:
   - volume для `NODE_PORTS_FILE` / state, чтобы sticky порты переживали рестарт
   - volume для `accounts/` (cookies, state.json) — с хоста mount `./accounts:/app/accounts`
   - `./config.yaml`, `./communities.txt` если есть — mount read-only или rw по необходимости
   - `./out` → `/app/out` для dry_run

Если subscription URL пустой — vpn может стартовать с `nodes.txt` с хоста (mount), иначе fail с понятным логом.

## Поведение parser-контейнера

1. `depends_on: vpn` (+ healthcheck vpn, если сделаете).
2. Тот же код, те же env, что в `.env.example`.
3. `COLLECTOR_URL` по умолчанию в example для Docker: `http://host.docker.internal:9000/store_items`.
4. `DRY_RUN=true/false` только из `.env`.
5. Логи в stdout (docker compose logs -f parser).

## Порты и конфликты (жёсткое правило)

| Что | Publish на хост |
|-----|-----------------|
| SOCKS sing-box | **Нет** |
| Любые внутренние порты парсера | **Нет** |
| Опциональный metrics HTTP | Только если `METRICS_PUBLISH=true`; порт из env `METRICS_HOST_PORT` (дефолт высокий, напр. 18090), иначе не публиковать |

Пользователь **не знает** свободные порты ПК — поэтому default = **ноль опубликованных портов**. Всё общение parser↔vpn внутри netns; parser→collector через host.docker.internal.

## Env / конфиг

- Один файл `.env` на хосте (не коммитить секреты).
- `docker compose` сам подхватывает `.env`.
- В README: скопировать `.env.example` → `.env`, вписать subscription + collector, положить аккаунты в `accounts/`, затем:

```bash
docker compose up -d --build
docker compose logs -f parser
```

Не требовать PYTHONPATH, venv, ручной gen config.

## Тесты (лёгкая команда)

Без поднятия vpn/collector:

```bash
docker compose run --rm --no-deps parser pytest -q
```

или

```bash
docker compose run --rm --no-deps parser python -m pytest tests/ -q --tb=line
```

Требования:
- тесты идут **внутри** того же образа parser
- не нужен живой X / sing-box / collector
- вывод короткий; пользователь копирует stdout клоду
- `requirements.txt` должен включать pytest (или requirements-dev.txt + установка в Dockerfile — простой один Dockerfile предпочтительнее)

Опционально smoke dry-run без сети аккаунтов (HAR replay), если уже есть:

```bash
docker compose run --rm --no-deps -e DRY_RUN=true parser python main.py
```
(с таймаутом/одним проходом — не вешать вечный цикл в CI; для ручного прогона ок с Ctrl+C)

## Health / рестарт

- `restart: unless-stopped` на обоих сервисах
- vpn healthcheck: проверка, что sing-box слушает хотя бы один SOCKS (или `sing-box check -c ...` при старте)
- parser при недоступности SOCKS — ретраи с логом, не silent fail

## Документация в README (кратко)

1. Установка Docker  
2. `cp .env.example .env` и что заполнить  
3. `docker compose up -d --build`  
4. `docker compose logs -f parser`  
5. `docker compose run --rm --no-deps parser pytest -q`  
6. Как слать на коллектор хоста (`host.docker.internal`)  
7. Где лежат accounts / out / state  

## Критерии приёмки

- [ ] На чистой машине с Docker: только `.env` + `accounts/` + `docker compose up -d --build` поднимает vpn и parser  
- [ ] Нет published SOCKS-портов на хост  
- [ ] Sticky account→node сохраняется после `compose restart`  
- [ ] `DRY_RUN=true` пишет batch в `./out`  
- [ ] `DRY_RUN=false` POSTит на collector хоста (если collector запущен)  
- [ ] `docker compose run --rm --no-deps parser pytest -q` проходит без vpn  
- [ ] README обновлён; старый способ через venv можно оставить как advanced, но Docker — основной путь  

## Вне скоупа этого модуля

- Playwright login в Docker (GUI) — не делать, login остаётся на хосте  
- Kubernetes / multi-host  
- Смена формата айтемов collector (поле `content` уже должно быть)  

## Порядок работы

1. Dockerfile + .dockerignore  
2. docker-compose.yml (vpn + parser, network_mode, volumes, extra_hosts)  
3. entrypoint-скрипты  
4. правка .env.example + README  
5. прогон pytest в контейнере  
6. короткий smoke: compose up, лог parser без traceback  

Всё пушить в ветку `docker` (создать от main). В конце — список команд для пользователя и что проверить.