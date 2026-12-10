"""Checks the step-by-step trace, the market context and the saved path slices, and that the
trading decisions are identical to the previous engine (agent_v2.py) on the same inputs."""
import json
import math
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
NEW = os.path.join(HERE, "agent.py")
OLD = sys.argv[1] if len(sys.argv) > 1 else None

SHEET = {"range": "Feed!A1:B17", "values": [
    ["Field", "Value"], ["Gold spot XAU/USD (Google Finance no longer quotes it)"], ["EURUSD", "1.0852"],
    ["USDJPY", "161.1540"], ["AUDJPY", "105.8615"], ["Dollar index (ICE formula)", "104.8903"],
    ["Sheet recalculated", "2026-12-10 09:39:34"], ["US 10-year yield (TNX)", "49.37"], ["VIX", "21.43"],
    ["S&P 500", "7,258.07"], ["US 13-week T-bill (IRX)", "42.43"], ["Gold ETF GLD (US hours only)", "#N/A"]]}


def seed(t0):
    return {"status": "alive", "started_utc": t0, "start_capital": 5000.0, "cash": 5000.0, "equity": 5000.0,
            "rent_per_day": 300.0, "rent_paid_through": t0, "rent_total": 0.0, "realized_pnl": 0.0,
            "trades": 0, "wins": 0, "position": None, "day": None, "last_quote": None, "runs": 0,
            "schedule_minute": 7}


def price_at(t, kind):
    h = (t - datetime(2026, 12, 10, tzinfo=timezone.utc)).total_seconds() / 3600
    if kind == "trend":      # rises through the London morning, keeps going
        return 3770 + max(0, h - 8) * 6 + 2 * math.sin(h * 3)
    if kind == "stop":       # rises in the morning, then collapses at 12:30
        return 3770 + max(0, min(h, 11) - 8) * 8 - (0 if h < 12.5 else (h - 12.5) * 40)
    return 3775 + 6 * math.sin(h * 2.2)   # chop


def quote(now, kind, with_path=True):
    pts, t = [], datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
    while t <= now:
        pts.append([t.strftime("%Y-%m-%dT%H:%M:%SZ"), round(price_at(t, kind), 2)])
        t += timedelta(minutes=5)
    mid = pts[-1][1]
    ps = [p for _, p in pts]
    q = {"bid": round(mid - 0.1, 2), "ask": round(mid + 0.1, 2), "low": min(ps), "high": max(ps),
         "quote_time_utc": pts[-1][0], "source": "test path"}
    if with_path:
        q["path"] = pts
    return q


def run(agent, state, now, q, d, ctx=True):
    sp, qp, cp = (os.path.join(d, n) for n in ("s.json", "q.json", "c.json"))
    json.dump(state, open(sp, "w"))
    json.dump(q, open(qp, "w"))
    json.dump(SHEET, open(cp, "w"))
    out = os.path.join(d, "out")
    if os.path.exists(os.path.join(out, "trade.json")):
        os.remove(os.path.join(out, "trade.json"))
    cmd = [sys.executable, agent, sp, qp, now.strftime("%Y-%m-%dT%H:%M:%SZ"), out] + ([cp] if ctx else [])
    r = subprocess.run(cmd, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    st = json.load(open(os.path.join(out, "state.json")))
    tk = json.load(open(os.path.join(out, "tick.json")))
    tr = json.load(open(os.path.join(out, "trade.json"))) if os.path.exists(os.path.join(out, "trade.json")) else None
    return st, tk, tr


KEYS = ("cash", "equity", "position", "trades", "wins", "realized_pnl", "rent_total", "next_check_utc", "status")


def day(kind, d, show=()):
    s_new = s_old = seed("2026-12-10T06:40:00Z")
    trades, ticks = [], []
    for h in range(7, 22):
        now = datetime(2026, 12, 10, h, 7, tzinfo=timezone.utc)
        q = quote(now, kind)
        s_new, tk, tr = run(NEW, s_new, now, q, d)
        ticks.append(tk)
        if tr:
            trades.append(tr)
        if OLD:
            s_old, _, tr_old = run(OLD, s_old, now, q, d, ctx=False)
            for k in KEYS:
                assert s_new.get(k) == s_old.get(k), (kind, h, k, s_new.get(k), s_old.get(k))
            for k in ("open", "m_hi", "m_lo", "decided", "traded"):
                assert s_new["day"].get(k) == s_old["day"].get(k), (kind, h, k)
            assert tr == tr_old, (tr, tr_old)
        if h in show:
            print(f"\n--- {kind} {h:02d}:07 UTC ---")
            for s in tk["trace"]:
                print(f"  [{s['status']:4s}] {s['label']}: {s['text']}")
    return s_new, ticks, trades


with tempfile.TemporaryDirectory() as d:
    st, ticks, trades = day("trend", d, show=(8, 11, 13, 21))
    assert len(trades) == 1 and trades[0]["side"] == "long", trades
    assert all(t["trace"] and t["ctx"]["v"]["us10y"] == 4.937 for t in ticks)
    assert ticks[0]["ctx"]["v"]["spx"] == 7258.07 and "gld" not in ticks[0]["ctx"]["v"]
    assert ticks[0]["ctx"]["as_of"] == "2026-12-10T09:39:34Z"
    # path slices: no overlaps, no gaps, together they cover the whole path once
    allp = [p for t in ticks for p in (t["seg"] or [])]
    assert len(allp) == len({a for a, _ in allp}), "duplicate path points across ticks"
    assert len(allp) == len(quote(datetime(2026, 12, 10, 21, 7, tzinfo=timezone.utc), "trend")["path"])
    dec = [t for t in ticks if t["day"].get("decision")][0]["day"]["decision"]
    assert dec["verdict"] == "long" and dec["oz"] >= 1, dec
    print("\nOK trend day with trace, context and path slices:", trades[0]["reason"], trades[0]["pnl"])

    st, ticks, trades = day("stop", d, show=(13,))
    assert len(trades) == 1 and trades[0]["reason"].startswith("stop hit at 13:10"), trades
    print("OK stop day:", trades[0]["reason"], trades[0]["pnl"])

    st, ticks, trades = day("chop", d, show=(11,))
    assert not trades
    print("OK chop day: no trade")

    # no quote at all: trace says why, context still shown
    s0 = seed("2026-12-10T06:40:00Z")
    s1, tk, _ = run(NEW, s0, datetime(2026, 12, 10, 9, 7, tzinfo=timezone.utc), {}, d)
    assert tk["trace"][1]["status"] == "fail" and "returned nothing" in tk["trace"][1]["text"], tk["trace"][1]
    # no context file: still runs
    s2, tk, _ = run(NEW, s1, datetime(2026, 12, 10, 10, 7, tzinfo=timezone.utc),
                    quote(datetime(2026, 12, 10, 10, 7, tzinfo=timezone.utc), "trend", with_path=False), d, ctx=False)
    assert tk["ctx"] is None and any(s["k"] == "context" for s in tk["trace"])
    print("OK missing quote and missing context")
    for s in tk["trace"]:
        print(f"  [{s['status']:4s}] {s['label']}: {s['text']}")
print("\nALL TRACE TESTS PASSED")
