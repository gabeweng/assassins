# Slack MVP: complete Windows run and deployment guide

This guide runs the supplied Django game and Slack MVP from Windows PowerShell using Docker Desktop **Linux containers**. The bot receives commands and button interactions through **Slack Socket Mode**. It adds two long-running processes to the existing web and clock processes, all from the same production image.

The two coursework topics extended by this feature are **Docker** and **ECS/Fargate**. Terraform, the existing CI pipeline, IAM, and CloudWatch support those two topics. There is no additional queue service, public Slack callback endpoint, or Discord implementation.

## 1. What you will be running

| Process | Responsibility | Slack credentials available to it |
|---|---|---|
| `web` | Website, host configuration, linking-code issuance, database migrations | None |
| `tick` | Existing timed game rules and reminder scheduling | None |
| `slack_listener` | Outbound Socket Mode connection; authorized commands and button actions | App-level token and bot token |
| `notify` | Durable notification delivery, retries, report-card updates | Bot token only |
| `db` | Local PostgreSQL and durable delivery state | None |

The full MVP includes private mission briefings, assignment-change notices, victim Confirm/Dispute cards, quota and pending-report reminders, host review links, and public round messages. `/assassins report` opens the existing website reporting flow. There is no Slack report modal.

Socket Mode needs outbound access to Slack over port 443, so local development needs no tunnel, public IP, or Slack Request URL. Slack documents the WebSocket setup and separate app-level token in its [Socket Mode guide](https://docs.slack.dev/apis/events-api/using-socket-mode/).

## 2. Put the changed files in the project

### 2.1 Updating the working Slack MVP

If Slack already works, keep the same project directory and `.env.slack`. Apply `Assassins-Slack-MVP-Preservation-Patch.zip` over the previously delivered **revised Slack MVP**, not over the unmodified original repository. This patch restores original website/DevOps behavior and improves replies. It adds no migration, dependency, Slack permission, or token requirement.

Back up the checkout and database using the README's upgrade steps. In PowerShell inside your existing project root:

```powershell
docker compose --env-file .env.slack --profile slack stop slack_listener notify web tick
Expand-Archive "$env:USERPROFILE\Downloads\Assassins-Slack-MVP-Preservation-Patch.zip" -DestinationPath . -Force
docker compose --profile test run --build --rm tests
if ($LASTEXITCODE -ne 0) { throw 'Tests failed; review the output before restarting.' }
docker compose --env-file .env.slack --profile slack up -d --build --wait --wait-timeout 240
docker compose --env-file .env.slack --profile slack ps
Invoke-RestMethod http://localhost:8000/healthz
```

Review any local edits before overwriting matching files. Keep the Compose project name and `pgdata` volume. Do not run `down -v`, reseed an existing game, or overwrite your token file with the example. Run `/assassins help` and `/assassins me GAME` to see the new formatting, and try one report button in a disposable game. Existing links remain unless an admin moved the linked player to a different game; that case requires a new link. Historical Slack messages are not bulk rewritten; subsequent replies and event-driven card updates use the new style.

### 2.2 Starting from the full project

For a new working copy or the unmodified original repository, use `Assassins-Slack-MVP-Preserved-Project.zip`. It contains the complete project, including all earlier Slack additions. The preservation patch alone does not contain the full initial Slack implementation.

For a new working copy, put the full ZIP in Downloads and run:

```powershell
New-Item -ItemType Directory -Force C:\Projects | Out-Null
Expand-Archive "$env:USERPROFILE\Downloads\Assassins-Slack-MVP-Preserved-Project.zip" -DestinationPath C:\Projects
Set-Location C:\Projects\assassins-main
Get-Item .\Dockerfile, .\compose.yaml, .\app\manage.py, .\deploy\slack-app-manifest.yaml
```

This creates `C:\Projects\assassins-main`. Choose an empty destination if that folder already exists. Existing installations should use section 2.1 so their directory/project name stays the same. The patch has no enclosing project directory; the full ZIP does. `SLACK-MVP-CHANGED-FILES.md` lists the patch destinations and remaining differences from the original. Neither archive contains real Slack credentials.

If manually merging into an existing teammate checkout, back it up, compare the full project's `assassins-main` contents with your checkout, and copy selected files while preserving their relative paths. Include the earlier Slack migrations, dependency lock, templates, and workflow files. Do not copy only the Python modules. Files you changed locally need a merge rather than blind replacement.

The remaining commands assume the repository root: the folder containing `Dockerfile`, `compose.yaml`, and `app`. Replace example paths with your actual path. A folder containing another nested `assassins-main` usually means you are one directory above the root.

## 3. Install and check Docker Desktop

Install a currently supported Docker Desktop for Windows release following the official [Windows installation instructions](https://docs.docker.com/desktop/setup/install/windows-install/). Use its WSL 2 backend and Linux containers. If WSL is missing, install/update it as directed there, restart Windows when requested, then start Docker Desktop.

You do not need to install Python, PostgreSQL, `uv`, or GNU Make on Windows for this guide. Docker builds and runs them.

In a new PowerShell window, verify:

```powershell
wsl --version
docker version
docker compose version
docker info --format '{{.OSType}}'
```

The final command must print `linux`. `docker version` must show both a client and a server. If it only shows a client or a named-pipe connection error, wait for Docker Desktop to finish starting. If it reports Windows containers, switch Docker Desktop to Linux containers.

## 4. Run the tests before adding Slack credentials

The dedicated Docker `test` target contains development tools. The production image deliberately excludes pytest and Ruff.

```powershell
docker compose --profile test run --build --rm tests
docker compose --profile test run --rm tests python -m ruff check .
docker compose --profile test run --rm tests python -m ruff format --check .
docker compose --profile test run --rm tests python manage.py makemigrations --check --dry-run
```

The first command starts the local database if needed, builds the test image, and runs the complete test suite against a separate Django test database. These tests exercise the bot's fake transport and simulated Socket Mode commands/buttons without contacting Slack. The PostgreSQL data volume persists between runs.

For website-only use, the default remains:

```powershell
docker compose up -d --build --wait --wait-timeout 180
Invoke-RestMethod http://localhost:8000/healthz
```

The health response should contain `ok: true`. Compose's `--wait` waits for services to become running or healthy; see the [Compose up reference](https://docs.docker.com/reference/cli/docker/compose/up/).

## 5. Create the Slack app

Use a workspace where you can install a development app. If your workspace requires app approval, its administrator must approve installation before a real-workspace test can proceed.

1. Open [Your Apps](https://api.slack.com/apps) and create a new app **from an app manifest**. Select the workspace you will use for this game.
2. Choose YAML and paste the contents of `deploy\slack-app-manifest.yaml`. Review the manifest and create the app. Slack's [manifest reference](https://docs.slack.dev/reference/app-manifest/) explains this configuration.
3. Under **Socket Mode**, verify Socket Mode is enabled. Under **Interactivity & Shortcuts**, verify interactivity is enabled. The manifest configures both.
4. Under **OAuth & Permissions**, verify the bot scopes are exactly `commands`, `chat:write`, and `im:write`. Install the app to the workspace and approve those permissions. Copy the **Bot User OAuth Token**, which starts with `xoxb-`, into your local configuration in the next section.
5. Under **Basic Information**, find the App ID, which starts with `A`. In **App-Level Tokens**, generate a token named something recognizable, such as `assassins-socket-local`, with the `connections:write` scope. Its value starts with `xapp-`. This app-level scope is separate from the three bot scopes.
6. Record the workspace ID. Opening the workspace in Slack's browser client normally gives a URL containing `/client/T.../`; the `T...` component is the workspace ID. Use the workspace where this app was installed.
7. Create or choose a game announcement channel and a private host-review channel. Invite the Assassins app to both. In each channel's details, copy the channel ID. Use the actual IDs, such as a `C...` ID, rather than channel names or invitation links.

The app has one slash command: `/assassins`. It does not subscribe to ordinary channel messages. No Request URL or signing secret is required for this Socket Mode implementation. If you later change bot scopes, reinstall the app so the installed token receives those permissions.

## 6. Configure local credentials and start the full MVP

Create the local environment file:

```powershell
Copy-Item .\.env.slack.example .\.env.slack
notepad .\.env.slack
```

Replace every placeholder with values from your Slack app. Use unquoted `KEY=value` lines:

```dotenv
CHAT_ENABLED=1
CHAT_TRANSPORT=slack
SLACK_APP_ID=A_YOUR_ACTUAL_APP_ID
SLACK_TEAM_ID=T_YOUR_ACTUAL_WORKSPACE_ID
SLACK_APP_TOKEN=xapp-YOUR_ACTUAL_APP_LEVEL_TOKEN
SLACK_BOT_TOKEN=xoxb-YOUR_ACTUAL_BOT_TOKEN
PUBLIC_BASE_URL=http://localhost:8000
RELEASE_ID=local
```

The example underscores above are explanatory placeholders; actual Slack IDs consist of the leading letter and the remaining ID characters. Save the file before continuing.

`.env.slack` is ignored by Git and excluded from the image build. Compose reads it for interpolation and injects only the variables explicitly assigned to each service. Web and tick never receive either Slack token, and notify never receives the app-level token. Anyone with Docker administrator access can inspect container environments, so keep local machine access restricted. Do not publish an expanded `docker compose config` or `docker inspect` dump: those can contain the tokens.

Start all roles:

```powershell
docker compose --env-file .env.slack --profile slack config --quiet
docker compose --env-file .env.slack --profile slack up -d --build --wait --wait-timeout 240
docker compose --env-file .env.slack --profile slack ps
Invoke-RestMethod http://localhost:8000/healthz
```

Expect `db`, `web`, `slack_listener`, and `notify` to be healthy; `tick` should be running. The listener must connect to the configured workspace before its heartbeat health check passes.

Inspect safe application logs if startup fails:

```powershell
docker compose --env-file .env.slack --profile slack logs --tail 100 web slack_listener notify
```

Web runs migrations before Gunicorn starts. Compose starts tick after web is healthy, preserving the original dependency; listener and notify also check schema readiness in their own commands. Tick's ECS startup command is restored to the original `tick --loop 60`. Do not start an old image against a newer, incompatible schema to force an unhealthy deployment through.

Local web and PostgreSQL port mappings now match the original project's host/LAN reachability. The web optionally accepts `WEB_BIND_HOST=127.0.0.1` to restrict its binding. See the [README network section](../README.md#local-network-behavior-and-lan-demos) for both port defaults and local restrictions. Slack commands use the outbound connection, but `http://localhost:8000` in a Slack link refers to the computer of whoever opens that link. For a shared demonstration, use the actual LAN/AWS origin in `PUBLIC_BASE_URL`.

## 7. Create a game and link players

For a quick local sample:

```powershell
docker compose --env-file .env.slack --profile slack exec web python manage.py seed
```

This creates a new started demo game each time you run it. It prints the game ID and login URLs. On a fresh local database, the seeded host credentials are `host` / `host-password`. These are local demonstration credentials. The optional AWS steps require a host account provisioned through your team's existing authorized administration procedure; they do not copy this local account into RDS.

Open `http://localhost:8000/login/`, sign in as the host, and select your game. You can also create a fresh game from `/host/`, add players, change game settings, and start its first round.

For each real test player:

1. Have the player open `/g/GAME/login`, choose their name, and **set their player PIN before linking Slack**. Setting or resetting a PIN invalidates previous player sessions and Slack identity links.
2. As the game host, open `/host/games/GAME/slack/` on the website, replacing `GAME` with the numeric game ID.
3. Enable the game's Slack integration and save the public announcement and host-review channel IDs. The configured workspace comes from `SLACK_TEAM_ID`.
4. Generate a linking code for the intended player. The code is displayed once, is single-use, and expires after ten minutes. Give it privately to that player.
5. That player runs `/assassins link GAME CODE` in Slack, using their own account and the exact game ID and code. The reply should confirm the link. The player should receive a private welcome/briefing notice and any relevant current report card.
6. Run `/assassins me GAME` from the same Slack account. Confirm its player identity, current target when eligible, round deadline, confirmed quota progress, and pending reports.

One Slack account represents one player in a given game. Use two different Slack accounts for a real victim-action demonstration. Never distribute linking codes in the public game channel. The host page supports revocation; a revoked or PIN-invalidated link needs a fresh host-issued code.

The seeded game already started before the integration was enabled. Old round announcements are not replayed as a backlog. To demonstrate a new public round announcement, enable the integration on a fresh game before starting it, or advance the sample game through a new round.

## 8. Player commands and expected behavior

Replace `GAME` with your game's numeric ID. Brackets indicate an optional argument and should not be typed.

| Command | Result |
|---|---|
| `/assassins help` | Usage guidance. |
| `/assassins link GAME CODE` | Redeems the host-issued code and enables private notifications. |
| `/assassins me [GAME]` | Private current mission briefing. A target appears only while the player and round are eligible. |
| `/assassins status [GAME]` | Private summary of public game status. |
| `/assassins rules [GAME]` | Rules and game link. |
| `/assassins report [GAME]` | Link to the existing player website for reporting. |
| `/assassins notifications off GAME` | Stops future private notifications for this game; the identity link remains. |
| `/assassins notifications on GAME` | Restores private notifications and reconciles relevant current state. |
| `/assassins unlink [GAME]` | Asks for confirmation before revoking this Slack identity link. |

When a user has links to multiple enabled games, specify the game ID. Command replies are private to the caller and use headings, grouped bullets, blank lines, status emojis, and a private-response footer. Assignment-change messages ask the player to fetch a current briefing instead of storing an old target name for delayed delivery. Public messages use a separate public-data renderer.

Confirm and Dispute appear on a victim's DM card for an eligible clean pending report. For flagged/disputed reports, Slack removes those buttons and links to the existing website. **The website retains its original policy:** a flagged pending report can still be answered there and auto-confirms after its timeout while the game is active; a disputed report does not auto-confirm. Slack displays that distinction instead of claiming flags stop the timer. The current database state and linked victim identity decide whether a Slack action is accepted; an old button cannot override a newer state.

Django admin remains editable as originally designed. Direct admin changes do not automatically emit the game events used for proactive Slack card refreshes. The normal host/player routes do emit them. Slack rechecks current state for commands, deliveries, and actions, including the player's game membership after an admin move.

## 9. Full MVP smoke test

Use a disposable game for this walkthrough. For a compact two-person demonstration, create a fresh game with two players and link each to a separate Slack account. With two players they are each other's target. Set their PINs before linking, configure Slack before starting, and choose a first-round deadline about 20 minutes ahead so the quota-reminder window is easy to observe.

1. **Start and briefing.** Start the game from the host website. Check the public channel for a round announcement and both player DMs for assignment notices. Run `/assassins me GAME` from each account and verify the target and deadline.
2. **Quota reminder.** Keep the quota at one and neither player credited with a confirmed kill. Tick runs once per minute. With the deadline inside 30 minutes, eligible players should receive one reminder for that deadline version. Repeated tick runs should not send the same reminder repeatedly.
3. **Report reminder.** In the host settings, set auto-confirmation to **six minutes** before creating the test report. The seeded game uses five minutes, which intentionally skips the five-minute reminder. Have player A use `/assassins report GAME`, sign in to the website if needed, and report the current target B with a current occurrence time. B should receive a report card. If the report stays clean and pending, the five-minutes-remaining reminder becomes eligible roughly one minute after submission.
4. **Dispute and reconciliation.** B clicks Dispute. Check that the host-review channel links to the report's game page and that the report card reflects the changed state. The host website should show the disputed report. An old Slack Confirm action must not override that dispute; website adjudication retains its original behavior.
5. **Host resolution and confirm.** Have the host reject that demonstration report, restoring the applicable game state. A can submit a new valid report against the restored current target. B confirms this new report. Check the updated card, game state, and public end-of-game message when only one player remains. For testing another round instead, use a game with more players.
6. **Identity revocation.** Revoke one player's link in the host Slack page, then run `/assassins me GAME` from that account. It should require linking again. Issue a fresh code to reconnect. A PIN reset should also invalidate the old link.
7. **Privacy review.** Inspect the public channel. It should contain game/round/deadline/count or permitted winner information, without private targets, linking codes, report location text, or PINs.

A report that is already resolved, flagged, disputed, or no longer actionable should not receive an obsolete pending reminder. A quota reminder should not arrive after its round closes or when its recipient is no longer eligible. Automated tests cover the cases that are awkward to reproduce manually, including retries, stale actions, authorization failures, and concurrent changes.

## 10. Restart and failure-recovery demonstration

Use an active disposable game for this demonstration. The two-player smoke test above finishes its game: create and configure another game, or have the host reverse that demonstration's confirmed report while its original round deadline is still in the future. Verify the game is active before continuing.

Keep the listener and website running, then stop only the sender:

```powershell
docker compose --env-file .env.slack --profile slack stop notify
```

Create a report or another eligible game change from the website. The game change should commit successfully while delivery is paused. The host Slack page shows delivery counts, statuses, and sanitized error categories; after projection resumes, relevant committed events become durable delivery work. Use Compose/ECS health and `chat_health` for worker status. Timed rules continue through tick.

Resume the sender:

```powershell
docker compose --env-file .env.slack --profile slack up -d --wait --wait-timeout 180 notify
docker compose --env-file .env.slack --profile slack logs --tail 100 notify
docker compose --env-file .env.slack --profile slack exec notify python manage.py chat_health --role notify --max-age 90
```

Relevant messages should be delivered or reconciled; state that became obsolete while the worker was stopped should be suppressed. Then restart the inbound connection and verify another private command:

```powershell
docker compose --env-file .env.slack --profile slack restart slack_listener
docker compose --env-file .env.slack --profile slack ps
```

After it returns healthy, run `/assassins me GAME` again. Worker heartbeats are tied to the container instance and release, so an old healthy process cannot make its replacement look ready.

Delivery is retryable with persisted receipts, leases, and reconciliation. A provider acceptance followed by a lost network response can still lead to a duplicate notification; this is not a claim of universal exactly-once message delivery. Game mutations remain guarded against replay.

Docker's restart policy restarts exited containers. A Docker health check alone does not restart a container that is still running but unhealthy. Inspect the logs and restart that role if necessary. ECS services also use container health to replace unhealthy bot tasks.

## 11. Optional fake-transport mode

The fake transport tests the application's outbound pipeline without Slack credentials. It is not an interactive Slack emulator; use the test profile in section 4 for simulated inbound command and button coverage.

Stop real bot roles first if they are running:

```powershell
docker compose --env-file .env.slack --profile slack stop slack_listener notify
$env:CHAT_ENABLED = '1'
$env:CHAT_TRANSPORT = 'fake'
$env:SLACK_TEAM_ID = 'TLOCAL'
docker compose --profile fake up -d --build --wait --wait-timeout 180
docker compose --profile fake logs --tail 100 notify
```

Create a new disposable game that has never had its Slack integration configured. Enable that game's integration from its host Slack page, set syntactically valid test channel IDs such as `CLOCAL`, and generate game events. An existing integration stays bound to its original workspace and cannot be reassigned to `TLOCAL`. The fake sender records delivery outcomes without contacting Slack. Real user linking and interactive cards are demonstrated through the real Slack setup; tests supply their own synthetic identities.

Before returning to real Slack, remove the temporary PowerShell overrides. Shell variables take precedence over the values in `--env-file`:

```powershell
Remove-Item Env:CHAT_ENABLED, Env:CHAT_TRANSPORT, Env:SLACK_TEAM_ID -ErrorAction SilentlyContinue
docker compose --env-file .env.slack --profile slack up -d --build --wait --wait-timeout 240
```

Return to your original real-workspace game after switching back. The disposable fake game's integration remains bound to `TLOCAL` and is ignored by the real-workspace worker.

## 12. Stop, resume, and update locally

For an existing local database, follow the backup, volume-preservation and compatibility steps in [README.md](../README.md) before the first Slack upgrade. The [compatibility checklist](Slack-MVP-Compatibility.md) includes commands for the original web-only tests and the original suite with chat enabled.

Stop all project containers while keeping the database volume:

```powershell
docker compose --env-file .env.slack --profile slack down
```

Run the full `up -d --build --wait` command from section 6 to resume or rebuild after an update. Rebuilding an image does not erase PostgreSQL data. Avoid `down -v` unless you intentionally want to delete the local game database.

To stop just the integration temporarily:

```powershell
docker compose --env-file .env.slack --profile slack stop slack_listener notify
```

For a persistent global disable, set `CHAT_ENABLED=0` in `.env.slack`, stop both bot services, then recreate `web` and `tick` with that file so they see the disabled flag. For one game, disable its integration in the host Slack page instead.

## 13. Optional AWS deployment from Windows

This section uses the project's existing Terraform, ECR, ECS Fargate, RDS, and S3 layout. It incurs AWS resource charges. Run it only in the account where you intend to deploy the project.

### 13.1 Prepare the existing account and backend

Install the [AWS CLI v2 for Windows](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html) and [Terraform](https://developer.hashicorp.com/terraform/install), version 1.10 or newer. Keep Docker Desktop running: Terraform builds and pushes the Docker image through the Docker provider.

The supplied project uses an AWS profile named `cis1912` and a state backend bucket containing the original account ID. In an existing deployment, keep the backend pointing to that deployment's existing state. In a different account, review `infra\main.tf` and `infra\bootstrap\main.tf`, use your actual state-bucket name, and initialize that backend before creating the main stack. Do not copy the teammate's account ID or assume their state bucket is yours.

Verify your profile and identity:

```powershell
$env:AWS_PROFILE = 'cis1912'
aws sts get-caller-identity
terraform version
docker info --format '{{.OSType}}'
```

Configure that AWS profile using the credentials/login method your class account provides. When using a different profile, also set `$env:TF_VAR_aws_profile` to that actual profile name. If your account uses temporary credentials, its session token must be configured as well.

For a new account/backend, the original bootstrap is still the first step:

```powershell
terraform -chdir=infra/bootstrap init
terraform -chdir=infra/bootstrap plan
terraform -chdir=infra/bootstrap apply
```

With the backend ready, deploy or update the original application with chat disabled. This creates the private configuration bucket if it does not already exist:

```powershell
$env:TF_VAR_chat_enabled = 'false'
terraform -chdir=infra init
terraform -chdir=infra fmt -check -recursive
terraform -chdir=infra validate
terraform -chdir=infra plan
terraform -chdir=infra apply
$configBucket = terraform -chdir=infra output -raw config_bucket_name
if ($LASTEXITCODE -ne 0) { throw 'Could not read the configuration bucket.' }
```

Review the plan before applying, especially if this is an existing game database. This is an update to the existing stack; it should not require replacing RDS to add the Slack roles.

This preservation update restores the original web/tick service policies and tick security group. With chat disabled, no bot networking or bot IAM/services are created. If you previously deployed the earlier MVP, keep the `moved` blocks in `infra/network.tf`: they map existing bot network resources to their conditional addresses. Review your existing-state plan with the correct `chat_enabled` setting and environment-file ARNs. The supplied code does not require replacing RDS, the ALB, or the VPC, and downloading it does not deploy anything.

### 13.2 Upload separate secret files without putting Slack tokens in Terraform state

The original class project documents that Secrets Manager and SSM writes are restricted, so this implementation retains its private, encrypted S3 environment-file approach. New Slack token values are uploaded outside Terraform. Terraform receives only S3 object ARNs and a non-secret configuration revision. The existing Django/database secrets retain their original Terraform-managed storage behavior.

ECS needs UTF-8 `.env` objects and S3 access on the **task execution role**, as documented in [ECS environment files](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/use-environment-file.html). Listener and sender have different execution roles: each can read the base application file and its exact role file. Their application task role has no AWS API permissions.

Use a new object prefix for each upload/rotation. The following PowerShell reads your local `.env.slack` silently, creates a restricted temporary directory, writes UTF-8 files without a byte-order mark, uploads them encrypted, then removes the temporary files. It never prints the token values. Keep values unquoted in `.env.slack` as instructed above.

```powershell
$ErrorActionPreference = 'Stop'
$accountId = aws sts get-caller-identity --query Account --output text
if ($LASTEXITCODE -ne 0) { throw 'AWS identity lookup failed.' }
$configBucket = terraform -chdir=infra output -raw config_bucket_name
if ($LASTEXITCODE -ne 0) { throw 'Terraform output failed.' }
$revision = Get-Date -Format 'yyyyMMdd-HHmmss'
$slackValues = @{}
Get-Content .\.env.slack | ForEach-Object {
    if ($_ -match '^([A-Z_]+)=(.*)$') { $slackValues[$Matches[1]] = $Matches[2] }
}
if (-not ([string]$slackValues['SLACK_APP_TOKEN']).StartsWith('xapp-')) {
    throw 'Missing app-level Slack token in .env.slack.'
}
if (-not ([string]$slackValues['SLACK_BOT_TOKEN']).StartsWith('xoxb-')) {
    throw 'Missing bot token in .env.slack.'
}
$secretDir = Join-Path $env:TEMP ('assassins-slack-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $secretDir | Out-Null
try {
    $sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    icacls $secretDir /inheritance:r /grant:r "*${sid}:(OI)(CI)F" 'SYSTEM:(OI)(CI)F' | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Could not restrict temporary directory access.' }
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    $listenerFile = Join-Path $secretDir 'listener.env'
    $notifyFile = Join-Path $secretDir 'notify.env'
    [System.IO.File]::WriteAllLines($listenerFile, @(
        'SLACK_APP_TOKEN=' + $slackValues['SLACK_APP_TOKEN']
        'SLACK_BOT_TOKEN=' + $slackValues['SLACK_BOT_TOKEN']
    ), $utf8)
    [System.IO.File]::WriteAllLines($notifyFile, @(
        'SLACK_BOT_TOKEN=' + $slackValues['SLACK_BOT_TOKEN']
    ), $utf8)
    aws s3api put-object --bucket $configBucket --key "slack/$revision/listener.env" --body $listenerFile --server-side-encryption AES256 --expected-bucket-owner $accountId --no-cli-pager | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Listener environment upload failed.' }
    aws s3api put-object --bucket $configBucket --key "slack/$revision/notify.env" --body $notifyFile --server-side-encryption AES256 --expected-bucket-owner $accountId --no-cli-pager | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Notification environment upload failed.' }
} finally {
    Remove-Item -LiteralPath $secretDir -Recurse -Force -ErrorAction SilentlyContinue
}
$env:TF_VAR_slack_app_id = $slackValues['SLACK_APP_ID']
$env:TF_VAR_slack_team_id = $slackValues['SLACK_TEAM_ID']
$env:TF_VAR_slack_listener_env_file_arn = "arn:aws:s3:::$($configBucket)/slack/$revision/listener.env"
$env:TF_VAR_slack_notify_env_file_arn = "arn:aws:s3:::$($configBucket)/slack/$revision/notify.env"
$env:TF_VAR_chat_config_revision = $revision
$env:TF_VAR_chat_enabled = 'true'
$slackValues.Clear()
```

The execution-role policy restricts object access to the current AWS account. Use this same account's private bucket and SSE-S3 (`AES256`) as shown. A different account or customer-managed KMS key needs additional permissions and is outside this supplied configuration.

The `TF_VAR_...` settings above exist only in this PowerShell session. Before a later manual plan/apply from a new session, set the same complete set of non-secret IDs, object ARNs, revision, and `TF_VAR_chat_enabled='true'` again. Terraform does not use its previous variable inputs as defaults; omitting the enabled flag selects this project's default of disabled chat. GitHub deployments use the separate repository/environment variables in section 13.4.

### 13.3 Enable ECS roles and verify the release

Stop the local listener and sender before using the same Slack app against the AWS database:

```powershell
docker compose --env-file .env.slack --profile slack stop slack_listener notify
```

Slack may distribute incoming envelopes across connections. Running one app against two independent databases would make command routing inconsistent. Use separate Slack apps/workspaces for simultaneous isolated local and cloud testing.

Leave `TF_VAR_public_base_url` unset to use the existing ALB URL automatically. If you have an actual configured browser origin, set it explicitly; do not use `localhost` for the AWS deployment. Then run:

```powershell
terraform -chdir=infra plan
terraform -chdir=infra apply
$cluster = terraform -chdir=infra output -raw ecs_cluster_name
$appUrl = terraform -chdir=infra output -raw url
aws ecs wait services-stable --cluster $cluster --services web tick slack_listener notify
if ($LASTEXITCODE -ne 0) { throw 'ECS services did not stabilize.' }
aws ecs describe-services --cluster $cluster --services web tick slack_listener notify --query 'services[].{Service:serviceName,Desired:desiredCount,Running:runningCount,TaskDefinition:taskDefinition,Deployments:deployments[].rolloutState}' --output table
Invoke-RestMethod "$appUrl/healthz"
terraform -chdir=infra output ecs_task_definitions
terraform -chdir=infra output image
```

Each service should run one task. Compare the service task-definition ARNs with the Terraform output, then check the running task health and image digest in ECS. A service being stable is insufficient evidence if ECS rolled back to an older task revision. For Slack-enabled deployments, the deployment workflow performs these comparisons automatically and fails when an old revision or different image remains active. The added verifier is skipped for web-only deployments, preserving the original workflow's completion behavior.

Fargate uses separate bot services, no bot inbound security-group rules, outbound HTTPS, and database access limited to the RDS security group on port 5432. Bot rollouts stop the old task before starting its replacement to reduce connection overlap. Durable receipts and delivery leases provide the application-level retry protection. The web service retains its rolling update and ALB health check.

The ALB configuration remains the original HTTP setup. Socket Mode protects the Slack transport independently; it does not add HTTPS to browser logins. Use the existing project as a controlled demonstration until browser TLS is configured for a wider deployment.

The AWS database is separate from your local Docker database. Provision your host account through your existing authorized ECS administration procedure, then create a game and repeat the host configuration/linking flow against `$appUrl`. Do not assume the local seeded host exists in RDS. This change does not enable ECS Exec or add a public database login route.

### 13.4 Keep automatic deployments configured consistently

Before allowing the existing `main` branch workflow to deploy with Slack enabled, set these **GitHub repository or `prod` environment variables**:

| GitHub variable | Value |
|---|---|
| `CHAT_ENABLED` | `true` |
| `SLACK_APP_ID` | The app ID |
| `SLACK_TEAM_ID` | The workspace ID |
| `SLACK_LISTENER_ENV_FILE_ARN` | The listener object's S3 ARN from the upload |
| `SLACK_NOTIFY_ENV_FILE_ARN` | The sender object's S3 ARN from the upload |
| `CHAT_CONFIG_REVISION` | The revision used for the upload |
| `PUBLIC_BASE_URL` | Leave unset for the existing ALB origin, or supply your configured origin |

These values are non-secret references. Do not put `xapp-` or `xoxb-` token values in GitHub variables. The workflow retains the project's AWS credential secrets, `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`. If your class session uses temporary credentials, also set the optional `AWS_SESSION_TOKEN` secret and refresh all three together before they expire.

If `CHAT_ENABLED` is absent, the workflow intentionally defaults to `false` and a later deployment removes the optional Slack services. Configure the variables before your next automatic deployment.

Automatic deployment accepts successful CI runs caused by a push to this repository's `main` branch, checks out the exact tested commit, and builds/pushes the image with Terraform. When Slack is enabled, the additional verifier waits for ECS and checks task revisions, image digests, bot health, and the public health endpoint. Pull-request CI cannot trigger this privileged deployment path. The manual action retains the original repository-branch choice; selecting a branch for manual deployment is an explicit operator action.

### 13.5 Routine operations and token rotation

Read role logs without dumping task environments:

```powershell
aws logs tail /assassins/slack_listener --since 10m
aws logs tail /assassins/notify --since 10m
```

If you changed Terraform's `name`, replace `assassins` in the log-group paths with your actual prefix. The host Slack page provides game-specific delivery counts, statuses, and sanitized failure categories. Check worker heartbeat health through ECS/Compose or `chat_health`; CloudWatch holds process-level logs with the release identifier.

For token rotation, obtain the replacement tokens through the Slack app controls, update `.env.slack` securely, upload both role files under a **new** revision prefix, update the two ARN variables and `CHAT_CONFIG_REVISION`, then apply. Update GitHub's matching variables before the next workflow run. New ECS tasks fetch the new objects. Replacing an S3 object in place does not automatically restart existing tasks. Retain the previous objects while older task revisions may still be needed for an authorized rollback, then remove them when they are no longer needed.

If an authentication or permission error paused an integration, fixing the credentials and restarting its worker does not clear that database-level pause. Open each affected game's host Slack page, keep the integration enabled, and click **Save settings** after correcting the problem. This clears the displayed block and retries current-generation failures associated with that configuration error.

For an emergency integration stop, set `chat_enabled=false` and apply through the same configuration source used by your deployment. This removes the optional bot services and recreates web/tick with chat disabled. Existing game data remains in RDS. Disable automatic deployments or update the GitHub variable too, so a later deployment does not re-enable it unexpectedly.

If a deployment fails after a schema migration, inspect the migration and worker logs before changing images. This feature's migrations are additive, but reverting a task definition does not reverse database migrations. Do not use `terraform destroy` as a recovery command: the original class stack is configured to delete its database without a final snapshot.

## 14. Troubleshooting

| Symptom | What to check |
|---|---|
| Docker cannot connect to its engine | Start Docker Desktop; verify Linux containers and a server in `docker version`. |
| Port 8000 or 5432 is already allocated | Stop the conflicting local service or explicitly change the Compose host-side binding. If changing the web port, change `PUBLIC_BASE_URL` to match. |
| Container builds but pytest is missing | Use `--profile test run --build --rm tests`; runtime images contain production dependencies only. |
| Listener is unhealthy or repeatedly exits | Inspect its sanitized logs; check `CHAT_ENABLED=1`, transport `slack`, actual IDs, token prefixes, app installation, and outbound 443/WebSocket access. |
| Workspace/token mismatch | App ID, workspace ID, app-level token, and bot token must belong to the same installed app/workspace setup. |
| Slack reports missing permissions | Verify the three manifest bot scopes, app-level `connections:write`, and reinstall after changing bot scopes. |
| Worker is healthy but the host page says delivery is paused | Correct the displayed credential/scope problem, restart the affected worker with the new configuration, then save the enabled integration's settings to clear its delivery block. |
| Channel post fails with `not_in_channel`/`channel_not_found` | Invite the app to the configured public and private channels; use their IDs, not their names. |
| Command says no linked game | Enable that game's integration; redeem a fresh host-issued code; specify the game ID if needed. |
| Link stops working after a PIN change | This is intentional identity revocation. Issue a new code after the new PIN is set. |
| A generated linking code is rejected | Check the numeric game ID, ten-minute expiry, whether it was already used/replaced, and that the host enabled the game's integration. |
| A report has no victim Confirm button | Check whether it is flagged, disputed, already resolved, or belongs to an invalid/revoked link. Hosts adjudicate through the website. |
| No five-minute report reminder | The confirmation timeout must be greater than five minutes; the report must still be clean and pending when the reminder becomes eligible. |
| Old round messages do not appear after first enabling | The projector starts from the current event boundary; historical announcements are not replayed. Generate a new round transition. |
| Fake transport still runs after editing the file | Remove temporary PowerShell environment overrides, then recreate the containers. Shell variables override the Compose env file. |
| Workers wait for schema or fail health checks | Check web's migration logs and database availability. Do not bypass migration waiting. |
| ECS says stable but the feature is absent | Compare the active task-definition ARN and image digest with Terraform's expected outputs; inspect rollback events. |
| ECS cannot download the environment file | Check exact same-account S3 ARN, `.env` suffix, UTF-8 encoding, object existence, SSE-S3 encryption, and the role-specific execution policy. |
| The next GitHub deployment disables Slack | Set `CHAT_ENABLED=true` and all non-secret Slack configuration variables in the repository or `prod` environment. |

## 15. Evidence to capture for the two-topic writeup

For **Docker**, capture the runtime and test targets in the Dockerfile, a healthy Compose service listing, passing provider-free tests, and the stop/resume sender demonstration. Explain why one frozen-dependency image supports four independently supervised roles; why only web migrates; how worker readiness is tied to the schema and current container; and why secrets are assigned by role rather than copied into the image.

For **ECS/Fargate**, capture the four service task revisions and matching image digest, healthy bot containers, a sanitized CloudWatch worker log, and a successful release-verification summary. Explain the no-ingress Socket Mode worker security group, scoped execution roles, private environment-file injection outside Terraform token state, rolling web deployment versus stop-before-start singleton bot roles, and the difference between a stable service and the intended release actually running.

Keep linking codes, credentials, and private targets out of screenshots. Passing local automated tests validates application behavior; the two-account Slack workflow, Windows Docker runtime, and real ECS rollout must be recorded from your own environment when you perform them.
