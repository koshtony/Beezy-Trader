"""Full-page views (thin shells; data arrives via the Ninja API and HTMX fragments)."""

from pathlib import Path

from django.contrib.admin.views.decorators import staff_member_required
from django.db import connection
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_safe

from . import queries
from .services import catalog

# Served at the site root under fixed names: browsers, phones and search engines (Google's results-page
# icon included) look for them there, and the address must not change between deploys.
PUBLIC_DIR = Path(__file__).resolve().parent / "public"
PUBLIC_FILES = {
    "favicon.ico": "image/x-icon",
    "favicon-96x96.png": "image/png",
    "icon-192.png": "image/png",
    "apple-touch-icon.png": "image/png",
    "site.webmanifest": "application/manifest+json",
}


@require_safe
def robots_txt(request):
    """Crawl rules plus where the sitemap is. On an address other than BEEZY_SITE_URL (e.g. the railway.app one)
    the whole site is closed to crawlers, so search results show the main domain only."""
    from django.conf import settings

    site = settings.BEEZY.get("SITE_URL", "")
    here = f"{request.scheme}://{request.get_host()}"
    if site and here.split("://", 1)[1].lower() != site.split("://", 1)[1].lower():
        rules = ["User-agent: *", "Disallow: /"]
    else:
        rules = ["User-agent: *", "Disallow: /api/", "Disallow: /admin/", "Disallow: /account/", "Disallow: /stats/"]
    body = "\n".join(["# Beezy Markets", *rules, "", f"Sitemap: {site or here}/sitemap.xml", ""])
    resp = HttpResponse(body, content_type="text/plain; charset=utf-8")
    resp["Cache-Control"] = "public, max-age=86400"
    return resp


@require_GET
def dashboard(request):
    from accounts.services import portfolios, view_scope

    followed, mine = view_scope(request)
    rows = [r for r in queries.stock_rows(sort="market_cap") if not r["suspended"]]
    my_rows = [r for r in rows if r["ticker"] in followed]
    ctx = {
        "summary": queries.market_summary(),
        "recs": queries.recommendations_for(followed) if mine else queries.recommendations(),
        "tape": my_rows if mine else rows[:40],
        "my_rows": sorted(my_rows, key=lambda r: r["ticker"]),
        "my_portfolios": portfolios(request.user),
        "status": queries.job_status(),
        "nav": "dashboard",
    }
    return render(request, "market/dashboard.html", ctx)


@require_GET
def screener(request):
    from accounts.services import view_scope

    sort = request.GET.get("sort", "risk_adjusted")
    followed, mine = view_scope(request)
    rows = queries.stock_rows(sort=sort)
    ctx = {
        "summary": queries.market_summary(),
        "sectors": queries.sectors(),
        "rows": [r for r in rows if r["ticker"] in followed] if mine else rows,
        "nav": "screener",
    }
    return render(request, "market/screener.html", ctx)


@require_GET
def stock(request, ticker: str):
    from accounts.services import view_scope

    d = queries.stock_detail(ticker)
    if d is None:
        raise Http404("Unknown ticker")
    m = d["metrics"]
    v = m.get("verdicts", {})
    sections = [
        ("Valuation", [
            ("pe", "Price-to-Earnings (P/E)", m.get("pe"), "x", "Price ÷ EPS. What you pay for KES 1 of earnings."),
            ("peg", "PEG ratio", m.get("peg"), "x", f"P/E ÷ EPS growth ({m.get('growth_source') or 'n/a'}). Below 1.0 may signal undervaluation."),
            ("pb", "Price-to-Book (P/B)", m.get("pb"), "x", "Price ÷ book value per share. Key for banks and asset-heavy firms."),
            ("ps", "Price-to-Sales (P/S)", m.get("ps"), "x", "Market cap ÷ annual revenue."),
        ]),
        ("Profitability & cash flow", [
            ("eps", "Earnings per share (TTM)", m.get("eps"), "kes", "Net income ÷ shares outstanding. Look for steady growth."),
            ("roe", "Return on equity", m.get("roe"), "pct", "Net income ÷ shareholders' equity. 15%+ is strong."),
            ("fcf", "Free cash flow", m.get("fcf"), "big", "Operating cash flow − capital expenditure."),
            ("gross_margin", "Gross margin", m.get("gross_margin"), "pct", "Gross profit ÷ revenue: pricing power."),
        ]),
        ("Debt & dividends", [
            ("debt_to_equity", "Debt-to-equity", m.get("debt_to_equity"), "x", "Total debt ÷ equity. Above 2.0 flags leverage risk."),
            ("dividend_yield", "Dividend yield", m.get("dividend_yield"), "pct", "Annual dividend ÷ price."),
            ("payout_ratio", "Payout ratio", m.get("payout_ratio"), "pct", "Dividend ÷ EPS. Cover = EPS ÷ dividend."),
        ]),
    ]
    ctx = {
        "d": d,
        "m": m,
        "t": d["technicals"],
        "verdicts": v,
        "sections": sections,
        "summary": queries.market_summary(),
        "pillars": (d["scores"] or {}).get("pillars", {}),
        "news_agg": (d["scores"] or {}).get("news", {}),
        "non_equity": d["ticker"] in catalog.NON_EQUITY,
        "followed": d["ticker"] in view_scope(request)[0],
        "nav": "stock",
    }
    return render(request, "market/stock.html", ctx)


@require_GET
def calculator(request):
    from .services.portfolio import PROFILES

    return render(request, "market/calculator.html", {"summary": queries.market_summary(), "profiles": PROFILES, "nav": "calculator"})


@require_GET
def experiments_page(request):
    tab = request.GET.get("tab", "pca")
    tab = tab if tab in ("pca", "eigen", "markov", "accuracy", "notes") else "pca"
    return render(request, "market/experiments.html", {"summary": queries.market_summary(), "tab": tab, "nav": "experiments"})


@require_GET
def factors_page(request):
    from accounts.services import view_scope

    followed, mine = view_scope(request)
    x = queries.factors_overview()
    if mine:  # per-stock tables narrowed to the chosen stocks (the macro environment itself stays market-wide)
        x = dict(x)
        if x.get("sensitivity"):
            x["sensitivity"] = dict(x["sensitivity"], rows=[r for r in x["sensitivity"].get("rows", []) if r["ticker"] in followed])
        x["events"] = [e for e in x.get("events", []) if e["ticker"] in followed]
        x["event_counts"] = [c for c in (dict(c, n=sum(c["key"] in e["tags"] for e in x["events"]))
                                         for c in x.get("event_counts", [])) if c["n"]]
    return render(request, "market/factors.html", {
        "summary": queries.market_summary(), "x": x, "nav": "factors",
    })


@require_GET
def data_page(request):
    from .downloads import DATASETS
    from .glossary import GLOSSARY
    from .models import Stock

    short = {"stocks": "Stocks", "prices": "Prices", "fundamentals": "Fundamentals", "projections": "Projections",
             "news": "News", "picks": "Picks", "accuracy": "Accuracy", "macro": "Macro", "pca": "PCA",
             "eigenvalues": "Eigenvalues", "markov": "Markov"}
    datasets = [{"key": d.key, "short": short.get(d.key, d.title), "title": d.title, "description": d.description,
                 "filters": d.filters, "count": d.count()}
                for d in DATASETS.values() if d.key != "glossary"]
    tickers = list(Stock.objects.exclude(kind=Stock.KIND_INDEX).order_by("ticker").values_list("ticker", "name"))
    tab = request.GET.get("tab", "stocks")
    if tab not in {d["key"] for d in datasets} | {"glossary"}:
        tab = "stocks"
    from .services.macro import SERIES

    return render(request, "market/data.html", {
        "summary": queries.market_summary(), "datasets": datasets, "tickers": tickers,
        "macro_series": [(k, name) for k, (name, _, _) in SERIES.items()],
        "glossary": GLOSSARY, "term_count": sum(len(items) for _, items in GLOSSARY), "nav": "data", "tab": tab,
    })


@require_GET
def news_page(request):
    return render(request, "market/news.html", {"summary": queries.market_summary(), "nav": "news"})


@require_GET
def method(request):
    from .services import projections, scoring

    ctx = {
        "summary": queries.market_summary(),
        "pillars": scoring.PILLAR_WEIGHTS,
        "drift": projections.DRIFT_WEIGHTS,
        "anchors": projections.ANCHOR_WEIGHTS,
        "nav": "method",
    }
    return render(request, "market/method.html", ctx)


@require_safe
def public_file(request, name: str):
    if name not in PUBLIC_FILES:
        raise Http404
    resp = FileResponse(open(PUBLIC_DIR / name, "rb"), content_type=PUBLIC_FILES[name])
    resp["Cache-Control"] = "public, max-age=604800"  # a week
    return resp


@never_cache
@require_GET
def healthz(request):
    """Liveness for the hosting platform: the app is up and the database answers."""
    try:
        with connection.cursor() as c:
            c.execute("SELECT 1")
    except Exception:
        return HttpResponse("database unavailable", status=503, content_type="text/plain")
    return HttpResponse("ok", content_type="text/plain")


STATS_RANGES = (7, 30, 90, 365)


@never_cache
@staff_member_required
@require_GET
def stats_page(request):
    """Visitor counts (staff only; sign in through /admin/)."""
    from . import visits

    try:
        days = int(request.GET.get("days", 30))
    except ValueError:
        days = 30
    days = days if days in STATS_RANGES else 30
    s = visits.summary(days)
    top = max([p["views"] for p in s["pages"]] + [1])
    top_ref = max([r["visits"] for r in s["referrers"]] + [s["direct"], 1])
    chart = {"dates": [d["date"].isoformat() for d in s["series"]],
             "visitors": [d["visitors"] for d in s["series"]], "views": [d["views"] for d in s["series"]]}
    return render(request, "market/stats.html", {
        "s": s, "ranges": STATS_RANGES, "chart": chart, "nav": "stats",
        "pages": [dict(p, width=round(100 * p["views"] / top)) for p in s["pages"]],
        "referrers": [dict(r, width=round(100 * r["visits"] / top_ref)) for r in s["referrers"]],
        "direct_width": round(100 * s["direct"] / top_ref),
        "per_visit": s["views"] / s["visits"] if s["visits"] else None,
        "series_desc": list(reversed(s["series"])),
    })
