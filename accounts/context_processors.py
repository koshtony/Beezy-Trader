"""`me` on every page: who is signed in, the stocks they follow, and whether pages show only those."""


def personal(request):
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return {"me": None}
    from .services import view_scope

    tickers, mine = view_scope(request)
    return {"me": {
        "name": user.first_name or user.email,
        "watch": tickers,
        "count": len(tickers),
        "mine": mine,  # pages narrowed to the followed stocks
    }}
