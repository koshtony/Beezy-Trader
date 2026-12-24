"""Accounts: sign-up with an emailed code, sign-in by password or passkey, following stocks, saved portfolios."""

import datetime as dt
import json
import re

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import EmailCode, Passkey, SavedPortfolio, Watch
from accounts.services import MAX_ATTEMPTS
from accounts.tests.softkey import SoftPasskey
from market.models import Stock
from market.tests import test_api  # its sample market, not its tests (importing the class would re-run them)

User = get_user_model()
PW = "kilimanjaro-shares-42"


def code_from(message) -> str:
    return re.search(r"\b(\d{6})\b", message.body).group(1)


class SignUpTests(TestCase):
    def setUp(self):
        cache.clear()

    def register(self, email="Wanjiku@Example.com", **extra):
        data = {"name": "Wanjiku", "email": email, "password": PW, "password2": PW, **extra}
        return self.client.post("/account/register/", data)

    def test_register_then_activate_with_the_emailed_code(self):
        r = self.register()
        self.assertRedirects(r, "/account/activate/")
        user = User.objects.get(username="wanjiku@example.com")
        self.assertFalse(user.is_active)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["wanjiku@example.com"])
        code = code_from(mail.outbox[0])
        self.assertIn(code, mail.outbox[0].subject)
        self.assertNotIn(code, EmailCode.objects.get().code_hash)  # only a keyed hash is stored
        self.assertContains(self.client.get("/account/activate/"), "wanjiku@example.com")
        r = self.client.post("/account/activate/", {"code": f"{code[:3]} {code[3:]}"})  # spaces are fine
        self.assertRedirects(r, "/account/stocks/", fetch_redirect_response=False)  # next: pick your stocks
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertContains(self.client.get("/account/"), "Signed in as")
        self.assertEqual(self.client.post("/account/activate/", {"code": code}).status_code, 302)  # nothing pending now

    def test_wrong_and_expired_codes(self):
        self.register()
        code = code_from(mail.outbox[0])
        wrong = "000000" if code != "000000" else "111111"
        r = self.client.post("/account/activate/", {"code": wrong})
        self.assertContains(r, f"{MAX_ATTEMPTS - 1} attempts left")
        for _ in range(MAX_ATTEMPTS - 1):
            self.client.post("/account/activate/", {"code": wrong})
        self.assertContains(self.client.post("/account/activate/", {"code": code}), "Too many wrong codes")
        self.assertFalse(User.objects.get().is_active)
        EmailCode.objects.update(created_at=timezone.now() - dt.timedelta(minutes=5))  # past the resend wait
        self.client.post("/account/activate/", {"action": "resend"})
        fresh = code_from(mail.outbox[-1])
        EmailCode.objects.filter(used_at__isnull=True).update(expires_at=timezone.now() - dt.timedelta(seconds=1))
        self.assertContains(self.client.post("/account/activate/", {"code": fresh}), "expired")

    def test_resend_waits_a_minute(self):
        self.register()
        r = self.client.post("/account/activate/", {"action": "resend"}, follow=True)
        self.assertEqual(len(mail.outbox), 1)
        self.assertContains(r, "Wait a minute")

    def test_an_existing_account_is_not_revealed(self):
        User.objects.create_user("wanjiku@example.com", "wanjiku@example.com", PW)
        r = self.register()
        self.assertRedirects(r, "/account/activate/")  # same as a new address
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(mail.outbox[0].subject, "You already have a Beezy Markets account")

    def test_validation(self):
        r = self.register(password2="something-else")
        self.assertContains(r, "don&#x27;t match")
        self.assertContains(self.client.post("/account/register/", {"email": "x@example.com", "password": "123", "password2": "123"}),
                            "too short")
        self.assertFalse(User.objects.exists())

    @override_settings(EMAIL_READY=False)
    def test_sign_ups_closed_until_email_is_set_up(self):
        self.assertContains(self.client.get("/account/register/"), "email delivery is set up")
        self.register()
        self.assertFalse(User.objects.exists())


class SignInTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("amina@example.com", "amina@example.com", PW, first_name="Amina")

    def test_password_sign_in_and_out(self):
        r = self.client.post("/account/login/", {"email": "AMINA@example.com", "password": PW, "next": "/screener/"})
        self.assertRedirects(r, "/screener/", fetch_redirect_response=False)
        self.assertContains(self.client.get("/method/"), "★ Amina")
        self.client.post("/account/logout/")
        self.assertContains(self.client.get("/method/"), "Sign in")

    def test_wrong_password_and_lockout(self):
        for _ in range(8):
            self.assertContains(self.client.post("/account/login/", {"email": "amina@example.com", "password": "nope"}),
                                "Wrong email or password")
        r = self.client.post("/account/login/", {"email": "amina@example.com", "password": PW})
        self.assertContains(r, "Too many attempts")

    def test_external_next_is_ignored(self):
        r = self.client.post("/account/login/", {"email": "amina@example.com", "password": PW, "next": "https://evil.example/"})
        self.assertRedirects(r, "/", fetch_redirect_response=False)

    def test_unactivated_account_is_sent_to_enter_a_code(self):
        self.user.is_active = False
        self.user.save()
        r = self.client.post("/account/login/", {"email": "amina@example.com", "password": PW})
        self.assertRedirects(r, "/account/activate/")
        self.assertEqual(len(mail.outbox), 1)

    def test_forgot_and_reset_password(self):
        r = self.client.post("/account/forgot/", {"email": "amina@example.com"})
        self.assertRedirects(r, "/account/reset/")
        code = code_from(mail.outbox[0])
        new = "nairobi-bourse-2026"
        r = self.client.post("/account/reset/", {"code": code, "password": new, "password2": new})
        self.assertRedirects(r, "/account/", fetch_redirect_response=False)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(new))
        self.client.post("/account/forgot/", {"email": "nobody@example.com"})  # same page, no email
        self.assertEqual(len(mail.outbox), 1)

    def test_delete_account(self):
        self.client.force_login(self.user)
        self.client.post("/account/delete/", {"password": "wrong"})
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
        self.client.post("/account/delete/", {"password": PW})
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())


class PasskeyTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("baraka@example.com", "baraka@example.com", PW)
        self.key = SoftPasskey()

    def post_json(self, url, body=None):
        return self.client.post(url, json.dumps(body or {}), content_type="application/json")

    def add_passkey(self):
        self.client.force_login(self.user)
        options = self.post_json("/account/passkeys/options/").json()
        self.assertEqual(options["rp"]["id"], "testserver")
        self.assertEqual(options["authenticatorSelection"]["residentKey"], "required")
        r = self.post_json("/account/passkeys/register/", {"credential": self.key.create(options), "name": "My phone"})
        self.assertEqual(r.json(), {"ok": True, "name": "My phone"})
        self.client.logout()

    def test_add_a_passkey_then_sign_in_with_it(self):
        self.add_passkey()
        stored = Passkey.objects.get()
        self.assertEqual((stored.user, stored.name, stored.transports), (self.user, "My phone", ["internal"]))
        options = self.post_json("/account/passkey-login/options/").json()
        self.assertEqual(options["rpId"], "testserver")
        r = self.post_json("/account/passkey-login/verify/", {"credential": self.key.get(options), "next": "/news/"})
        self.assertEqual(r.json(), {"ok": True, "redirect": "/news/"})
        self.assertEqual(int(self.client.session["_auth_user_id"]), self.user.pk)
        stored.refresh_from_db()
        self.assertEqual(stored.sign_count, 1)
        self.assertIsNotNone(stored.last_used_at)

    def test_a_replayed_or_foreign_response_is_refused(self):
        self.add_passkey()
        options = self.post_json("/account/passkey-login/options/").json()
        answer = self.key.get(options)
        self.assertEqual(self.post_json("/account/passkey-login/verify/", {"credential": answer}).status_code, 200)
        self.client.logout()
        r = self.post_json("/account/passkey-login/verify/", {"credential": answer})  # challenge already used
        self.assertEqual(r.status_code, 400)
        options = self.post_json("/account/passkey-login/options/").json()
        r = self.post_json("/account/passkey-login/verify/", {"credential": SoftPasskey().get(options)})
        self.assertEqual(r.status_code, 400)
        self.assertIn("isn't registered here", r.json()["error"])
        options = self.post_json("/account/passkey-login/options/").json()
        options["challenge"] = "AAAA"  # signed for a different challenge
        self.assertEqual(self.post_json("/account/passkey-login/verify/", {"credential": self.key.get(options)}).status_code, 400)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_passkeys_need_a_signed_in_user_to_add_and_belong_to_active_accounts(self):
        r = self.post_json("/account/passkeys/options/")
        self.assertEqual(r.status_code, 302)
        self.add_passkey()
        self.user.is_active = False
        self.user.save()
        options = self.post_json("/account/passkey-login/options/").json()
        self.assertEqual(self.post_json("/account/passkey-login/verify/", {"credential": self.key.get(options)}).status_code, 400)


class PersonalPagesTests(TestCase):
    """Following stocks narrows the pages to them; saved portfolios are valued at today's prices."""

    @classmethod
    def setUpTestData(cls):
        test_api.PipelineApiTests.setUpTestData.__func__(cls)  # the same small synthetic market, without its tests

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("kamau@example.com", "kamau@example.com", PW, first_name="Kamau")

    def test_follow_and_pages_narrow_to_followed_stocks(self):
        r = self.client.post("/account/watch/GOOD/", HTTP_HX_REQUEST="true", HTTP_HX_CURRENT_URL="http://testserver/stocks/GOOD/")
        self.assertEqual(r["HX-Redirect"], "/account/login/?next=%2Fstocks%2FGOOD%2F")  # anonymous: sign in first
        self.client.force_login(self.user)
        r = self.client.post("/account/watch/GOOD/", HTTP_HX_REQUEST="true")
        self.assertContains(r, "★ Following")
        self.client.post("/account/watch/BANK/")
        self.assertEqual(set(Watch.objects.values_list("stock__ticker", flat=True)), {"GOOD", "BANK"})

        screener = self.client.get("/screener/").content.decode()
        self.assertIn("My stocks · 2", screener)
        self.assertIn('href="/stocks/GOOD/"', screener)
        self.assertNotIn('href="/stocks/WILD/"', screener)
        rows = self.client.get("/api/ui/screener?scope=mine").content.decode()
        self.assertNotIn("/stocks/WILD/", rows)
        self.assertIn("/stocks/WILD/", self.client.get("/api/ui/screener?scope=all").content.decode())
        self.assertContains(self.client.get("/"), "Your stocks")
        self.assertContains(self.client.get("/news/"), "scope=mine")
        news = self.client.get("/api/ui/news?scope=mine&limit=50").content.decode()
        self.assertIn("GOOD", news)
        self.assertNotIn("LOSS issues profit warning", news)
        self.assertContains(self.client.get("/stocks/GOOD/"), "★ Following")

        self.client.post("/account/scope/", {"show": "all", "next": "/screener/"})
        self.assertIn('href="/stocks/WILD/"', self.client.get("/screener/").content.decode())
        self.client.post("/account/watch/GOOD/")
        self.assertFalse(Watch.objects.filter(stock__ticker="GOOD").exists())

    def test_save_a_portfolio_and_value_it(self):
        self.client.force_login(self.user)
        page = self.client.get("/api/ui/calculator?amount=100000&profile=steady&horizon=1&unit=years&costs=1").content.decode()
        self.assertIn("Save this portfolio", page)
        r = self.client.post("/account/portfolios/save/", {"amount": "100000.0", "profile": "steady", "horizon": "1.0",
                                                            "unit": "years", "costs": "1", "name": "Retirement"},
                             HTTP_HX_REQUEST="true")
        self.assertContains(r, "Saved as “Retirement”")
        saved = SavedPortfolio.objects.get()
        self.assertEqual((saved.user, saved.amount, saved.profile), (self.user, 100000.0, "steady"))
        self.assertTrue(saved.holdings and all(h["shares"] > 0 for h in saved.holdings))
        first = saved.holdings[0]
        Stock.objects.get(ticker=first["ticker"]).analytics.__class__.objects.filter(stock__ticker=first["ticker"]).update(
            last_price=first["price"] * 1.1)
        from accounts.services import value
        v = value(saved)
        row = next(h for h in v["rows"] if h["ticker"] == first["ticker"])
        self.assertAlmostEqual(row["change"], 0.10, places=6)
        self.assertAlmostEqual(row["gain"], first["shares"] * first["price"] * 1.1 - first["cost"], places=4)
        self.assertContains(self.client.get("/account/"), "Retirement")
        self.assertContains(self.client.get("/"), "Retirement")
        anon = self.client_class()
        self.assertIn("create an account", anon.get("/api/ui/calculator?amount=100000&profile=steady&horizon=1&unit=years").content.decode())
        other = User.objects.create_user("other@example.com", "other@example.com", PW)
        self.client.force_login(other)
        self.client.post(f"/account/portfolios/{saved.pk}/delete/")  # not theirs
        self.assertTrue(SavedPortfolio.objects.filter(pk=saved.pk).exists())


class MyStocksTests(TestCase):
    """The My stocks page, and every page adapting to the chosen stocks (with All stocks one click away)."""

    @classmethod
    def setUpTestData(cls):
        test_api.PipelineApiTests.setUpTestData.__func__(cls)

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("njeri@example.com", "njeri@example.com", PW)
        self.client.force_login(self.user)

    def choose(self, *tickers, **extra):
        return self.client.post("/account/stocks/", {"tickers": list(tickers), **extra})

    def test_page_lists_every_stock_by_sector_and_saving_replaces_the_list(self):
        page = self.client.get("/account/stocks/")
        self.assertContains(page, "Banking · 2")
        self.assertContains(page, 'value="GOOD"')
        self.assertContains(page, "+ Top picks")
        Watch.objects.create(user=self.user, stock=Stock.objects.get(ticker="WILD"))
        r = self.choose("GOOD", "BANK", "NOPE")  # an unknown ticker is ignored
        self.assertRedirects(r, "/", fetch_redirect_response=False)
        self.assertEqual(set(Watch.objects.values_list("stock__ticker", flat=True)), {"GOOD", "BANK"})
        self.assertTrue(self.user.profile.show_mine)
        self.assertContains(self.client.get("/account/stocks/"), 'value="GOOD" checked')
        r = self.choose(next="/screener/")
        self.assertRedirects(r, "/screener/", fetch_redirect_response=False)
        self.assertFalse(Watch.objects.exists())
        self.user.profile.refresh_from_db()
        self.assertFalse(self.user.profile.show_mine)
        self.client.logout()
        self.assertRedirects(self.client.get("/account/stocks/"), "/account/login/?next=/account/stocks/", fetch_redirect_response=False)

    def test_dashboard_picks_movers_and_chart_come_from_my_stocks(self):
        self.choose("GOOD", "BANK", "WILD")
        page = self.client.get("/").content.decode()
        self.assertIn("Top picks · your stocks", page)
        from market import queries
        recs = queries.recommendations_for({"GOOD", "BANK", "WILD"})
        picked = {p["ticker"] for k in ("top5", "high_risk_high_gain", "low_risk_low_gain") for p in recs[k]}
        self.assertTrue(picked and picked <= {"GOOD", "BANK", "WILD"})
        self.assertIn("/api/ui/movers?kind=gainers&scope=mine", page)
        self.assertIn('data-scope="mine"', page)
        movers = self.client.get("/api/ui/movers?kind=volatile&scope=mine").content.decode()
        self.assertNotIn("STDY", movers)
        tickers = {p["ticker"] for p in self.client.get("/api/recommendations/scatter?scope=mine").json()}
        self.assertTrue(tickers and tickers <= {"GOOD", "BANK", "WILD"})
        self.client.post("/account/scope/", {"show": "all"})
        self.assertIn("Top 5 Picks", self.client.get("/").content.decode())

    def test_no_qualifying_stock_says_so(self):
        self.choose("LOSS")  # loss-making: never a pick
        self.assertContains(self.client.get("/"), "None of your stocks qualify as a pick")
        r = self.client.get("/api/ui/calculator?amount=100000&profile=steady&horizon=1&unit=years&mine=1")
        self.assertContains(r, "None of your stocks can go into a portfolio")

    def test_calculator_builds_from_my_stocks(self):
        self.choose("GOOD", "BANK", "STDY")
        self.assertContains(self.client.get("/calculator/"), 'name="mine" value="1" checked')
        r = self.client.get("/api/ui/calculator?amount=100000&profile=steady&horizon=1&unit=years&costs=1&mine=1").content.decode()
        self.assertIn("from your stocks", r)
        self.client.post("/account/portfolios/save/", {"amount": "100000.0", "profile": "steady", "horizon": "1.0",
                                                        "unit": "years", "costs": "1", "mine": "1"}, HTTP_HX_REQUEST="true")
        held = {h["ticker"] for h in SavedPortfolio.objects.get().holdings}
        self.assertTrue(held and held <= {"GOOD", "BANK", "STDY"})

    def test_labs_macro_and_data_follow_the_choice(self):
        self.choose("TELE", "GOOD")
        self.assertContains(self.client.get("/api/ui/experiments/markov"), 'value="GOOD" selected')  # first of my stocks
        self.assertContains(self.client.get("/factors/"), "Share tables show the stocks you picked")
        self.assertContains(self.client.get("/data/"), '<option value="MINE" selected>★ My stocks (2)</option>', html=False)
        import csv, io
        r = self.client.get("/api/download/prices?ticker=MINE")
        self.assertIn("my-stocks", r["Content-Disposition"])
        rows = list(csv.DictReader(io.StringIO(b"".join(r.streaming_content).decode("utf-8-sig"))))
        self.assertEqual({row["ticker"] for row in rows}, {"TELE", "GOOD"})
        self.assertContains(self.client.get("/api/ui/data-preview/stocks?ticker=MINE"), "TELE")
        self.client.logout()
        self.assertEqual(self.client.get("/api/download/prices?ticker=MINE").status_code, 400)
