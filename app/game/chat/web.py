from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db.models import Count
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.views.decorators.cache import never_cache

from game.chat_models import ChatIntegration, ChatLink
from game.models import Game, Player
from game.services import GameError

from .identity import configure, issue_code, revoke


@login_required
@never_cache
def host_slack(request, game_id):
    game = get_object_or_404(Game, pk=game_id, host=request.user)
    code, error, notice = None, "", ""
    if request.method == "POST":
        try:
            action = request.POST.get("action")
            if action == "configure":
                configure(
                    request.user,
                    game.pk,
                    enabled=request.POST.get("enabled") == "on",
                    public_channel_id=request.POST.get("public_channel_id", "").strip(),
                    host_channel_id=request.POST.get("host_channel_id", "").strip(),
                )
                notice = "Slack settings saved. Configuration delivery errors were cleared."
            elif action == "issue_code":
                code = issue_code(request.user, game.pk, int(request.POST["player"]))
                notice = (
                    "Give this code privately to the intended player. It expires in 10 minutes."
                )
            elif action == "revoke":
                revoke(request.user, game.pk, int(request.POST["link"]))
                notice = "Slack link revoked. Unused codes for that player were also invalidated."
            else:
                raise Http404
        except (
            GameError,
            ValueError,
            KeyError,
            Player.DoesNotExist,
            ChatLink.DoesNotExist,
            ChatIntegration.DoesNotExist,
        ) as exc:
            error = str(exc) if isinstance(exc, GameError) else "Invalid player or link."
    integration = ChatIntegration.objects.filter(game=game).first()
    links, deliveries, totals = [], [], []
    if integration:
        links = integration.links.select_related("player").order_by("player__display_name")
        deliveries = integration.deliveries.order_by("-created_at")[:20]
        totals = (
            integration.deliveries.values("status").annotate(count=Count("pk")).order_by("status")
        )
    return render(
        request,
        "game/host_slack.html",
        {
            "game": game,
            "integration": integration,
            "links": links,
            "deliveries": deliveries,
            "totals": totals,
            "players": game.players.order_by("display_name"),
            "code": code,
            "error": error,
            "notice": notice,
            "chat_enabled": settings.CHAT_ENABLED,
            "team_id": settings.SLACK_TEAM_ID,
            "transport": settings.CHAT_TRANSPORT,
        },
    )
