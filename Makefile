.PHONY: up down restart logs test

up:
	docker compose up -d --build

down:
	docker compose down

restart:
	docker compose restart

logs:
	docker compose logs -f parser vpn

# works without .env, vpn or collector (no network at all)
test:
	docker compose build parser
	docker run --rm --network none -v "$(CURDIR)/HAR:/app/HAR:ro" x_scraper:local python -m pytest -q
