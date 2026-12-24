"""sitemap.xml for search engines: the main pages and every analysed stock, with when each last changed.

Accounts, staff pages and the API are left out (robots.txt keeps crawlers away from them too).
"""

from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.sitemaps import Sitemap
from django.db.models import F
from django.urls import reverse

from .models import RecommendationRun, Stock


class _SiteSitemap(Sitemap):
    """Addresses on BEEZY_SITE_URL when it is set, so a sitemap fetched on another address lists the real one."""

    def get_protocol(self, protocol=None):
        site = settings.BEEZY.get("SITE_URL")
        return urlsplit(site).scheme if site else super().get_protocol(protocol)

    def get_domain(self, site=None):
        url = settings.BEEZY.get("SITE_URL")
        return urlsplit(url).netloc if url else super().get_domain(site)


class PagesSitemap(_SiteSitemap):
    changefreq = "daily"
    PAGES = [("dashboard", 1.0), ("screener", 0.9), ("news", 0.8), ("calculator", 0.7), ("factors", 0.7),
             ("experiments", 0.6), ("data", 0.6), ("method", 0.5)]

    def items(self):
        return self.PAGES

    def location(self, item):
        return reverse(item[0])

    def priority(self, item):
        return item[1]

    def lastmod(self, item):
        if item[0] == "method":
            return None  # the methodology changes with the code, not the data
        return RecommendationRun.objects.order_by("-created_at").values_list("created_at", flat=True).first()


class StocksSitemap(_SiteSitemap):
    changefreq = "daily"
    priority = 0.6

    def items(self):
        return (Stock.objects.filter(kind=Stock.KIND_EQUITY, analytics__isnull=False)
                .annotate(updated=F("analytics__computed_at")).order_by("ticker"))

    def location(self, item):
        return reverse("stock", args=[item.ticker])

    def lastmod(self, item):
        return item.updated


SITEMAPS = {"pages": PagesSitemap, "stocks": StocksSitemap}
