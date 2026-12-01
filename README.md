# Assassins

A web app for hosting games of Assassins. It gives the host tools to run the game, gives each player a secret link, and shows a live public list of who is still alive. It's built with Django + HTMX and runs on AWS ECS Fargate with RDS Postgres, all provisioned by Terraform.

## What the MVP does

- **Host** (logs in at `/login/`): creates a game, adds players by name, starts the game (one target per player, in a random ring), reviews flagged or disputed kills, confirms or rejects them, reverses any confirmed kill, removes players, and resets forgotten PINs.
- **Player** (logs in at `/g/<game_id>/login` with their display name, any case, plus a PIN once they've set one): sees their target and reports kills. When a kill is reported on them, they confirm or dispute it.
  - On first login with no PIN, the player is offered a 4–8 digit PIN; they can skip it. Names are public, so until a PIN is set anyone can log in as that player. The player page keeps warning them.
  - Once a PIN is set, it's required. Five wrong PINs lock that player's login for 15 minutes.
  - Setting a PIN, or a host reset, signs out every other session for that player.
- **Everyone** (`/g/<game_id>/`): sees the alive / pending / dead list. It refreshes every 10 s, with time of death and killer.
- **Inheritance:** when a player leaves the ring (killed, pending or removed), whoever was hunting them inherits their target. A reject or reverse puts the victim back in the ring right after their old hunter, or after a random alive player if that hunter has since died.
- **Flags, not rejections:** a kill on someone who isn't your target gets `not_target`, a report filed past the deadline gets `late`, and a second claim on the same victim gets `conflict`. The host decides all of them.
- **Auto-confirm:** pending reports confirm themselves after the game's timeout (default 30 min). The `tick` job runs this, and so does any page load. Disputed reports wait for the host.
- **Audit log:** every action appends a `GameEvent`. A Postgres trigger blocks UPDATE and DELETE on that table, except through `purge_game` when a game's data is deleted.

Not built yet (from the spec): rounds, gaps and kill quotas; protected windows; busy blocks; photos; Slack; and rebuilding state from the event log.

Game logic lives in `app/game/services.py`. Views and commands only call into it.

## Local development

```bash
docker compose up -d --build                     # web :8000, tick loop, Postgres :5432
docker compose exec web python manage.py seed    # demo game; prints host and player login URLs
cd app && uv run pytest -q                       # tests (use the Compose Postgres)
```

Seeded host login: `host` / `host-password` (local only).

## AWS

```bash
export AWS_PROFILE=cis1912
terraform -chdir=infra/bootstrap init && terraform -chdir=infra/bootstrap apply   # once: state bucket
terraform -chdir=infra init && terraform -chdir=infra apply
scripts/deploy.sh                                # build → push to ECR → migrate task → roll out
```

Each deploy pushes an image tagged with the git SHA, and registers new task definition revisions (`assassins-web:N`, etc.) that run exactly that image. If the new tasks fail health checks, the circuit breaker rolls back to the previous revision. To roll back by hand:

```bash
aws ecs list-task-definitions --family-prefix assassins-web --sort DESC --max-items 5
aws ecs describe-task-definition --task-definition assassins-web:N --query 'taskDefinition.containerDefinitions[0].image'
aws ecs update-service --cluster assassins --service web --task-definition assassins-web:N
```

Rolling back code doesn't roll back migrations, so keep migrations backward-compatible: add columns first, and remove them a release later.

What gets created (`infra/`):
- A VPC with public subnets for the ALB and Fargate tasks (no NAT gateway) and private subnets for RDS.
- An ALB on HTTP :80 with a `/healthz` health check (it checks the database too).
- ECS services `web` and `tick`, plus a `migrate` task. All three run the same image.
- RDS Postgres 16 on `db.t4g.micro`.
- An ECR repo.
- CloudWatch log groups, JSON-log metric filters (`TickRuns`, `KillsAutoConfirmed`), and alarms for a stalled tick, 5xx errors, and no healthy web task.
- The web service uses the ECS deployment circuit breaker with rollback.

Rough cost while it's up is about $45–55/month: ALB ~$16, RDS ~$13, two 0.25 vCPU tasks ~$18, public IPv4 ~$11. Tear it down between demos (see below).

### Workarounds for the shared class account

The `cis1912` account denies students several services the spec planned to use:

| Spec said | Denied | What we do instead |
| --- | --- | --- |
| Secrets Manager for secrets | `secretsmanager:CreateSecret`, `ssm:PutParameter` | Secrets go in an env file in a private, SSE-encrypted S3 bucket, loaded through ECS `environmentFiles`. Terraform generates the values, so they're also in the private state bucket. |
| `tick` started every minute by EventBridge Scheduler | `scheduler:*`, `events:TagResource` | `tick` runs as an always-on ECS service with `manage.py tick --loop 60`. Same cost; a Postgres advisory lock prevents double runs during deploys. |
| Alarms send email through SNS | `sns:CreateTopic` | Alarms show state in the CloudWatch console. Set `alarm_topic_arn` to an existing topic to get notifications. |
| AWS Budgets alarm | `budgets:*` | Off by default (`enable_budget = false`). |
| GitHub OIDC deploy role | `iam:*OpenIDConnectProvider*` | `deploy.yml` falls back to access keys in repo secrets (`AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`). It uses the OIDC role if `vars.AWS_DEPLOY_ROLE` is set. |

### Tearing down

`terraform destroy` can't delete IAM roles in this account (`iam:ListInstanceProfilesForRole` is denied). Run destroy, then delete the roles from the CLI:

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

## CI/CD

- `ci.yml` runs on every PR and push: ruff, a migrations check, and pytest against a Postgres service; Terraform fmt and validate; and a Docker build.
- `deploy.yml` runs after CI passes on `main` and calls `scripts/deploy.sh`.
