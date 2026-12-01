from django.contrib import admin

from .models import Assignment, Game, GameEvent, KillReport, Player


@admin.register(Game)
class GameAdmin(admin.ModelAdmin):
    list_display = ["name", "host", "status", "created_at"]


@admin.register(Player)
class PlayerAdmin(admin.ModelAdmin):
    list_display = ["display_name", "game", "status", "died_at", "killed_by"]
    list_filter = ["game", "status"]
    exclude = ["token_hash"]


@admin.register(KillReport)
class KillReportAdmin(admin.ModelAdmin):
    list_display = ["killer", "victim", "occurred_at", "status", "flags"]
    list_filter = ["game", "status"]


@admin.register(Assignment)
class AssignmentAdmin(admin.ModelAdmin):
    list_display = ["hunter", "target", "source", "active"]
    list_filter = ["game", "active"]


@admin.register(GameEvent)
class GameEventAdmin(admin.ModelAdmin):
    """Read-only: the log is append-only."""

    list_display = ["game", "seq", "type", "actor", "created_at"]
    list_filter = ["game", "type"]

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
