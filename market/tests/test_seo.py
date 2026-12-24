"""Search engines: sitemap.xml, robots.txt, canonical links and Google Search Console verification."""

import re

from django.core.cache import cache
from django.test import TestCase, override_settings

from market.tests import test_api  # its sample market, not its tests

SITE = "https://beezy-markets.com"


def beezy(**extra):
    from django.conf import settings
    return override_settings(BEEZY={**settings.BEEZY, **extra})


class SeoTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        test_api.PipelineApiTests.setUpTestData.__func__(cls)

    def setUp(self):
        cache.clear()

    def test_sitemap_lists_pages_and_stocks_not_private_ones(self):
        r = self.client.get("/sitemap.xml")
        self.assertEqual(r.status_code, 200)
        self.assertIn("xml", r["Content-Type"])
        xml = r.content.decode()
        locs = re.findall(r"<loc>([^<]+)</loc>", xml)
        for path in ("/", "/screener/", "/news/", "/calculator/", "/factors/", "/experiments/", "/data/", "/method/",
                     "/stocks/GOOD/", "/stocks/TELE/"):
            self.assertIn(f"http://testserver{path}", locs)  # the request's scheme: https on the live site
        self.assertFalse([u for u in locs if re.search(r"/(account|admin|stats|api)/", u)])
        self.assertIn("<lastmod>", xml)
        self.assertIn("<priority>1.0</priority>", xml)

    def test_sitemap_uses_the_main_address(self):
        with beezy(SITE_URL=SITE):
            xml = self.client.get("/sitemap.xml").content.decode()
        self.assertIn(f"<loc>{SITE}/stocks/GOOD/</loc>", xml)
        self.assertNotIn("testserver", xml)

    def test_robots(self):
        body = self.client.get("/robots.txt").content.decode()
        for line in ("Disallow: /api/", "Disallow: /admin/", "Disallow: /account/", "Disallow: /stats/",
                     "Sitemap: http://testserver/sitemap.xml"):
            self.assertIn(line, body)
        with beezy(SITE_URL=SITE), override_settings(ALLOWED_HOSTS=["testserver", "beezy-markets.com"]):
            other = self.client.get("/robots.txt").content.decode()  # testserver is not the main address
            main = self.client.get("/robots.txt", HTTP_HOST="beezy-markets.com", secure=True).content.decode()
        self.assertIn("Disallow: /\n", other)
        self.assertIn(f"Sitemap: {SITE}/sitemap.xml", other)
        self.assertNotIn("Disallow: /\n", main)
        self.assertIn("Disallow: /account/", main)

    def test_canonical_link_and_google_verification(self):
        page = self.client.get("/screener/?sort=pe").content.decode()
        self.assertNotIn('rel="canonical"', page)
        self.assertNotIn("google-site-verification", page)
        with beezy(SITE_URL=SITE, GOOGLE_SITE_VERIFICATION="abc123XYZ"):
            page = self.client.get("/screener/?sort=pe").content.decode()
        self.assertIn(f'<link rel="canonical" href="{SITE}/screener/">', page)
        self.assertIn('<meta name="google-site-verification" content="abc123XYZ">', page)
