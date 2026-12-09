# Assassins

A web app for running a game of Assassins. The host sets up the game and resolves disputes, players log in to see their target and report kills, and anyone can watch the live list of who's still alive. Built with Django + HTMX, and it runs on AWS ECS Fargate with RDS Postgres, provisioned by Terraform. An optional Slack bot integrates with the game using Slack Socket Mode.

## Features

- **Host:** create a game, add players, start it (each player gets one target in a random ring), confirm or reject flagged and disputed kills, reverse any kill, remove players, reset a player's PIN.
- **Players:** log in with their name and an optional PIN, see their target, report kills, confirm or dispute kills reported on them.
- **Inheritance:** when a player is killed or removed, whoever was hunting them takes over their target.
- **Auto-confirm:** a reported kill confirms itself after 30 minutes unless the victim disputes it.
- **Public list:** anyone can see who's alive, pending and dead; it refreshes every 10 seconds.
- **Audit log:** every action is recorded in an append-only event log.
- **Rounds and quotas:** timed rounds, intermissions, kill quotas, and host-adjustable deadlines.
- **Slack:** private player briefings, assignment notifications, kill confirmation/dispute buttons, reminders, round announcements, and host review links.
- TODO: protected times and places
- TODO: photo evidence
- TODO: HTTPS on a custom domain

## Run locally

```bash
docker compose up -d --build                     # web on :8000, tick loop, Postgres on :5432
docker compose exec web python manage.py seed    # optional: creates a new demo game; prints login URLs
cd app && uv run pytest -q                       # tests (uses the Compose Postgres)
```

Seeded host login: `host` / `host-password` (local only). Open <http://localhost:8000/login/>.

Slack is optional and disabled by default. No Slack credentials are needed to run the web app.

### Run with Slack

1. Create a Slack app using [deploy/slack-app-manifest.yaml](deploy/slack-app-manifest.yaml) at <https://api.slack.com/apps>.
2. Install the app in your workspace and obtain its bot token (`xoxb-...`). Generate an app-level token (`xapp-...`) with the `connections:write` scope for Socket Mode.
3. Copy `.env.slack.example` to `.env.slack` and fill in the workspace/app IDs and both tokens. Ensure `CHAT_ENABLED=1` and set `PUBLIC_BASE_URL` to the website URL accessible to your players. Do not commit `.env.slack` or any tokens.

   ```powershell
   Copy-Item .env.slack.example .env.slack
   notepad .env.slack
   ```

4. From the project root, start the web app and Slack services:

   ```bash
   docker compose --env-file .env.slack --profile slack up -d --build --wait --wait-timeout 240
   docker compose --env-file .env.slack --profile slack exec web python manage.py seed  # optional: new demo game
   ```

5. Log in as the host, open the game's **Slack** page, and enable the integration. Enter the public announcement channel ID and a host-only review channel ID, and invite the app to both channels.
6. Have players set their PINs before linking. Generate a one-use linking code for each player and share it privately. Players run `/assassins link GAME CODE` in Slack.

Socket Mode does not require a public callback URL or tunnel. Use a reachable LAN IP or deployed website URL for `PUBLIC_BASE_URL` if players are on other devices; `localhost` only works on the host computer.

For more detailed setup instructions, see the [Slack MVP run guide](docs/Slack-MVP-Windows-Guide.md).

#### Slack commands

| Command | Description |
| --- | --- |
| `/assassins help` | Show available commands. |
| `/assassins link GAME CODE` | Link a player to their Slack account. |
| `/assassins me [GAME]` | View your current target, round deadline, and quota progress privately. |
| `/assassins status [GAME]` | View the game standings. |
| `/assassins rules [GAME]` | View the game rules. |
| `/assassins report [GAME]` | Open the web kill-report form. |
| `/assassins notifications on\|off GAME` | Enable or mute private notifications. |
| `/assassins unlink [GAME]` | Revoke your Slack link after confirmation. |

Specify the game ID if you are linked to multiple games. Eligible victims can confirm or dispute a kill using buttons in Slack.

#### Disable Slack

Set `CHAT_ENABLED=0` in `.env.slack` (clear any shell override), then run:

```bash
docker compose --env-file .env.slack --profile slack stop slack_listener notify
docker compose --env-file .env.slack up -d --build --wait --wait-timeout 180 db web tick
```

The web app and existing game data are preserved.

## Deploy to AWS

```bash
export AWS_PROFILE=cis1912
terraform -chdir=infra/bootstrap init && terraform -chdir=infra/bootstrap apply   # once: state bucket
terraform -chdir=infra init && terraform -chdir=infra apply                       # build, push, deploy
```

`terraform apply` is the whole deploy. It builds the image (Docker must be running), pushes it to ECR, and rolls out ECS when the code changed. Migrations run when the web container starts. Run the same `apply` again to ship new code.

Pushing to `main` does this automatically: CI (`.github/workflows/ci.yml`) runs lint, tests and a Docker build, and if it passes, `.github/workflows/deploy.yml` runs `terraform apply`. It needs repo secrets `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` (also `AWS_SESSION_TOKEN` for temporary credentials).

### Deploy with Slack

Slack is disabled by default (`chat_enabled=false`). To enable it on AWS, configure the Slack Terraform variables and upload the two role-specific private S3 environment files as described in the deployment section of the [Slack MVP run guide](docs/Slack-MVP-Windows-Guide.md). Set `chat_enabled=true` and configure the Slack repository variables for automated deployment. Review `terraform plan` before applying. Keep Slack tokens out of Git and Terraform state.

## Tear down

`terraform destroy` can't delete IAM roles in the class account, so delete them from the CLI afterwards. If Slack was enabled, also include `assassins-slack_listener-execution` and `assassins-notify-execution` in the role list below.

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
app/            Django project (game logic in app/game/services.py)
app/game/chat/  Slack integration
deploy/         Slack app manifest
docs/           Slack setup guide
infra/          Terraform for AWS (infra/bootstrap creates the state bucket)
.github/        CI and deploy workflows
```
