# Slack MVP preservation update: changed files

## Which archive to use

- **Assassins-Slack-MVP-Preservation-Patch.zip** contains the 28 complete replacement/new files below. Extract it into the existing project root of **Assassins-Slack-MVP-Revised.zip**, the version used as the tested baseline. The patch has no enclosing directory.
- **Assassins-Slack-MVP-Preserved-Project.zip** contains the complete 90-file project under `assassins-main/`. Use it for a fresh checkout or comparison with the original repository.
- Keep your existing `.env.slack`, database volume, and Compose project name. Neither archive contains real credentials, a database, caches, a virtual environment, build output, or downloaded providers. No file deletion is required.
- The preservation patch alone is not the full initial Slack implementation. Do not apply it alone to the unmodified original project.

Original source SHA-256: `80bf9d62d9033087198cf33ba98781b76e209404143143923a1e62da41d35edc`.

Revised baseline SHA-256: `24dac40163cc109611fff5932ce9c917c4652ddd3933a42c8a0f8369750f1d69`.

## Exact destinations

Every path is relative to the folder containing `Dockerfile` and `compose.yaml`. The ZIP already preserves these paths; copy/extract with replacement after reviewing local edits.

| Destination | Change from revised MVP | Why |
| --- | --- | --- |
| `.github/workflows/deploy.yml` | Replace | Restore manual branch choice; scope added release verifier to Slack-enabled deployments; keep trusted automatic trigger. |
| `Dockerfile` | Replace | Clarify that only bot commands independently wait for schema; original web startup command is retained. |
| `README.md` | Replace | Document restoration, exact Windows update/rebuild steps, original network defaults, and compatibility checks. |
| `SLACK-MVP-CHANGED-FILES.md` | Replace | This exact replacement-file inventory and remaining-difference summary. |
| `WRITEUP.md` | Replace | Align the existing Docker/ECS sections with bot-only controls and preserved original framework. |
| `app/assassins/settings.py` | Replace | Remove the bot connection timeout from global web/timer database settings. |
| `app/game/admin.py` | Replace | Restore the complete original admin implementation and editing permissions. |
| `app/game/chat/delivery.py` | Replace | Show the original flagged-pending timer accurately; suppress cross-game report references. |
| `app/game/chat/identity.py` | Replace | Reject old links and unused codes after an admin moves a player to another game. |
| `app/game/chat/renderers.py` | Replace | Add emoji headings, grouped bullets, spacing, private footer, and accurate report-state text. |
| `app/game/chat/runtime.py` | Replace | Configure the short database connection timeout only in standalone bot processes. |
| `app/game/chat/selectors.py` | Replace | Suppress cross-game target/winner references in Slack snapshots after direct admin edits. |
| `app/game/management/commands/notify.py` | Replace | Apply the worker-only database connection configuration before bot startup. |
| `app/game/management/commands/slack_listener.py` | Replace | Apply the worker-only database connection configuration before listener startup. |
| `app/game/services.py` | Replace | Restore original shared gameplay/adjudication; retain bot-only response guards and two additive events. |
| `app/game/templates/game/player.html` | Replace | Restore the complete original player template and report controls. |
| `app/game/tests/test_chat_admin_compatibility.py` | New | Add nine regression cases for Slack isolation with original admin editing available. |
| `app/game/tests/test_chat_core.py` | Replace | Test original admin permissions and accurate flagged/disputed cards; align report-link wording. |
| `app/game/tests/test_report_guards.py` | Replace | Verify original website/timer/host policies alongside strict Slack response handling. |
| `app/game/tests/test_slack_adapter.py` | Replace | Verify refreshed presentation, mention safety, accurate timers, and signed/native unlink confirmation. |
| `app/game/views.py` | Replace | Restore original website player responses; retain optional host Slack navigation context. |
| `compose.yaml` | Replace | Restore original web/tick/db runtime policies and port reachability; isolate lifecycle hardening to bot roles. |
| `docs/Slack-MVP-Compatibility.md` | Replace | Current source comparison, restoration rationale, executed test evidence, and runtime limits. |
| `docs/Slack-MVP-Implementation.md` | Replace | Document Slack-only authorization, current messages, and preserved website/DevOps behavior. |
| `docs/Slack-MVP-Windows-Guide.md` | Replace | Update instructions for this patch/full ZIP and an already-working Slack installation. |
| `infra/ecs.tf` | Replace | Restore original web/tick service policies, IAM, and group attachment; retain optional bot controls. |
| `infra/image.tf` | Replace | Restore original source-hash build workflow; retain minimal bot release identification. |
| `infra/network.tf` | Replace | Make bot networking conditional; preserve existing MVP state addresses with moved blocks. |

## What is still different from the unmodified original

The complete project keeps 38 of the original 61 files byte-identical, modifies 23 original files, and adds 29 files. No original file is deleted. The following original files remain modified for the optional Slack implementation or its documentation:

| Original file(s) | Retained purpose |
| --- | --- |
| `.dockerignore`, `.gitignore` | Keep Slack secret files, caches, and development artifacts out of Git/images. |
| `.github/workflows/ci.yml` | Add provider-free Slack/regression tests, Docker test-target checks, and original web-only smoke coverage. |
| `.github/workflows/deploy.yml` | Supply optional bot configuration and verify Slack-enabled releases; protect automatic privileged deployment origin. |
| `Dockerfile`, `Makefile`, `compose.yaml` | Add optional listener/sender/test roles and commands while preserving original web/timer startup. |
| `README.md`, `WRITEUP.md` | Explain setup, implementation choices, operations, and the two existing Docker/ECS topics. |
| `app/assassins/settings.py`, `app/assassins/urls.py` | Add optional bot settings and a host-owned Slack configuration route. |
| `app/game/models.py` | Register the added chat models without altering original model classes. |
| `app/game/services.py` | Add two notification events and a Slack-only response wrapper; original shared policies restored. |
| `app/game/management/commands/tick.py` | Schedule optional reminders after game jobs with disabled-mode/error isolation. |
| `app/game/views.py`, `app/game/templates/game/host_game.html` | Display optional Slack navigation for the host. |
| `app/pyproject.toml`, `app/uv.lock` | Add the Slack SDK; original dependency versions stay unchanged. No dependency change in this preservation update. |
| `infra/ecs.tf`, `infra/network.tf`, `infra/image.tf`, `infra/outputs.tf`, `infra/variables.tf` | Add optional bot services/networking/configuration/health outputs while retaining the existing AWS framework. |

The added files contain the bot adapters, identity/queue/readiness models and commands, additive chat migration, host configuration page, manifest/example configuration, regression tests, and guides. The complete archive includes them all. The restored `admin.py` and `player.html` now match the unmodified original exactly.

## Verification and application

- Full PostgreSQL suite: **204 passed**. Original suite with chat enabled: **55 passed**. Ruff, migration/system checks, static collection, and bot schema readiness passed.
- Terraform formatting and backend-disabled initialization passed. Provider validation could not run because this environment prohibits the provider Unix sockets; run it in the normal team environment.
- Docker Desktop/PowerShell, final live Slack appearance, real CI execution, and an AWS rollout were not executed here. See the [compatibility report](docs/Slack-MVP-Compatibility.md) for the exact evidence and limitations.
- Apply/rebuild using [README](README.md#update-an-already-working-slack-mvp) or [Windows guide section 2](docs/Slack-MVP-Windows-Guide.md#21-updating-the-working-slack-mvp). No new migration, Slack install, scope, token, or reseeding is needed for this update.
