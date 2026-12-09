# Project Writeup

## Topic 1: Terraform

Terraform supports reproducibility since it helps you recreate the same infrastructure multiple times. Without it, you would need to click through the AWS console or write a custom script to create the VPC, RDS, ECS, ALB, IAM roles and S3, remembering/checking what you already did and what you still need to do in order to reproduce a setup. It would be very procedural and thus is error-prone.

## Topic 2: Docker/Dockerfile

Docker supports reproducibility and portability. Without it, you'd have to install Python, uv, and the dependencies by hand on a server by running a bunch of commands, having to match whatever server type you happen to have. You would have to customize the commands to whatever machine that you need, and machine differences could mean the same commands might just not work. Or you might not remember all the commands or apply them correctly.

### Slack MVP implementation: one image, four process roles

The Slack extension develops this existing topic. `Dockerfile` builds the Django app and the Slack SDK from `app/uv.lock` with `uv sync --frozen`. Its build stage collects static files. The final `runtime` stage runs as UID 1000, uses production dependencies, and starts Gunicorn only after successful migrations. A separate `test` target installs development dependencies, so Windows users can run the real test suite without installing Python or pytest on their host.

`compose.yaml` runs this one runtime image with four entrypoints: web serves the UI, tick advances game timers and inserts reminders, `slack_listener` receives Socket Mode envelopes, and `notify` projects committed events and sends messages. Slack is an optional Compose profile. The fake profile runs the sender without a Slack connection, and the test profile builds the test stage. This division gives each process its own logs, restart policy, and lifecycle while preserving one set of models and game rules.

Separate roles matter because a provider outage should not stop a round or undo an accepted report. Web/tick perform database work without Slack network calls. The sender claims durable delivery rows, commits the lease, calls Slack, and records the outcome. It rechecks identity, game state, deadline, and integration generation before delivery. The listener stores action receipts atomically with a game mutation; replayed buttons cannot repeat that mutation. This is application behavior made operable by the container roles, rather than four independent implementations of the game.

Security settings have a concrete purpose. The original app image already runs without root. Additional dropped capabilities, no-new-privileges, init, restart, and shutdown settings are scoped to the optional Slack containers. Web/PostgreSQL retain their original host/LAN port bindings; the README describes optional local restrictions. `.dockerignore` excludes local environment files and development artifacts. Compose supplies the app token only to the listener and the bot token only to the two bot roles; web/tick receive neither. The checked-in `.env.slack.example` contains placeholders. Docker administrator access can still inspect runtime environments, so these controls do not make tokens inaccessible to a machine administrator.

The two bot commands wait until the database has the migrations required by their image. This prevents their ECS/Compose startup race against the chat tables. The original web command still uses `exec` for Gunicorn, and tick retains its original command and Compose web-health dependency. Bot containers enable an init process and handle shutdown signals. PostgreSQL lives in a named local volume, so replacing a container does not discard the delivery queue.

**Compatibility choice:** the original website's report rules, admin editing, and shared web/timer operational policies are preserved. Bot-specific authorization, connection timeouts, and process hardening stay at the Slack boundary. This keeps the project's original workflows usable while adding independently supervised chat roles. See [the compatibility report](docs/Slack-MVP-Compatibility.md) for source comparisons and executed regression tests.

**Why these decisions:** one image avoids dependency/schema drift between the game and bot, a frozen dependency graph makes application dependencies reproducible, profiles keep the original web-only workflow useful, and a dedicated test stage makes the Windows verification steps concrete. Separate containers allow the sender to be stopped and restarted independently for a recovery demonstration. We retained Python/uv base-image tags; byte-for-byte rebuild reproducibility across upstream tag changes is not claimed. ECS records the digest of the built release.

**Evidence and verification:** the relevant files are `Dockerfile`, `compose.yaml`, `.dockerignore`, `app/pyproject.toml`, `app/uv.lock`, and the management commands in `app/game/management/commands/`. The [Windows guide](docs/Slack-MVP-Windows-Guide.md) provides exact commands to build both targets, run pytest, check worker health, pause/restart notify, and observe eligible messages recovering. The [implementation record](docs/Slack-MVP-Implementation.md) separates checks executed during development from Docker, Windows, and live Slack checks still to run. Capture `docker compose ps`, a passing test result, sanitized worker logs, and a restart demonstration for the final submission.

## Topic 3: CI/CD with GitHub Actions

This helps support Reproducibility. Without it, one person would have to deploy with `terraform apply` from a device, while also remembering to always lint, run migration, run tests, and making sure nothing goes wrong with the Terraform apply. You could forget to do any of these, meaning there could be an outdated or broken version of the app that is deployed.

## Topic 4: ECS + Fargate

This helps support reproducibility. Without it, you could run a container on EC2, running it with SSH and dealing with crashed processes manually. Alternatively one could use EKS.

### Slack MVP implementation: supervised outbound workers

The second and final topic expanded for the bot is ECS/Fargate. In `infra/ecs.tf`, `chat_enabled` adds two desired-count-one services, `slack_listener` and `notify`, using the same immutable image digest as web/tick. Their commands are the same commands used locally. They have separate CloudWatch streams and container health checks. Disabling chat preserves the original web/timer service policies and does not create bot services, IAM roles, or networking resources.

Socket Mode was chosen because the listener initiates an outbound WebSocket connection. `infra/network.tf` gives only the optional Slack workers a security group with no inbound rules, HTTPS egress, and PostgreSQL egress to the database security group. The original web/tick security-group attachment is preserved. The bot adds no load-balancer target or public callback route. The project's existing public-subnet/public-IP choice supplies outbound connectivity without adding a NAT gateway; no inbound worker rule is created. The existing browser ALB remains HTTP, so Socket Mode does not solve the website's separate HTTPS limitation.

Each bot worker writes a heartbeat keyed by role and container instance, with its release identifier. `chat_health` requires the caller's own fresh, connected heartbeat for that release. A healthy old task therefore cannot make a new broken task pass. Both commands check configuration and schema readiness, and real Slack startup verifies the bot belongs to the configured workspace. ECS can replace a failed process without relying on `/healthz` to detect a bot failure; `/healthz` still covers the web/database path.

Bot deployments use minimum healthy percentage 0 and maximum 100. With one desired task, ECS stops the old task before replacing it. This favors simple rate limiting and one active sender over uninterrupted chat delivery. PostgreSQL receipts prevent duplicate game actions; leases allow unfinished notification work to recover. If Slack accepts a new message but the process dies before storing its timestamp, a duplicate visible notification remains possible. The implementation promises durable retries and idempotent game mutations, not exactly-once external message delivery.

The listener and sender have distinct execution IAM roles. Each can read the base application environment file and its exact role-specific private S3 object. Only the listener file includes the app-level token. Slack token files are uploaded outside Terraform; only object ARNs and a non-secret revision enter task definitions/state. The application task role itself has no AWS API permissions. A new object key and revision trigger fresh tasks for token rotation. This respects the existing class-account restrictions without placing Slack token values in Terraform configuration. The original database/application secrets remain Terraform-managed, so state access still needs protection.

The supporting CI/deploy edits make this ECS implementation reviewable without adding another writeup topic. CI checks tests, migration drift, Terraform configuration, and both Docker targets. Automatic deployment accepts a successful trusted-main push, checks out the exact tested commit, and applies Terraform. For Slack-enabled deployments, the added verifier checks requested task-definition ARNs, actual running image digests, bot health, and web/database health. Web-only deployments retain their original completion behavior, and manual dispatch retains the original repository-branch choice. A circuit-breaker rollback can leave a service stable on an older revision; verifying the requested revision prevents reporting that as a successful new deployment.

**Evidence and verification:** inspect `infra/ecs.tf`, `infra/network.tf`, `infra/image.tf`, `infra/variables.tf`, `infra/outputs.tf`, `.github/workflows/deploy.yml`, and the worker runtime commands. The Windows guide includes secret-file upload, optional deployment, health checks, token rotation, and rollback cautions. For the final demo, retain a successful rollout summary, healthy new task revisions, the absence of worker inbound rules, and a recovered queue after a worker restart. No AWS deployment or live Slack connection was performed while preparing this implementation; use the documented checks to collect that operational evidence in the team's environment.

## Topic 5: CloudWatch Logs

CloudWatch helps with observability since it provides logging functionality. Without it, you'd either SSH into containers to read their logs, which may not be persistent if the container is replaced, or you'd set up another logging service like Prometheus/Grafana, which would work well but are also more to setup compared to this which comes with Fargate.

# Topic 6: ALB + Health Checks

The ALB checking the health route supports observability. Without it, a user would have to notice when a process crashes.
