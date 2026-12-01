"""Backtest: how did stocks do after a screen flagged them?

Two sources, kept apart on the dashboard:
  replay  Technical screens rerun on the stored price history, one step per week, with exactly the
          rules in screens_technical.py and only the data available on that day.
  live    Every screen and recipe as it actually fired on a scheduled run (fundamental, event and
          combined screens can only be tested this way: their statements are not stored by date).

Each flag is scored from the close on the flag date to the latest close, against the index ETF
for the stock's size: Nifty 100 (largest 100 by market cap), Midcap 150 (next 150), Smallcap 250
(the rest, and stocks without statements). NSE prices are not adjusted for splits and bonuses,
so splits and bonuses come from Yahoo Finance's records (screener/splits.py); an overnight gap
beyond the price band is used only where Yahoo has nothing (demergers, stocks Yahoo lacks).
Dividends are not added back (price return).
"""
import json
from pathlib import Path

import numpy as np

from . import screens_technical, splits
from .tech import History, rs_ranks

ROOT = Path(__file__).resolve().parent.parent
LOG = ROOT / "data" / "flag_log.json"
ADJ = ROOT / "data" / "adjustments.json"

STEP = 5           # replay once a week (the breakout screen looks back 5 sessions, so no day is skipped)
START = 60         # first replay day: the screens need about 60 sessions of history
COOLDOWN = 20      # the same screen re-flagging a stock within 20 sessions counts once
BENCH = {"large": ("NIF100BEES", "Nifty 100"), "mid": ("MID150BEES", "Midcap 150"),
         "small": ("HDFCSML250", "Smallcap 250")}


def _load(p, d):
    try:
        return json.loads(Path(p).read_text())
    except (FileNotFoundError, ValueError):
        return d


def _save(p, obj):
    Path(p).write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def view(H, t):
    """History as it stood at the close of day t (days 0..t only)."""
    v = object.__new__(History)
    v.dates, v.T = H.dates[:t + 1], t + 1
    v.syms, v.idx, v.series = H.syms, H.idx, H.series
    for a in ("O", "H", "L", "C", "V", "DP", "TO", "PREV"):
        setattr(v, a, getattr(H, a)[:, :t + 1])
    return v


def buckets(fm):
    """Size bucket per symbol from market cap rank (SEBI-style: top 100 large, next 150 mid)."""
    caps = sorted(((m.get("mcap_cr") or 0, s) for s, m in fm.items() if m.get("mcap_cr")), reverse=True)
    out = {}
    for k, (_, s) in enumerate(caps):
        out[s] = "large" if k < 100 else "mid" if k < 250 else "small"
    return out


def close_on(H, sym, d):
    i, t = H.idx.get(sym), (H.dates.index(d) if d in H.dates else None)
    if i is None or t is None:
        return None
    c = H.C[i, :t + 1]
    ok = c[~np.isnan(c)]
    return float(ok[-1]) if len(ok) else None


def last_close(H, i):
    c = H.C[i]
    ok = np.where(~np.isnan(c))[0]
    return (float(c[ok[-1]]), H.dates[ok[-1]]) if len(ok) else (None, None)


# Price factors of common splits and bonuses: split 1:n -> 1/n, bonus a:b -> b/(a+b)
RATIOS = sorted({1 / 2, 1 / 3, 1 / 4, 1 / 5, 1 / 6, 1 / 8, 1 / 10, 1 / 20, 2 / 5, 3 / 5, 2 / 3, 3 / 4, 4 / 5, 5 / 6,
                 10 / 11})
CLUSTER = 10       # more than this many mismatches on one day means a missing session, not corporate actions


GAP = 0.22        # NSE price bands (at most 20%) stop a stock opening further than this from the last close,
                  # so a bigger overnight gap means a split, bonus or consolidation (NSE's PREV_CLOSE is not adjusted)
SNAP = 0.08       # snap to a standard ratio when the opening gap is within 8% of it


def _ratio(r):
    """Nearest standard split/bonus factor, or the raw opening gap (demergers have odd ratios)."""
    cands = RATIOS if r < 1 else [float(n) for n in range(2, 51)]
    best = min(cands, key=lambda x: abs(r / x - 1))
    return best if abs(r / best - 1) <= SNAP else r


def update_adjustments(H):
    """Split/bonus factors: an overnight gap beyond the price band, with the stock trading the day before
    (a resumption after a long suspension is not counted). Small bonuses (1:4 and smaller) fall inside
    the band and are not detected. Rebuilt over the stored window each run; older events are kept."""
    old = _load(ADJ, {})
    first = H.dates[0]
    found, per_day = [], {}
    for i, s in enumerate(H.syms):
        c, o = H.C[i], H.O[i]
        for k in range(1, H.T):
            if np.isnan(c[k - 1]) or np.isnan(o[k]) or c[k - 1] <= 0:
                continue
            r = o[k] / c[k - 1]
            if abs(r - 1) > GAP:
                per_day[H.dates[k]] = per_day.get(H.dates[k], 0) + 1
                found.append((s, H.dates[k], float(r)))
    adj = {s: {d: r for d, r in ev.items() if d < first} for s, ev in old.items()}
    for s, d, r in found:
        if per_day[d] <= CLUSTER:
            adj.setdefault(s, {})[d] = round(_ratio(r), 6)
    adj = {s: ev for s, ev in adj.items() if ev}
    _save(ADJ, adj)
    return adj


def merge_events(adj, yahoo):
    """Price factors per symbol and date. Yahoo's records win; a gap event is kept only where Yahoo
    has no event within a week of it and the gap is too large to be a real move (< 0.6 or > 1.6)."""
    out = {}
    for s in set(adj) | set(yahoo):
        y = yahoo.get(s) or {}
        ev = {d: 1 / r for d, r in (y.get("ev") or {}).items()} if y.get("ok") else {}
        for d, r in (adj.get(s) or {}).items():
            if not y.get("ok"):
                ev[d] = r
                continue
            near = any(abs((date_(d) - date_(e)).days) <= 7 for e in ev)
            if not near and (r < 0.6 or r > 1.6):
                ev[d] = r
        if ev:
            out[s] = ev
    return out


def date_(s):
    from datetime import date
    return date.fromisoformat(s)


def factor(adj, sym, d0, d1):
    f = 1.0
    for d, r in (adj.get(sym) or {}).items():
        if d0 < d <= d1:
            f *= r
    return f


def note(adj, sym, d0, d1):
    """Short text for the adjustments between two dates, e.g. '1:1 bonus or 2-for-1 split, 3 Jun'."""
    parts = []
    for d, r in sorted((adj.get(sym) or {}).items()):
        if d0 < d <= d1:
            n = 1 / r
            k = f"shares ×{n:g}" if n >= 1 else f"consolidated {1 / n:g}:1"
            parts.append(f"{k} on {date_(d).strftime('%-d %b')}")
    return "; ".join(parts)


def _entry(H, sym, d, src, screen, bk):
    p = close_on(H, sym, d)
    if not p:
        return None
    b = bk.get(sym, "small")
    bp = close_on(H, BENCH[b][0], d)
    return {"s": screen, "y": sym, "d": d, "src": src, "p": round(p, 4), "k": b, "bp": round(bp, 4) if bp else None}


def _cool_ok(last_seen, key, d, H):
    prev = last_seen.get(key)
    if prev is None:
        return True
    if prev not in H.dates or d not in H.dates:
        return d > prev
    return H.dates.index(d) - H.dates.index(prev) >= COOLDOWN


def replay(H, log, bk, out_log):
    """Rerun the technical screens on each weekly step not replayed yet."""
    upto = log.get("replay_upto")
    t = START if not upto or upto not in H.dates else H.dates.index(upto) + STEP
    seen = log.setdefault("replay_seen", {})
    steps = 0
    while t <= H.T - 1:
        V = view(H, t)
        ctx = {"H": V, "rs": rs_ranks(V), "w52_new_highs": {}}
        for scr in screens_technical.SCREENS:
            try:
                hits = scr.run(ctx)
            except Exception as e:
                out_log.append(f"Backtest replay {scr.ID} on {H.dates[t]} failed: {e}")
                continue
            for h in sorted(hits, key=lambda h: h["date"]):
                key = f"{scr.ID}:{h['symbol']}"
                if not _cool_ok(seen, key, h["date"], H):
                    continue
                e = _entry(H, h["symbol"], h["date"], "replay", scr.ID, bk)
                if e:
                    log["replay"].append(e)
                    seen[key] = h["date"]
        log["replay_upto"] = H.dates[t]
        t += STEP
        steps += 1
    return steps


def harvest(H, log, bk, stocks_out, recipes, match, latest):
    """Add this run's flags to the live log. Technical signals enter at their signal date; the rest
    enter at the latest close available when the run first showed them."""
    seen = log.setdefault("live_seen", {})
    tech = {s.ID for s in screens_technical.SCREENS}
    new = 0

    def add(screen, sym, d):
        nonlocal new
        if d not in H.dates:
            d = latest
        key = f"{screen}:{sym}"
        if not _cool_ok(seen, key, d, H):
            return
        e = _entry(H, sym, d, "live", screen, bk)
        if e:
            log["live"].append(e)
            seen[key] = d
            new += 1

    for sym, s in stocks_out.items():
        for sid, h in s["hits"].items():
            add(sid, sym, h["date"] if sid in tech else latest)
    for rc in recipes:
        for sym in match(stocks_out, rc):
            add("recipe:" + rc["id"], sym, stocks_out[sym]["hits"][rc["tech"]]["date"])
    return new


def score(H, log, adj, names):
    """Flag rows for the dashboard: [screen, symbol, date, src, price on flag date (as traded), latest,
    ret% (split/bonus adjusted), bench, bench ret%, days, adjustment note]."""
    rows, latest = [], H.dates[-1]
    bench_last = {k: last_close(H, H.idx[v[0]])[0] if v[0] in H.idx else None for k, v in BENCH.items()}
    syms = set()
    for e in log["live"] + log["replay"]:
        i = H.idx.get(e["y"])
        if i is None:
            continue
        lc, ld = last_close(H, i)
        if lc is None or ld < e["d"]:
            continue
        p0 = e["p"] * factor(adj, e["y"], e["d"], ld)
        ret = (lc / p0 - 1) * 100
        adj_note = note(adj, e["y"], e["d"], ld)
        bret = None
        bsym = BENCH[e["k"]][0]
        if e.get("bp") and bench_last[e["k"]]:
            bret = (bench_last[e["k"]] / (e["bp"] * factor(adj, bsym, e["d"], latest)) - 1) * 100
        days = H.dates.index(ld) - H.dates.index(e["d"]) if e["d"] in H.dates else None
        rows.append([e["s"], e["y"], e["d"], e["src"][0], round(e["p"], 2), round(lc, 2), round(ret, 2), e["k"][0],
                     None if bret is None else round(bret, 2), days, adj_note])
        syms.add(e["y"])
    return rows, {s: names.get(s, s) for s in syms}


def update(H, ctx, stocks_out, recipes, match, names, screens_out, out_log):
    log = _load(LOG, {})
    log.setdefault("live", [])
    log.setdefault("replay", [])
    bk = buckets(ctx.get("fm") or {})
    gaps = update_adjustments(H)
    steps = replay(H, log, bk, out_log)
    new = harvest(H, log, bk, stocks_out, recipes, match, H.dates[-1])
    _save(LOG, log)
    syms = sorted({e["y"] for e in log["live"] + log["replay"]} | {v[0] for v in BENCH.values()})
    gap_dates = {s: max(ev) for s, ev in gaps.items()}
    yahoo = splits.refresh(syms, gap_dates, out_log)
    adj = merge_events(gaps, yahoo)
    rows, nm = score(H, log, adj, names)
    titles = {s["id"]: {"title": s["title"], "group": s["group"]} for s in screens_out}
    for rc in recipes:
        titles["recipe:" + rc["id"]] = {"title": rc["title"], "group": "combined"}
    out_log.append(f"Backtest: {len(log['replay'])} replay flags ({steps} new weeks), "
                   f"{len(log['live'])} live flags ({new} new)")
    return {"asof": H.dates[-1], "replay_from": H.dates[START] if H.T > START else None,
            "live_from": min((e["d"] for e in log["live"]), default=None),
            "bench": {k[0]: v[1] for k, v in BENCH.items()}, "screens": titles,
            "cols": ["screen", "symbol", "date", "src", "entry", "last", "ret", "bench", "bench_ret", "days", "adj"],
            "first_replay": min((e["d"] for e in log["replay"]), default=None),
            "splits_checked": sum(1 for s in syms if (yahoo.get(s) or {}).get("ok")), "splits_total": len(syms),
            "rows": rows, "names": nm}
