export AWS_PROFILE ?= cis1912

.PHONY: up slack-up fake-up down seed test test-host test-docker lint deploy destroy

up:            ## Local stack: web on :8000, tick loop, Postgres
	docker compose up -d --build

slack-up:      ## Real Slack workspace; configure .env.slack first
	docker compose --env-file .env.slack --profile slack up -d --build

fake-up:       ## Provider-free notification worker; no Slack tokens required
	docker compose --profile slack stop slack_listener
	CHAT_ENABLED=1 CHAT_TRANSPORT=fake SLACK_TEAM_ID=TLOCAL docker compose --profile fake up -d --build

down:
	docker compose --profile slack --profile fake --profile test down

seed:          ## Demo game in the local stack (prints login URLs)
	docker compose exec web python manage.py seed

test:          ## Original workflow: uv and Postgres on localhost:5432
	cd app && uv run pytest -q

test-host: test

test-docker:   ## Test image includes pytest; no host Python installation required
	docker compose --profile test run --build --rm tests

lint:
	cd app && uv run ruff check . && uv run ruff format --check .
	terraform -chdir=infra fmt -check -recursive

deploy:        ## Build + push the image and create/update all AWS resources
	terraform -chdir=infra apply

destroy:       ## Tear down AWS (see README: IAM roles need a manual delete)
	terraform -chdir=infra destroy
