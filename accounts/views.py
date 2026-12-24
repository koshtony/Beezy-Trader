"""Sign-up with an emailed activation code, sign-in with a password or a passkey, and personal settings."""

import logging
from urllib.parse import urlencode, urlparse

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login, logout
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from market import queries
from market.models import Stock
from market.services.portfolio import PROFILES, CalculatorError
from market.visits import client_ip

from . import passkeys
from .forms import CodeForm, DeleteAccountForm, ForgotForm, LoginForm, RegisterForm, ResetForm
from .models import SavedPortfolio, Watch
from .services import CodeError, check_code, portfolios, profile_of, send_already_registered, send_code, watched

log = logging.getLogger("accounts")
User = get_user_model()
BACKEND = "django.contrib.auth.backends.ModelBackend"
PENDING, RESETTING = "account-pending-email", "account-reset-email"
MAX_PORTFOLIOS = 30


def _next(request, default="/") -> str:
    url = request.POST.get("next") or request.GET.get("next") or ""
    ok = url_has_allowed_host_and_scheme(url, allowed_hosts={request.get_host()}, require_https=request.is_secure())
    return url if ok and url.startswith("/") else default


def _limited(request, bucket: str, limit: int, seconds: int) -> bool:
    """True once this address has done `bucket` more than `limit` times in `seconds` (counts this attempt)."""
    key = f"acct-limit:{bucket}:{client_ip(request)}"
    n = cache.get(key, 0) + 1
    cache.set(key, n, seconds)
    return n > limit


def _sign_in(request, user):
    login(request, user, backend=BACKEND)
    profile_of(user)


# ---------------------------------------------------------------- sign up and activation
@never_cache
@require_http_methods(["GET", "POST"])
def register(request):
    if request.user.is_authenticated:
        return redirect("account")
    form = RegisterForm(request.POST or None)
    if request.method == "POST" and settings.EMAIL_READY and form.is_valid():
        if _limited(request, "register", 10, 3600):
            form.add_error(None, "Too many sign-ups from this connection. Try again later.")
        else:
            d = form.cleaned_data
            user = User.objects.filter(username=d["email"]).first()
            try:
                if user is not None and user.is_active:
                    send_already_registered(user, request)  # tell the owner, not the visitor
                else:
                    with transaction.atomic():
                        if user is None:
                            user = User(username=d["email"], email=d["email"], is_active=False)
                        user.first_name = d["name"].strip()
                        user.set_password(d["password"])
                        user.save()
                        profile_of(user)
                    send_code(user, "activate", request)
            except CodeError as exc:
                messages.info(request, str(exc))
            except Exception as exc:
                log.error("activation email failed: %s", exc)
                form.add_error(None, "We couldn't send the email just now. Try again in a few minutes.")
            if not form.errors:
                request.session[PENDING] = d["email"]
                return redirect("activate")
    return render(request, "accounts/register.html", {"form": form, "email_ready": settings.EMAIL_READY})


@never_cache
@require_http_methods(["GET", "POST"])
def activate(request):
    email = request.session.get(PENDING)
    if not email:
        return redirect("register")
    form = CodeForm(request.POST or None)
    if request.method == "POST" and request.POST.get("action") == "resend":
        user = User.objects.filter(username=email, is_active=False).first()
        try:
            if user is not None:
                send_code(user, "activate", request)
            messages.info(request, f"If {email} is waiting to be activated, a new code is on its way.")
        except CodeError as exc:
            messages.info(request, str(exc))
        except Exception as exc:
            log.error("activation email failed: %s", exc)
            messages.error(request, "We couldn't send the email just now. Try again in a few minutes.")
        return redirect("activate")
    if request.method == "POST" and form.is_valid():
        user = User.objects.filter(username=email, is_active=False).first()
        try:
            if user is None:
                raise CodeError("That code isn't right.")
            check_code(user, "activate", form.cleaned_data["code"])
        except CodeError as exc:
            form.add_error("code", str(exc))
        else:
            user.is_active = True
            user.save(update_fields=["is_active"])
            request.session.pop(PENDING, None)
            _sign_in(request, user)
            messages.success(request, "Your account is active. Now pick the stocks you're interested in: every page will open on them.")
            return redirect("customise")
    return render(request, "accounts/activate.html", {"form": form, "email": email})


# ---------------------------------------------------------------- sign in / out
@never_cache
@require_http_methods(["GET", "POST"])
def login_view(request):
    if request.user.is_authenticated:
        return redirect(_next(request))
    form = LoginForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        email, pw = form.cleaned_data["email"], form.cleaned_data["password"]
        fails_key = f"acct-fails:{client_ip(request)}:{email}"
        if cache.get(fails_key, 0) >= 8:
            form.add_error(None, "Too many attempts. Wait 15 minutes, or reset your password.")
        else:
            user = User.objects.filter(username=email).first()
            if user is not None and user.check_password(pw) and user.is_active:
                cache.delete(fails_key)
                _sign_in(request, user)
                return redirect(_next(request))
            if user is not None and not user.is_active and user.check_password(pw):
                request.session[PENDING] = email  # signed up but never entered the code
                try:
                    send_code(user, "activate", request)
                except CodeError:
                    pass
                except Exception as exc:
                    log.error("activation email failed: %s", exc)
                messages.info(request, "Your account isn't active yet. Enter the code we emailed you.")
                return redirect("activate")
            cache.set(fails_key, cache.get(fails_key, 0) + 1, 900)
            form.add_error(None, "Wrong email or password.")
    return render(request, "accounts/login.html", {"form": form, "next": _next(request, "")})


@require_POST
def logout_view(request):
    logout(request)
    messages.info(request, "You're signed out.")
    return redirect("dashboard")


@require_POST
def passkey_login_options(request):
    if _limited(request, "passkey-login", 30, 300):
        return JsonResponse({"error": "Too many attempts. Wait a few minutes."}, status=429)
    return HttpResponse(passkeys.login_options(request), content_type="application/json")


@require_POST
def passkey_login_verify(request):
    try:
        data = passkeys.parse(request.body)
        user = passkeys.authenticate(request, data["credential"])
    except passkeys.PasskeyError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    _sign_in(request, user)
    nxt = str(data.get("next") or "/")
    ok = url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}) and nxt.startswith("/")
    return JsonResponse({"ok": True, "redirect": nxt if ok else "/"})


# ---------------------------------------------------------------- forgotten password
@never_cache
@require_http_methods(["GET", "POST"])
def forgot(request):
    form = ForgotForm(request.POST or None)
    if request.method == "POST" and settings.EMAIL_READY and form.is_valid():
        email = form.cleaned_data["email"]
        if not _limited(request, "forgot", 10, 3600):
            user = User.objects.filter(username=email, is_active=True).first()
            try:
                if user is not None:
                    send_code(user, "reset", request)
            except CodeError:
                pass  # same answer either way: never reveal whether an address has an account
            except Exception as exc:
                log.error("reset email failed: %s", exc)
        request.session[RESETTING] = email
        return redirect("reset")
    return render(request, "accounts/forgot.html", {"form": form, "email_ready": settings.EMAIL_READY})


@never_cache
@require_http_methods(["GET", "POST"])
def reset(request):
    email = request.session.get(RESETTING)
    if not email:
        return redirect("forgot")
    user = User.objects.filter(username=email, is_active=True).first()
    form = ResetForm(request.POST or None, user=user)
    if request.method == "POST" and form.is_valid():
        try:
            if user is None:
                raise CodeError("That code isn't right.")
            check_code(user, "reset", form.cleaned_data["code"])
        except CodeError as exc:
            form.add_error("code", str(exc))
        else:
            user.set_password(form.cleaned_data["password"])
            user.save(update_fields=["password"])
            request.session.pop(RESETTING, None)
            _sign_in(request, user)
            messages.success(request, "Your password has been changed.")
            return redirect("account")
    return render(request, "accounts/reset.html", {"form": form, "email": email})


# ---------------------------------------------------------------- the account page
@never_cache
@login_required
def account(request):
    tickers = watched(request.user)
    rows = [r for r in queries.stock_rows(sort="ticker", desc=False) if r["ticker"] in set(tickers)]
    return render(request, "accounts/account.html", {
        "rows": rows, "portfolios": portfolios(request.user), "passkeys": request.user.passkeys.all(),
        "profile": profile_of(request.user), "delete_form": DeleteAccountForm(), "nav": "account",
    })


@login_required
@require_POST
def passkey_options(request):
    return HttpResponse(passkeys.registration_options(request, request.user), content_type="application/json")


@login_required
@require_POST
def passkey_register(request):
    try:
        data = passkeys.parse(request.body)
        key = passkeys.register(request, request.user, data["credential"], str(data.get("name") or ""))
    except passkeys.PasskeyError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    return JsonResponse({"ok": True, "name": key.name})


@login_required
@require_POST
def passkey_delete(request, pk: int):
    request.user.passkeys.filter(pk=pk).delete()
    messages.info(request, "Passkey removed. Remove it from your device's password manager too.")
    return redirect(reverse("account") + "#passkeys")


@login_required
@require_POST
def delete_account(request):
    form = DeleteAccountForm(request.POST)
    if form.is_valid() and request.user.check_password(form.cleaned_data["password"]):
        user = request.user
        logout(request)
        user.delete()
        messages.info(request, "Your account and everything saved with it have been deleted.")
        return redirect("dashboard")
    messages.error(request, "Wrong password: the account was not deleted.")
    return redirect(reverse("account") + "#delete")


# ---------------------------------------------------------------- following stocks, the page scope, portfolios
def _needs_login(request):
    """Anonymous clicks go to sign-in, then back to the page they were on (HTMX is redirected by header)."""
    if request.headers.get("HX-Request"):
        cur = urlparse(request.headers.get("HX-Current-URL", "/"))
        back = (cur.path or "/") + (f"?{cur.query}" if cur.query else "")
    else:
        back = _next(request)
    url = f"{reverse('login')}?{urlencode({'next': back})}"
    if request.headers.get("HX-Request"):
        resp = HttpResponse(status=204)
        resp["HX-Redirect"] = url
        return resp
    return redirect(url)


@require_POST
def watch_toggle(request, ticker: str):
    if not request.user.is_authenticated:
        return _needs_login(request)
    stock = get_object_or_404(Stock, ticker=ticker.upper()[:16])
    deleted, _ = Watch.objects.filter(user=request.user, stock=stock).delete()
    if not deleted:
        Watch.objects.create(user=request.user, stock=stock)
    if request.headers.get("HX-Request"):
        return render(request, "accounts/partials/watch_button.html",
                      {"ticker": stock.ticker, "on": not deleted, "compact": request.POST.get("compact") == "1"})
    return redirect(_next(request, reverse("stock", args=[stock.ticker])))


@require_POST
def scope(request):
    if not request.user.is_authenticated:
        return _needs_login(request)
    profile = profile_of(request.user)
    profile.show_mine = request.POST.get("show") == "mine"
    profile.save(update_fields=["show_mine"])
    return redirect(_next(request))


@require_POST
def portfolio_save(request):
    if not request.user.is_authenticated:
        return _needs_login(request)
    if request.user.portfolios.count() >= MAX_PORTFOLIOS:
        return render(request, "accounts/partials/portfolio_saved.html",
                      {"error": f"You can keep up to {MAX_PORTFOLIOS} portfolios. Delete one on your account page first."})
    if _limited(request, "save-portfolio", 30, 3600):  # each save re-runs the simulation
        return render(request, "accounts/partials/portfolio_saved.html", {"error": "Too many saves. Try again later."})
    p = request.POST
    try:
        amount = float(str(p.get("amount", "")).replace(",", "") or 0)
        horizon = float(p.get("horizon") or 0)
        profile = p.get("profile") if p.get("profile") in PROFILES else "steady"
        followed = set(watched(request.user))
        only = followed if p.get("mine") == "1" and followed else None
        r = queries.calculator(amount, profile, horizon, p.get("unit", "years"), p.get("costs") in ("1", "on", "true"), only=only)
    except (ValueError, CalculatorError):
        return render(request, "accounts/partials/portfolio_saved.html", {"error": "This portfolio can't be saved."})
    name = (p.get("name") or "").strip()[:80] or f"{r['profile_label']} · KES {amount:,.0f}"
    saved = SavedPortfolio.objects.create(
        user=request.user, name=name, amount=r["amount"], profile=r["profile"], profile_label=r["profile_label"],
        horizon=r["horizon"], unit=r["unit"], horizon_label=r["horizon_label"], include_costs=r["include_costs"],
        as_of=r["as_of"], cash_left=r["summary"].get("cash_left", 0),
        holdings=[{k: h[k] for k in ("ticker", "name", "shares", "price", "cost")} for h in r["holdings"]],
        expected={k: r["summary"].get(k) for k in ("median", "p5", "p95", "prob_profit", "return_median")},
    )
    return render(request, "accounts/partials/portfolio_saved.html", {"saved": saved})


@login_required
@require_POST
def portfolio_delete(request, pk: int):
    SavedPortfolio.objects.filter(user=request.user, pk=pk).delete()
    messages.info(request, "Portfolio deleted.")
    return redirect(reverse("account") + "#portfolios")


# ---------------------------------------------------------------- choosing your stocks
@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def customise(request):
    """Pick the stocks you're interested in; the whole site then opens on them (with a switch to all stocks)."""
    stocks = list(Stock.objects.filter(kind=Stock.KIND_EQUITY).order_by("sector", "ticker"))
    if request.method == "POST":
        by_ticker = {s.ticker: s for s in stocks}
        wanted = {t.strip().upper() for t in request.POST.getlist("tickers")} & set(by_ticker)
        have = set(watched(request.user))
        with transaction.atomic():
            Watch.objects.filter(user=request.user).exclude(stock__ticker__in=wanted).delete()
            Watch.objects.bulk_create([Watch(user=request.user, stock=by_ticker[t]) for t in sorted(wanted - have)])
            profile = profile_of(request.user)
            profile.show_mine = bool(wanted)
            profile.save(update_fields=["show_mine"])
        if wanted:
            messages.success(request, f"Saved {len(wanted)} stock{'s' if len(wanted) != 1 else ''}. Pages now open on them; "
                                      "use “All stocks” at the top of a page to see the whole market.")
        else:
            messages.info(request, "No stocks selected: pages show the whole market.")
        return redirect(_next(request, reverse("dashboard")))

    rows = {r["ticker"]: r for r in queries.stock_rows(sort="ticker", desc=False)}
    mine = set(watched(request.user))
    groups: dict[str, list] = {}
    for s in stocks:
        r = rows.get(s.ticker, {})
        groups.setdefault(s.sector or "Other", []).append({
            "ticker": s.ticker, "name": s.name, "price": r.get("price"), "change_pct": r.get("change_pct"),
            "composite": r.get("composite"), "suspended": s.is_suspended, "on": s.ticker in mine,
        })
    ranked = sorted((r for r in rows.values() if r.get("market_cap") and not r.get("suspended")),
                    key=lambda r: -r["market_cap"])
    presets = {
        "Top picks": [p["ticker"] for p in queries.recommendations().get("top5", [])],
        "10 largest": [r["ticker"] for r in ranked[:10]],
        "Best scores": [r["ticker"] for r in sorted(rows.values(), key=lambda r: -(r.get("composite") or 0))[:10]],
    }
    return render(request, "accounts/customise.html", {
        "groups": sorted(groups.items()), "count": len(mine), "presets": {k: v for k, v in presets.items() if v},
        "next": _next(request, ""), "nav": "account",
    })
