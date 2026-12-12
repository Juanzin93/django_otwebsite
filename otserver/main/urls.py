from pages import views_p2p
from pages import views_ai
from pages import views_crypto
from pages import views_cashout
"""
URL configuration for main project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include

from pages import views_bots
from pages import views_economy
from pages import views_trail
from pages import views_runes
from pages import views_stalls
from pages import views_gm
from pages.views_store import pix_admin as views_store_pix_admin

urlpatterns = [
    # staff pages about the autonomous bots (before admin/, which would take these URLs)
    path('admin/pix/', views_store_pix_admin, name='pix_admin'),
    path('admin/p2p/', views_p2p.p2p_admin, name='p2p_admin'),
    path('admin/ai/', views_ai.ai_admin, name='ai_admin'),
    path('admin/bots/', views_bots.bots_overview, name='bots_overview'),
    path('admin/economy/', views_economy.economy_report, name='economy_report'),
    path('admin/trail/', views_trail.trail_report, name='trail_report'),
    path('admin/runes/', views_runes.runes_report, name='runes_report'),
    path('admin/stalls/', views_stalls.stalls_report, name='stalls_report'),
    path('admin/gm/', views_gm.gm_report, name='gm_report'),
    path('admin/bots/<path:name>/', views_bots.bot_detail, name='bot_detail'),
    path('admin/', admin.site.urls),
    path('i18n/', include('django.conf.urls.i18n')),  # language-switcher POST target (set_language)
    path('', include('pages.urls')),
    path("accounts/", include("django.contrib.auth.urls")),
]
