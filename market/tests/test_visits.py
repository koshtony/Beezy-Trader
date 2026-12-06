"""Visitor counts: what is counted, privacy, the totals and the staff-only page."""

import datetime as dt
from unittest import mock

from django.contrib.auth.models import AnonymousUser, User
from django.http import HttpResponseNotModified
from django.test import RequestFactory, TestCase, override_settings
from django.urls import resolve
from django.utils import timezone

from market import visits
from market.models import PageViewDay, VisitorDay, VisitSalt

PHONE = "Mozilla/5.0 (Linux; Android 14; SM-A155F) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Mobile Safari/537.36"
LAPTOP = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


class CountingTests(TestCase):
    def get(self, url, ua=PHONE, **extra):
        return self.client.get(url, HTTP_USER_AGENT=ua, **extra)

    def test_visitors_and_page_views(self):
        self.assertEqual(self.get("/method/").status_code, 200)
        self.get("/method/")
        self.get("/data/")
        self.get("/method/", ua=LAPTOP)
        today = timezone.localdate()
        self.assertEqual(VisitorDay.objects.filter(date=today).count(), 2)  # phone and laptop
        self.assertEqual(sorted(VisitorDay.objects.values_list("views", flat=True)), [1, 3])
        self.assertEqual(dict(PageViewDay.objects.values_list("path", "views")), {"/method/": 3, "/data/": 1})
        self.assertEqual(VisitorDay.objects.get(views=3).landing, "/method/")

    def test_not_counted(self):
        staff = User.objects.create_user("owner", password="x", is_staff=True)
        self.get("/method/", ua="Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)")
        self.get("/method/", ua="WhatsApp/2.24.25.78 A")  # link preview
        self.get("/method/", ua="python-requests/2.32")
        self.get("/method/", ua="")
        self.get("/method/", HTTP_HX_REQUEST="true")
        self.get("/method/", HTTP_SEC_PURPOSE="prefetch")
        self.get("/api/market/summary")
        self.get("/healthz")
        self.get("/stocks/NOPE/")  # 404
        self.client.force_login(staff)
        self.get("/method/")
        self.assertFalse(VisitorDay.objects.exists())
        self.assertFalse(PageViewDay.objects.exists())

    def test_a_cached_page_304_still_counts(self):
        request = RequestFactory().get("/method/", HTTP_USER_AGENT=PHONE)
        request.resolver_match = resolve("/method/")
        request.user = AnonymousUser()
        visits.VisitMiddleware(lambda r: HttpResponseNotModified())(request)
        self.assertEqual(VisitorDay.objects.count(), 1)

    def test_a_counting_error_never_breaks_the_page(self):
        with mock.patch.object(visits, "record", side_effect=RuntimeError("database locked")):
            self.assertEqual(self.get("/method/").status_code, 200)

    def test_referrer(self):
        self.get("/method/", HTTP_REFERER="https://www.google.com/search?q=nse")
        self.get("/data/", HTTP_REFERER="http://testserver/method/")  # within the site
        self.get("/method/", ua=LAPTOP, HTTP_REFERER="http://testserver/")
        self.assertEqual(sorted(VisitorDay.objects.values_list("referrer", flat=True)), ["", "google.com"])


class PrivacyTests(TestCase):
    def test_no_ip_stored_and_salt_changes_daily(self):
        rf = RequestFactory()
        request = rf.get("/", HTTP_USER_AGENT=PHONE, REMOTE_ADDR="196.201.214.10")
        d1, d2 = dt.date(2026, 12, 7), dt.date(2026, 12, 8)
        a, b = visits.visitor_id(request, d1), visits.visitor_id(request, d2)
        self.assertNotEqual(a, b)  # the same person is a different visitor tomorrow
        self.assertNotIn("196", a)
        self.assertEqual(list(VisitSalt.objects.values_list("date", flat=True)), [d2])  # yesterday's salt deleted
        visits._salt = None  # another worker reads the same salt from the database
        self.assertEqual(visits.visitor_id(request, d2), b)

    @override_settings(NINJA_NUM_PROXIES=1)
    def test_client_address_behind_the_proxy(self):
        request = RequestFactory().get("/", REMOTE_ADDR="10.0.0.2", HTTP_X_FORWARDED_FOR="1.2.3.4, 196.201.214.10")
        self.assertEqual(visits.client_ip(request), "196.201.214.10")  # the address the platform's proxy saw
        with override_settings(NINJA_NUM_PROXIES=0):
            self.assertEqual(visits.client_ip(request), "10.0.0.2")


class SummaryAndPageTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        for i, (ago, views, ref) in enumerate([(0, 3, ""), (0, 1, "google.com"), (2, 2, "facebook.com"), (40, 5, "")]):
            VisitorDay.objects.create(date=self.today - dt.timedelta(days=ago), visitor=f"v{i}", views=views, referrer=ref)
        PageViewDay.objects.create(date=self.today, path="/", views=4)
        PageViewDay.objects.create(date=self.today - dt.timedelta(days=2), path="/stocks/SCOM/", views=2)

    def test_summary(self):
        s = visits.summary(30)
        self.assertEqual(len(s["series"]), 30)
        self.assertEqual(s["series"][-1], {"date": self.today, "visitors": 2, "views": 4})
        self.assertEqual((s["visitors_today"], s["visits_7"], s["visits"], s["views"], s["direct"]), (2, 3, 3, 6, 1))
        self.assertEqual([p["path"] for p in s["pages"]], ["/", "/stocks/SCOM/"])
        self.assertEqual([(r["referrer"], r["visits"]) for r in s["referrers"]], [("facebook.com", 1), ("google.com", 1)])
        self.assertEqual(visits.summary(90)["visits"], 4)

    def test_stats_page_is_staff_only(self):
        page = self.client.get("/stats/")
        self.assertEqual(page.status_code, 302)
        self.assertIn("/admin/login/", page["Location"])
        self.client.force_login(User.objects.create_user("owner", password="x", is_staff=True))
        page = self.client.get("/stats/?days=7")
        self.assertContains(page, "Visitors today")
        self.assertContains(page, "/stocks/SCOM/")
        self.assertContains(page, "google.com")
        self.assertContains(page, 'id="visits-data"')
        self.assertContains(page, 'name="robots" content="noindex"')
        self.assertContains(self.client.get("/stats/?days=abc"), "last 30 days")
        self.assertContains(self.client.get("/method/"), 'href="/stats/"')  # footer link for staff
        self.assertFalse(VisitorDay.objects.filter(views=1, referrer="", date=self.today).exclude(visitor__startswith="v").exists())
