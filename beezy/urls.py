from django.contrib import admin
from django.contrib.sitemaps.views import sitemap
from django.urls import include, path
from django.views.decorators.cache import cache_page

from market import views
from market.sitemaps import SITEMAPS
from market.api import api

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("screener/", views.screener, name="screener"),
    path("stocks/<str:ticker>/", views.stock, name="stock"),
    path("calculator/", views.calculator, name="calculator"),
    path("experiments/", views.experiments_page, name="experiments"),
    path("factors/", views.factors_page, name="factors"),
    path("data/", views.data_page, name="data"),
    path("news/", views.news_page, name="news"),
    path("method/", views.method, name="method"),
    path("stats/", views.stats_page, name="stats"),
    path("account/", include("accounts.urls")),
    path("api/", api.urls),
    path("admin/", admin.site.urls),
    path("healthz", views.healthz, name="healthz"),
    path("robots.txt", views.robots_txt, name="robots"),
    path("sitemap.xml", cache_page(3600)(sitemap), {"sitemaps": SITEMAPS}, name="django.contrib.sitemaps.views.sitemap"),
    # favicon, app icons and manifest at fixed root addresses
    *[path(name, views.public_file, {"name": name}) for name in views.PUBLIC_FILES],
]
