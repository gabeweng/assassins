from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import path
from django.views.generic import RedirectView

from game import views
from game.chat import web as chat_web

urlpatterns = [
    path("", RedirectView.as_view(pattern_name="host_home")),
    path("healthz", views.healthz),
    path("robots.txt", views.robots),
    path("admin/", admin.site.urls),
    path("login/", auth_views.LoginView.as_view(), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    # Public alive list (no login).
    path("g/<int:game_id>/", views.alive_list, name="alive_list"),
    path("g/<int:game_id>/table", views.alive_list_partial, name="alive_list_partial"),
    # Player: log in with display name + optional PIN.
    path("g/<int:game_id>/login", views.player_login, name="player_login"),
    path("g/<int:game_id>/logout", views.player_logout, name="player_logout"),
    path("g/<int:game_id>/me/", views.player_home, name="player_home"),
    path("g/<int:game_id>/me/pin", views.player_pin, name="player_pin"),
    path("g/<int:game_id>/me/report", views.player_report, name="player_report"),
    path(
        "g/<int:game_id>/me/kills/<int:report_id>/<str:action>",
        views.player_respond,
        name="player_respond",
    ),
    # Host.
    path("host/", views.host_home, name="host_home"),
    path("host/games/<int:game_id>/", views.host_game, name="host_game"),
    path("host/games/<int:game_id>/slack/", chat_web.host_slack, name="host_slack"),
    path("host/games/<int:game_id>/<str:action>", views.host_action, name="host_action"),
]
