# Slack MVP: website preservation and reply formatting

## Scope and source versions

This update implements two requests: preserve the teammate's original website and main DevOps framework wherever the Slack bot does not need a change, and improve the bot's command replies. The starting point is the previously delivered revised Slack MVP, which the user reported working in Slack. The comparison uses the actual original and revised archives:

| Source | SHA-256 |
| --- | --- |
| Original `assassins-main.zip` | `80bf9d62d9033087198cf33ba98781b76e209404143143923a1e62da41d35edc` |
| Tested baseline `Assassins-Slack-MVP-Revised.zip` | `24dac40163cc109611fff5932ce9c917c4652ddd3933a42c8a0f8369750f1d69` |

The original archive and revised baseline were kept separate from the edited working copy. This document supersedes the earlier compatibility note: global website/admin restrictions described there have now been removed. This update does not claim that the original game rules have been redesigned or repaired.

## 1. Website behavior restored

| Area | Previous Slack MVP change | Behavior in this update |
| --- | --- | --- |
| Player Confirm/Dispute routes | Website responses went through the stricter Slack authorization wrapper. | Original `player_respond` restored. Existing website adjudication works as before. |
| Player report controls | Flagged pending reports lost their original website buttons and timer explanation. | Original `player.html` restored byte-for-byte, including its pending-report controls. |
| Automatic confirmation | Flagged pending reports were excluded from the timer. | Original `auto_confirm_expired` restored. Pending flagged reports can auto-confirm while the game is active; disputed reports do not. |
| Host adjudication | Shared `_confirm` rejected competing/current-victim cases previously permitted. | Original `_confirm` restored. The host retains the original authority and credit behavior. |
| Player removal | Host removal was blocked while an applied claim remained open. | Original `remove_player` restored. No new requirement to resolve a report before removal. |
| Django admin | Game-state records became read-only, including for superusers. | Original `admin.py` restored byte-for-byte. Game/player/report/assignment editing is available; the audit log keeps its original change/delete restrictions. |
| Web/timer database timeout | Every process inherited a new two-second connection timeout. | Original web/timer connection defaults restored. Only standalone bot commands configure the short connection timeout. |

The original competing-claim and removal policies have consequences: the host can still credit competing claims or edit state directly, as in the teammate's project. This update deliberately preserves that behavior. Slack applies its own stricter authorization to its own buttons without changing the website's rules.

### Changes retained in shared application code

- `respond_as_player()` is an added **Slack-only** wrapper. It checks linked victim/game, session epoch, current report state, cross-game references, and confirmation eligibility. The original web response route no longer calls it.
- `_reopen` emits `GAME_REOPENED`, allowing Slack to reconcile a winner/game reopening after a reversal.
- `report_kill` emits `KILL_FLAGS_CHANGED` when a later claim flags an earlier report, allowing existing Slack buttons/cards to be refreshed.
- `tick` retains optional reminder scheduling after original game jobs, skips it when chat is disabled, and isolates reminder-scheduling errors from completed game work.
- The optional host Slack route, its navigation item, chat settings, model registration, and the existing additive chat migration remain necessary to configure/use the bot.

No new migration is introduced by this update. Existing chat links, receipts, action nonces, queues, and heartbeat records use the same schema. No existing game data is rewritten.

### Admin compatibility at the Slack boundary

Restoring the original admin makes inconsistent manual relationships possible again. The following defensive checks are confined to Slack:

- An old identity link or unused code cannot be used after its player is moved to another game, even if the session epoch stayed the same.
- Private briefings suppress targets from another game; public status/round output suppresses a cross-game winner.
- Report actions and pending deliveries reject a killer, victim, or round belonging to a different game.
- Stale confirmation buttons cannot confirm a report for a removed/noneligible victim or bypass a competing applied claim.

These checks do not restrict the original admin or alter its forms. Direct admin edits still do not emit the domain events used for proactive Slack card refreshes. An already-delivered card can therefore remain visually stale after an arbitrary admin edit. Commands, pending deliveries, and button actions check current state; normal host/player routes produce the events that refresh cards.

## 2. Main DevOps framework preserved

| Area | Restored original behavior | Slack-specific addition retained |
| --- | --- | --- |
| Compose default services | `db`, `web`, `tick`; original tick command, web-health dependency, health timing, and service runtime policies. | Optional `slack`, `fake`, and `test` profiles. |
| Local port access | Original host/LAN reachability for web port 8000 and PostgreSQL port 5432. | Existing `WEB_BIND_HOST` override remains available; default is now `0.0.0.0`. |
| Container lifecycle | Shared web/tick/db do not inherit new restart/init/capability settings. Original final web `CMD` preserved. | Bot-only init, restart, shutdown, dropped capabilities, readiness, and heartbeat checks. Additive Docker test stage remains. |
| ECS web/tick services | Original service resource blocks, rolling web deployment, health grace period, tick deployment policy, and original application security group. | Two optional singleton bot services with their own health checks and rollout policy. |
| Network | Original VPC/subnets, ALB, app security group, and RDS design preserved. | No-ingress Slack worker group and its HTTPS/RDS access exist only when chat is enabled. |
| IAM/secrets | Original web/tick roles and execution policy preserved. | Bot execution roles read their exact private environment files; web/tick receive neither Slack token. |
| Image build/release | Original source hash/globs and Terraform build/push/digest workflow restored. | Explicit runtime build target and non-secret bot release identifier. |
| CI | Original checks remain, with additive regression/test-image/web-only smoke coverage. | Tests use fake Slack and no real Slack tokens. |
| Deployment workflow | Automatic deployment still follows successful main CI; manual dispatch retains repository-branch choice. Added release verification is skipped for web-only deploys. | Automatic privileged deployment checks trusted push origin; Slack-enabled releases verify task revision, digest, heartbeat, and web health. |

The automatic-origin guard is retained because deployment now manages token-bearing bot tasks: a successful CI run from an untrusted workflow origin must not become privileged bot deployment. The original explicitly invoked manual deployment remains available.

With `chat_enabled=false`, Terraform defines no bot services, bot execution IAM roles, or bot network resources. With it enabled, web/tick receive the non-secret chat settings needed by the host page and reminder scheduler. They do not make Slack network calls or receive Slack tokens.

The existing default network exposure is intentionally preserved, not presented as a new security feature. On an untrusted local network, use `WEB_BIND_HOST=127.0.0.1` and a local database mapping of `127.0.0.1:5432:5432`. The original browser HTTP setup and original Terraform-managed application/database secrets are outside this change's scope.

### Upgrading an earlier AWS deployment

The bot networking resources now use conditional resource counts. Supplied `moved` blocks map their previous addresses to the indexed addresses when present in state. Keep those blocks when upgrading an earlier MVP; Terraform documents this mechanism for [resource-address changes without replacement](https://developer.hashicorp.com/terraform/language/modules/develop/refactoring).

Review a plan against the existing state with the actual `chat_enabled` value and environment-file references. Resource-address moves, restored web/tick settings, and new task revisions are expected. This update does not require replacement of RDS, the ALB, or the VPC. A real plan remains necessary to evaluate the team's actual state. No AWS deployment, plan against the team's account, or state migration was executed while preparing these files.

## 3. Slack response improvements

The renderer now produces:

- Emoji headings and native Block Kit header/section/context blocks.
- Help grouped into connecting, game commands, and preferences, with one command per bullet.
- Separate game/player state, current target, quota progress, pending reports, and deadline sections.
- A visibility footer for private command replies.
- Clearer report-link, rules, unlink, success, error, and notification text.
- Paragraph breaks in fallback notification/screen-reader text as well as the displayed blocks.

Example content for `/assassins me 12` (illustrative data, not a live Slack screenshot):

```text
🎯 Your private briefing

Game #12 · Campus Assassins
🟢 Game status: active

• 🟢 Your status: alive
• 🔄 Round: 2

🎯 Current target: Alex

📊 Your progress
• Confirmed kills: 1 / 3
• Pending reports: 2 (not counted as confirmed kills)

⏰ Round deadline: Dec 08, 2026 10:00 PM EST

🔒 Only visible to you · /assassins help for commands
```

Variable text stays in `plain_text` blocks and fallback text escapes Slack markup delimiters. Button action IDs, signed unlink values, confirmation dialog, URL checks, private response visibility, and command syntax remain intact. Native headers/sections follow Slack's [header contract](https://docs.slack.dev/reference/block-kit/blocks/header-block/) and [section contract](https://docs.slack.dev/reference/block-kit/blocks/section-block/).

Flagged pending cards accurately show the website's auto-confirmation schedule when active, while directing the player to the website instead of presenting Slack response buttons. Disputed cards state that they do not auto-confirm. Existing historical messages are not bulk updated; new replies and event-driven card refreshes use the improved style.

## 4. Verification of this revision

| Executed check | Result |
| --- | --- |
| Locked dependency installation with Python 3.13.5 | Passed; no dependency or lockfile changes in this update. |
| Full application suite with real PostgreSQL 16.2 and fake Slack | **204 passed** in 39.73 seconds. Includes original game tests, migration/session upgrade, report restoration, new admin-isolation checks, replay/concurrency, renderer, and operations coverage. |
| All original tests rerun with `CHAT_ENABLED=1`, fake transport | **55 passed** in 22.91 seconds. |
| Ruff lint and formatting | Passed for all 42 Python files checked by the project configuration. |
| Fresh database migration | Passed, including the unchanged additive chat migration. |
| Django system check | Passed: no issues. |
| Migration drift check | Passed: no changes detected. |
| Static file collection | Passed. |
| Bot schema-readiness command | Passed against the migrated disposable database. |
| YAML/HCL structure | Compose and workflow YAML parse; all nine Terraform files parse; embedded deployment-verifier Python compiles. |
| DevOps preservation assertions | 35 targeted static assertions passed for original service/runtime blocks, optional workers, token isolation, and workflow scope. |
| Terraform formatting | Passed with SHA-verified Terraform 1.10.5. |
| Backend-disabled Terraform initialization | Passed in a disposable copy with the locked provider versions; no application backend/state accessed. |
| Terraform provider validation | Could not complete: provider processes cannot open their required Unix sockets in this environment. This is not a passing validation result. |

The initial integrated run found one test assertion still expecting the previous report-link wording. That assertion was aligned to the new text; authorization/link checks were retained. The table reports the subsequent complete passing run, including the nine additional admin-compatibility cases. A fresh static collection also removed the initial test environment's missing-static-directory warnings.

### Original-source comparison

- Original archive: **61 files**. Current complete project: **90 files**; **38 original files byte-identical**, **23 modified**, **29 added**, no original files deleted.
- `admin.py` and `templates/game/player.html` are byte-identical to the original.
- All original service functions are structurally identical except `_reopen` and `report_kill`, which contain the two additive event emissions. `respond_as_player` is the separate added Slack wrapper.
- All original view functions are structurally identical except `host_game`, which adds the optional Slack-navigation context.
- All six original domain model classes are structurally identical; only additional chat-model registration is appended to the module.
- Original migrations `0001`–`0004`, the 55 original tests, original backend/ALB/RDS files, and original Docker runtime `CMD` are unchanged.
- The entire original ECS `web` and `tick` service blocks and original execution IAM policy are restored.
- Compared with the working revised MVP, dependencies, app manifest/scopes, chat schema, command syntax, and action identifiers are unchanged.

### Runtime limits

The automated suite uses actual PostgreSQL with simulated Slack API/Socket Mode interactions. It does not send messages to a real workspace. Docker Desktop/PowerShell startup, the final messages' appearance in live Slack, a real GitHub Actions run, and an AWS rollout were not executed here. The user reported the preceding MVP working; validate this revised build's live command/button behavior using the short Windows update check. Source comparison and passing tests provide bounded evidence, not a claim that every possible game/admin/runtime state has been exercised.

Run `terraform -chdir=infra validate` in the team's normal environment before an AWS plan. Initialization downloaded the locked providers successfully here, but validation stopped before they supplied schemas because their Unix socket creation is prohibited. The source parsing and formatting checks do not replace that gate or a review of the real deployment plan.

## 5. Apply the files

- `Assassins-Slack-MVP-Preservation-Patch.zip`: overlay the **revised Slack MVP** in its existing project root. It contains complete replacement files with relative paths and no outer folder.
- `Assassins-Slack-MVP-Preserved-Project.zip`: complete project under `assassins-main/`; use for a fresh copy or comparison with the unmodified original.
- `SLACK-MVP-CHANGED-FILES.md`: exact replacement destinations and rationale.

Keep `.env.slack`, the existing Compose directory/project name, and the database volume. Back up local edits and database before overwriting. This update needs a rebuild/restart, not a new Slack app, OAuth install, token, migration, or seeded game. Follow the [README update steps](../README.md#update-an-already-working-slack-mvp) or [Windows guide section 2](Slack-MVP-Windows-Guide.md#21-updating-the-working-slack-mvp). Do not run `docker compose down -v` as part of the update.
