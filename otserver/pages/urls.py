from . import views_p2p
from django.views.generic import TemplateView
from . import views_crypto
from . import views_market, views_cashout
from . import views_streamers
from django.urls import path, include, re_path
from . import views, views_register, views_guild, views_store, views_bans, views_houses, views_news, views_updater, views_systems, views_download
from django.contrib.auth import views as auth_views
from .password_forms import GamePasswordChangeForm, GamePasswordResetForm, GameSetPasswordForm
from .views_bazaar import bazaar_list, bazaar_offer, bazaar_bid, bazaar_sell


# BestServerRetro: pages of Retrowar systems that are off send visitors home.
from django.views.generic import RedirectView as _RV
_GONE = _RV.as_view(url="/", permanent=False)

urlpatterns = [
    # Client updater (replaces the old MyAAC api/updater.php, which stopped being
    # reachable once Apache started routing everything on this domain to Django)
    path("updater/", views_updater.updater_manifest, name="updater_manifest"),
    re_path(r"^updater/files/(?P<path>.*)$", views_updater.updater_files, name="updater_files"),
    path("api/updater.php", views_updater.updater_manifest_legacy, name="updater_manifest_legacy"),
    re_path(r"^api/(?P<path>.*)$", views_updater.updater_files, name="updater_files_legacy"),

    path("download/", views_download.download_page, name="download"),
    path("downloads/latest.json", views_download.latest_json, name="download_latest"),
    path("downloads/<str:filename>", views_download.download_file, name="download_file"),

    path('', views_news.news_list, name='home'),
    path('gallery/', views.gallery, name='gallery'), 
    path('highscores/', views.highscores, name='highscores'), 
    path('lucera/', views.lucera_ranking, name='lucera_ranking'),
    path('replays/<str:token>.cam', views.lucera_replay, name='lucera_replay'),
    path("guilds/", views_guild.guild_list, name="guild_list"),
    path("guilds/<path:name>/", views_guild.guild_detail, name="guild_detail"),

    path("server_status/", views.server_status, name="server_status"), # JSON
    path("server_players/", views.server_players, name="server_players"),  # JSON
    #path("character/<str:name>/inventory.json", views.character_inventory_json, name="char_inventory_json"), # JSON
    path("character/<str:name>/inventory.json", views.character_inventory, name="character_inventory"),
    path("character/<str:name>/equipment.json", views.character_equipment, name="character_equipment"),
    path("character/<str:name>/depot.json", views.character_depot, name="character_depot"),
    
    path("community/search-character/", views.search_character, name="search_character"),
    path("character/<str:name>/", views.character_detail, name="character_detail"),
    
    path("online/", views.online_list, name="online_list"),       
    path("server_info/", views.server_info, name="server_info"),
    path("accounts/signup/", views_register.register, name="signup"),  # make a new game account
    path("accounts/signup/done/", views_register.signup_done, name="signup_done"),
    path("accounts/link/", views.signup, name="signup_link"),  # link a game account made elsewhere
    path("invite/<str:name>/", views_register.invite, name="invite"),
    path("go/<str:which>/", views_register.go, name="go"),
    path("accounts/signup/confirm/<uidb64>/<token>/", views.signup_confirm, name="signup_confirm"),


    path("bazaar/", bazaar_list, name="bazaar_list"),
    path("bazaar/sell/", bazaar_sell, name="bazaar_sell"),
    path("bazaar/<int:offer_id>/", bazaar_offer, name="bazaar_offer"),
    path("bazaar/<int:offer_id>/bid/", bazaar_bid, name="bazaar_bid"),
    path("bazaar/<int:offer_id>/buy/", views_market.buy_brl, name="bazaar_buy_brl"),
    path("bazaar/buy/status/", views_market.buy_status, name="bazaar_buy_status"),
    path("bazaar/<int:offer_id>/reserve/", views_p2p.reserve, name="p2p_reserve"),
    path("account/trades/", views_p2p.trades, name="account_trades"),
    path("account/trades/<int:trade_id>/paid/", views_p2p.mark_paid, name="p2p_paid"),
    path("account/trades/<int:trade_id>/cancel/", views_p2p.cancel, name="p2p_cancel"),
    path("account/trades/<int:trade_id>/confirm/", views_p2p.confirm, name="p2p_confirm"),
    path("account/trades/<int:trade_id>/dispute/", views_p2p.dispute, name="p2p_dispute"),
    path("guide/crypto/", _GONE, name="guide_crypto"),  # coins only since 2026-11-26
    path("bazaar/mercadopago/connect/", views_market.mp_connect, name="bazaar_mp_connect"),
    path("bazaar/mercadopago/callback/", views_market.mp_callback, name="bazaar_mp_callback"),
    path("bazaar/mercadopago/disconnect/", views_market.mp_disconnect, name="bazaar_mp_disconnect"),
    path("bazaar/mercadopago/webhook/", views_market.mp_webhook, name="bazaar_mp_webhook"),

    
    path("account/", views.account_manage, name="account_manage"),
    path("account/streamer/", views_streamers.streamer_page, name="streamer"),
    path("account/streamer/twitch/", views_streamers.twitch_connect, name="streamer_twitch_connect"),
    path("account/streamer/twitch/callback/", views_streamers.twitch_callback, name="streamer_twitch_callback"),
    path("account/characters/new/", views.account_character_create, name="account_character_create"),
    path("account/characters/<int:pid>/edit/", views.account_character_edit, name="account_character_edit"),
    path("account/characters/<int:pid>/delete/", views.account_character_delete, name="account_character_delete"),
    
    # authentication URLs
    path("accounts/password_reset/",
         auth_views.PasswordResetView.as_view(
             template_name="registration/reset_form.html", form_class=GamePasswordResetForm),
         name="password_reset"),
    path("accounts/password_reset/done/",
         auth_views.PasswordResetDoneView.as_view(
             template_name="registration/reset_done.html"),
         name="password_reset_done"),
    path("accounts/reset/<uidb64>/<token>/",
         auth_views.PasswordResetConfirmView.as_view(
             template_name="registration/reset_confirm.html", form_class=GameSetPasswordForm),
         name="password_reset_confirm"),
    path("accounts/reset/done/",
         auth_views.PasswordResetCompleteView.as_view(
             template_name="registration/reset_complete.html"),
         name="password_reset_complete"),

    path("accounts/password_change/",
         auth_views.PasswordChangeView.as_view(
             template_name="registration/change_form.html", form_class=GamePasswordChangeForm),
         name="password_change"),
    path("accounts/password_change/done/",
         auth_views.PasswordChangeDoneView.as_view(
             template_name="registration/change_done.html"),
         name="password_change_done"),

    path("accounts/", include("django.contrib.auth.urls")),  # optional

    path("donate/", views_store.donate, name="donate"),

    # Stripe
    path("store/stripe/create-session/", views_store.create_checkout_session, name="store_create_checkout"),
    path("store/stripe/webhook/", views_store.stripe_webhook, name="store_stripe_webhook"),

    # PayPal
    path("donate/pix/claim/", views_store.pix_claim, name="store_pix_claim"),
    path("donate/mercadopago/pix/", views_store.mp_pix_create, name="mp_pix_create"),
    path("donate/mercadopago/status/", views_store.mp_pix_status, name="mp_pix_status"),
    path("donate/mercadopago/webhook/", views_store.mp_webhook, name="mp_webhook"),
    path("store/paypal/create/", views_store.paypal_create, name="store_paypal_create"),
    path("store/paypal/capture/", views_store.paypal_capture, name="store_paypal_capture"),

    # Results
    path("store/success/", views_store.store_success, name="store_success"),
    path("store/cancel/", views_store.store_cancel, name="store_cancel"),

    path("last-kills/", views.last_kills, name="last_kills"),
    path("team/", views.team, name="team"),
    path("bans/", views_bans.bans_list, name="bans_list"),
    path("houses/", views_houses.houses_list, name="houses_list"),
    path("house/<int:house_id>/", views_houses.house_detail, name="house_detail"),
    path("rules/", views.rules, name="rules"),
    path("commands/", views.commands, name="commands"),

    path("systems/", _GONE, name="systems_index"),
    path("systems/cooking/", _GONE, name="systems_cooking"),
    path("systems/farming/", _GONE, name="systems_farming"),
    # Forge is disabled on the server; page hidden. Re-enable together with the forge in game.cpp.
    # path("systems/forge/", views_systems.forge_detail, name="systems_forge"),
    path("systems/gates/", _GONE, name="systems_gates"),
    path("library/hunting-guide/", _GONE, name="hunting_guide"),
    path("systems/refine/", _GONE, name="systems_refine"),
    path("systems/playershop/", _GONE, name="systems_playershop"),
    path("systems/durability/", _GONE, name="systems_durability"),
    path("systems/spells/", _GONE, name="systems_spells"),
    path("systems/character-market/", _GONE, name="systems_charmarket"),
    path("systems/<str:key>/", _GONE, name="systems_profession"),
    
    path("news/", views_news.news_list, name="news_list"),
    path("news/archive/", views_news.news_archive, name="news_archive"),
    path("news/<int:year>/<int:month>/", views_news.news_archive_month, name="news_archive_month"),
    path("news/<slug:slug>/", views_news.news_detail, name="news_detail"),
    path("tinymce/", include("tinymce.urls")),
]