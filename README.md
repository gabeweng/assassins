# Assassins

A web app for running a game of Assassins. The host sets up the game and resolves disputes, players log in to see their target and report kills, and anyone can watch the live list of who's still alive. Built with Django + HTMX, and it runs on AWS ECS Fargate with RDS Postgres, provisioned by Terraform.

## Features

- **Host:** create a game, add players, start it (each player gets one target in a random ring), confirm or reject flagged and disputed kills, reverse any kill, remove players, reset a player's PIN.
- **Players:** log in with their name and an optional PIN, see their target, report kills, confirm or dispute kills reported on them.
- **Inheritance:** when a player is killed or removed, whoever was hunting them takes over their target.
- **Auto-confirm:** a reported kill confirms itself after 30 minutes unless the victim disputes it.
- **Public list:** anyone can see who's alive, pending and dead; it refreshes every 10 seconds.
- **Audit log:** every action is recorded in an append-only event log.
- TODO: rounds and kill quotas
- TODO: protected times and places
- TODO: photo evidence
- TODO: Slack notifications
- TODO: HTTPS on a custom domain

## Run locally

```bash
docker compose up -d --build                     # web on :8000, tick loop, Postgres on :5432
docker compose exec web python manage.py seed    # demo game; prints login URLs
cd app && uv run pytest -q                       # tests (uses the Compose Postgres)
```

Seeded host login: `host` / `host-password` (local only).

## Deploy to AWS

```bash
export AWS_PROFILE=cis1912
terraform -chdir=infra/bootstrap init && terraform -chdir=infra/bootstrap apply   # once: state bucket
terraform -chdir=infra init && terraform -chdir=infra apply                       # build, push, deploy
```

`terraform apply` is the whole deploy. It builds the image (Docker must be running), pushes it to ECR, and rolls out ECS when the code changed. Migrations run when the web container starts. Run the same `apply` again to ship new code.

Pushing to `main` does this automatically: CI (`.github/workflows/ci.yml`) runs lint, tests and a Docker build, and if it passes, `.github/workflows/deploy.yml` runs `terraform apply`. It needs repo secrets `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`.

## Tear down

`terraform destroy` can't delete IAM roles in the class account, so delete them from the CLI afterwards:

```bash
terraform -chdir=infra destroy
for r in assassins-ecs-execution assassins-ecs-task; do
  for p in $(aws iam list-role-policies --role-name $r --query 'PolicyNames[]' --output text); do
    aws iam delete-role-policy --role-name $r --policy-name $p; done
  for a in $(aws iam list-attached-role-policies --role-name $r --query 'AttachedPolicies[].PolicyArn' --output text); do
    aws iam detach-role-policy --role-name $r --policy-arn $a; done
  aws iam delete-role --role-name $r
done
```

## Layout

```
app/        Django project (game logic in app/game/services.py)
infra/      Terraform for AWS (infra/bootstrap creates the state bucket)
.github/    CI and deploy workflows
```
