from market.services import ingest

from ._base import TickerCommand, job_lock


class Command(TickerCommand):
    help = (
        "Check about the last 60 sessions of each counter against its page on stocks.rokamsystem.co.ke, which "
        "matches the NSE's official price list: store day highs, lows and exact volumes, and correct any close "
        "recorded late. One request per counter, about two minutes. The daily refresh runs this weekly."
    )

    def handle(self, *args, **opts):
        with job_lock(self):
            checked, corrected = ingest.verify_recent(opts["tickers"] or None)
        self.stdout.write(self.style.SUCCESS(f"Checked {checked} sessions; corrected {corrected} late closes"))
