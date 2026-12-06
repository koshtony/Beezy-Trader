"""Account logic: emailed codes, the stocks someone follows, and what their saved portfolios are worth today."""

import datetime as dt
import logging
import secrets

from django.conf import settings
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from market.models import PriceBar, StockAnalytics

from .models import EmailCode, Profile, SavedPortfolio, Watch

log = logging.getLogger("accounts")

CODE_TTL = dt.timedelta(minutes=15)
MAX_ATTEMPTS = 5  # wrong guesses per code
RESEND_AFTER = dt.timedelta(seconds=60)
MAX_CODES_PER_HOUR = 5


class CodeError(Exception):
    pass


def profile_of(user) -> Profile:
    return Profile.objects.get_or_create(user=user)[0]


def _hash(user, purpose: str, code: str) -> str:
    return salted_hmac("accounts.email-code", f"{user.pk}:{purpose}:{code}").hexdigest()


def send_code(user, purpose: str, request=None) -> None:
    """Email a fresh 6-digit code (earlier unused ones stop working). Raises CodeError when sent too often."""
    now = timezone.now()
    recent = EmailCode.objects.filter(user=user, purpose=purpose, created_at__gte=now - dt.timedelta(hours=1))
    last = recent.first()
    if last and now - last.created_at < RESEND_AFTER:
        raise CodeError("A code was just sent. Wait a minute before asking for another.")
    if recent.count() >= MAX_CODES_PER_HOUR:
        raise CodeError("Too many codes requested. Try again in an hour.")
    code = f"{secrets.randbelow(10 ** 6):06d}"
    EmailCode.objects.filter(user=user, purpose=purpose, used_at__isnull=True).update(used_at=now)
    EmailCode.objects.create(user=user, purpose=purpose, code_hash=_hash(user, purpose, code), expires_at=now + CODE_TTL)
    ctx = {"code": code, "purpose": purpose, "minutes": int(CODE_TTL.total_seconds() // 60),
           "name": user.first_name, "site": request.get_host() if request else "Beezy Markets"}
    subject = {"activate": "Your Beezy Markets activation code", "reset": "Your Beezy Markets password reset code"}[purpose]
    send_mail(f"{subject}: {code}", render_to_string("accounts/email/code.txt", ctx),
              settings.DEFAULT_FROM_EMAIL, [user.email], html_message=render_to_string("accounts/email/code.html", ctx))


def send_already_registered(user, request=None) -> None:
    """Someone tried to sign up with an address that already has an account: tell its owner, not the visitor."""
    ctx = {"name": user.first_name, "site": request.get_host() if request else "Beezy Markets"}
    send_mail("You already have a Beezy Markets account", render_to_string("accounts/email/exists.txt", ctx),
              settings.DEFAULT_FROM_EMAIL, [user.email])


def check_code(user, purpose: str, code: str) -> None:
    """Accept the latest code or raise CodeError (wrong, expired or too many attempts)."""
    now = timezone.now()
    row = EmailCode.objects.filter(user=user, purpose=purpose, used_at__isnull=True).first()
    if row is None or row.expires_at < now:
        raise CodeError("That code has expired. Ask for a new one.")
    if row.attempts >= MAX_ATTEMPTS:
        raise CodeError("Too many wrong codes. Ask for a new one.")
    row.attempts += 1
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    if not constant_time_compare(row.code_hash, _hash(user, purpose, code)):
        row.save(update_fields=["attempts"])
        left = MAX_ATTEMPTS - row.attempts
        raise CodeError(f"That code isn't right. {left} attempt{'s' if left != 1 else ''} left." if left
                        else "Too many wrong codes. Ask for a new one.")
    row.used_at = now
    row.save(update_fields=["attempts", "used_at"])


# ---------------------------------------------------------------- personalisation
def watched(user) -> list[str]:
    if not getattr(user, "is_authenticated", False):
        return []
    return list(Watch.objects.filter(user=user).values_list("stock__ticker", flat=True))


def latest_prices(tickers) -> dict[str, tuple[float, dt.date | None]]:
    """Latest close per ticker: from the analysis, or the last stored price if a counter has none."""
    tickers = list(set(tickers))
    out = {t: (p, d) for t, p, d in StockAnalytics.objects.filter(stock__ticker__in=tickers, last_price__isnull=False)
           .values_list("stock__ticker", "last_price", "as_of")}
    for t in set(tickers) - set(out):
        bar = PriceBar.objects.filter(stock__ticker=t).order_by("-date").values_list("close", "date").first()
        if bar:
            out[t] = bar
    return out


def value(portfolio: SavedPortfolio, prices: dict | None = None) -> dict:
    """What a saved portfolio is worth at the latest closes (before selling costs)."""
    prices = prices if prices is not None else latest_prices(h["ticker"] for h in portfolio.holdings)
    rows, worth, dates = [], portfolio.cash_left, []
    for h in portfolio.holdings:
        now, when = prices.get(h["ticker"], (None, None))
        mv = h["shares"] * now if now is not None else None
        worth += mv if mv is not None else h["cost"]
        if when:
            dates.append(when)
        rows.append(dict(h, price_now=now, value_now=mv, change=(now / h["price"] - 1) if now and h["price"] else None,
                         gain=(mv - h["cost"]) if mv is not None else None))
    gain = worth - portfolio.amount
    return {"p": portfolio, "rows": rows, "value": worth, "gain": gain,
            "gain_pct": gain / portfolio.amount if portfolio.amount else None, "as_of": max(dates) if dates else None}


def portfolios(user) -> list[dict]:
    if not getattr(user, "is_authenticated", False):
        return []
    saved = list(SavedPortfolio.objects.filter(user=user))
    prices = latest_prices(h["ticker"] for p in saved for h in p.holdings)
    return [value(p, prices) for p in saved]


def view_scope(request) -> tuple[set[str], bool]:
    """(followed tickers, whether pages show only those), worked out once per request."""
    memo = getattr(request, "_beezy_scope", None)
    if memo is None:
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            memo = (set(), False)
        else:
            tickers = set(watched(user))
            memo = (tickers, profile_of(user).show_mine and bool(tickers))
        request._beezy_scope = memo
    return memo
