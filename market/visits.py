"""Visitor counts: page views of the site's pages, counted without cookies.

A visitor is a hash of the IP address and browser (user agent) with a random salt that lasts one day,
so no IP address is stored and the salt is deleted the next day; nobody can be followed across days.
"Visits" over a period are therefore daily visitors added up (one person on two days is two visits).

Counted: GET requests for the site's pages (not the API, admin, files or HTMX fragments) answered 200 or
304, from browsers. Not counted: bots and scripts, link prefetches, and logged-in staff (the owner).
"""

import datetime as dt
import hashlib
import logging
import re
import secrets
from urllib.parse import urlparse

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Sum
from django.utils import timezone

from .models import PageViewDay, VisitorDay, VisitSalt

log = logging.getLogger("market.visits")

# URL names of the pages people read (market/urls.py); everything else is ignored.
PAGES = {"dashboard", "screener", "stock", "calculator", "experiments", "factors", "data", "news", "method"}
BOTS = re.compile(
    r"bot|crawl|spider|slurp|archiv|preview|facebookexternalhit|^whatsapp/|monitor|uptime|pingdom|"
    r"lighthouse|headless|phantom|selenium|curl|wget|python|httpx|aiohttp|go-http|java/|okhttp|axios|node-fetch|scan",
    re.I,
)  # link-preview fetchers (WhatsApp/…, TelegramBot, Slackbot…) included

_salt: tuple[dt.date, str] | None = None


def client_ip(request) -> str:
    """The visitor's address, behind as many proxies as the API throttle trusts (NINJA_NUM_PROXIES)."""
    xff = request.META.get("HTTP_X_FORWARDED_FOR")
    proxies = getattr(settings, "NINJA_NUM_PROXIES", 0) or 0
    if not proxies or not xff:
        return request.META.get("REMOTE_ADDR", "")
    addrs = [a.strip() for a in xff.split(",") if a.strip()]
    return addrs[-min(proxies, len(addrs))] if addrs else request.META.get("REMOTE_ADDR", "")


def should_count(request, response) -> bool:
    if request.method != "GET" or response.status_code not in (200, 304):
        return False
    match = getattr(request, "resolver_match", None)
    if match is None or match.url_name not in PAGES:
        return False
    h = request.headers
    if h.get("HX-Request") or "prefetch" in (h.get("Sec-Purpose", "") + h.get("Purpose", "")).lower():
        return False
    ua = h.get("User-Agent", "")
    if not ua or BOTS.search(ua):
        return False
    user = getattr(request, "user", None)
    return not (user is not None and user.is_authenticated and user.is_staff)


def today_salt(today: dt.date) -> str:
    """Today's salt, shared by every worker through the database; older salts are deleted."""
    global _salt
    if _salt and _salt[0] == today:
        return _salt[1]
    row, created = VisitSalt.objects.get_or_create(date=today, defaults={"salt": secrets.token_hex(32)})
    if created:
        VisitSalt.objects.filter(date__lt=today).delete()
    _salt = (today, row.salt)
    return row.salt


def visitor_id(request, today: dt.date) -> str:
    raw = f"{today_salt(today)}|{client_ip(request)}|{request.headers.get('User-Agent', '')}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def referrer_host(request) -> str:
    """The other site a visitor came from (empty for direct visits and links within this site)."""
    host = urlparse(request.headers.get("Referer", "")).netloc.lower().split("@")[-1].split(":")[0]
    host = host.removeprefix("www.")
    own = request.get_host().lower().split(":")[0].removeprefix("www.")
    return "" if not host or host == own else host[:120]


def _bump(model, key: dict, first: dict | None = None) -> None:
    """Add one view to a day's row, creating it (with `first`) if this is its first view."""
    if model.objects.filter(**key).update(views=F("views") + 1):
        return
    try:
        with transaction.atomic():
            model.objects.create(views=1, **key, **(first or {}))
    except IntegrityError:  # another request created it first
        model.objects.filter(**key).update(views=F("views") + 1)


def record(request) -> None:
    today = timezone.localdate()
    path = request.path[:200]
    _bump(VisitorDay, {"date": today, "visitor": visitor_id(request, today)},
          {"referrer": referrer_host(request), "landing": path})
    _bump(PageViewDay, {"date": today, "path": path})


class VisitMiddleware:
    """Counts page views after the response is ready; a counting error never affects the page."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        try:
            if should_count(request, response):
                record(request)
        except Exception as exc:
            log.warning("visit not counted: %s", exc)
        return response


# ---------------------------------------------------------------- reading the counts
def summary(days: int = 30, today: dt.date | None = None) -> dict:
    """Visitor and page-view totals, a day-by-day series and top pages / referrers for the last `days` days."""
    today = today or timezone.localdate()
    start = today - dt.timedelta(days=days - 1)
    visitors = VisitorDay.objects.filter(date__gte=start, date__lte=today)
    per_day = {d: (n, v) for d, n, v in visitors.values("date").annotate(n=Count("id"), v=Sum("views"))
               .values_list("date", "n", "v")}
    series = [{"date": start + dt.timedelta(days=i), "visitors": per_day.get(start + dt.timedelta(days=i), (0, 0))[0],
               "views": per_day.get(start + dt.timedelta(days=i), (0, 0))[1]} for i in range(days)]
    week = [s for s in series if s["date"] > today - dt.timedelta(days=7)]
    pages = list(PageViewDay.objects.filter(date__gte=start, date__lte=today).values("path")
                 .annotate(views=Sum("views")).order_by("-views", "path")[:15])
    refs = list(visitors.exclude(referrer="").values("referrer").annotate(visits=Count("id"))
                .order_by("-visits", "referrer")[:15])
    total = sum(s["visitors"] for s in series)
    return {
        "days": days,
        "start": start,
        "today": today,
        "visitors_today": series[-1]["visitors"],
        "views_today": series[-1]["views"],
        "visits_7": sum(s["visitors"] for s in week),
        "visits": total,
        "views": sum(s["views"] for s in series),
        "direct": visitors.filter(referrer="").count(),
        "series": series,
        "pages": pages,
        "referrers": refs,
        "since": VisitorDay.objects.order_by("date").values_list("date", flat=True).first(),
    }
