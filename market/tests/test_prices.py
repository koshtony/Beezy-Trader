"""Price sources: parsers for each site, checks, failover, and the bundled history."""

import csv
import datetime as dt
import gzip
import tempfile
from pathlib import Path
from unittest import mock

import requests
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from market.models import JobLog, PriceBar, Stock
from market.services import afx, ingest, pipeline, prices

TICKERS = [f"T{i:02d}" for i in range(45)] + ["SCOM", "HFCK"]
TODAY = dt.date(2026, 11, 24)


def mansa_html(price=33.95):
    rows = "".join(
        f'<tr><td>{i}</td><td><div><a href="/kenya/{t.lower()}">{t} Plc</a><span>{t}</span></div></td>'
        f'<td><span>KSh{price if t == "SCOM" else 10 + i}</span></td><td><span>-0.15</span></td><td>−0.44%</td>'
        f'<td>1.05M</td><td>40.07B</td><td>KSh1.21T</td></tr>'
        for i, t in enumerate(TICKERS)
    )
    return (f"<html><body><p>Last updated 24 Nov, 15:15 GMT+3</p><table><tr><th>#</th><th>Stock</th><th>Price</th>"
            f"<th>Change</th><th>Chg %</th><th>Volume</th><th>Shares</th><th>Mkt Cap</th></tr>{rows}</table></body></html>")


def af_html():
    rows = "".join(
        f'<tr><td><a href="https://africanfinancials.com/company/ke-{t.lower()}/" title="{t} PLC ({t}.ke)">{t}</a></td>'
        f'<td class="numeric">{"33.95" if t == "SCOM" else 10 + i}</td><td class="numeric">{"-0.44" if t == "SCOM" else "+1.00"}</td>'
        f'<td class="numeric">48,740,691</td><td class="numeric">1,435,661</td><td class="numeric">+19.75</td><td>Tech</td>'
        f'<td class="numeric">{"Nov 23, 2026" if t == "T00" else "Nov 24, 2026"}</td></tr>'
        for i, t in enumerate(TICKERS)
    )
    return ('<table><tr><th>Company</th><th>Price</th><th>% Change</th><th>Value</th><th>Volume</th><th>YTD %</th>'
            f'<th>Sector</th><th>Updated</th></tr>{rows}</table>')


def rokam_html():
    cells = "".join("<td>x</td>" for _ in range(14))
    exact = ('data-volume="4503896" data-day-high="34.6" data-day-low="33.9" '
             'data-url="https://stocks.rokamsystem.co.ke/stocks/45"')
    rows = "".join(
        f'<tr class="equity-row" data-code="{t}" data-name-display="{t} Plc" data-price="{34.1 if t == "SCOM" else 10 + i}" '
        f'data-change-amt="-0.1" {exact if t == "SCOM" else ""}>{cells}<td>4.6M</td></tr>'
        for i, t in enumerate(TICKERS)
    )
    index = ('<tr data-is-index="1" data-code="^NASI" data-price="236.58" data-change-amt="-1.28" '
             'data-url="https://stocks.rokamsystem.co.ke/stocks/44"><td>NASI</td></tr>')
    return f"<title>Market Price List (2026-11-23) - Rokam</title><table>{index}{rows}</table>"


def rokam_stock_html():
    """A counter's page: the history table rounds volumes; the chart script has them exact."""
    rows = [("2026-11-24", "32.30", "33.20", "KES 32.85", "4.5M"), ("2026-11-23", "33.90", "34.60", "KES 34.10", "1.2M"),
            ("2026-11-20", "0.00", "0.00", "KES 34.20", "0"), ("Total", "", "", "", "")]
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return ('<table><thead><tr><th>Trade Date</th><th>Day Low</th><th>Day High</th><th>Close Price</th>'
            f'<th>Shares Traded</th><th>VWAP</th></tr></thead><tbody>{body}</tbody></table>'
            '<script>const labels = ["2026-11-23","2026-11-24"]; const prices = [34.1,32.85];'
            ' const volumes = [1234567,4503896];</script>')


class ParserTests(SimpleTestCase):
    def test_mansa(self):
        snap = prices.parse_mansa(mansa_html(), today=TODAY)
        by = {r.ticker: r for r in snap.rows}
        self.assertEqual(snap.as_of, TODAY)
        self.assertEqual((by["SCOM"].price, by["SCOM"].change, by["SCOM"].volume), (33.95, -0.15, 1_050_000))
        self.assertIn("HFCB", by)  # HF Group's other code
        self.assertEqual(prices.parse_mansa(mansa_html(), today=dt.date(2027, 1, 3)).as_of, dt.date(2026, 11, 24))

    def test_africanfinancials(self):
        snap = prices.parse_africanfinancials(af_html())
        by = {r.ticker: r for r in snap.rows}
        self.assertEqual(snap.as_of, TODAY)
        self.assertEqual(by["SCOM"].price, 33.95)
        self.assertAlmostEqual(by["SCOM"].change, -0.15, places=2)  # from the % change
        self.assertEqual((by["T00"].change, by["T00"].volume), (0.0, 0))  # didn't trade today

    def test_rokam(self):
        snap = prices.parse_rokam(rokam_html())
        by = {r.ticker: r for r in snap.rows}
        self.assertEqual((snap.as_of, snap.nasi, snap.nasi_change), (dt.date(2026, 11, 23), 236.58, -1.28))
        self.assertEqual((by["SCOM"].price, by["SCOM"].change, by["SCOM"].volume), (34.1, -0.1, 4_503_896))  # exact
        self.assertEqual((by["SCOM"].high, by["SCOM"].low), (34.6, 33.9))
        self.assertEqual((by["T00"].volume, by["T00"].high, by["T00"].low), (4_600_000, None, None))  # from the cell
        self.assertNotIn("NASI", by)
        self.assertEqual(prices.rokam_pages(rokam_html()), {"SCOM": "https://stocks.rokamsystem.co.ke/stocks/45"})

    def test_rokam_history(self):
        hist = prices.parse_rokam_history(rokam_stock_html())
        self.assertEqual(hist, [  # oldest first; the untraded day (no range) and the totals row are skipped
            prices.DayRange(dt.date(2026, 11, 23), 33.9, 34.6, 34.1, 1_234_567),
            prices.DayRange(dt.date(2026, 11, 24), 32.3, 33.2, 32.85, 4_503_896),
        ])
        self.assertEqual(prices.parse_rokam_history("<table><tr><th>Other</th></tr></table>"), [])


class OfficialTests(TestCase):
    """Rokam's values match the NSE's official daily price list; AFX can record a thin counter's previous price."""

    def test_store_official(self):
        s = Stock.objects.create(ticker="SCOM", name="Safaricom")
        d1, d2, d3 = dt.date(2026, 11, 20), dt.date(2026, 11, 23), dt.date(2026, 11, 24)
        PriceBar.objects.create(stock=s, date=d1, close=34.2, change=-0.2, volume=7, source="afx-hist")
        PriceBar.objects.create(stock=s, date=d2, close=34.1, volume=4_600_000, source="rokam-daily")
        PriceBar.objects.create(stock=s, date=d3, close=32.85, volume=4_503_000, source="afx-daily")
        n = ingest.store_official({"SCOM": prices.parse_rokam_history(rokam_stock_html()) + [
            prices.DayRange(d1, 34.3, 34.8, 34.7, 10)],  # AFX had the previous session's 34.2: a day late
            "NONE": [prices.DayRange(d1, 1.0, 2.0, 1.5, 5)]})
        self.assertEqual(n, (3, 1))
        b1, b2, b3 = PriceBar.objects.order_by("date")
        self.assertEqual((b1.close, b1.change, b1.source, b1.high, b1.low, b1.volume),
                         (34.7, None, "rokam-hist", 34.8, 34.3, 10))  # corrected, with the official volume
        self.assertEqual((b2.close, b2.high, b2.low, b2.volume), (34.1, 34.6, 33.9, 1_234_567))  # rounded volume made exact
        self.assertEqual((b3.close, b3.source, b3.high, b3.low, b3.volume), (32.85, "afx-daily", 33.2, 32.3, 4_503_000))
        self.assertEqual(ingest.store_official({}), (0, 0))

    def test_nothing_while_the_session_is_trading(self):
        s = Stock.objects.create(ticker="SCOM", name="Safaricom")
        day = dt.date(2026, 11, 24)
        PriceBar.objects.create(stock=s, date=day, close=32.25, source="afx-daily")
        tz = timezone.get_current_timezone()
        sessions = {"SCOM": [prices.DayRange(day, 32.3, 33.2, 32.85, 4_503_896)]}
        self.assertEqual(ingest.store_official(sessions, now=dt.datetime(2026, 11, 24, 12, 30, tzinfo=tz)), (0, 0))
        self.assertEqual((PriceBar.objects.get().high, PriceBar.objects.get().close), (None, 32.25))
        self.assertEqual(ingest.store_official(sessions, now=dt.datetime(2026, 11, 24, 17, 30, tzinfo=tz)), (1, 1))
        self.assertEqual((PriceBar.objects.get().high, PriceBar.objects.get().close), (33.2, 32.85))

    def test_verify_recent(self):
        Stock.objects.create(ticker="SCOM", name="Safaricom")
        PriceBar.objects.create(stock=Stock.objects.get(ticker="SCOM"), date=dt.date(2026, 11, 24), close=34.1, source="afx-hist")
        pages = {prices.URLS["rokam"]: rokam_html(), "https://stocks.rokamsystem.co.ke/stocks/45": rokam_stock_html()}
        with mock.patch("market.services.http.fetch", side_effect=lambda url, **kw: pages[url]) as fetch:
            self.assertEqual(ingest.verify_recent(), (1, 1))
        self.assertEqual(fetch.call_count, 2)  # the list, then each known counter's page
        bar = PriceBar.objects.get()
        self.assertEqual((bar.close, bar.source, bar.high, bar.low, bar.volume), (32.85, "rokam-hist", 33.2, 32.3, 4_503_896))
        self.assertIn("1 sessions across 1 counters checked against Rokam, 1 late closes corrected",
                      JobLog.objects.get(job="verify").message)

    def test_afx_history_never_overwrites_a_checked_close(self):
        s = Stock.objects.create(ticker="SCOM", name="Safaricom")
        d1, d2 = dt.date(2026, 11, 20), dt.date(2026, 11, 23)
        PriceBar.objects.create(stock=s, date=d1, close=34.7, source="rokam-hist")
        PriceBar.objects.create(stock=s, date=d2, close=34.0, source="afx-hist")
        self.assertEqual(ingest.store_history(s, [(d1, 34.2), (d2, 34.1), (dt.date(2026, 11, 24), 33.9)]), 2)
        self.assertEqual(list(PriceBar.objects.order_by("date").values_list("close", "source")),
                         [(34.7, "rokam-hist"), (34.1, "afx-hist"), (33.9, "afx-hist")])


def good_snapshot(as_of=TODAY, scale=1.0, n=47):
    rows = [afx.ListingRow(ticker=t, name=t, volume=100, price=(10 + i) * scale, change=0.1, suspended=False)
            for i, t in enumerate(TICKERS[:n])]
    return afx.MarketSnapshot(as_of=as_of, nasi=None, nasi_change=None, market_cap=None, rows=rows)


class CheckTests(TestCase):
    def test_rejects_short_stale_or_off_scale_lists(self):
        prices.check(good_snapshot(), today=TODAY)
        with self.assertRaisesMessage(prices.SourceRejected, "only 10 prices"):
            prices.check(good_snapshot(n=10), today=TODAY)
        with self.assertRaisesMessage(prices.SourceRejected, "dated"):
            prices.check(good_snapshot(as_of=TODAY - dt.timedelta(days=9)), today=TODAY)
        for i, t in enumerate(TICKERS[:30]):
            st = Stock.objects.create(ticker=t, name=t)
            PriceBar.objects.create(stock=st, date=TODAY - dt.timedelta(days=1), close=10 + i)
        prices.check(good_snapshot(scale=1.02), today=TODAY)  # normal moves pass
        with self.assertRaisesMessage(prices.SourceRejected, "don't match recent closes"):
            prices.check(good_snapshot(scale=100), today=TODAY)  # cents instead of shillings, wrong page...


class FailoverTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_falls_through_to_the_first_good_source_and_demotes_failures(self):
        self.assertEqual(prices.order(), ["rokam", "africanfinancials", "afx", "mansa"])  # official-matching ones first

        def fake(name, retries=1):
            if name == "rokam":
                raise requests.ConnectionError("HTTPSConnectionPool(host='stocks.rokamsystem.co.ke', port=443): "
                                               "[Errno 101] Network is unreachable")
            if name == "africanfinancials":
                return good_snapshot(n=12)
            return good_snapshot(as_of=timezone.localdate())

        with mock.patch.object(prices, "fetch_source", side_effect=fake) as fetch:
            snap, source, problems = prices.fetch_snapshot()
        self.assertEqual(source, "afx")
        self.assertEqual([c.args[0] for c in fetch.call_args_list], ["rokam", "africanfinancials", "afx"])
        self.assertEqual(problems, ["Rokam: can't reach stocks.rokamsystem.co.ke (network unreachable)",
                                    "African Financials: only 12 prices"])
        self.assertTrue(prices.is_down("rokam"))
        self.assertEqual(prices.order(), ["afx", "mansa", "rokam", "africanfinancials"])  # failing ones go last

    def test_all_sources_down(self):
        with mock.patch.object(prices, "fetch_source", side_effect=requests.ConnectionError("boom")):
            with self.assertRaisesMessage(RuntimeError, "all price sources failed"):
                prices.fetch_snapshot()

    def test_index_comes_from_rokam_when_the_source_has_none(self):
        snap = good_snapshot(as_of=timezone.localdate())
        before = timezone.localdate() - dt.timedelta(days=1)
        while before.weekday() >= 5:  # Rokam dates its list by trading day (a weekend would be moved to Friday)
            before -= dt.timedelta(days=1)
        rokam = afx.MarketSnapshot(as_of=before, nasi=236.58, nasi_change=-1.28, market_cap=None, rows=[])
        with mock.patch.object(prices, "fetch_snapshot", return_value=(snap, "mansa", [])), \
             mock.patch.object(prices, "fetch_source", return_value=rokam):
            ingest.update_daily_prices()
        bar = PriceBar.objects.get(stock__ticker="NASI")
        self.assertEqual((bar.close, bar.date, bar.source), (236.58, rokam.as_of, "rokam-daily"))
        self.assertIn("NASI 236.58", JobLog.objects.get(job="prices").message)

    def test_rokam_corrects_a_fallback_source(self):
        as_of = timezone.localdate() - dt.timedelta(days=1)  # a finished session
        while as_of.weekday() >= 5:  # a trading day, as the sources date their lists
            as_of -= dt.timedelta(days=1)
        snap = good_snapshot(as_of=as_of)
        snap.nasi = 230.0
        rows = [afx.ListingRow("T00", "T00", 5_000, 10.0, 0.1, False, high=10.5, low=9.8),
                afx.ListingRow("T01", "T01", 5_000, 11.4, 0.4, False, high=11.5, low=11.3)]  # AFX's 11.0 is a day late
        rokam = afx.MarketSnapshot(as_of=snap.as_of, nasi=231.0, nasi_change=1.0, market_cap=None, rows=rows)
        with mock.patch.object(prices, "fetch_snapshot", return_value=(snap, "afx", [])), \
             mock.patch.object(prices, "fetch_source", return_value=rokam) as fetch:
            ingest.update_daily_prices()
        fetch.assert_called_once_with("rokam")
        t0, t1 = (PriceBar.objects.get(stock__ticker=t, date=snap.as_of) for t in ("T00", "T01"))
        self.assertEqual((t0.close, t0.high, t0.low, t0.volume, t0.source), (10.0, 10.5, 9.8, 100, "afx-daily"))
        self.assertEqual((t1.close, t1.change, t1.high, t1.low, t1.volume, t1.source),
                         (11.4, 0.4, 11.5, 11.3, 5_000, "rokam-daily"))
        self.assertTrue(pipeline._reported_changes())
        self.assertEqual(PriceBar.objects.get(stock__ticker="NASI").close, 230.0)  # AFX's NASI, not Rokam's
        self.assertIn("day ranges for 2, 1 late closes corrected via Rokam", JobLog.objects.get(job="prices").message)
        # a later fallback run (Rokam down) neither undoes the correction nor drops the ranges
        with mock.patch.object(prices, "fetch_snapshot", return_value=(snap, "afx", [])), \
             mock.patch.object(prices, "fetch_source", side_effect=requests.ConnectionError("down")):
            ingest.update_daily_prices()
        t0.refresh_from_db()
        t1.refresh_from_db()
        self.assertEqual((t0.high, t0.low), (10.5, 9.8))
        self.assertEqual((t1.close, t1.source), (11.4, "rokam-daily"))

    def test_update_records_the_source(self):
        snap = good_snapshot(as_of=timezone.localdate())
        with mock.patch.object(prices, "fetch_snapshot", return_value=(snap, "rokam", ["AFX: down"])):
            ingest.update_daily_prices()
        self.assertTrue(PriceBar.objects.filter(source="rokam-daily").exists())
        row = JobLog.objects.get(job="prices")
        self.assertIn("via Rokam", row.message)
        self.assertIn("skipped AFX: down", row.message)
        self.assertEqual(ingest.LAST_PRICE_SOURCE, "rokam")
        self.assertTrue(pipeline._reported_changes())  # day changes from any source are used


class BundleTests(TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        a = Stock.objects.create(ticker="AAA", name="Alpha", sector="Banking", history_backfilled_at=timezone.now())
        Stock.objects.create(ticker="ZZZ", name="Zed", sector="Other", is_suspended=True)
        for i in range(5):
            PriceBar.objects.create(stock=a, date=dt.date(2026, 1, 1) + dt.timedelta(days=i), close=10 + i,
                                    volume=100 * i, change=0.5 if i == 4 else None, source="afx-daily" if i == 4 else "afx-hist",
                                    high=14.5 if i == 4 else None, low=13.5 if i == 4 else None)

    def test_export_import_round_trip(self):
        self.assertEqual(ingest.export_history(self.folder), (2, 5))
        PriceBar.objects.all().delete()
        Stock.objects.all().delete()
        self.assertEqual(ingest.import_bundled_history(self.folder), 5)
        a = Stock.objects.get(ticker="AAA")
        self.assertIsNotNone(a.history_backfilled_at)
        self.assertTrue(Stock.objects.get(ticker="ZZZ").is_suspended)
        last = PriceBar.objects.filter(stock=a).order_by("-date").first()
        self.assertEqual((last.close, last.change, last.source, last.volume), (14.0, 0.5, "afx-daily", 400))
        self.assertEqual((last.high, last.low), (14.5, 13.5))  # recorded range kept
        first = PriceBar.objects.filter(stock=a).order_by("date").first()
        self.assertEqual((first.high, first.low, first.volume), (None, None, 0))  # no range recorded: none imported
        self.assertIn("to 2026-01-05", JobLog.objects.get(job="history").message)
        self.assertEqual(ingest.import_bundled_history(self.folder / "missing"), 0)

    def test_bundle_is_ohlcv(self):
        ingest.export_history(self.folder)
        with gzip.open(self.folder / "price_history.csv.gz", "rt", newline="") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual(list(rows[0]), ["ticker", "Date", "Open", "High", "Low", "Close", "Volume", "change", "source"])
        self.assertEqual([(r["Date"], r["Open"], r["High"], r["Low"], r["Close"], r["Volume"]) for r in rows[-2:]],
                         [("2026-01-04", "", "", "", "13", "300"),  # recorded values only, blanks otherwise
                          ("2026-01-05", "", "14.5", "13.5", "14", "400")])

    def test_old_bundle_format_still_imports(self):
        with open(self.folder / "stocks.csv", "w") as fh:
            fh.write("ticker,name,sector,kind,is_suspended,has_history\nAAA,Alpha,Banking,equity,0,1\n")
        with gzip.open(self.folder / "price_history.csv.gz", "wt") as fh:
            fh.write("ticker,date,close,volume,change,source\nAAA,2025-12-01,9.5,,,afx-hist\n"
                     "AAA,2025-12-02,9.7,250,0.2,afx-daily\nAAA,2025-12-03,9.7,,0,afx-daily\n")
        self.assertEqual(ingest.import_bundled_history(self.folder), 3)
        hist, daily, quiet = PriceBar.objects.filter(date__lt=dt.date(2026, 1, 1)).order_by("date")
        self.assertEqual((hist.close, hist.volume, hist.high), (9.5, None, None))  # unknown volume stays unknown, not 0
        self.assertEqual((daily.close, daily.volume, daily.change), (9.7, 250, 0.2))
        self.assertEqual(quiet.volume, 0)  # the old export wrote a no-trade day's 0 as blank

    def test_exact_numbers(self):
        a = Stock.objects.get(ticker="AAA")
        PriceBar.objects.create(stock=a, date=dt.date(2026, 2, 2), close=12345.25, volume=3_494_541, source="afx-daily")
        ingest.export_history(self.folder)
        with gzip.open(self.folder / "price_history.csv.gz", "rt", newline="") as fh:
            last = list(csv.DictReader(fh))[-1]
        self.assertEqual((last["Close"], last["Volume"]), ("12345.25", "3494541"))

    def test_new_server_starts_from_the_bundle_without_afx(self):
        ingest.export_history(self.folder)
        PriceBar.objects.all().delete()
        Stock.objects.all().delete()
        cache.set("bz:price-down:afx", "unreachable", 60)
        snap = good_snapshot(as_of=timezone.localdate())
        with mock.patch.object(ingest, "BUNDLE_DIR", self.folder), \
             mock.patch.object(prices, "fetch_snapshot", return_value=(snap, "mansa", [])), \
             mock.patch.object(ingest, "update_fundamentals"), mock.patch.object(ingest, "update_news"), \
             mock.patch("market.services.macro.update"), \
             mock.patch.object(ingest, "backfill_history") as history, \
             mock.patch.object(pipeline, "run_analysis") as analysis:
            analysis.return_value.payload = {"top5": []}
            pipeline.bootstrap()
        self.assertEqual(PriceBar.objects.filter(source="afx-hist").count(), 4)
        self.assertTrue(PriceBar.objects.filter(source="mansa-daily").exists())
        history.assert_not_called()  # history only comes from AFX, which is down
        self.assertFalse(pipeline.needs_bootstrap())
