"""
Sector rotation (added 2026-12-03, Kalani: "i want sector leaders, laggers, and rotation alerted ...
like today, there was a rotation to tech, specifically cyber security" — alerts all day until the
close, and "lets go in 100%": it affects card scores, not display only).

Every read (4:12 pre-market, 4:45 bias read, 5:02 confirmation, every re-scan):
  * quote the 11 S&P sector ETFs and the theme ETFs below (one Schwab request)
  * each one's move vs SPY's = relative strength (CIBR +2.1% with SPY -0.1% -> +2.2)
  * leaders = top 3, laggards = bottom 3 -> shown in the reports and on the board

A group is LEADING when it is >= THRESHOLD_PCT ahead of SPY, LAGGING when >= THRESHOLD_PCT behind,
on two reads in a row (same 2-read hold as the bias tracker, so one spike can't trigger it);
it stops only after two reads back inside the threshold.
When a group starts or stops leading/lagging -> ROTATION alert to Telegram, any time until the close.

Card scoring (engine.evaluate): each watchlist name maps to its sector/theme ETFs (data/sectors.csv).
  call on a name in a LEADING group, or put on a name in a LAGGING group  -> +1 ("with rotation")
  call on a name in a LAGGING group, or put on a name in a LEADING group  -> -1 ("against rotation")
  both at once (e.g. sector lagging but theme leading) or no group moving -> 0
Size chosen 12/03 (Kalani left it to me): +-1 breaks ties and can tip a strong card into A+, but
can't carry a weak card. Review after ~2 weeks of cards.
State: ledger/rotation/<date>.json.
"""
from __future__ import annotations

import csv
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import engine as E  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
STATE_DIR = REPO / "ledger" / "rotation"
MAP_PATH = REPO / "data" / "sectors.csv"
THRESHOLD_PCT = 1.5
SCORE_ADJ = 1

SECTORS = {"XLK": "Tech", "XLF": "Financials", "XLE": "Energy", "XLV": "Health care",
           "XLY": "Discretionary", "XLP": "Staples", "XLI": "Industrials", "XLB": "Materials",
           "XLU": "Utilities", "XLRE": "Real estate", "XLC": "Communications"}
THEMES = {"CIBR": "Cybersecurity", "SMH": "Semis", "IGV": "Software", "QTUM": "Quantum",
          "XBI": "Biotech", "KRE": "Regional banks", "ITB": "Homebuilders", "GDX": "Gold miners",
          "IBIT": "Bitcoin"}
GROUPS = {**SECTORS, **THEMES}


def name(etf: str) -> str:
    return f"{GROUPS.get(etf, etf)} {etf}"


# ------------------------------------------------------------------ map: ticker -> group ETFs

_MAP = None


def groups_of(ticker: str) -> list:
    global _MAP
    if _MAP is None:
        _MAP = {}
        try:
            lines = [l for l in MAP_PATH.read_text().splitlines() if l.strip() and not l.startswith("#")]
            for row in csv.DictReader(lines):
                g = [row.get("sector", "").strip()] + (row.get("themes") or "").split(";")
                _MAP[row["ticker"].strip().upper()] = [x.strip() for x in g if x.strip() in GROUPS]
        except Exception as e:  # noqa: BLE001
            print(f"[warn] sectors.csv: {type(e).__name__}: {e}", file=sys.stderr)
    return _MAP.get(ticker.upper(), [])


# ------------------------------------------------------------------ measuring

def measure(spy) -> dict:
    """{etf: move vs SPY in % points} for every group with a price. spy = engine Quote."""
    if spy is None or spy.chg_pct is None:
        return {}
    if E.PROVIDER is not None:
        try:
            E.PROVIDER.prefetch_quotes(list(GROUPS))
        except Exception as e:  # noqa: BLE001
            print(f"[warn] schwab sector quotes: {type(e).__name__}", file=sys.stderr)
    rel = {}
    for etf in GROUPS:
        try:
            q = E.fetch_quote(etf)
        except Exception:  # noqa: BLE001
            continue
        if q.chg_pct is not None:
            rel[etf] = round(q.chg_pct - spy.chg_pct, 2)
    return rel


def _path(d) -> Path:
    return STATE_DIR / f"{d.isoformat()}.json"


def load(d) -> dict:
    p = _path(d)
    try:
        return json.loads(p.read_text()) if p.exists() else {}
    except ValueError:
        return {}


def confirmed(prev: dict, cur: dict) -> dict:
    """{etf: 'lead'|'lag'} for groups past the threshold on BOTH reads (2-read hold)."""
    out = {}
    for etf, v in cur.items():
        p = prev.get(etf)
        if p is None:
            continue
        if v >= THRESHOLD_PCT and p >= THRESHOLD_PCT:
            out[etf] = "lead"
        elif v <= -THRESHOLD_PCT and p <= -THRESHOLD_PCT:
            out[etf] = "lag"
    return out


def reading(d, spy) -> dict:
    """This read's numbers + what's confirmed, using the last saved read of the day. No writing."""
    rel = measure(spy)
    st = load(d)
    prev = (st.get("last") or {}).get("rel", {})
    active = confirmed(prev, rel)
    # Ending needs 2 reads too: a group already leading/lagging stays that way until it has been
    # back inside the threshold on two reads in a row.
    for g, was in (st.get("active") or {}).items():
        if g in active or g not in rel:
            continue
        beyond = (lambda v: v is not None and (v >= THRESHOLD_PCT if was == "lead" else v <= -THRESHOLD_PCT))
        if beyond(rel.get(g)) or beyond(prev.get(g)):
            active[g] = was
    return {"rel": rel, "active": active}


def card_adjust(ticker: str, right: str, active: dict) -> tuple:
    """(+1 / -1 / 0, reason) for a call ('C') or put ('P') on this ticker."""
    if not active:
        return 0, ""
    want = "lead" if right == "C" else "lag"
    with_, against = [], []
    for g in groups_of(ticker):
        st = active.get(g)
        if st == want:
            with_.append(g)
        elif st:
            against.append(g)
    if with_ and not against:
        return SCORE_ADJ, "with rotation (" + ", ".join(f"{g} {'leading' if active[g] == 'lead' else 'lagging'}"
                                                   for g in with_) + ")"
    if against and not with_:
        return -SCORE_ADJ, "against rotation (" + ", ".join(
            f"{g} {'leading' if active[g] == 'lead' else 'lagging'}" for g in against) + ")"
    return 0, ""


# ------------------------------------------------------------------ text

def leaders_line(rel: dict, n: int = 3) -> str:
    if len(rel) < 2 * n:
        return ""
    s = sorted(rel.items(), key=lambda kv: -kv[1])
    f = lambda kv: f"{kv[0]} {kv[1]:+.1f}"  # noqa: E731
    return "Leaders: " + " · ".join(map(f, s[:n])) + " | Laggards: " + " · ".join(map(f, s[-n:][::-1]))


def record(now: datetime, rot: dict) -> str:
    """Save this read; return a ROTATION Telegram message if the leading/lagging set changed."""
    if not rot or not rot.get("rel"):
        return ""
    d = now.date()
    st = load(d)
    before = st.get("active", {})
    after = rot["active"]
    st["last"] = {"at": now.isoformat(), "rel": rot["rel"]}
    st["active"] = after
    log = st.setdefault("log", [])
    msg = ""
    if after != before:
        rel = rot["rel"]
        new_lead = [g for g, v in after.items() if v == "lead" and before.get(g) != "lead"]
        new_lag = [g for g, v in after.items() if v == "lag" and before.get(g) != "lag"]
        ended = [g for g in before if g not in after]
        log.append({"at": now.isoformat(), "lead": new_lead, "lag": new_lag, "ended": ended})
        lines = [f"<b>ROTATION</b> · {E._dt(now)} HST"]
        if new_lead:
            lines.append("<b>Into:</b> " + " · ".join(f"{E._h(name(g))} {rel[g]:+.1f}" for g in new_lead))
        if new_lag:
            lines.append("<b>Out of:</b> " + " · ".join(f"{E._h(name(g))} {rel[g]:+.1f}" for g in new_lag))
        if ended:
            lines.append("No longer moving: " + " · ".join(
                f"{E._h(name(g))} {rel[g]:+.1f}" if g in rel else E._h(name(g)) for g in ended))
        still = [g for g in after if g not in new_lead + new_lag]
        if still:
            lines.append("Still: " + " · ".join(
                f"{E._h(g)} {'leading' if after[g] == 'lead' else 'lagging'}" for g in still))
        lines.append(f"<i>vs SPY, held 2 reads (±{THRESHOLD_PCT:g}). Cards with the rotation +1, "
                     f"against it −1.</i>")
        msg = "\n".join(lines) if (new_lead or new_lag or ended) else ""
    st["log"] = log[-100:]
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    _path(d).write_text(json.dumps(st, indent=1))
    return msg
