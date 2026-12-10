"""Replays synthetic hourly checks through agent.py and asserts the rules behave."""
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.join(HERE, "agent.py")


def seed(t0):
    return {"status": "alive", "started_utc": t0, "start_capital": 5000.0, "cash": 5000.0, "equity": 5000.0,
            "rent_per_day": 300.0, "rent_paid_through": t0, "rent_total": 0.0, "realized_pnl": 0.0,
            "trades": 0, "wins": 0, "position": None, "day": None, "last_quote": None, "runs": 0}


def step(state, now, quote, d):
    sp, qp = os.path.join(d, "s.json"), os.path.join(d, "q.json")
    json.dump(state, open(sp, "w"))
    json.dump(quote, open(qp, "w"))
    out = os.path.join(d, "out")
    for f in ("trade.json",):
        p = os.path.join(out, f)
        if os.path.exists(p):
            os.remove(p)
    r = subprocess.run([sys.executable, AGENT, sp, qp, now, out], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    st = json.load(open(os.path.join(out, "state.json")))
    jr = json.load(open(os.path.join(out, "journal.json")))
    tr = json.load(open(os.path.join(out, "trade.json"))) if os.path.exists(os.path.join(out, "trade.json")) else None
    return st, jr, tr


def q(mid, lo, hi, t):
    return {"bid": round(mid - 1, 2), "ask": round(mid + 1, 2), "low": lo, "high": hi, "quote_time_utc": t, "source": "test"}


def day_run(path_mids, lows, highs, start_state, date="2026-12-10", d=None):
    st = start_state
    log = []
    trades = []
    for k, (h, mid) in enumerate(path_mids):
        now = f"{date}T{h:02d}:05:00Z"
        st, jr, tr = step(st, now, q(mid, lows[k], highs[k], now), d)
        log += [f"{h:02d}:05 {j['kind']:6s} {j['text']}" for j in jr]
        if tr:
            trades.append(tr)
    return st, log, trades


with tempfile.TemporaryDirectory() as d:
    # 1) trend day up: open 3776, morning to 3800 -> long at 11:05, exit 21:05 (16:05 NY)
    hours = list(range(7, 22))
    mids = [3770, 3776, 3785, 3795, 3800, 3805, 3808, 3812, 3815, 3818, 3820, 3822, 3825, 3826, 3828]
    lows = [3753.8] * 15
    highs = [3842.6] * 15
    st, log, trades = day_run(list(zip(hours, mids)), lows, highs, seed("2026-12-10T06:40:00Z"), d=d)
    print("\n".join(log))
    assert len(trades) == 1 and trades[0]["side"] == "long" and trades[0]["reason"].startswith("16:00"), trades
    t = trades[0]
    exp_pnl = round((3828 - 0.175 - t["entry"]) * t["oz"], 2)
    assert abs(t["pnl"] - exp_pnl) < 0.02, (t, exp_pnl)
    rent_expected = 300 * (21 * 3600 + 5 * 60 - (6 * 3600 + 40 * 60)) / 86400
    assert abs(st["rent_total"] - rent_expected) < 0.01, st["rent_total"]
    assert abs(st["cash"] - (5000 - rent_expected + t["pnl"])) < 0.02
    print(f"\nOK trend day: {t}\n rent {st['rent_total']:.2f}, equity {st['equity']:.2f}\n")

    # 2) stop day: long at 11:05, then a new day low below the stop between checks -> stopped
    mids = [3770, 3776, 3785, 3795, 3800, 3790, 3780, 3779, 3778, 3777, 3776, 3775, 3774, 3773, 3772]
    lows = [3753.8] * 6 + [3740.0] * 9          # new day low at 13:05 check, far below the stop
    st2, log2, trades2 = day_run(list(zip(hours, mids)), lows, highs, seed("2026-12-10T06:40:00Z"), d=d)
    print("\n".join(log2))
    s = trades2[0]
    assert s["reason"] == "stop hit" and abs(s["exit"] - (s["stop"] - 0.30 - 0.175)) < 0.011, s
    assert s["r"] < -1.0 and s["r"] > -1.2, s
    print(f"\nOK stop day: {s}\n")

    # 3) chop: no decisive move -> no trade
    mids = [3770, 3776, 3790, 3765, 3778, 3780, 3779, 3781, 3780, 3779, 3778, 3777, 3779, 3780, 3781]
    st3, log3, trades3 = day_run(list(zip(hours, mids)), [3753.8] * 15, [3842.6] * 15, seed("2026-12-10T06:40:00Z"), d=d)
    assert not trades3 and any("not decisive" in l for l in log3), log3
    print("OK chop day: no trade\n", [l for l in log3 if "skip" in l])

    # 4) stale quote at 11:05 -> no trade; bad quote -> data log, rent still charged
    st4 = seed("2026-12-10T06:40:00Z")
    st4, jr, _ = step(st4, "2026-12-10T08:05:00Z", q(3776, 3753.8, 3842.6, "2026-12-10T08:04:00Z"), d)
    st4, jr, _ = step(st4, "2026-12-10T11:05:00Z", q(3800, 3753.8, 3842.6, "2026-12-10T08:30:00Z"), d)
    assert st4["position"] is None and any(j["kind"] == "data" for j in jr), jr
    st4, jr, _ = step(st4, "2026-12-10T12:05:00Z", {}, d)
    assert any(j["kind"] == "data" for j in jr) and st4["rent_total"] > 0
    print("OK stale/bad quote handled:", [j["text"][:60] for j in jr])

    # 5) death: 17 days of rent with no trading -> destroyed
    st5 = seed("2026-12-10T06:40:00Z")
    st5, jr, _ = step(st5, "2026-12-27T08:05:00Z", q(3776, 3753.8, 3842.6, "2026-12-27T08:04:00Z"), d)
    assert st5["status"] == "destroyed" and any(j["kind"] == "death" for j in jr), (st5["equity"], jr)
    st5b, jr, _ = step(st5, "2026-12-27T09:05:00Z", q(3776, 3753.8, 3842.6, "2026-12-27T09:04:00Z"), d)
    assert st5b["status"] == "destroyed" and st5b["rent_total"] == st5["rent_total"]
    print("OK death:", jr if jr else st5["equity"])

    # 6) overdue exit: position open, feed stale at 16:05 NY, next morning closes it
    st6 = seed("2026-12-10T06:40:00Z")
    for h, m in [(8, 3776), (9, 3785), (10, 3795), (11, 3800)]:
        st6, jr, _ = step(st6, f"2026-12-10T{h:02d}:05:00Z", q(m, 3753.8, 3842.6, f"2026-12-10T{h:02d}:04:00Z"), d)
    assert st6["position"]
    st6, jr, tr = step(st6, "2026-12-10T21:05:00Z", q(3810, 3753.8, 3842.6, "2026-12-10T18:00:00Z"), d)  # stale
    assert st6["position"] and tr is None
    st6, jr, tr = step(st6, "2026-12-11T07:05:00Z", q(3815, 3790, 3830, "2026-12-11T07:04:00Z"), d)
    assert tr and "overdue" in tr["reason"], (tr, jr)
    print("OK overdue exit:", tr["reason"])
print("\nALL TESTS PASSED")
