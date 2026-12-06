"""Date, Open, High, Low, Close, Volume rows for the price datasets (downloads, API, bundled history).

Only recorded values; nothing is estimated. A field no source recorded is left blank (None):

    Open    blank: no NSE source publishes an opening price (the exchange's own list has none)
    High    the day's high as published (Rokam), blank where not recorded (all of the AFX history)
    Low     the day's low, likewise
    Close   always recorded
    Volume  shares traded as published, blank where not recorded (all of the AFX history)

Close is the NSE's official closing price (volume-weighted, ignoring odd lots under 100 shares, and
carried over from the previous session when no full lot trades), so it can sit outside the day's
traded High / Low. Both are kept as published.
"""

from typing import Iterator

from django.db.models import QuerySet

COLUMNS = ["Date", "Open", "High", "Low", "Close", "Volume"]


def rows(bars: QuerySet) -> Iterator[dict]:
    """OHLCV rows for a PriceBar queryset, in its order."""
    fields = ("stock__ticker", "date", "high", "low", "close", "volume", "change", "source")
    for t, d, h, l, c, v, ch, src in bars.values_list(*fields).iterator(chunk_size=5000):
        yield {"ticker": t, "Date": d.isoformat(), "Open": None, "High": h, "Low": l, "Close": c, "Volume": v,
               "change": ch, "source": src}
