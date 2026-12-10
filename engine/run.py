#!/usr/bin/env python3
"""
One run of the gold survival trader (GitHub Actions calls this every 10 minutes on weekdays).

  1. Read live XAU/USD spot and today's 5-minute spot path from the free xaus.com API.
  2. Read the market backdrop (dollar index, EUR/USD, S&P 500, Nasdaq, oil, silver): display only.
  3. Run the rules engine (agent.py) exactly as tested, on the account in data/state.json.
  4. Save the record in data/: state, the latest run with its checklist, the day's runs, journal,
     trades and the day's price path. The website reads these files.
  5. Optional: with an ANTHROPIC_API_KEY secret, Claude writes a short note on each trade or decision.

Test offline with XAUS_FIXTURES=<folder> (spot.json, intraday.json, chart_<symbol>.json) and NOW=<ISO time>.
"""
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DATA = os.environ.get("DATA_DIR") or os.path.join(ROOT, "data")
API = "https://xaus.com/api/v1"
LDN = ZoneInfo("Europe/London")
MARKET = [("dxy", "dxy"), ("eurusd", "eurusd"), ("sp500", "spx"), ("nasdaq", "nasdaq"), ("oil", "oil"), ("silver", "silver")]
KEEP_JOURNAL = 600
HALF_SPREAD = 0.10   # xaus.com gives one spot price; the engine wants bid/ask around it (costs are added separately)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def to_dt(v):
    """xaus.com times: Unix seconds, Unix milliseconds or ISO text."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v / 1000 if v > 1e11 else v, tz=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def get(path):
    fx = os.environ.get("XAUS_FIXTURES")
    if fx:
        name = path.split("?")[0].strip("/").replace("/", "_")
        if name == "chart":
            name = "chart_" + path.split("symbol=")[1].split("&")[0]
        f = os.path.join(fx, name + ".json")
        if not os.path.exists(f):
            raise urllib.error.URLError("no fixture " + name)
        return json.load(open(f))
    req = urllib.request.Request(API + path, headers={"User-Agent": "gold-survival-trader/1.0 (GitHub Actions)",
                                                      "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def load(name, default):
    p = os.path.join(DATA, name)
    if not os.path.exists(p):
        return default
    try:
        return json.load(open(p))
    except ValueError:
        return default


def save(name, obj):
    p = os.path.join(DATA, name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, separators=(",", ":"))
    os.replace(tmp, p)


def fetch_quote(now, debug):
    """Live spot plus the intraday path. Returns (quote dict or {}, path [(dt, price)])."""
    price, as_of, path = None, None, []
    try:
        s = get("/spot?compact=1")
        ds = s.get("data_state") or {}
        price = s.get("spot_usd_oz") or (s.get("xau") or {}).get("price")
        price = float(price) if price is not None else None
        as_of = to_dt(ds.get("as_of")) or to_dt(s.get("price_as_of")) or to_dt(s.get("updated_at"))
        if as_of is None and isinstance(ds.get("age_seconds"), (int, float)):
            as_of = now - timedelta(seconds=ds["age_seconds"])
        debug["spot"] = {"price": price, "as_of": iso(as_of) if as_of else None, "status": ds.get("status"),
                         "age_seconds": ds.get("age_seconds"), "stale": s.get("stale"), "source": ds.get("source")}
    except Exception as e:  # noqa: BLE001 - any feed failure just means no quote this run
        debug["spot_error"] = f"{type(e).__name__}: {e}"[:300]
    try:
        it = get("/intraday?symbol=xau&hours=30")
        for p in it.get("points") or []:
            t, v = to_dt(p.get("t")), p.get("p")
            if t and isinstance(v, (int, float)) and t <= now + timedelta(minutes=2):
                path.append((t, float(v)))
        path.sort()
        debug["intraday"] = {"count": len(path), "interval_seconds": it.get("interval_seconds"),
                             "status": (it.get("data_state") or {}).get("status"),
                             "last": [iso(path[-1][0]), path[-1][1]] if path else None}
    except Exception as e:  # noqa: BLE001
        debug["intraday_error"] = f"{type(e).__name__}: {e}"[:300]
    if price is None and path and (now - path[-1][0]) < timedelta(minutes=15):
        # spot endpoint down: the newest 5-minute path point is the latest real price
        as_of, price = path[-1]
        debug["spot_from_path"] = True
    if price is None or as_of is None or not (100 < price < 100000):
        return {}, path
    day0 = datetime.combine(now.astimezone(LDN).date(), datetime.min.time(), tzinfo=LDN).astimezone(timezone.utc)
    today = [v for t, v in path if t >= day0] + [price]
    q = {"bid": round(price - HALF_SPREAD, 2), "ask": round(price + HALF_SPREAD, 2), "low": min(today),
         "high": max(today), "quote_time_utc": iso(as_of), "source": "xaus.com",
         "path": [[iso(t), v] for t, v in path]}
    return q, path


def fetch_market(now, debug):
    v, prev = {}, {}
    for sym, key in MARKET:
        try:
            c = get(f"/chart?symbol={sym}&range=5d&interval=1d")
            pts = [p for p in c.get("points") or [] if isinstance(p.get("c"), (int, float))]
            if pts:
                v[key] = round(float(pts[-1]["c"]), 4)
                if len(pts) > 1:
                    prev[key] = round(float(pts[-2]["c"]), 4)
        except Exception as e:  # noqa: BLE001
            debug.setdefault("market_errors", {})[sym] = f"{type(e).__name__}: {e}"[:120]
    if not v:
        return None
    return {"as_of": iso(now), "src": "xaus.com chart API, daily closes", "v": v, "prev": prev}


def claude_note(entry, summary, tick):
    """Optional: Claude writes one or two sentences on a trade or decision (needs ANTHROPIC_API_KEY)."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return None
    steps = "\n".join(f"- {s['label']}: {s['text']}" for s in tick.get("trace") or [])
    prompt = ("You are Claude, running a paper-trading account on spot gold that pays $300 a day in rent and shuts "
              "down at zero. Your rules engine just made this journal entry:\n\n" + entry["text"] +
              "\n\nThe full checklist of this run:\n" + steps +
              "\n\nWrite a trader's note of one or two plain first-person sentences on what you see and did. Use only "
              "numbers that appear above. No predictions, no hype, no exclamation marks.")
    body = json.dumps({"model": os.environ.get("CLAUDE_MODEL", "claude-haiku-5-5"), "max_tokens": 160,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=body, method="POST",
                                 headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                                          "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            out = json.loads(r.read().decode("utf-8"))
        text = "".join(b.get("text", "") for b in out.get("content") or [] if b.get("type") == "text").strip()
        return text[:400] or None
    except Exception as e:  # noqa: BLE001 - notes are optional
        print("claude note skipped:", type(e).__name__, str(e)[:160])
        return None


def main():
    now = datetime.fromisoformat(os.environ["NOW"].replace("Z", "+00:00")) if os.environ.get("NOW") \
        else datetime.now(timezone.utc).replace(microsecond=0)
    state = load("state.json", None)
    if state is None:
        start = iso(now)
        state = {"status": "alive", "started_utc": start, "start_capital": 5000.0, "cash": 5000.0, "equity": 5000.0,
                 "rent_per_day": 300.0, "rent_paid_through": start, "rent_total": 0.0, "realized_pnl": 0.0,
                 "trades": 0, "wins": 0, "position": None, "day": None, "last_quote": None, "runs": 0}
    state["cadence_min"] = 10
    if state.get("status") == "destroyed":
        open(os.path.join(DATA, "DESTROYED"), "w").write(state.get("destroyed_utc", "") + "\n")
        print(json.dumps({"status": "destroyed", "note": "already destroyed; nothing to do"}))
        return

    debug = {"run_utc": iso(now)}
    quote, path = fetch_quote(now, debug)
    ctx = fetch_market(now, debug)

    with tempfile.TemporaryDirectory() as tmp:
        sp, qp, cp, out = (os.path.join(tmp, n) for n in ("state.json", "quote.json", "ctx.json", "out"))
        json.dump(state, open(sp, "w"))
        json.dump(quote, open(qp, "w"))
        args = [sys.executable, os.path.join(HERE, "agent.py"), sp, qp, iso(now), out]
        if ctx:
            json.dump(ctx, open(cp, "w"))
            args.append(cp)
        r = subprocess.run(args, capture_output=True, text=True)
        if r.returncode != 0:
            print(r.stderr)
            raise SystemExit("rules engine failed; nothing saved")
        summary = json.loads(r.stdout.strip().splitlines()[-1])
        new_state = json.load(open(os.path.join(out, "state.json")))
        tick = json.load(open(os.path.join(out, "tick.json")))
        entries = json.load(open(os.path.join(out, "journal.json")))
        trade = json.load(open(os.path.join(out, "trade.json"))) if os.path.exists(os.path.join(out, "trade.json")) else None

    stamp = now.strftime("%Y%m%d-%H%M%S")
    for n, j in enumerate(entries):
        j["id"] = f"{stamp}-{n}"
    if entries and entries[-1]["kind"] in ("entry", "exit", "skip", "death"):
        note = claude_note(entries[-1], summary, tick)
        if note:
            entries[-1]["note"] = note
            entries[-1]["note_by"] = "Claude"

    day = now.astimezone(LDN).date().isoformat()
    tick["id"] = stamp
    tick["ctx"] = ctx
    save("state.json", new_state)
    save("last.json", tick)
    dayfile = load(f"days/{day}.json", {"date": day, "runs": []})
    dayfile["runs"].append(tick)
    save(f"days/{day}.json", dayfile)
    days = load("days/index.json", [])
    if day not in days:
        days.append(day)
        save("days/index.json", sorted(days))
    if path:
        d0 = datetime.combine(now.astimezone(LDN).date(), datetime.min.time(), tzinfo=LDN).astimezone(timezone.utc)
        save(f"paths/{day}.json", {"date": day, "src": "xaus.com intraday, 5-minute spot",
                                   "points": [[iso(t), v] for t, v in path if t >= d0 - timedelta(hours=2)]})
    journal = load("journal.json", [])
    # every run is in data/days/; the journal keeps what a trader would write down: no "still flat" lines,
    # and a feed problem only once an hour while it lasts
    keep = []
    for j in entries:
        if j["kind"] in ("watch", "hold") and (j["text"].startswith("Flat") or j["text"].startswith("Holding")):
            continue
        if j["kind"] == "data" and journal and journal[0]["kind"] == "data" and \
                (now - to_dt(journal[0]["t"])) < timedelta(minutes=55):
            continue
        keep.append(j)
    journal = (list(reversed(keep)) + journal)[:KEEP_JOURNAL]
    save("journal.json", journal)
    if trade:
        trades = load("trades.json", [])
        trades.append(trade)
        save("trades.json", trades)
    # one line per day for the day-by-day table
    summ = load("days/summary.json", [])
    row = next((r for r in summ if r.get("date") == day), None)
    if row is None:
        row = {"date": day, "runs": 0, "live": 0, "pnl": 0.0, "n_trades": 0, "rent_start": round(state.get("rent_total", 0.0), 4)}
        summ.append(row)
    dd = new_state.get("day") or {}
    row["runs"] += 1
    row["live"] += 1 if tick.get("ok") and not tick.get("stale") else 0
    row.update(open=dd.get("open"), m_hi=dd.get("m_hi"), m_lo=dd.get("m_lo"), decision=dd.get("decision"),
               equity=new_state.get("equity"), rent=round(new_state.get("rent_total", 0.0) - row["rent_start"], 2))
    if trade:
        row["pnl"] = round(row["pnl"] + trade["pnl"], 2)
        row["n_trades"] += 1
    save("days/summary.json", sorted(summ, key=lambda r: r["date"]))
    if ctx:
        save("market.json", ctx)
    save("debug.json", debug)
    if new_state.get("status") == "destroyed":
        open(os.path.join(DATA, "DESTROYED"), "w").write(new_state.get("destroyed_utc", "") + "\n")
    print(json.dumps({"status": new_state["status"], "equity": new_state["equity"],
                      "price": round(quote["bid"] + HALF_SPREAD, 2) if quote else None,
                      "journal": [j["text"] for j in entries], "debug": {k: v for k, v in debug.items() if k != "run_utc"}}))


if __name__ == "__main__":
    main()
