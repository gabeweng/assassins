# Slack MVP: implementation, security, and verification

## Scope and topic choice

This implements the approved full Slack MVP in the uploaded Assassins Django project: Socket Mode with the existing Docker/ECS architecture. The two writeup topics extended are **Topic 2: Docker/Dockerfile** and **Topic 4: ECS + Fargate**. The other existing topics remain in `WRITEUP.md`; supporting Terraform and CI changes make the two selected implementations deployable and verifiable.

Use [Slack-MVP-Windows-Guide.md](Slack-MVP-Windows-Guide.md) for the complete installation and demonstration procedure. This document records the behavior and the reasons behind it. Report creation and host adjudication use the existing web application. The MVP has no report modal, Discord adapter, added HTTPS infrastructure, Redis, Celery, AI dependency, or new cloud service.

## Feature-to-code map

| Feature | Implemented behavior | Main code |
| --- | --- | --- |
| Account linking | A game's host issues a random, one-use, ten-minute code. Slack redeems it for a stable workspace/user ID. PIN epoch changes and explicit revocation invalidate the link. | `app/game/chat/identity.py`, `web.py`, `app/game/templates/game/host_slack.html` |
| Private briefing | `/assassins me [GAME]` reads current player, game, round, assignment, and quota state. Confirmed kills and open reports are separate. Targets appear only during an eligible, non-overdue active round. | `chat/application.py`, `selectors.py`, `renderers.py` |
| Assignment notices | A DM says the assignment changed and asks the player to request a fresh briefing. It does not store an old target name for delayed delivery. Multiple changes coalesce into one current notice. | `chat/projection.py`, `delivery.py` |
| Victim actions | Clean pending reports get DM Confirm/Dispute buttons bound to the linked victim and a random delivery nonce. Actions use a Slack-only authorization wrapper around the original game mutations; website adjudication is unchanged. | `chat/application.py`, `game/services.py:respond_as_player` |
| Card reconciliation | Web, timer, and Slack resolutions refresh the existing Slack card when its channel/timestamp are known. Flagged/disputed/resolved cards lose their victim action buttons. | `chat/projection.py`, `delivery.py`, `renderers.py` |
| Quota reminders | One reminder per player, round, and deadline version inside the last 30 minutes, while alive and below the confirmed-kill quota. | `chat/projection.py:schedule_game` |
| Report reminders | One reminder inside the last five minutes before nominal auto-confirmation, for clean pending reports. Games whose total confirmation timeout is five minutes or less skip it. | `chat/projection.py:schedule_game` |
| Host review | A configured host channel gets authenticated web review links for flagged/disputed reports and an overdue-round summary when open reports delay closure. | `chat/projection.py`, `delivery.py`, `renderers.py` |
| Public round feed | Round starts, deadline changes, round completion, game completion, and reopening use an allowlisted public renderer and suppress obsolete transitions. | `chat/projection.py`, `selectors.py`, `renderers.py` |
| Player controls | `/assassins rules`, `status`, and `report` provide the corresponding information/link. Notifications can be muted/restored, and unlink requires a signed confirmation. | `chat/application.py` |
| Operations | Separate listener/sender processes, durable work, per-instance/release health, sanitized logs, host delivery status, role-scoped secrets, and verified ECS rollouts. | management commands, `compose.yaml`, `infra/`, workflows |

The global feature defaults to disabled. A host must also enable each game's integration. The deployment supports one configured Slack workspace and multiple games; a user linked to multiple games must specify a game ID when the selection would otherwise be ambiguous.

## Architecture and transaction boundaries

The same production image supplies four processes. PostgreSQL holds both the authoritative game state and the durable notification records.

```mermaid
flowchart TD
    Slack["Slack workspace"] <-->|"Socket Mode"| Listener["Slack listener"]
    Listener -->|"Authorized commands and receipts"| DB["PostgreSQL"]
    Web["Django web"] -->|"Game services and events"| DB
    Tick["Timer worker"] -->|"Due rules and reminders"| DB
    DB -->|"Committed events and delivery leases"| Notify["Notification worker"]
    Notify -->|"HTTPS messages and updates"| Slack
```

The listener initiates its Slack connection outbound. The diagram's bidirectional Socket Mode edge describes communication over that connection, not a new inbound HTTP endpoint. Browser traffic still follows the project's original web/ALB path.

### Incoming actions

The transport validates workspace, app identity where supplied/required, stable user ID, supported command/action, and DM message context. Slash responses are forced private. The application resolves the host-issued link, then uses the game lock before integration/link and report work. It rechecks the current player epoch and intended victim after acquiring the lock.

A receipt key binds a provider operation to its workspace and actor. Game mutation, receipt, and feedback intent commit together before a button is acknowledged. A repeated callback returns the durable outcome, and competing callbacks serialize on the game row. The self-unlink retry path can return its actor-bound receipt after its link has intentionally become inactive. Fresh actions still require an active authorized link. Unlinking invalidates unused codes for that player as well.

Database lock and statement limits reduce the time spent on a blocked action. The command also checks its elapsed budget before committing. An uncertain/failed button operation receives no false success ACK. These controls do not guarantee a hard end-to-end response time under every database or network condition. A Slack timeout can occur after a successful database commit; the persisted receipt makes a retry safe.

Private reads always load current identity and state. They do not replay a cached target from an earlier response. A private button ACK has no visible success text; report feedback is queued as a separate DM. The unlink confirmation explains that `/assassins me GAME` verifies the disconnected state.

### Event processing and sending

`GameEvent` remains the original append-only audit log. It is not repurposed as a mutable delivery queue, and it is not a complete event-sourced database rebuild mechanism. Current game tables decide what a user may see.

Each integration has a cursor over its own game's event sequence. The projector locks that game, creates or refreshes delivery intents, and advances the cursor in one transaction. A failure rolls back both. A per-game cursor avoids skipping another game's later commit because of global primary-key allocation order. Initial integration/link boundaries avoid replaying pre-link private events; explicit reconciliation supplies current open reports.

The sender claims a due row with `SELECT ... FOR UPDATE SKIP LOCKED`, records an expiring lease, and commits. Slack network calls happen outside database transactions. Completion checks the lease owner, so an old worker cannot overwrite a newer claimant. Refreshing a report card during delivery increments its revision while preserving the active lease; completion then schedules a current-state update.

Before delivery, the worker rechecks workspace, integration generation, identity epoch, preference, and relevant game/report/deadline state. It performs a second check after opening a new DM channel. Failed private delivery never falls back to a public channel. The public renderer receives only approved public fields, and text is escaped or represented as plain-text blocks to avoid unintended mentions/markup.

429 responses respect `Retry-After`; the singleton sender pauses that workspace and paces each channel. Transient errors use bounded backoff. Attempts are capped, including an expired last lease left by a crashed worker. Permanent failures remain visible in the host panel. Configuration failures persist a block so the queue does not repeatedly consume a broken token; after fixing configuration/restarting workers, an explicit host **Save settings** clears the block and retries matching current-generation failures. Current-state validation still suppresses obsolete work.

Delivery uses durable **at-least-once processing with bounded retries and visible failures**. A row can reach `FAILED` without Slack accepting it, so external acceptance is not guaranteed. Slack and PostgreSQL cannot share a transaction: if Slack accepts a message before the sender loses its response or crashes, a duplicate visible message can occur. Known message timestamps let later reconciliation update the existing card. Game mutations remain protected against replay.

## Preserve the website; authorize Slack at its own boundary

The original website's `player_respond`, `_confirm`, `remove_player`, and `auto_confirm_expired` behavior is restored. A pending flagged report can be confirmed/disputed through the website and can auto-confirm on its original timeout. The host retains the original competing-claim adjudication and player-removal behavior. The bot does not redefine those rules. Django admin and the player template are restored byte-for-byte from the original ZIP, including the original audit-log change/delete restrictions.

The added `respond_as_player()` function is now used only by Slack. It binds the report to the linked victim/game, rechecks the session epoch and current state, rejects inconsistent cross-game references, and allows Slack buttons only for clean pending reports. Confirmation also checks current victim state and competing applied claims. Original host/web/timer functions do not acquire these Slack-specific restrictions.

Keeping original admin editing requires defensive Slack reads. An admin can move a player without changing the session epoch, so old links and unused codes now also verify the player's current game. Slack snapshots suppress cross-game targets/winners, and report deliveries/actions reject cross-game killer, victim, or round references. These checks protect the bot without changing admin permissions or rewriting existing game data.

Two additive event emissions remain: `GAME_REOPENED` reconciles a reopened game, and `KILL_FLAGS_CHANGED` refreshes an earlier report card when a later claim flags it. These are the only changes to the original existing service functions; the new Slack response wrapper is separate. The original event schema and append-only trigger remain intact.

Direct admin edits still bypass the domain event stream, as they did originally. Existing Slack cards therefore may not refresh immediately after an arbitrary admin edit. Subsequent commands, pending deliveries, and button actions read current state. The normal host/player workflows emit events and update cards. No silent game-policy repair or bulk admin interception was added.

## Security boundaries and operational tradeoffs

| Boundary | Control and reason |
| --- | --- |
| Host to player link | Host ownership checks, random code, stored digest only, expiry, one use, rate-limited redemption, stable Slack IDs. Display-name guessing cannot establish a Slack link. |
| Browser code issuance | Login/host scope, normal Django CSRF protection, escaped templates, and `no-store` responses. The raw code is shown only in the issuing response. |
| Player to report | Linked victim, game, epoch, delivery nonce, current state, and known message context are checked together. Host adjudication stays behind web host authentication. |
| Workspace changes | Inbound and outbound code checks the configured workspace; an existing integration cannot silently be reassigned to a different workspace. |
| Notification backlog | Per-game cursors, per-link activation boundary, generation/deadline versions, current-state rendering, leases, and receipt deduplication. |
| Credentials | App token only in listener; bot token only in bot roles. Slack files are private runtime configuration and excluded from Git/images. The manifest has `commands`, `chat:write`, `im:write`; the app token has `connections:write`. |
| Container/runtime | Original non-root app image; additional capability dropping/init/restart policy scoped to the optional bot processes. Bot commands have schema gates, shutdown handling, and heartbeat checks tied to current instance/release. |
| AWS network/IAM | No worker ingress or ALB target, HTTPS plus RDS egress, exact S3-object permissions on role-specific execution IAM, no application AWS API permissions. |
| Logs/diagnostics | SDK payload tracing disabled, sanitized provider error categories, internal delivery/game IDs and timings. Host diagnostics omit raw private messages, codes, and tokens. |
| Deployment | Original frozen dependencies and digest-based ECS release workflow; automatic privileged deployment checks trusted CI origin. Added task revision/image/bot health verification runs only for Slack-enabled deployments. |

There are deliberate limits:

- The inherited website permits name-only login before a PIN is claimed. Set each player's PIN before issuing the Slack code. Code issuance does not enforce this prerequisite; Slack cannot secure an unclaimed web identity. Changing/resetting the PIN invalidates the previous Slack epoch.
- Revocation prevents subsequent authorized reads/actions and suppresses queued deliveries when rechecked. It cannot retract previously delivered content, and a provider call already in flight can complete after revocation. The worker avoids holding game locks during network I/O.
- Local Docker retains the original host/LAN web and database port mappings and development settings. `WEB_BIND_HOST=127.0.0.1` can restrict web locally; PostgreSQL can be restricted in a local Compose override. The original AWS browser endpoint is HTTP. Socket Mode protects its own connection and does not add browser TLS.
- Slack token values are outside Terraform state. The original Django/database secrets are still managed by the existing Terraform/S3 design; protect that state and its bucket. Docker administrators can inspect runtime environment variables.
- One sender and stop-before-start ECS bot rollouts simplify pacing and reduce connection overlap. They permit a brief chat pause. Do not run the same Slack app against independent local/cloud databases simultaneously.
- Python/uv base image tags remain upstream tags. Application dependencies are locked and deployed ECS images use a digest, but byte-identical rebuilds after upstream tag changes are not promised.
- Delivery/card mappings remain while a game exists so later report reversals can reconcile old cards. Used/expired codes, receipts, throttle windows, and old heartbeats have bounded cleanup. Purging a game removes its related chat records through database cascades.

## Command presentation

Replies use native Block Kit headers, plain-text sections, grouped bullets, paragraph breaks, and status emojis. `/assassins help` separates connecting, game commands, and notification preferences. `/assassins me` separates game/player state, target, confirmed-versus-pending progress, and deadline. Private command replies include a small visibility footer. Rules and report links retain the existing website action; unlink retains its signed value and native confirmation dialog.

Variable game/player text remains `plain_text`; fallback text escapes Slack markup delimiters and preserves paragraph breaks for notifications/screen readers. Header text is capped at 150 characters and sections stay below Slack's 3,000-character limit. No new scope, API method, external image, or user data is required. See Slack's [header](https://docs.slack.dev/reference/block-kit/blocks/header-block/) and [section](https://docs.slack.dev/reference/block-kit/blocks/section-block/) contracts.

Flagged pending report cards accurately show the original auto-confirmation schedule when the game is active, while withholding Slack Confirm/Dispute buttons. Disputed cards explain that they do not auto-confirm. Existing historical messages are not bulk rewritten; new replies and subsequent event-driven updates use the new style.

## Verification record

Development verification uses Python 3.13 and real PostgreSQL 16, including separate connections for the duplicate-callback race. Slack API calls are simulated; no credentials or messages are needed for the automated suite.

The tests include the unchanged original game suite, restored website-policy regression cases, admin-edit/Slack-isolation checks, provider-free transport/rendering/listener tests, database-backed end-to-end chat tests, and host/process operations tests. Coverage includes code expiry/replay, tenant/recipient isolation, CSRF/cache policy, stale card/reminder suppression, projector rollback, actual concurrent callbacks, lease/revision fencing, provider rate limits, retry exhaustion, configuration recovery, and per-instance/release health.

The final delivery's verification result is recorded alongside the changed-file inventory. Commands for repeating the checks are:

```powershell
docker compose --profile test run --build --rm tests
docker compose --profile test run --rm tests python -m ruff check .
docker compose --profile test run --rm tests python -m ruff format --check .
docker compose --profile test run --rm tests python manage.py makemigrations --check --dry-run
```

See [the compatibility report](Slack-MVP-Compatibility.md) for verification of this exact revision. Automated tests use real PostgreSQL and fake Slack transport. Docker Desktop, PowerShell, visual rendering in the user's live Slack workspace, AWS deployment, and the GitHub workflow need their documented runtime checks. The user reported that the preceding Slack version works; that does not by itself verify this update's live Slack/ECS behavior.

For the rubric, attach observed results from your environment: a passing Docker test run, four healthy running application roles, a private briefing, victim confirmation/dispute and updated cards, a public round message with no private target, sender stop/recovery, and the ECS rollout receipt showing the requested new release. Explain the choice and tradeoff beside each screenshot; simply naming a technology does not explain how it was used.

## Primary references used for platform behavior

- [Slack Socket Mode](https://docs.slack.dev/apis/events-api/using-socket-mode/) — outbound connection and envelope acknowledgements.
- [Slack slash commands](https://docs.slack.dev/interactivity/implementing-slash-commands/) — acknowledgement timing and response visibility.
- [Slack Python SDK Socket Mode](https://docs.slack.dev/tools/python-slack-sdk/socket-mode/) — listener/client lifecycle.
- [Slack conversations.open](https://docs.slack.dev/reference/methods/conversations.open/) and [chat.postMessage](https://docs.slack.dev/reference/methods/chat.postMessage/) — explicit DM channels and outbound delivery.
- [Slack rate limits](https://docs.slack.dev/apis/web-api/rate-limits/) — provider backoff behavior.
- [ECS environment files](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/use-environment-file.html) — private S3 files and execution-role access.
- [ECS deployment circuit breaker](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/deployment-circuit-breaker.html) — why stable service status must also be checked against the requested release.

These references support platform contracts; the source files and tests are the evidence for this project's implementation.

## Follow-up compatibility review

See [Slack-MVP-Compatibility.md](Slack-MVP-Compatibility.md) for the current preservation changes, original-source comparison, executed checks, and remaining runtime limits. It supersedes the earlier compatibility note that described global game/admin restrictions.
