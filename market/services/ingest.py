"""Persist scraped data into the database."""

import csv
import datetime as dt
import gzip
import logging
from contextlib import contextmanager
from pathlib import Path
from dataclasses import dataclass

from django.conf import settings
from django.db import transaction
from django.db.models import Count
from django.utils import timezone

from .. import ohlc
from ..models import Fundamentals, JobLog, NewsArticle, PriceBar, Stock
from . import afx, catalog, news, stockanalysis

log = logging.getLogger("market.ingest")

INDEX_TICKER = "NASI"
# Price history exported from a working database (manage.py export_history), so a new server
# starts with years of closes instead of downloading them again.
BUNDLE_DIR = Path(__file__).resolve().parent.parent / "data"
LAST_PRICE_SOURCE: str | None = None


@contextmanager
def job(name: str):
    """Record a job run in JobLog; yields the log row so callers can report progress."""
    row = JobLog.objects.create(job=name)
    try:
        yield row
    except BaseException as exc:  # includes Ctrl+C, so a killed job never looks "running" forever
        row.status, row.message = JobLog.FAILED, f"{type(exc).__name__}: {exc}"
        row.finished_at = timezone.now()
        row.save()
        raise
    else:
        row.status = JobLog.OK
        row.finished_at = timezone.now()
        row.save()


def _progress(row: JobLog | None, text: str):
    if row is not None:
        row.progress = text[:120]
        row.save(update_fields=["progress"])
    log.info(text)


def ensure_catalog_stocks() -> int:
    """Create the known NSE counters from the built-in catalogue, so fundamentals, news and macro can
    load even while the price list can't be fetched. Returns how many were added."""
    have = set(Stock.objects.values_list("ticker", flat=True))
    new = [
        Stock(ticker=t, name=catalog.NEWS_ALIASES.get(t, (t,))[0], sector=catalog.sector_for(t), kind=Stock.KIND_EQUITY)
        for t in catalog.TICKER_SECTOR
        if t not in have
    ]
    Stock.objects.bulk_create(new, ignore_conflicts=True)
    return len(new)


def ensure_stock(ticker: str, name: str, *, suspended: bool | None = None) -> Stock:
    kind = Stock.KIND_EQUITY
    stock, created = Stock.objects.get_or_create(
        ticker=ticker,
        defaults={"name": name, "kind": kind, "sector": catalog.sector_for(ticker)},
    )
    dirty = []
    if name and stock.name != name:
        stock.name = name
        dirty.append("name")
    if not stock.sector or stock.sector == "Other":
        sec = catalog.sector_for(ticker)
        if sec != stock.sector:
            stock.sector = sec
            dirty.append("sector")
    if suspended is not None and stock.is_suspended != suspended:
        stock.is_suspended = suspended
        dirty.append("is_suspended")
    if dirty:
        stock.save(update_fields=dirty + ["updated_at"])
    return stock


def index_stock() -> Stock:
    stock, _ = Stock.objects.get_or_create(
        ticker=INDEX_TICKER,
        defaults={"name": "NSE All Share Index", "kind": Stock.KIND_INDEX, "sector": "Index"},
    )
    return stock


# ---------------------------------------------------------------- prices
# Sources whose closes match the NSE's official daily price list (see services/prices.py).
OFFICIAL_SOURCES = {"rokam", "africanfinancials"}
OFFICIAL_LABELS = {"rokam-daily", "africanfinancials-daily", "rokam-hist"}


def store_snapshot(snap: afx.MarketSnapshot, source: str = "afx") -> int:
    """Upsert the daily price list (from any source in services/prices.py). Returns bars written."""
    label = f"{source}-daily"
    as_of = snap.as_of or timezone.localdate()
    while as_of.weekday() >= 5:  # the NSE never trades at weekends
        as_of -= dt.timedelta(days=1)
    as_of = _session_date(snap, as_of)
    written = 0
    # A fallback list (AFX, Mansa Markets) never replaces a close that matches the NSE's official list.
    official = set() if source in OFFICIAL_SOURCES else set(
        PriceBar.objects.filter(date=as_of, source__in=OFFICIAL_LABELS).values_list("stock__ticker", flat=True))
    with transaction.atomic():
        for row in snap.rows:
            stock = ensure_stock(row.ticker, row.name, suspended=row.suspended)
            if row.price is None or row.suspended or row.ticker in official:
                continue
            values = {"close": row.price, "volume": row.volume or 0, "change": row.change or 0.0, "source": label}
            if row.high is not None and row.low is not None:
                values.update(high=row.high, low=row.low)  # a source without ranges keeps any already stored
            PriceBar.objects.update_or_create(stock=stock, date=as_of, defaults=values)
            written += 1
        if snap.nasi:
            idx = index_stock()
            prev = PriceBar.objects.filter(stock=idx, date__lt=as_of).order_by("-date").first()
            # AFX refreshes NASI only after the close; mid-session it still shows the last
            # session's value and change, which must not become a new trading day.
            stale = prev is not None and prev.close == snap.nasi and (prev.change or 0) == (snap.nasi_change or 0)
            if not stale:
                PriceBar.objects.update_or_create(
                    stock=idx,
                    date=as_of,
                    defaults={"close": snap.nasi, "change": snap.nasi_change, "source": label},
                )
    return written


def _session_date(snap: afx.MarketSnapshot, as_of: dt.date) -> dt.date:
    """If the list is just the previous session repeated, keep it on that session's date."""
    prev_date = (
        PriceBar.objects.filter(source__endswith="-daily", date__lt=as_of)
        .exclude(stock__ticker=INDEX_TICKER)
        .order_by("-date")
        .values_list("date", flat=True)
        .first()
    )
    if prev_date is None:
        return as_of
    prev = {
        t: (c, ch)
        for t, c, ch in PriceBar.objects.filter(date=prev_date, source__endswith="-daily").values_list("stock__ticker", "close", "change")
    }
    movers = [r for r in snap.rows if r.price is not None and (prev.get(r.ticker, (None, 0))[1] or 0) != 0]
    if len(movers) < 5:
        return as_of
    same = sum(1 for r in movers if prev[r.ticker] == (r.price, r.change or 0.0))
    return prev_date if same / len(movers) >= 0.9 else as_of


def update_daily_prices() -> int:
    """Today's price list from the first source that works (AFX, Mansa Markets, African Financials, Rokam)."""
    from . import prices

    with job("prices") as row:
        global LAST_PRICE_SOURCE
        snap, source, problems = prices.fetch_snapshot()
        n = store_snapshot(snap, source)
        LAST_PRICE_SOURCE = source
        nasi, ranges = _extras_from_rokam(source, need_index=not snap.nasi)
        if snap.nasi:
            nasi = f"NASI {snap.nasi}"
        row.message = (f"{n} closes for {snap.as_of} via {prices.NAMES[source]}"
                       + (f" ({nasi})" if nasi else "")
                       + (f" · {ranges}" if ranges else "")
                       + (f" · skipped {'; '.join(problems)}" if problems else ""))
        return n


def _extras_from_rokam(source: str, need_index: bool) -> tuple[str, str]:
    """What the other sources lack, from Rokam's list (official NSE values): NASI (Mansa Markets, African
    Financials), every source's day highs / lows, and the right close where a fallback recorded one late.
    Returns (NASI note, ranges note); a failure only skips the extras."""
    from . import prices

    if source == "rokam" or prices.is_down("rokam"):
        return "", ""
    try:
        snap = prices.fetch_source("rokam")
    except Exception as exc:
        log.warning("Rokam extras failed: %s", exc)
        return "", ""
    nasi = ""
    if need_index and snap.nasi is not None and snap.as_of is not None:
        store_snapshot(afx.MarketSnapshot(as_of=snap.as_of, nasi=snap.nasi, nasi_change=snap.nasi_change,
                                          market_cap=None, rows=[]), "rokam")
        nasi = f"NASI {snap.nasi} on {snap.as_of} via Rokam"
    if snap.as_of is None:
        return nasi, ""
    sessions = {r.ticker: [prices.DayRange(date=snap.as_of, low=r.low, high=r.high, close=r.price, volume=r.volume,
                                           change=r.change)]
                for r in snap.rows if r.high is not None and r.low is not None}
    ranged, corrected = store_official(sessions, label="rokam-daily")
    note = ", ".join(x for x in (f"day ranges for {ranged}" if ranged else "",
                                 f"{corrected} late closes corrected" if corrected else "") if x)
    return nasi, (f"{note} via Rokam" if note else "")


# Closes within this fraction of Rokam's are the same price (rounding), not a late one.
CLOSE_TOLERANCE = 0.001


def store_official(sessions: dict[str, list], now: dt.datetime | None = None, label: str = "rokam-hist") -> tuple[int, int]:
    """Bring stored sessions in line with Rokam's (prices.DayRange by ticker), which match the NSE's official
    daily price list. Returns (sessions updated, closes corrected).

    Each stored session of the same date gets the official day high / low; a close that differs (a fallback
    source such as AFX often records a thin counter's previous price under the new date) is replaced, with
    its day change (None when Rokam gives none) and `label` as its source. A recorded volume is kept, except
    on a corrected session and Rokam's own daily ones (once stored rounded, "4.6M"); an unknown one is filled.
    A session still trading (before CLOSE_FINAL_AT) is left alone, so nothing partial is stored. Sessions
    missing from the database are not added.
    """
    from .accuracy import CLOSE_FINAL_AT

    now = timezone.localtime(now)
    settled = now.date() if now.time() >= CLOSE_FINAL_AT else now.date() - dt.timedelta(days=1)
    dates = {r.date for rs in sessions.values() for r in rs if r.date <= settled}
    if not dates:
        return 0, 0
    by_key = {(t, r.date): r for t, rs in sessions.items() for r in rs}
    bars = PriceBar.objects.filter(stock__ticker__in=list(sessions), date__in=dates).select_related("stock")
    changed, corrected = [], 0
    for b in bars:
        r = by_key.get((b.stock.ticker, b.date))
        if r is None:
            continue
        b.high, b.low = r.high, r.low
        late = bool(r.close) and abs(r.close / b.close - 1) > CLOSE_TOLERANCE
        if late:
            log.info("%s %s: close %s corrected to %s (was from %s)", b.stock.ticker, b.date, b.close, r.close, b.source)
            b.close, b.change, b.source = r.close, r.change, label
            corrected += 1
        if r.volume is not None and (late or b.volume is None or b.source == "rokam-daily"):
            b.volume = r.volume
        changed.append(b)
    PriceBar.objects.bulk_update(changed, ["high", "low", "volume", "close", "change", "source"], batch_size=1000)
    return len(changed), corrected


def verify_recent(tickers: list[str] | None = None) -> tuple[int, int]:
    """Check about the last 60 sessions of every counter against its Rokam page: official day highs, lows and
    exact volumes, and any close recorded late corrected. Returns (sessions checked, closes corrected)."""
    from . import http, prices

    with job("verify") as row:
        pages = prices.rokam_pages(http.fetch(prices.URLS["rokam"], browser_ua=True))
        known = set(Stock.objects.filter(kind=Stock.KIND_EQUITY).values_list("ticker", flat=True))
        wanted = {t.upper() for t in tickers} if tickers else known
        todo = sorted((t, url) for t, url in pages.items() if t in wanted and t in known)
        checked = corrected = 0
        failed = []
        for i, (ticker, url) in enumerate(todo, 1):
            _progress(row, f"{i}/{len(todo)} {ticker}")
            try:
                n, c = store_official({ticker: prices.parse_rokam_history(http.fetch(url, browser_ua=True))})
                checked, corrected = checked + n, corrected + c
            except Exception as exc:
                failed.append(ticker)
                log.warning("verifying %s failed: %s", ticker, exc)
        row.message = (f"{checked} sessions across {len(todo)} counters checked against Rokam, "
                       f"{corrected} late closes corrected" + (f" · failed: {', '.join(failed)}" if failed else ""))
    return checked, corrected


BUNDLE_COLUMNS = ["ticker", *ohlc.COLUMNS, "change", "source"]


def _fmt(v) -> str:
    if v is None:
        return ""
    return str(v) if isinstance(v, int) else f"{v:.10g}"


def export_history(folder: Path | None = None) -> tuple[int, int]:
    """Write every stock and every session (Date, Open, High, Low, Close, Volume) to the bundle. Returns (stocks, bars).

    Recorded values only: a field no source recorded is blank (see market/ohlc.py).
    """
    folder = folder or BUNDLE_DIR
    folder.mkdir(parents=True, exist_ok=True)
    stocks = list(Stock.objects.order_by("ticker"))
    with open(folder / "stocks.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["ticker", "name", "sector", "kind", "is_suspended", "has_history"])
        for s in stocks:
            w.writerow([s.ticker, s.name, s.sector, s.kind, int(s.is_suspended), int(s.history_backfilled_at is not None)])
    n = 0
    with gzip.open(folder / "price_history.csv.gz", "wt", newline="", compresslevel=9) as fh:
        w = csv.writer(fh)
        w.writerow(BUNDLE_COLUMNS)
        for r in ohlc.rows(PriceBar.objects.order_by("stock__ticker", "date")):
            w.writerow([r["ticker"], r["Date"], _fmt(r["Open"]), _fmt(r["High"]), _fmt(r["Low"]), _fmt(r["Close"]),
                        _fmt(r["Volume"]), _fmt(r["change"]), r["source"]])
            n += 1
    return len(stocks), n


def import_bundled_history(folder: Path | None = None) -> int:
    """Load the bundled history into an empty database. Returns closes added (0 if there is no bundle)."""
    folder = folder or BUNDLE_DIR
    stocks_csv, bars_gz = folder / "stocks.csv", folder / "price_history.csv.gz"
    if not (stocks_csv.exists() and bars_gz.exists()):
        return 0
    with job("history") as row:
        with open(stocks_csv, newline="") as fh:
            meta = list(csv.DictReader(fh))
        for m in meta:
            Stock.objects.get_or_create(
                ticker=m["ticker"],
                defaults={"name": m["name"], "sector": m["sector"], "kind": m["kind"], "is_suspended": m["is_suspended"] == "1"},
            )
        ids = dict(Stock.objects.values_list("ticker", "id"))
        added, last, batch = 0, None, []
        with gzip.open(bars_gz, "rt", newline="") as fh:
            for r in csv.DictReader(fh):
                sid = ids.get(r["ticker"])
                if sid is None:
                    continue
                # Bundles before the OHLCV columns: ticker,date,close,volume,change,source
                d = dt.date.fromisoformat(r.get("Date") or r["date"])
                last = max(last, d) if last else d
                vol = r.get("Volume", r.get("volume"))
                if vol:
                    volume = int(float(vol))
                elif "Volume" not in r and r["source"].endswith("-daily"):
                    volume = 0  # older bundles wrote a daily list's 0 (no trades) as blank
                else:
                    volume = None  # never recorded
                high, low = r.get("High"), r.get("Low")
                batch.append(PriceBar(stock_id=sid, date=d, close=float(r.get("Close") or r["close"]),
                                      high=float(high) if high else None, low=float(low) if low else None,
                                      volume=volume,
                                      change=float(r["change"]) if r["change"] else None, source=r["source"]))
                if len(batch) >= 5000:
                    PriceBar.objects.bulk_create(batch, ignore_conflicts=True)
                    added += len(batch)
                    batch = []
        PriceBar.objects.bulk_create(batch, ignore_conflicts=True)
        added += len(batch)
        Stock.objects.filter(ticker__in=[m["ticker"] for m in meta if m["has_history"] == "1"],
                             history_backfilled_at__isnull=True).update(history_backfilled_at=timezone.now())
        row.message = f"{added} closes for {len(meta)} counters imported from the bundled history (to {last})"
    return added


def store_history(stock: Stock, points: list[tuple[dt.date, float]]) -> int:
    if not points:
        return 0
    # Only AFX's own history is refreshed: a daily list's close, or one corrected from Rokam, is never
    # overwritten by AFX's chart (which can be a day late for thin counters).
    kept = set(PriceBar.objects.filter(stock=stock).exclude(source="afx-hist").values_list("date", flat=True))
    bars = [PriceBar(stock=stock, date=d, close=c, source="afx-hist") for d, c in points if d not in kept]
    with transaction.atomic():
        PriceBar.objects.bulk_create(
            bars,
            batch_size=1000,
            update_conflicts=True,
            unique_fields=["stock", "date"],
            update_fields=["close"],
        )
        stock.history_backfilled_at = timezone.now()
        stock.save(update_fields=["history_backfilled_at"])
    return len(bars)


def backfill_history(tickers: list[str] | None = None, *, only_missing: bool = False) -> int:
    qs = Stock.objects.filter(kind=Stock.KIND_EQUITY, is_suspended=False)
    if tickers:
        qs = qs.filter(ticker__in=[t.upper() for t in tickers])
    if only_missing:
        qs = qs.filter(history_backfilled_at__isnull=True)
    stocks = list(qs.order_by("ticker"))
    total = 0
    with job("history") as row:
        if not tickers and (not only_missing or index_stock().history_backfilled_at is None):
            try:
                total += store_history(index_stock(), afx.fetch_index_history())
            except Exception as exc:  # index chart is a nice-to-have (beta)
                log.warning("NASI history unavailable: %s", exc)
        for i, stock in enumerate(stocks, 1):
            _progress(row, f"{i}/{len(stocks)} {stock.ticker}")
            try:
                n = store_history(stock, afx.fetch_history(stock.ticker))
                total += n
                log.info("%s: %d historical closes", stock.ticker, n)
            except Exception as exc:
                log.warning("history failed for %s: %s", stock.ticker, exc)
        row.message = f"{total} historical closes for {len(stocks)} stocks"
    return total


# ---------------------------------------------------------------- fundamentals
def _clean_period(p: str) -> str:
    # "Sep '26 Sep 30, 2026" -> "Sep 30, 2026"
    parts = p.split(" ")
    return " ".join(parts[2:]) if len(parts) > 3 else p


def store_fundamentals(stock: Stock, s: stockanalysis.SAStats) -> Fundamentals:
    v = s.values
    capex = v.get("capex")
    f, _ = Fundamentals.objects.get_or_create(stock=stock)
    f.eps_ttm = v.get("eps")
    f.eps_history = s.eps_history
    f.revenue_ttm = v.get("revenue")
    f.gross_profit_ttm = v.get("gross_profit")
    f.net_income_ttm = v.get("net_income")
    f.equity = v.get("equity")
    f.book_value_per_share = v.get("bvps")
    f.total_debt = v.get("total_debt")
    f.cash = v.get("cash")
    f.operating_cash_flow = v.get("ocf")
    f.capex = abs(capex) if capex is not None else None
    f.free_cash_flow = v.get("fcf")
    f.dividend_per_share = v.get("dps")
    f.shares_outstanding = v.get("shares")
    f.src_pe = v.get("pe")
    f.src_forward_pe = v.get("forward_pe")
    f.src_peg = v.get("peg")
    f.src_pb = v.get("pb")
    f.src_ps = v.get("ps")
    f.src_roe = v.get("roe")
    f.src_roa = v.get("roa")
    f.src_debt_to_equity = v.get("debt_to_equity")
    f.src_gross_margin = v.get("gross_margin")
    f.src_profit_margin = v.get("profit_margin")
    f.src_payout_ratio = v.get("payout_ratio")
    f.src_current_ratio = v.get("current_ratio")
    f.eps_growth_forecast = v.get("eps_growth_forecast")
    f.revenue_growth_forecast = v.get("revenue_growth_forecast")
    f.analyst_target = v.get("price_target")
    f.analyst_consensus = v.get("consensus") or ""
    ac = v.get("analyst_count")
    f.analyst_count = int(ac) if ac else None
    f.fiscal_period = _clean_period(s.fiscal_period)
    f.source = "stockanalysis.com"
    f.save()
    return f


def update_fundamentals(tickers: list[str] | None = None) -> int:
    qs = Stock.objects.filter(kind=Stock.KIND_EQUITY).exclude(ticker__in=catalog.NON_EQUITY)
    if tickers:
        qs = qs.filter(ticker__in=[t.upper() for t in tickers])
    stocks = list(qs.order_by("ticker"))
    ok = 0
    with job("fundamentals") as row:
        for i, stock in enumerate(stocks, 1):
            _progress(row, f"{i}/{len(stocks)} {stock.ticker}")
            try:
                stats = stockanalysis.fetch(stock.ticker)
                if not stats.values:
                    log.info("no fundamentals for %s", stock.ticker)
                    continue
                store_fundamentals(stock, stats)
                ok += 1
            except Exception as exc:
                log.warning("fundamentals failed for %s: %s", stock.ticker, exc)
        row.message = f"fundamentals for {ok}/{len(stocks)} stocks"
    return ok


# ---------------------------------------------------------------- news
FULL_NEWS_EVERY = dt.timedelta(days=7)  # full per-stock sweep (60-day window) at least weekly
QUICK_MIN_DAYS, QUICK_MAX_DAYS = 2, 14  # routine runs only ask for the days since the last run
SOLO_HEADLINES = 8  # stocks with this many headlines in 14 days get a query of their own
GROUP_MAX, GROUP_WORDS = 8, 28  # names per combined query; Google reads at most 32 words


@dataclass
class _NewsTarget:
    stock: Stock
    phrase: str
    terms: list[str]
    context: str


def _news_targets(tickers: list[str] | None) -> list[_NewsTarget]:
    qs = Stock.objects.filter(kind=Stock.KIND_EQUITY, is_suspended=False).exclude(ticker__in=catalog.NON_EQUITY)
    if tickers:
        qs = qs.filter(ticker__in=[t.upper() for t in tickers])
    out = []
    for stock in qs.order_by("ticker"):
        phrase, terms = catalog.news_terms(stock.ticker, stock.name)
        if stock.news_query:
            phrase = stock.news_query
            terms = [stock.news_query.lower(), *terms]
        out.append(_NewsTarget(stock, phrase, terms, catalog.news_context(stock.ticker)))
    return out


def _store_headlines(stock: Stock, items: list[news.Headline]) -> int:
    if not items:
        return 0
    existing = set(NewsArticle.objects.filter(stock=stock, title__in=[it.title[:500] for it in items]).values_list("title", flat=True))
    fresh = [it for it in items if it.title[:500] not in existing]
    NewsArticle.objects.bulk_create(
        [
            NewsArticle(
                stock=stock, title=it.title[:500], url=it.url[:1000], source=it.source[:200],
                published_at=it.published_at, sentiment=it.score, label=it.label, matched_terms=it.terms,
            )
            for it in fresh
        ],
        ignore_conflicts=True,
    )
    return len(fresh)


def news_plan(now=None) -> tuple[bool, int]:
    """(full sweep?, look-back days) for the next automatic news run."""
    now = now or timezone.now()
    ok = JobLog.objects.filter(status=JobLog.OK)
    last_full = ok.filter(job="news-full").values_list("started_at", flat=True).first()
    last_any = ok.filter(job__in=["news", "news-full"]).values_list("started_at", flat=True).first()
    if last_full is None or now - last_full > FULL_NEWS_EVERY or last_any is None:
        return True, settings.BEEZY["NEWS_LOOKBACK_DAYS"]
    gap_days = (now - last_any).total_seconds() / 86400
    days = max(QUICK_MIN_DAYS, int(gap_days) + 2)
    if days > QUICK_MAX_DAYS:
        return True, settings.BEEZY["NEWS_LOOKBACK_DAYS"]
    return False, days


def group_targets(targets: list[_NewsTarget], solo_ids: set[int]) -> list[list[_NewsTarget]]:
    """Busy names alone; quiet ones packed into combined OR queries that share a context word."""
    groups = [[t] for t in targets if t.stock.id in solo_ids]
    by_context: dict[str, list[_NewsTarget]] = {}
    for t in targets:
        if t.stock.id not in solo_ids:
            by_context.setdefault(t.context, []).append(t)
    for context, items in by_context.items():
        cur: list[_NewsTarget] = []
        for t in items:
            words = news.query_words([x.phrase for x in cur + [t]], context)
            if cur and (len(cur) >= GROUP_MAX or words > GROUP_WORDS):
                groups.append(cur)
                cur = []
            cur.append(t)
        if cur:
            groups.append(cur)
    return groups


def update_news(tickers: list[str] | None = None, *, full: bool | None = None) -> int:
    """Fetch headlines. A full sweep queries each stock over 60 days; routine runs batch quiet
    stocks into a few combined queries covering only the days since the last run."""
    targets = _news_targets(tickers)
    auto_full, days = news_plan()
    if full is None:
        full = bool(tickers) or auto_full
    if full:
        days = settings.BEEZY["NEWS_LOOKBACK_DAYS"]
    added, failed = 0, 0
    with job("news-full" if full else "news") as row:
        if full:
            groups = [[t] for t in targets]
        else:
            since = timezone.now() - dt.timedelta(days=14)
            busy = (
                NewsArticle.objects.filter(published_at__gte=since)
                .values("stock").annotate(n=Count("id")).filter(n__gte=SOLO_HEADLINES)
                .values_list("stock", flat=True)
            )
            groups = group_targets(targets, set(busy))
        queue, done = list(groups), 0
        while queue:
            grp = queue.pop(0)
            done += 1
            _progress(row, f"{done}/{done + len(queue)} {grp[0].stock.ticker}{f' +{len(grp) - 1}' if len(grp) > 1 else ''}")
            try:
                if len(grp) == 1:
                    t = grp[0]
                    found = {t.stock.ticker: news.fetch(t.phrase, t.terms, t.context, days)}
                else:
                    found, capped = news.fetch_group(
                        [t.phrase for t in grp], {t.stock.ticker: t.terms for t in grp}, grp[0].context, days
                    )
                    if capped:  # feed hit Google's item cap: some headlines may be missing, split it
                        mid = len(grp) // 2
                        queue[:0] = [grp[:mid], grp[mid:]]
                        continue
            except Exception as exc:
                failed += len(grp)
                log.warning("news failed for %s: %s", ", ".join(t.stock.ticker for t in grp), exc)
                continue
            for t in grp:
                added += _store_headlines(t.stock, found.get(t.stock.ticker, []))
        mode = "full sweep" if full else f"last {days} days"
        row.message = f"{added} new headlines for {len(targets)} stocks · {done} queries · {mode}" + (
            f" · {failed} failed" if failed else ""
        )
    return added
