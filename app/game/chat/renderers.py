"""Small, allowlisted Slack views. Domain objects and raw events never enter Block Kit."""

import re
from html import escape
from urllib.parse import urlsplit


def _text(value, limit=2800):
    text = str(value if value is not None else "")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    return text[:limit]


def _url(value):
    value = _text(value, 3000)
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or any(c.isspace() for c in value)
    ):
        return None
    return value


def _section(text):
    return {"type": "section", "text": {"type": "plain_text", "text": _text(text), "emoji": False}}


def _context(text):
    return {
        "type": "context",
        "elements": [{"type": "plain_text", "text": _text(text, 1900), "emoji": False}],
    }


def _status_icon(status):
    return {
        "setup": "⚙️",
        "active": "🟢",
        "intermission": "⏸️",
        "finished": "🏁",
        "alive": "🟢",
        "pending": "🟡",
        "dead": "⚫",
        "removed": "➖",
        "confirmed": "✅",
        "disputed": "⚠️",
        "rejected": "❌",
        "reversed": "↩️",
    }.get(status, "ℹ️")


def _button(label, action_id, value, *, danger=False):
    button = {
        "type": "button",
        "text": {"type": "plain_text", "text": label, "emoji": False},
        "action_id": action_id,
        "value": value,
    }
    if danger:
        button["style"] = "danger"
    return button


def _message(title, paragraphs, *, url=None, buttons=None, private=False):
    title = _text(title, 150)
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": title, "emoji": False}}]
    content = [title]
    for paragraph in paragraphs:
        text = _text(paragraph, 9000)
        if not text:
            continue
        content.append(text)
        blocks.extend(_section(text[i : i + 2800]) for i in range(0, len(text), 2800))
    actions = list(buttons or [])
    link = _url(url) if url else None
    if link:
        actions.append(
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Open game website", "emoji": False},
                "action_id": "assassins_open_web",
                "url": link,
            }
        )
    if actions:
        blocks.append({"type": "actions", "elements": actions})
    if private:
        footer = "🔒 Only visible to you · /assassins help for commands"
        blocks.append(_context(footer))
        content.append(footer)
    # Fallback notifications may be interpreted as markup even when blocks are plain_text.
    # Escape Slack mention delimiters; do not copy untrusted markup into the fallback.
    # Keep paragraph breaks in notifications and screen-reader output as well as in blocks.
    fallback = escape("\n\n".join(content), quote=False)[:3900]
    return {"text": fallback, "blocks": blocks}


def render_reply(kind, data):
    """Return only text/blocks; the Socket Mode adapter sets ephemeral visibility."""
    if kind == "help":
        return _message(
            "🗡️ Assassins · Command guide",
            [
                "🔗 Get connected\n"
                "• /assassins link GAME CODE\n"
                "  Connect your player using a code from the host.",
                "🎯 Your game\n"
                "• /assassins me [GAME]\n"
                "  See your private target, status, and quota progress.\n\n"
                "• /assassins status [GAME]\n"
                "  Check the round, player counts, and deadline.\n\n"
                "• /assassins rules [GAME]\n"
                "  Read the rules your host added.\n\n"
                "• /assassins report [GAME]\n"
                "  Open the existing website report form.",
                "⚙️ Your preferences\n"
                "• /assassins notifications on|off GAME\n"
                "  Turn private notifications on or off.\n\n"
                "• /assassins unlink [GAME]\n"
                "  Disconnect your Slack account from a player.\n\n"
                "• /assassins help\n"
                "  Show this guide again.",
                "💡 GAME is the game number; CODE comes from your host.\n"
                "[GAME] is optional when only one game is linked.\n"
                "Example: /assassins me 12\n\n"
                "🔐 Never send your player PIN to this bot.",
            ],
            private=True,
        )
    if kind in {"error", "success"}:
        title = "⚠️ Command needs attention" if kind == "error" else "✅ All set"
        return _message(title, [data["text"]], private=True)
    if kind == "mission":
        progress = f"Confirmed kills: {data['confirmed']} / {data['quota']}"
        if not data["quota"]:
            progress = f"Confirmed kills: {data['confirmed']} (no quota)"
        lines = [
            f"Game #{data['game_id']} · {_text(data['game_name'], 200)}",
            f"• {_status_icon(data['status'])} Your status: {_text(data['status'], 30)}\n"
            f"• 🔄 Round: {data.get('round_number') or 'not started'}",
            f"🎯 Current target: {_text(data['target'], 100)}"
            if data.get("target")
            else "🎯 No current target is available in your present game state.",
            f"📊 Your progress\n• {progress}\n"
            f"• Pending reports: {data['pending']} (not counted as confirmed kills)",
        ]
        if data.get("game_status"):
            lines[0] += (
                f"\n{_status_icon(data['game_status'])} "
                f"Game status: {_text(data['game_status'], 50)}"
            )
        if data.get("deadline"):
            lines.append(f"⏰ Round deadline: {_text(data['deadline'], 100)}")
        return _message("🎯 Your private briefing", lines, url=data.get("url"), private=True)
    if kind == "status":
        return _message(
            "📊 Game status",
            [_text(data["game_name"], 200), *_round_lines(data)],
            url=data.get("url"),
            private=True,
        )
    if kind == "rules":
        return _message(
            f"📜 Rules · {_text(data['game_name'], 120)}",
            [data.get("rules") or "The host has not added rules yet."],
            url=data.get("url"),
            private=True,
        )
    if kind == "report_link":
        return _message(
            "📝 Report a game elimination",
            [
                f"Game #{data['game_id']}\n\n"
                "• Open the game website below.\n"
                "• Sign in to your player account if needed.\n"
                "• Use the existing report form to submit the details."
            ],
            url=data.get("url"),
            private=True,
        )
    if kind == "unlink_confirmation":
        button = _button("Unlink my player", "assassins_unlink", data["value"], danger=True)
        button["confirm"] = {
            "title": {"type": "plain_text", "text": "Unlink this player?"},
            "text": {
                "type": "plain_text",
                "text": "You will need a new code from the host to link again.",
            },
            "confirm": {"type": "plain_text", "text": "Unlink"},
            "deny": {"type": "plain_text", "text": "Keep linked"},
        }
        return _message(
            "🔗 Disconnect Slack",
            [
                f"Unlink your player in game #{data['game_id']}?\n\n"
                "• Your game progress will remain.\n"
                "• You will need a new code from the host to link again.",
                f"💡 After confirming, use /assassins me {data['game_id']} "
                "to verify that this game is no longer linked.",
            ],
            buttons=[button],
            private=True,
        )
    raise ValueError("Unsupported private reply kind")


def _round_lines(data):
    lines = [
        f"{_status_icon(data['status'])} Status: {_text(data['status'], 30)}\n"
        f"🔄 Round: {data.get('round_number') or 'not started'}",
        f"👥 Players\n• Alive: {data['alive']}\n"
        f"• Pending: {data['pending']}\n• Out: {data['dead']}",
    ]
    if data.get("deadline"):
        lines.append(f"⏰ Round deadline: {_text(data['deadline'], 100)}")
    if data.get("winner"):
        lines.append(f"🏆 Winner: {_text(data['winner'], 100)}")
    return lines


def render_delivery(kind, data, action_token=None):
    """Allowlisted views: a public round message never serializes arbitrary data fields."""
    if kind in {"assignment", "welcome", "feedback"}:
        titles = {
            "assignment": "🎯 Your assignment changed",
            "welcome": "🔗 Slack is connected",
            "feedback": "📬 Report response",
        }
        return _message(titles[kind], [data["text"]], url=data.get("url"))
    if kind in {"report", "report_reminder"}:
        lines = [
            f"{_text(data['game_name'], 200)} · report #{data['report_id']}",
            f"• Reported by: {_text(data['killer'], 100)}\n"
            f"• {_status_icon(data['status'])} Status: {_text(data['status'], 30)}",
        ]
        if data["status"] == "disputed":
            lines.append(
                "⚖️ This report needs host review. It will not auto-confirm while disputed."
            )
        elif data["status"] == "pending":
            if data.get("flags"):
                lines.append(
                    "⚠️ This report needs host review. Slack response buttons are unavailable; "
                    "open the website to review or respond."
                )
            if data.get("auto_confirm_at"):
                lines.append(
                    f"⏳ Scheduled for auto-confirmation after "
                    f"{_text(data['auto_confirm_at'], 100)}, while the game is active."
                )
            if not data.get("flags"):
                lines.append("Your response is accepted only while the report is still pending.")
        buttons = []
        if (
            kind == "report"
            and data.get("actionable")
            and data["status"] == "pending"
            and not data.get("flags")
            and action_token
        ):
            buttons = [
                _button("Confirm", "assassins_confirm", action_token),
                _button("Dispute", "assassins_dispute", action_token, danger=True),
            ]
        return _message(
            "⏰ Report reminder" if kind == "report_reminder" else "📋 A game report involving you",
            lines,
            url=data.get("url"),
            buttons=buttons,
        )
    if kind == "quota":
        return _message(
            "⏰ Round quota reminder",
            [
                f"{_text(data['game_name'], 200)} · round {data['round_number']}",
                f"• Confirmed kills: {data['confirmed']} / {data['quota']}\n"
                f"• Round deadline: {_text(data['deadline'], 100)}",
                "💡 Pending reports do not count toward the confirmed quota.",
            ],
            url=data.get("url"),
        )
    if kind == "host_review":
        report = data.get("report_id")
        resolved = data.get("resolved", False)
        if resolved and report:
            subject = f"Report #{report} is {_text(data.get('status', 'resolved'), 30)}."
        elif resolved:
            subject = "The open reports have been resolved."
        elif report:
            subject = f"Report #{report} needs review."
        else:
            subject = f"{data.get('open_count', 0)} open reports are holding the round open."
        return _message(
            "✅ Host review updated" if resolved else "⚖️ Host review needed",
            [
                _text(data["game_name"], 200),
                subject,
                "Sign in to the host website for details."
                if resolved
                else "Sign in to the host website to review.",
            ],
            url=data.get("url"),
        )
    if kind == "round":
        labels = {
            "ROUND_STARTED": "🟢 Round started",
            "ROUND_DEADLINE_CHANGED": "⏰ Round deadline updated",
            "ROUND_ENDED": "🏁 Round ended",
            "GAME_FINISHED": "🏆 Game finished",
            "GAME_REOPENED": "↩️ Game reopened after a correction",
        }
        return _message(
            labels.get(data.get("event_type"), "📣 Game update"),
            [_text(data["game_name"], 200), *_round_lines(data)],
            url=data.get("url"),
        )
    raise ValueError("Unsupported delivery kind")
