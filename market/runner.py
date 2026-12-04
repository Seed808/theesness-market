#!/usr/bin/env python3
"""
TheEsness Market — runner. GitHub Actions wakes it every ~10 minutes from before the open
until 9:00am HST, and every ~30 minutes after the close.

GitHub's timer is best-effort: runs can be late or skipped. So each run asks "what is due
right now?" instead of assuming it fired on time:

  premarket   open-30 min until the open, once per day. Conditional cards, never graded.
  confirm     open+30 until open+120 min, once per day. Locked cards, graded.
  rescan      after confirm, every ~10 min until the market close (was 9:00am HST until 11/4). Posts
              NEW setups only (a ticker+direction already posted today is skipped). Locked,
              graded.
  after close grade GO cards · save the day's 1-minute bars · re-run the bias backtest.

Locking: every run is written once to ledger/runs/<date>_<mode>[_HHMM].json and its cards
appended to ledger/locks.csv. Nothing ever rewrites them. Grades go in ledger/grades.csv.

Saved data (for backtesting): data/raw/<date>/<HHMM>_<mode>.json.gz each run (quotes,
technicals, near-the-money option rows), data/bars/<date>.csv.gz after the close.

Public vs private: Max Contracts (reveals account size) goes to Telegram only.

Test runs: `--test premarket|confirm` scans now, whatever the time, saves to ledger/tests/.
Never graded or counted.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import sys
import time
from dataclasses import asdict
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import engine as E  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
LEDGER = REPO / "ledger"
RUNS = LEDGER / "runs"
TESTS = LEDGER / "tests"
LOCKS = LEDGER / "locks.csv"
GRADES = LEDGER / "grades.csv"
INPUTS = REPO / "inputs"
DATA = REPO / "data"

PREMARKET_DUE = (-20, 0)      # minutes relative to the open (4:10–4:30am HST winter, 3:10–3:30 summer).
                              # Kalani 2026-11-04: an hour before the open is too early. Was (-75, 0) 10/26–11/4.
                              # Was (-30, 0) until 2026-10-26; widened because GitHub's timer skipped the 30-min window.
CONFIRM_DUE = (30, 120)
RESCAN_EVERY_MIN = 10
GRADE_AFTER_CLOSE_MIN = 20
GRADE_GIVE_UP_DAYS = 3        # no usable price data after this many days -> UNGRADABLE
GRADED_MODES = {"confirm", "rescan"}

PRIVATE_FIELDS = {"max_contracts"}
LOCK_FIELDS = ["id", "trade_date", "mode", "locked_at"] + [
    f for f in E.Idea.__dataclass_fields__ if f not in PRIVATE_FIELDS]
GRADE_FIELDS = ["id", "graded_at", "result", "exit_premium", "pnl_pct", "method"]


# --------------------------------------------------------------------------------------------
# inputs (ToS paste / headlines) — only used when stamped with today's date
# --------------------------------------------------------------------------------------------

def dated_input(path: Path, today: date) -> str:
    """Returns the file's text only if its first non-comment line is `date=<today>`."""
    if not path.exists():
        return ""
    body = [l for l in path.read_text().splitlines() if l.strip() and not l.strip().startswith("#")]
    if not body or body[0].strip() != f"date={today.isoformat()}":
        return ""
    return "\n".join(body[1:])


def overrides_for(today: date) -> E.Overrides:
    try:
        return E.parse_overrides(dated_input(INPUTS / "tos_override.txt", today))
    except Exception as e:  # noqa: BLE001
        print(f"[warn] tos_override.txt ignored: {e}", file=sys.stderr)
        return E.Overrides()


# --------------------------------------------------------------------------------------------
# run files & due logic
# --------------------------------------------------------------------------------------------

def run_path(d: date, mode: str, now: Optional[datetime] = None) -> Path:
    stamp = f"_{now.strftime('%H%M')}" if mode == "rescan" else ""
    return RUNS / f"{d.isoformat()}_{mode}{stamp}.json"


def day_runs(d: date) -> list:
    """All run snapshots for date d, oldest first."""
    out = [json.loads(p.read_text()) for p in sorted(RUNS.glob(f"{d.isoformat()}_*.json"))]
    return sorted(out, key=lambda s: s["ran_at"])


def active_end(session: E.Session) -> datetime:
    return session.close_hst


def due_modes(session: E.Session, now: datetime) -> list:
    d = session.trade_date
    if session.at(PREMARKET_DUE[0]) <= now < session.at(PREMARKET_DUE[1]) \
            and not run_path(d, "premarket").exists():
        return ["premarket"]
    confirm_done = run_path(d, "confirm").exists()
    # The confirmation read normally runs at open+30. If every run in its window was missed
    # (GitHub outage), it runs at the next chance before the close — otherwise no cards could
    # be posted all day, because re-scans wait for the confirmation read (11/16).
    if session.at(CONFIRM_DUE[0]) <= now < active_end(session) and not confirm_done:
        return ["confirm"]
    if confirm_done and session.at(CONFIRM_DUE[0]) <= now < active_end(session):
        last = max(datetime.fromisoformat(s["ran_at"]) for s in day_runs(d)
                   if s["mode"] in GRADED_MODES)
        if now - last >= timedelta(minutes=RESCAN_EVERY_MIN - 2):   # 2 min slack for timer jitter
            return ["rescan"]
    return []


# --------------------------------------------------------------------------------------------
# locking
# --------------------------------------------------------------------------------------------

def card_id(d: date, mode: str, i: E.Idea) -> str:
    return f"{d.isoformat()}_{mode}_{i.ticker}_{i.type}_{i.expiry}_{i.strike:g}"


def public_card(i: E.Idea, d: date, mode: str, locked_at: str) -> dict:
    c = {k: v for k, v in asdict(i).items() if k not in PRIVATE_FIELDS}
    return {"id": card_id(d, mode, i), "trade_date": d.isoformat(), "mode": mode,
            "locked_at": locked_at, **c}


def snapshot(r: E.ScanResult, cards: list, test: bool = False) -> dict:
    d = r.session.trade_date
    locked_at = r.ran_at.isoformat()
    return {
        "trade_date": d.isoformat(), "mode": r.mode, "ran_at": locked_at, "test": test,
        "open_hst": r.session.open_hst.isoformat(), "close_hst": r.session.close_hst.isoformat(),
        "early_close": r.session.early_close,
        "bias": {"regime": r.bias.regime, "favored": r.bias.favored, "clean": r.bias.clean,
                 "notes": r.bias.notes},
        "quotes": {k: {"last": q.last, "prev_close": q.prev_close, "chg_pct": q.chg_pct,
                       "source": q.source} for k, q in r.quotes.items()},
        "flags": r.flags, "headlines": r.headlines, "data_note": E.data_note(),
        "cards": [public_card(i, d, r.mode, locked_at) for i in cards],
        "passing": len(r.ideas), "rejected": len(r.skipped),
        "rejections": r.skipped,          # all of them (was first 80, none on re-scans, until 11/06)
        "rotation": r.rotation,           # sector/theme vs SPY (12/03)
    }


def posted_today(d: date) -> set:
    return {(c["ticker"], c["type"]) for s in day_runs(d) if s["mode"] in GRADED_MODES
            for c in s["cards"]}


def lock(r: E.ScanResult) -> dict:
    """Write once. Refuses to overwrite. Rescans keep only setups not yet posted today."""
    d = r.session.trade_date
    p = run_path(d, r.mode, r.ran_at)
    if p.exists():
        raise RuntimeError(f"{p.name} already locked")
    if r.mode == "rescan":
        seen = posted_today(d)
        cards = [i for i in r.ideas if (i.ticker, i.type) not in seen][:E.MAX_CARDS]
    else:
        cards = r.top
    snap = snapshot(r, cards)
    RUNS.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(snap, indent=1, default=str))
    _append_csv(LOCKS, LOCK_FIELDS, snap["cards"])
    save_raw(r)
    snap["_ideas"] = cards        # in-memory only (has Max Contracts for Telegram)
    return snap


def _append_csv(path: Path, fields: list, rows: list) -> None:
    if not rows:
        return
    if path.exists():
        with path.open() as f:
            fields = next(csv.reader(f))        # keep the existing column order
    new = not path.exists()
    with path.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)


def save_test(r: E.ScanResult) -> dict:
    snap = snapshot(r, r.top, test=True)
    TESTS.mkdir(parents=True, exist_ok=True)
    (TESTS / f"{r.ran_at.strftime('%Y-%m-%dT%H%M')}_{r.mode}.json").write_text(
        json.dumps(snap, indent=1, default=str))
    return snap


# --------------------------------------------------------------------------------------------
# saved data
# --------------------------------------------------------------------------------------------

def save_raw(r: E.ScanResult) -> Path:
    d = r.session.trade_date
    out = DATA / "raw" / d.isoformat() / f"{r.ran_at.strftime('%H%M')}_{r.mode}.json.gz"
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {"ran_at": r.ran_at.isoformat(), "mode": r.mode,
               "quotes": {k: {"last": q.last, "prev_close": q.prev_close, "source": q.source}
                          for k, q in r.quotes.items()},
               "tickers": r.raw}
    with gzip.open(out, "wt") as f:
        json.dump(payload, f, default=str, separators=(",", ":"))
    return out


def bar_symbols() -> list:
    syms = E.load_watchlist()      # includes shares-only names (RR) — bars are still useful
    return [E.YF_SYMBOL_MAP.get(s, s) for s in syms] + list(E.FUTURES.values()) + [E.VIX_SYMBOL]


def save_day_bars(d: date) -> Optional[Path]:
    """One file per day: 1-minute bars (incl. pre/post) for every scanned symbol."""
    out = DATA / "bars" / f"{d.isoformat()}.csv.gz"
    if out.exists():
        return None
    import pandas as pd
    frames = []
    for sym in dict.fromkeys(bar_symbols()):
        try:
            df = E._yf().Ticker(sym).history(start=d.isoformat(),
                                             end=(d + timedelta(days=1)).isoformat(),
                                             interval="1m", prepost=True, auto_adjust=False)
            if df is None or df.empty:
                continue
            df = df[["Open", "High", "Low", "Close", "Volume"]].round(4)
            df.index = df.index.tz_convert(E.ET)
            df.insert(0, "symbol", sym)
            frames.append(df)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] day bars {sym}: {type(e).__name__}: {e}", file=sys.stderr)
    if not frames:
        return None
    out.parent.mkdir(parents=True, exist_ok=True)
    pd.concat(frames).to_csv(out, index_label="time_et", compression="gzip")
    return out


# --------------------------------------------------------------------------------------------
# grading
# --------------------------------------------------------------------------------------------
# Graded: GO cards from confirm and rescan runs. Pre-market cards are never graded.
# Entry = locked signal premium. Walk the contract's 5-minute bars from the lock time to that
# day's close. First bar whose high reaches the target -> WIN; first whose low reaches the
# stop -> LOSS; both in one bar -> LOSS (order unknown, so the conservative call). Neither ->
# exit at the day's last bar: WIN above entry, LOSS below, FLAT equal. Same-day exit matches
# the day-trade rules.

def load_grades() -> dict:
    if not GRADES.exists():
        return {}
    with GRADES.open() as f:
        return {r["id"]: r for r in csv.DictReader(f)}


def load_locks() -> list:
    if not LOCKS.exists():
        return []
    with LOCKS.open() as f:
        return list(csv.DictReader(f))


def fetch_contract_bars(contract: str, start: date, end: Optional[date] = None):
    """5-minute bars for one option contract from `start` through `end` (inclusive), index in
    HST. None on failure."""
    end = end or start
    if E.PROVIDER is not None:          # Schwab first: real-time, 1-minute
        try:
            import schwab as S
            s0 = E.session_for(start) or E.session_for(E.next_trading_day(start))
            t0 = s0.open_hst - timedelta(hours=6)
            t1 = min(datetime.combine(end, datetime.max.time(), tzinfo=E.HST), E.now_hst())
            df = S.option_history(contract, t0, t1)
            if df is not None and not df.empty:
                src = df.attrs.get("source", "schwab")
                df.index = df.index.tz_convert(E.HST)
                df.attrs["source"] = src
                return df
        except Exception as e:  # noqa: BLE001
            print(f"[warn] schwab bars {contract}: {type(e).__name__}: {e}", file=sys.stderr)
    try:
        df = E._yf().Ticker(contract).history(start=start.isoformat(),
                                              end=(end + timedelta(days=1)).isoformat(),
                                              interval="5m", auto_adjust=False)
        if df is None or df.empty:
            return None
        df.index = df.index.tz_convert(E.HST)
        df.attrs["source"] = "yahoo 5m"
        return df
    except Exception as e:  # noqa: BLE001
        print(f"[warn] bars {contract}: {type(e).__name__}: {e}", file=sys.stderr)
        return None


# Trailing stop after T1 (Kalani 11/12 6:51pm, "trail 15% with no cap"). Chosen after replaying
# 37 cards (11/09-11/12) on Schwab 1-minute prices: trail 15% no cap +7.9%/card vs +3.8% for the
# stop-to-entry plan and -1.1% for the old Banger/-20% rule (small sample, mostly one up day).
# Rule, for cards locked from TRAIL_FROM on:
#   * until a bar reaches Target 1 (+20%): the -20% stop, as before
#   * from the NEXT bar: stop = TRAIL_PCT below the highest price since T1 was hit, and never
#     below the entry price. It only moves up.
#   * no Banger cap: the trade runs until the trailing stop is hit or the expiry-day close.
#   * a bar that OPENS below the stop exits at that open (gap), like every other level.
# Earlier cards keep the rule they were posted with (Banger +50% / -20% stop).
TRAIL_FROM = "2026-11-13T00:00:00-10:00"
TRAIL_PCT = 0.15


def trail_applies(c: dict) -> bool:
    return datetime.fromisoformat(c["locked_at"]) >= datetime.fromisoformat(TRAIL_FROM)


def trail_stop(entry: float, high: float) -> float:
    return round(max(entry, high * (1 - TRAIL_PCT)), 2)


def _trail_result(px: float, entry: float) -> str:
    return "WIN" if px > entry + 1e-9 else "LOSS" if px < entry - 1e-9 else "FLAT"


def grade_from_bars(bars, entry: float, target: float, stop: float,
                    start: datetime, end: datetime, t1: Optional[float] = None,
                    with_time: bool = False) -> Optional[tuple]:
    """(result, exit_premium, method) or None if no bars in the window. Pure function.
    t1 given -> trailing-stop rule (see TRAIL_FROM): no fixed target; after a bar reaches t1 the
    stop trails TRAIL_PCT below the high since then, never below entry."""
    w = bars[(bars.index >= start) & (bars.index <= end)]
    if w.empty:
        return None
    out = _grade_walk(w, entry, target, stop, t1)
    return out if with_time else out[:3]


def _grade_walk(w, entry, target, stop, t1):
    hi = None                                # highest price since T1 (None = T1 not reached yet)
    for t, b in w.iterrows():
        o, h, l = float(b["Open"]), float(b["High"]), float(b["Low"])
        if hi is not None:
            st = trail_stop(entry, hi)
            if o <= st:
                return _trail_result(o, entry), o, "TRAILING STOP (gapped through)", t
            if l <= st:
                return _trail_result(st, entry), st, "TRAILING STOP", t
            hi = max(hi, h)
            continue
        # Gap through a level: the bar OPENED past it, so the realistic exit is the open price.
        if o <= stop:
            return "LOSS", o, "STOP (gapped through)", t
        if t1 is None:
            if o >= target:
                return "WIN", o, "TARGET (gapped through)", t
            hit_t, hit_s = h >= target, l <= stop
            if hit_t and hit_s:
                return "LOSS", stop, "STOP (target+stop same bar)", t
            if hit_s:
                return "LOSS", stop, "STOP", t
            if hit_t:
                return "WIN", target, "TARGET", t
            continue
        if l <= stop:
            return "LOSS", stop, "STOP", t
        if h >= t1:
            hi = h                           # T1 reached: the trailing stop starts next bar
    last = float(w["Close"].iloc[-1])
    res = "WIN" if last > entry else "LOSS" if last < entry else "FLAT"
    return res, last, "TIME (close)", w.index[-1]


def live_trail(bars, entry: float, stop: float, t1: float, start: datetime, end: datetime):
    """(t1_hit_at, high_since_t1, current_stop) for an open trailing card, or None before T1."""
    w = bars[(bars.index >= start) & (bars.index <= end)]
    hit = None
    hi = None
    for t, b in w.iterrows():
        if hi is None and float(b["High"]) >= t1:
            hit, hi = t, float(b["High"])
        elif hi is not None:
            hi = max(hi, float(b["High"]))
    if hi is None:
        return None
    return hit, hi, trail_stop(entry, hi)


def grade_due(now: datetime, fetch=None) -> list:
    """
    Holding window = lock time -> close of the contract's expiry day. Mon–Thu cards can span
    several days (never past the last trading day before a weekend/holiday); Friday cards are
    0DTE and finish the same day.
    Every run (intraday too): if the target or stop has been hit, the card is closed right away
    (Telegram "CLOSED"). If a bar opened already past the level (a gap), the exit is that open
    price, not the level. Otherwise it stays OPEN until its expiry day's close, then exits at the
    last price.
    """
    fetch = fetch or fetch_contract_bars
    graded, done, rows = [], load_grades(), []
    for c in load_locks():
        if c["mode"] not in GRADED_MODES or c["status"] != "GO" or c["id"] in done:
            continue
        d = date.fromisoformat(c["trade_date"])
        exp = date.fromisoformat(c["expiry"])
        s_open, s_exp = E.session_for(d), E.session_for(exp) or E.session_for(d)
        if s_open is None or now < datetime.fromisoformat(c["locked_at"]):
            continue
        # Target/stop are checked on every run, during the day too; a card with neither hit
        # stays open until its expiry-day close (handled below).
        finished = now >= s_exp.close_hst + timedelta(minutes=GRADE_AFTER_CLOSE_MIN)
        entry = float(c["premium"])
        g = None
        bars = fetch(c["contract"], d, min(exp, now.date())) if c.get("contract") else None
        if bars is not None:
            t1 = (float(c.get("target1") or 0) or E.target1_price(entry)) if trail_applies(c) else None
            g = grade_from_bars(bars, entry, float(c["target"]), float(c["stop"]),
                                datetime.fromisoformat(c["locked_at"]),
                                s_exp.close_hst if finished else now, t1)
            if g and not finished and g[2].startswith("TIME"):
                continue                    # still open: no target/stop yet, wait for expiry
            if g and finished and g[2].startswith("TIME"):
                g = (g[0], g[1], f"TIME ({exp.strftime('%a')} close)")
        if g is None:
            if finished and (now.date() - exp).days >= GRADE_GIVE_UP_DAYS:
                g = ("UNGRADABLE", None, "no contract price data")
            else:
                continue   # try again next run
        res, exit_p, method = g
        if bars is not None and bars.attrs.get("source"):
            method = f"{method} · {bars.attrs['source']}"
        row = {"id": c["id"], "graded_at": now.isoformat(), "result": res,
               "exit_premium": "" if exit_p is None else round(exit_p, 2),
               "pnl_pct": "" if exit_p is None else round((exit_p - entry) / entry * 100, 1),
               "method": method}
        rows.append(row)
        graded.append({**c, **row})
    _append_csv(GRADES, GRADE_FIELDS, rows)
    return graded


# --------------------------------------------------------------------------------------------
# open cards ("in play") — latest contract price for every GO card not yet graded
# --------------------------------------------------------------------------------------------
# ledger/marks.json is rewritten each run. It is a live view, not part of the locked record.

MARKS = LEDGER / "marks.json"


def open_cards(now: datetime) -> list:
    done = load_grades()
    out = []
    for c in load_locks():
        if c["mode"] in GRADED_MODES and c["status"] == "GO" and c["id"] not in done \
                and datetime.fromisoformat(c["locked_at"]) <= now:
            out.append(c)
    return out


def chain_quote(c: dict) -> Optional[dict]:
    """Fallback mark from the option chain (last trade, bid/ask) when no intraday bars exist."""
    try:
        sym = E.YF_SYMBOL_MAP.get(c["ticker"], c["ticker"])
        ch = E._yf().Ticker(sym).option_chain(c["expiry"])
        df = ch.calls if c["type"] == "CALL" else ch.puts
        row = df[df["contractSymbol"] == c["contract"]]
        if row.empty:
            row = df[(df["strike"] - float(c["strike"])).abs() < 1e-6]
        if row.empty:
            return None
        r = row.iloc[0]
        bid, ask, lastp = float(r.get("bid") or 0), float(r.get("ask") or 0), float(r.get("lastPrice") or 0)
        px = (bid + ask) / 2 if bid > 0 and ask > 0 else lastp
        if px <= 0:
            return None
        lt = r.get("lastTradeDate")
        return {"last": px, "last_time": (lt.to_pydatetime().astimezone(E.HST).isoformat()
                                          if hasattr(lt, "to_pydatetime") else None)}
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"[:200]}


def update_marks(now: datetime, fetch=None) -> dict:
    fetch = fetch or fetch_contract_bars
    marks, errors = {}, {}
    for c in open_cards(now):
        d, exp = date.fromisoformat(c["trade_date"]), date.fromisoformat(c["expiry"])
        entry = float(c["premium"])
        m = None
        try:
            bars = fetch(c["contract"], d, min(exp, now.date())) if c.get("contract") else None
        except Exception as e:  # noqa: BLE001
            bars, errors[c["id"]] = None, f"bars: {type(e).__name__}: {e}"[:200]
        if bars is not None:
            w = bars[bars.index >= datetime.fromisoformat(c["locked_at"])]
            if not w.empty:
                m = {"last": float(w["Close"].iloc[-1]), "last_time": w.index[-1].isoformat(),
                     "high": round(float(w["High"].max()), 2), "low": round(float(w["Low"].min()), 2),
                     "source": bars.attrs.get("source", "bars")}
            else:
                errors[c["id"]] = f"bars returned but none after lock ({len(bars)} rows)"
        else:
            errors.setdefault(c["id"], "no 5m bars")
        if E.PROVIDER is not None:      # live mark from Schwab beats the last bar close
            try:
                import schwab as S
                lq = S.option_quote(c["contract"])
                if lq:
                    if m is None:
                        m = {"high": None, "low": None}
                    m.update(lq)
            except Exception as e:  # noqa: BLE001
                print(f"[warn] schwab quote {c['contract']}: {type(e).__name__}", file=sys.stderr)
        if m is None:
            q = chain_quote(c)
            if q and "error" not in q:
                m = {**q, "high": None, "low": None, "source": "chain quote"}
            elif q:
                errors[c["id"]] += f"; chain: {q['error']}"
        if m:
            m["last"] = round(m["last"], 2)
            m["pnl_pct"] = round((m["last"] - entry) / entry * 100, 1)
            m["as_of"] = now.isoformat()
            marks[c["id"]] = m
    out = dict(marks)
    if errors:
        out["_errors"] = errors
    MARKS.write_text(json.dumps(out, indent=1))
    return marks


def open_block(now: datetime) -> str:
    """Telegram block listing every card still in play, with its latest price."""
    cards = open_cards(now)
    if not cards:
        return ""
    marks = json.loads(MARKS.read_text()) if MARKS.exists() else {}
    marks.pop("_errors", None)
    try:
        peaks = json.loads((LEDGER / "peaks.json").read_text()) if (LEDGER / "peaks.json").exists() else {}
    except ValueError:
        peaks = {}
    lines = [f"<b>IN PLAY ({len(cards)})</b>"]
    for c in cards:
        exp = date.fromisoformat(c["expiry"]).strftime("%a %-m/%-d")
        m = marks.get(c["id"])
        pk = peaks.get(c["id"], {})
        px = (f"last ${m['last']:.2f} ({m['pnl_pct']:+.1f}%)" if m else "price n/a")
        t1v = float(c.get("target1") or 0) or E.target1_price(float(c["premium"]))
        t1s = f"T1 ${t1v:.2f}" + (" ✓" if pk.get("t1_at") else "")
        if trail_applies(c) and pk.get("trail"):          # T1 hit: show the live trailing stop
            tail = (f"Banger ${float(c['target']):.2f}{' ✓' if pk.get('t2_at') else ''} (milestone) / "
                    f"<b>S ${pk['trail']['stop']:.2f} trailing</b> (high ${pk['trail']['high']:.2f})")
        else:
            tail = f"Banger ${float(c['target']):.2f} / S ${float(c['stop']):.2f}"
        lines.append(f"<b>{E._h(c['ticker'])} {E._h(c['type'])} {float(c['strike']):g}</b> exp {exp} · "
                     f"called {E._dt(c['locked_at'])} · "
                     f"entry ${float(c['premium']):.2f} · {px} · {t1s} · {tail}")
    return "\n".join(lines)


# --------------------------------------------------------------------------------------------
# open update (added 2026-11-02): pre-market cards re-priced once the first 5-minute candle closes
# --------------------------------------------------------------------------------------------
# Price only — nothing is passed or rejected here (amateur hour: no entries before open + 30).
# Written once to ledger/open/<date>.json and shown on each pre-market card with its time.

OPEN_DIR = LEDGER / "open"
OPEN_UPDATE_DUE = (1, 30)        # minutes after the open (first run after the bell, e.g. 4:32)


def _when(iso: str, d: date) -> str:
    """Time of a price, with the day added when it isn't today (e.g. a last trade from Friday)."""
    t = datetime.fromisoformat(iso).astimezone(E.HST)
    return E._dt(t) if t.date() == d else f"{E._dt(t)} (old)"


def open_update(session: E.Session, now: datetime) -> Optional[dict]:
    d = session.trade_date
    out_p = OPEN_DIR / f"{d.isoformat()}.json"
    pre = run_path(d, "premarket")
    if out_p.exists() or not pre.exists() or \
            not (session.at(OPEN_UPDATE_DUE[0]) <= now < session.at(OPEN_UPDATE_DUE[1])):
        return None
    cards = json.loads(pre.read_text())["cards"]
    res = {"trade_date": d.isoformat(), "ran_at": now.isoformat(), "cards": {}}
    for c in cards:
        q = None
        if E.PROVIDER is not None and c.get("contract"):
            try:
                import schwab as S
                q = S.option_quote(c["contract"])
            except Exception as e:  # noqa: BLE001
                print(f"[warn] open quote {c['contract']}: {type(e).__name__}", file=sys.stderr)
        if not q:
            cq = chain_quote(c)
            q = {**cq, "source": "chain quote"} if cq and "error" not in cq else None
        if q:
            res["cards"][c["id"]] = {"price": round(q["last"], 2), "time": q.get("last_time") or now.isoformat(),
                                     "source": q.get("source", ""), "underlying": q.get("underlying")}
    OPEN_DIR.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(res, indent=1))
    lines = [f"<b>MARKET OPEN</b> · {E._dt(now)} HST · pre-market cards at live prices "
             f"(amateur hour until {E._short_t(session.at(E.AMATEUR_HOUR_MIN))} — no entries yet)"]
    for c in cards:
        o = res["cards"].get(c["id"])
        px = (f"option ${o['price']:.2f} (was ${float(c['premium']):.2f} at {E._dt(c['locked_at'])})"
              + (f" · stock ${o['underlying']:,.2f}" if o.get("underlying") else "")
              + f" · {_when(o['time'], d)}") if o else "price n/a"
        lines.append(f"<b>{E._h(c['ticker'])} {E._h(c['type'])} {float(c['strike']):g}</b> · {px}")
    E.send_telegram("\n".join(lines), html=True)
    return res


# --------------------------------------------------------------------------------------------
# Bias 15 minutes after the bell (2026-12-03, Kalani: pre-market bias before the bell, a market
# bias 15 min after the bell and 30 min after, every day). Bias only: no cards, amateur hour
# rule unchanged. The run that starts a few minutes early (cron-job.org's 4:42) waits until
# exactly 4:45; if that run was missed, the next one before the confirmation read sends it late.
# --------------------------------------------------------------------------------------------

OPEN15_MIN = 15
OPEN15_EARLY_WAIT_MIN = 6       # a run starting up to this many minutes early waits for 4:45


def open15_bias(session: E.Session, now: datetime) -> Optional[str]:
    import biaswatch
    due, end = session.at(OPEN15_MIN), session.at(CONFIRM_DUE[0])
    if not (due - timedelta(minutes=OPEN15_EARLY_WAIT_MIN) <= now < end):
        return None
    if "open15" in biaswatch.load(session.trade_date).get("checks", {}):
        return None
    if now < due:
        wait = (due - now).total_seconds()
        print(f"waiting {wait:.0f}s for the bell +15 bias read")
        time.sleep(wait)
        now = E.now_hst()
    q, b = E.read_bias(overrides_for(session.trade_date))
    d = session.trade_date
    rot, rmsg = {}, ""
    try:                                          # sector rotation rides on this read too (12/03)
        import rotation
        rot = rotation.reading(d, q["SPY"])
        rmsg = rotation.record(now, rot)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] rotation: {type(e).__name__}: {e}", file=sys.stderr)
    head = biaswatch.change_note(d, "open15", b.regime)
    biaswatch.checkpoint("open15", b, now)
    body = (E.tg_bias(SimpleNamespace(bias=b, quotes=q))
            + E._rot_line(SimpleNamespace(rotation=rot))).split("\n", 1)[1]
    msg = (f"<b>BELL +15 BIAS</b> · {E._dt(now)} HST\n<b>{E._h(head)}</b> · "
           f"{ {'P': 'puts favored', 'C': 'calls favored'}.get(b.favored, 'no favored side') } · "
           f"{'clean' if b.clean else 'not clean'}\n{body}\n"
           f"Trail: {E._h(biaswatch.trail_text(d))}\n"
           f"<i>Amateur hour until {E._short_t(session.at(E.AMATEUR_HOUR_MIN))} — no new cards yet.</i>")
    E.send_telegram(msg, html=True)
    if rmsg:
        E.send_telegram(rmsg, html=True)
    return msg


# --------------------------------------------------------------------------------------------
# Thursday reassess (Kalani's rule: reassess all open contracts 1 hour before Thursday's close).
# Until 11/16 this was only a line in the day flags; now it's an actual Telegram message, sent
# once, listing every open card at live prices so the hold-into-Friday decision gets made.
# --------------------------------------------------------------------------------------------

REASSESS_DIR = LEDGER / "reassess"


def thursday_reassess(session: E.Session, now: datetime) -> bool:
    d = session.trade_date
    if d.weekday() != 3:
        return False
    due = session.close_hst - timedelta(minutes=E.THURSDAY_REASSESS_BEFORE_CLOSE_MIN)
    p = REASSESS_DIR / f"{d.isoformat()}.json"
    if not (due <= now < session.close_hst) or p.exists():
        return False
    try:
        update_marks(now)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] reassess marks: {type(e).__name__}", file=sys.stderr)
    ob = open_block(now)
    msg = (f"<b>THURSDAY REASSESS</b> · {E._dt(now)} HST · close {E._short_t(session.close_hst)}\n"
           "Rule: reassess every open contract one hour before Thursday's close — "
           "close it today, or hold into Friday (its expiry day) on an explicit decision. "
           "Tomorrow is 0DTE-only; nothing opens a new overnight position.\n\n"
           + (ob or "Nothing in play."))
    E.send_telegram(msg, html=True)
    REASSESS_DIR.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"sent_at": now.isoformat()}))
    return True


# --------------------------------------------------------------------------------------------
# after-close jobs
# --------------------------------------------------------------------------------------------

def after_close(now: datetime) -> None:
    graded = grade_due(now)
    if graded:
        lines = [f"<b>CLOSED</b> · {E._dt(now)} HST"]
        lines += [f"<b>{E._h(g['ticker'])} {E._h(g['type'])} {float(g['strike']):g}</b> "
                  f"(called {E._dt(g['locked_at'])}) → <b>{E._h(g['result'])}</b>"
                  + (f" ({float(g['pnl_pct']):+.1f}%)" if g['pnl_pct'] not in ('', None) else "")
                  + f" · {E._h(g['method'])}" for g in graded]
        update_marks(now)
        ob = open_block(now)
        E.send_telegram("\n".join(lines) + (f"\n\n{ob}" if ob else ""), html=True)
    s = E.session_for(now.date())
    if s and now >= s.close_hst + timedelta(minutes=GRADE_AFTER_CLOSE_MIN):
        save_day_bars(now.date())
        import backtest
        bt = LEDGER / "backtest.json"
        stale = not bt.exists() or json.loads(bt.read_text()).get("built_for") != now.date().isoformat()
        if stale:
            backtest.run(bt, now)
        try:                                   # living watchlist (11/12): add/drop market movers
            import autowatch
            autowatch.maintain(now)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] autowatch: {type(e).__name__}: {e}", file=sys.stderr)


# --------------------------------------------------------------------------------------------
# Schwab connection + weekly login reminder
# --------------------------------------------------------------------------------------------

REMIND_HOURS = 30          # warn when the 7-day Schwab login has less than this left


def connect_schwab(now: datetime) -> None:
    """Plug Schwab in as the live-data provider if its secrets and a valid login exist."""
    try:
        import schwab as S
    except Exception as e:  # noqa: BLE001
        print(f"[warn] schwab module: {type(e).__name__}: {e}", file=sys.stderr)
        return
    if not S.configured():
        return
    was = S.status().get("connected")
    E.PROVIDER = S.provider_if_connected()
    st = S.status()
    print(f"Schwab: {'connected' if E.PROVIDER else 'NOT connected'}"
          + (f", {st.get('hours_left')}h left on login" if st.get("hours_left") is not None else ""))
    step = (f"1) Open: {S.login_link()}\n2) Log in. The page then fails to load — that's expected. "
            "Copy the whole address (starts with https://127.0.0.1/?code=).\n3) GitHub → Actions → "
            "schwab-login → Run workflow → paste it → Run. Do it within a few seconds of copying.")
    if E.PROVIDER is None:
        if was or not st.get("expired_notice_at"):
            S._status_write(connected=False, expired_notice_at=now.isoformat())
            E.send_telegram("<b>SCHWAB NOT CONNECTED</b> — using Yahoo delayed data until you log in.\n\n"
                            + E._h(step), html=True)
        return
    left = st.get("hours_left")
    last = st.get("reminded_at")
    if left is not None and left < REMIND_HOURS and \
            (not last or now - datetime.fromisoformat(last) > timedelta(hours=20)):
        exp = datetime.fromisoformat(st["expires_at"]).astimezone(E.HST)
        S._status_write(reminded_at=now.isoformat())
        E.send_telegram(f"<b>SCHWAB LOGIN EXPIRES</b> {exp.strftime('%a %-m/%-d %I:%M %p')} HST "
                        f"(~{left:.0f}h). Re-login to keep live data:\n\n" + E._h(step), html=True)


# --------------------------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------------------------

def announce(snap: dict, r: E.ScanResult, now: datetime, pre_block: str = "") -> None:
    ideas = snap["_ideas"]
    if r.mode == "rescan":
        if ideas:
            day = " · <b>0DTE only, no overnight</b>" if any("0DTE only" in i.flags for i in ideas) else ""
            E.send_telegram(f"<b>NEW SETUP</b> · {E._dt(now)} HST · bias {E._h(r.bias.regime)}{day}"
                            + "\n\n" + "\n\n".join(E.tg_card(i) for i in ideas)
                            + f"\n\n<i>{E.TRAIL_NOTE}</i>", html=True)
    else:
        try:
            update_marks(now)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] marks: {type(e).__name__}: {e}", file=sys.stderr)
        ob = open_block(now)
        trail = ""
        if r.mode == "confirm":                   # bell +30 bias vs the 4:12 / 4:45 reads (12/03)
            try:
                import biaswatch
                d = r.session.trade_date
                trail = (f"<b>Bell +30: {E._h(biaswatch.change_note(d, 'confirm', r.bias.regime))}</b>\n"
                         f"Trail: {E._h(biaswatch.trail_text(d, ('confirm', r.bias, now)))}")
            except Exception as e:  # noqa: BLE001
                print(f"[warn] bias trail: {type(e).__name__}: {e}", file=sys.stderr)
        extra = [x for x in (pre_block, ob) if x]
        E.send_telegram(E.tg_report(r, ideas, extra=extra or None, bias_note=trail), html=True)
    for i in ideas:
        if i.a_plus:
            day = " · <b>0DTE only, no overnight</b>" if "0DTE only" in i.flags else ""
            E.send_telegram(f"<b>A+ ALERT</b> · {E._dt(now)} HST{day}\n\n{E.tg_card(i)}"
                            + ("" if i.status.startswith("CONDITIONAL") else f"\n\n<i>{E.TRAIL_NOTE}</i>"), html=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", choices=["premarket", "confirm"],
                    help="scan now regardless of time; saved as a test, never graded")
    ap.add_argument("--site", default=str(REPO / "_site"), help="output folder for the site")
    a = ap.parse_args()

    now = E.now_hst()
    print(f"Run at {E.fmt_hst(now)}")
    connect_schwab(now)
    today = now.date()
    session = E.session_for(today)
    hl = dated_input(INPUTS / "headlines.txt", today)
    E.load_headlines = lambda: [h.strip() for h in hl.splitlines() if h.strip()][:40]

    if a.test:
        s = session or E.session_for(E.next_trading_day(today))
        r = E.scan(a.test, s, overrides_for(today), now)
        save_test(r)
        print(E.format_report(r))
        E.send_telegram(E.tg_report(r, prefix="TEST RUN — not a live signal"), html=True)
    elif session is not None:
        try:
            open_update(session, now)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] open update: {type(e).__name__}: {e}", file=sys.stderr)
        try:
            if open15_bias(session, now):
                now = E.now_hst()                 # the read may have waited for 4:45
        except Exception as e:  # noqa: BLE001
            print(f"[warn] bell +15 bias: {type(e).__name__}: {e}", file=sys.stderr)
        try:
            thursday_reassess(session, now)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] thursday reassess: {type(e).__name__}: {e}", file=sys.stderr)
        for mode in due_modes(session, now):
            print(f"{mode} is due")
            r = E.scan("confirm" if mode == "rescan" else mode, session, overrides_for(today), now)
            r.mode = mode
            snap = lock(r)
            print(f"{mode}: locked {len(snap['cards'])} card(s)")
            pre_block = ""
            try:                                  # pre-market card statuses + watch cards
                import watch
                rows = watch.record_watch(today)
                if mode == "confirm":
                    pre_block = watch.status_block(rows)
            except Exception as e:  # noqa: BLE001
                print(f"[warn] watch: {type(e).__name__}: {e}", file=sys.stderr)
            announce(snap, r, now, pre_block)
            try:                                  # sector rotation alert (12/03), all day
                import rotation
                rmsg = rotation.record(now, r.rotation)
                if rmsg:
                    E.send_telegram(rmsg, html=True)
            except Exception as e:  # noqa: BLE001
                print(f"[warn] rotation: {type(e).__name__}: {e}", file=sys.stderr)
            try:                                  # intraday bias tracker (display + alert only)
                import biaswatch
                bmsg = biaswatch.update(r, mode, now)
                if bmsg:
                    E.send_telegram(bmsg, html=True)
            except Exception as e:  # noqa: BLE001
                print(f"[warn] biaswatch: {type(e).__name__}: {e}", file=sys.stderr)
    else:
        print("Market closed today.")

    after_close(now)
    try:
        import tracking
        hits = tracking.track(now)
        if hits:
            E.send_telegram(tracking.t1_hit_message(hits, now), html=True)
    except Exception as e:  # noqa: BLE001  (tracking must never break a run)
        print(f"[warn] tracking: {type(e).__name__}: {e}", file=sys.stderr)
    try:
        import watch
        if session is not None and run_path(today, "confirm").exists():
            late = [r for r in watch.record_watch(today) if r.get("_new")]   # idempotent catch-up
            if late:
                E.send_telegram(watch.status_block(late, late=True), html=True)
        for back in range(1, 8):                  # fill anything missing from the past week (idempotent)
            dd = today - timedelta(days=back)
            if run_path(dd, "confirm").exists():
                watch.record_watch(dd)
        watch.fill_missing_prices()
        watch.track_watch(now)
        if session is not None:
            watch.record_baseline(today)          # idempotent; needs today's confirmation read
        watch.grade_baseline(now)                 # only contracts past their expiry-day close
    except Exception as e:  # noqa: BLE001
        print(f"[warn] watch tracking: {type(e).__name__}: {e}", file=sys.stderr)
    try:
        update_marks(now)
    except Exception as e:  # noqa: BLE001  (a live-price view must never break a run)
        print(f"[warn] marks: {type(e).__name__}: {e}", file=sys.stderr)

    import site_build
    site_build.build(Path(a.site), now)
    return 0


if __name__ == "__main__":
    sys.exit(main())
