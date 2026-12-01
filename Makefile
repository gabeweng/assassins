export AWS_PROFILE ?= cis1912

.PHONY: up down seed test lint infra deploy destroy

up:            ## Local stack: web on :8000, tick loop, Postgres
	docker compose up -d --build

down:
	docker compose down

seed:          ## Demo game in the local stack (prints login URLs)
	docker compose exec web python manage.py seed

test:          ## Needs Postgres on localhost:5432 (e.g. `docker compose up -d db` with port mapped)
	cd app && uv run pytest -q

lint:
	cd app && uv run ruff check . && uv run ruff format --check .
	terraform -chdir=infra fmt -check -recursive

infra:         ## Create/update AWS resources
	terraform -chdir=infra apply

deploy:        ## Build, push, migrate, roll out
	scripts/deploy.sh

destroy:       ## Tear down AWS (see README: IAM roles need a manual delete)
	terraform -chdir=infra destroy
