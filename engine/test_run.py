"""Simulates a full trading day of 10-minute GitHub runs against fake xaus.com responses."""
import json, math, os, shutil, subprocess, sys, tempfile
from datetime import datetime, timedelta, timezone
HERE = os.path.dirname(os.path.abspath(__file__))
D0 = datetime(2026, 12, 14, tzinfo=timezone.utc)  # a Monday


def price(t, kind):
    h = (t - D0).total_seconds() / 3600
    if kind == "trend":
        return round(3770 + max(0, h - 8) * 6 + 1.5 * math.sin(h * 5), 2)
    return round(3772 + 5 * math.sin(h * 2.3), 2)


def fixtures(fx, now, kind, spot_ok=True, path_ok=True):
    os.makedirs(fx, exist_ok=True)
    for f in os.listdir(fx):
        os.remove(os.path.join(fx, f))
    last5 = now.replace(minute=now.minute - now.minute % 5, second=0)
    pts, t = [], last5 - timedelta(hours=30)
    while t <= last5:
        if t.weekday() < 5:
            pts.append({"t": int(t.timestamp()), "p": price(t, kind)})
        t += timedelta(minutes=5)
    if path_ok:
        json.dump({"symbol": "xau", "hours": 30, "interval_seconds": 300, "points": pts, "count": len(pts),
                   "data_state": {"status": "fresh"}}, open(os.path.join(fx, "intraday.json"), "w"))
    if spot_ok:
        p = price(now - timedelta(seconds=40), kind)
        asof = (now - timedelta(seconds=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
        json.dump({"xau": {"price": p, "currency": "USD", "unit": "troy_oz"}, "spot_usd_oz": p, "stale": False,
                   "data_state": {"status": "fresh", "source": "upstream", "age_seconds": 40, "as_of": asof},
                   "updated_at": asof}, open(os.path.join(fx, "spot.json"), "w"))
    for sym, base in (("dxy", 104.9), ("eurusd", 1.085), ("sp500", 7258), ("nasdaq", 25100), ("oil", 61.2), ("silver", 48.3)):
        json.dump({"symbol": sym, "points": [{"t": int((now - timedelta(days=k)).timestamp()), "o": base, "h": base, "l": base,
                                              "c": round(base * (1 + 0.001 * k), 4), "v": 0} for k in (2, 1, 0)]},
                  open(os.path.join(fx, f"chart_{sym}.json"), "w"))


def run(data, fx, now):
    env = dict(os.environ, DATA_DIR=data, XAUS_FIXTURES=fx, NOW=now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    env.pop("ANTHROPIC_API_KEY", None)
    r = subprocess.run([sys.executable, os.path.join(HERE, "run.py")], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr + r.stdout
    return json.loads(r.stdout.strip().splitlines()[-1])


with tempfile.TemporaryDirectory() as tmp:
    data, fx = os.path.join(tmp, "data"), os.path.join(tmp, "fx")
    os.makedirs(data)
    seed = {"status": "alive", "started_utc": "2026-12-14T05:00:00Z", "start_capital": 5000.0, "cash": 5000.0,
            "equity": 5000.0, "rent_per_day": 300.0, "rent_paid_through": "2026-12-14T05:00:00Z", "rent_total": 0.0,
            "realized_pnl": 0.0, "trades": 0, "wins": 0, "position": None, "day": None, "last_quote": None, "runs": 0}
    json.dump(seed, open(os.path.join(data, "state.json"), "w"))
    t = D0.replace(hour=6, minute=3)
    n = 0
    while t <= D0.replace(hour=21, minute=53):
        fixtures(fx, t, "trend", spot_ok=not (t.hour == 9 and t.minute == 3), path_ok=not (t.hour == 10 and t.minute == 13))
        out = run(data, fx, t)
        n += 1
        t += timedelta(minutes=10)
    st = json.load(open(os.path.join(data, "state.json")))
    trades = json.load(open(os.path.join(data, "trades.json")))
    day = json.load(open(os.path.join(data, "days", "2026-12-14.json")))
    jr = json.load(open(os.path.join(data, "journal.json")))
    last = json.load(open(os.path.join(data, "last.json")))
    print(n, "runs;", len(day["runs"]), "saved;", len(jr), "journal entries")
    for j in reversed(jr):
        if j["kind"] != "watch" and j["kind"] != "hold":
            print(" ", j["t"], j["kind"], j["text"][:140])
    assert len(trades) == 1 and trades[0]["side"] == "long" and trades[0]["reason"] == "16:00 New York exit", trades
    assert trades[0]["closed"] == "2026-12-14T21:00:00Z", trades[0]  # exact 16:00 NY from the path replay
    dec = st["day"]["decision"]
    assert dec["verdict"] == "long" and dec["t"].startswith("2026-12-14T11:03"), dec
    assert st["day"]["open"] == price(D0.replace(hour=8), "trend"), (st["day"]["open"], price(D0.replace(hour=8), "trend"))
    assert last["ctx"]["v"]["dxy"] == 104.9 and last["trace"], last["ctx"]
    assert os.path.exists(os.path.join(data, "paths", "2026-12-14.json"))
    assert abs(st["rent_total"] - 300 * (t - timedelta(minutes=10) - datetime(2026, 12, 14, 5, tzinfo=timezone.utc)).total_seconds() / 86400) < 0.02
    assert st["next_check_utc"] == "2026-12-15T06:03:00Z", st["next_check_utc"]
    print("trade:", trades[0])
    print("state:", {k: st[k] for k in ("equity", "cash", "rent_total", "trades", "wins", "next_check_utc")})
    # feed fully down: rent still charged, nothing breaks
    fixtures(fx, D0.replace(hour=22, minute=3), "trend", spot_ok=False, path_ok=False)
    out = run(data, fx, D0 + timedelta(days=1, hours=6, minutes=3))
    assert out["price"] is None and json.load(open(os.path.join(data, "debug.json"))).get("spot_error")
    print("OK feed down:", out["journal"])
print("ALL RUN TESTS PASSED")
