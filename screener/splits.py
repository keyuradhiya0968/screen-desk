"""Split and bonus history from Yahoo Finance (via yfinance), for stocks the backtest has flagged.

Yahoo records both splits and bonus issues as share-count ratios on the ex-date (a 1:1 bonus or a
2-for-1 split is 2.0), so the price factor is 1 / ratio. Each symbol is re-checked weekly, and
straight away when the price shows a large overnight gap after its last check. Fetches run in
the scheduled screen run within a time budget, so the first fill takes a few runs.

data/splits.json: {symbol: {"checked": "YYYY-MM-DD", "ok": true|false, "ev": {date: ratio}}}
"""
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "data" / "splits.json"
REFRESH_DAYS = 7
BUDGET_S = 150
WORKERS = 6


def load():
    try:
        return json.loads(STORE.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def _fetch(sym):
    import yfinance as yf
    s = yf.Ticker(sym + ".NS").splits
    ev = {}
    for ts, ratio in s.items():
        r = float(ratio)
        if r > 0 and abs(r - 1) > 1e-6:
            ev[ts.date().isoformat()] = round(r, 6)
    return ev


def refresh(symbols, gap_dates, log, budget_s=BUDGET_S):
    """symbols: the ones to keep current. gap_dates: {sym: latest large-gap date} forces a re-check."""
    store = load()
    try:
        import yfinance  # noqa: F401
    except ImportError:
        log.append("Splits: yfinance not installed; using price gaps only")
        return store
    today = date.today()
    stale = (today - timedelta(days=REFRESH_DAYS)).isoformat()

    def due(s):
        r = store.get(s)
        if not r:
            return (0, "")
        if r["checked"] < gap_dates.get(s, ""):
            return (1, r["checked"])
        return (2, r["checked"]) if r["checked"] < stale else None

    todo = sorted((s for s in symbols if due(s) is not None), key=due)
    t0, done, failed = time.time(), 0, 0
    with ThreadPoolExecutor(WORKERS) as ex:
        it = iter(todo)
        running = {}
        while True:
            while len(running) < WORKERS and time.time() - t0 < budget_s:
                s = next(it, None)
                if s is None:
                    break
                running[ex.submit(_fetch, s)] = s
            if not running:
                break
            for f in as_completed(list(running)):
                s = running.pop(f)
                try:
                    store[s] = {"checked": today.isoformat(), "ok": True, "ev": f.result()}
                    done += 1
                except Exception:
                    store[s] = {"checked": today.isoformat(), "ok": False, "ev": (store.get(s) or {}).get("ev", {})}
                    failed += 1
                break
    STORE.write_text(json.dumps(store, separators=(",", ":"), sort_keys=True))
    left = sum(1 for s in symbols if due(s) is not None)
    log.append(f"Splits: {done} checked on Yahoo, {failed} not found, {left} still to check")
    return store
