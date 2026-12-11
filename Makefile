CONFIG ?= baseline
CONCURRENCY ?= 4
export CONFIG
.PHONY: up seed test health down clean dev eval load rebuild
up:
	docker compose build agent
	docker compose up -d --wait postgres qdrant phoenix
	docker compose -f compose.yaml -f migrate.yaml run --rm --no-deps migrate
	docker compose up -d nimbusdesk agent
seed:
	docker compose exec nimbusdesk python -m app.domain
	docker compose exec agent python -m app.index seed
rebuild:
	docker compose exec agent python -m app.index rebuild
health:
	docker compose exec agent python -m app.cli health
test:
	uv run --frozen pytest -q
dev eval load:
	docker compose exec -e CODE_REV=$$(git rev-parse HEAD) agent python -m app.evaluate $@ $(CONFIG) $(CONCURRENCY)
down:
	docker compose down
clean:
	docker compose down -v
