#!/usr/bin/env python3
"""
Gold survival trader: ONE check (run every 10 minutes by GitHub Actions). Deterministic, so every decision
can be replayed.

Usage: python3 agent.py STATE.json QUOTE.json NOW_ISO OUT_DIR [CONTEXT.json]

  STATE.json    the account (trader/state document data)
  QUOTE.json    {"bid", "ask", "low", "high", "quote_time_utc", "source", "path"?}  (live XAU/USD spot)
  NOW_ISO       current UTC time, e.g. 2026-12-10T11:05:12Z
  OUT_DIR       writes state.json, tick.json, journal.json (list), trade.json (if a trade closed)
  CONTEXT.json  optional market context: {"as_of", "src", "v": {key: value}} (or a Google Sheets read).
                DISPLAY ONLY: copied into the tick and the trace, never used in a decision.

Every check also records, in tick.json:
  trace  the step-by-step checklist of what I looked at and why I did what I did
  seg    the slice of the intraday price path received since the last check (redraws the day)
  day    the London-morning numbers (open, high, low, the 11:00 decision)

The premise: $5,000 to start, rent of $300 per day accrues every second (weekends too).
The account is destroyed when equity (cash + open profit/loss) reaches zero.

The plan (frozen; the trader may not change it under pressure):
  * One setup only: London Session Momentum, the strategy that tested best on 2012-2022 data
    (it was roughly break-even out-of-sample: no strategy tested had a reliable edge).
  * 08:00-11:00 London: record the London morning (open, running high and low).
  * First check at or after 11:00 London: if the morning's move is at least half its range,
    trade in that direction. Stop beyond the morning's opposite extreme. One trade per day.
  * Risk 2% of equity per trade. Position in whole ounces, leverage capped at 20:1.
  * Exit at the first check at or after 16:00 New York, or at the stop.
  * Prices: mid of the live bid/ask, plus $0.175/oz each way (typical ECN spread + commission),
    $0.30/oz slippage on stops.
  * Stops are checked at every run against the intraday price path since the last run (or, with no path,
    against the price now and any new day high or low).
"""
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

LDN, NY = ZoneInfo("Europe/London"), ZoneInfo("America/New_York")
RENT_PER_DAY = 300.0
HALF_COST = 0.175
SLIP = 0.30
BUF = 0.30
RISK_PCT = 0.02
MAX_LEVERAGE = 20.0
MIN_FRAC = 0.5
STALE_MIN = 30            # quote older than this = not live (market closed, feed down or a stored copy): no new trades

# FOMC rate decisions (second day of each meeting; statement at 2:00 pm New York).
# Source: federalreserve.gov/monetarypolicy/fomccalendars.htm (2027 dates are tentative until confirmed).
FOMC_DECISIONS = ["2026-12-09", "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09",
                  "2027-07-28", "2027-09-15", "2027-10-27", "2027-11-17"]

# Google Sheets "Feed" rows -> (key, multiplier). TNX and IRX are quoted as 10x the yield.
CTX_LABELS = {
    "dollar index (ice formula)": ("dxy", 1.0),
    "eurusd": ("eurusd", 1.0), "usdjpy": ("usdjpy", 1.0), "gbpusd": ("gbpusd", 1.0),
    "usdcad": ("usdcad", 1.0), "usdsek": ("usdsek", 1.0), "usdchf": ("usdchf", 1.0),
    "audjpy": ("audjpy", 1.0),
    "us 10-year yield (tnx)": ("us10y", 0.1),
    "us 13-week t-bill (irx)": ("bill13w", 0.1),
    "vix": ("vix", 1.0),
    "s&p 500": ("spx", 1.0),
    "gold etf gld (us hours only)": ("gld", 1.0),
}


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def money(x):
    return f"-${abs(x):,.2f}" if x < 0 else f"${x:,.2f}"


def signed(x):
    return f"+${x:,.2f}" if x >= 0 else f"-${abs(x):,.2f}"


def dur(secs):
    m = int(round(secs / 60))
    if m < 60:
        return f"{m} min"
    h, m = divmod(m, 60)
    if h < 48:
        return f"{h} h {m} min" if m else f"{h} h"
    d, h = divmod(h, 24)
    return f"{d} days {h} h"


def hm(dt, tz=LDN):
    return dt.astimezone(tz).strftime("%H:%M")


def load_ctx(path):
    """Market context from the Google Sheet read. Returns None when missing or unreadable."""
    if not path or not os.path.exists(path) or os.path.getsize(path) < 3:
        return None
    try:
        raw = json.load(open(path))
    except ValueError:
        return None
    if isinstance(raw, dict) and isinstance(raw.get("v"), dict):
        v = {k: float(x) for k, x in raw["v"].items() if isinstance(x, (int, float)) and math.isfinite(x)}
        return dict(as_of=raw.get("as_of"), src=raw.get("src") or "market data", v=v, prev=raw.get("prev") or {}) if v else None
    rows = raw.get("values") if isinstance(raw, dict) else raw
    vals, as_of = {}, None
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, list) or len(row) < 2:
            continue
        label = str(row[0]).strip().lower()
        v = str(row[1]).strip().replace(",", "")
        if label == "sheet recalculated":
            try:
                as_of = iso(datetime.fromisoformat(v).replace(tzinfo=timezone.utc))
            except ValueError:
                pass
            continue
        if label in CTX_LABELS:
            key, mult = CTX_LABELS[label]
            try:
                x = float(v)
            except ValueError:
                continue
            if math.isfinite(x) and x > 0:
                vals[key] = round(x * mult, 4)
    if not vals:
        return None
    return dict(as_of=as_of, src="Google Finance via Google Sheets (delayed up to 20 min)", v=vals)


def ctx_text(c):
    v = c["v"]
    fmt = [("dxy", "dollar index {:.2f}"), ("us10y", "US 10-year yield {:.2f}%"),
           ("bill13w", "13-week T-bill {:.2f}%"), ("eurusd", "EUR/USD {:.4f}"), ("usdjpy", "USD/JPY {:.2f}"),
           ("audjpy", "AUD/JPY {:.2f}"), ("vix", "VIX {:.1f}"), ("spx", "S&P 500 {:,.0f}"),
           ("nasdaq", "Nasdaq {:,.0f}"), ("oil", "oil ${:.2f}"), ("silver", "silver ${:.2f}")]
    parts = [f.format(v[k]) for k, f in fmt if k in v]
    word = "sheet updated" if "Google" in (c.get("src") or "") else "read"
    when = f", {word} {hm(parse(c['as_of']))} London" if c.get("as_of") else ""
    src = "Google Finance, delayed up to 20 min" if "Google" in (c.get("src") or "") else (c.get("src") or "market data")
    return ("; ".join(parts) + f" ({src}{when}). Watched only: in testing, "
            "adding dollar and yen filters to the rules didn't hold up out of sample, and yields, VIX, "
            "stocks and Fed days weren't in that test, so none of them change a decision.")


def fed_text(now):
    nyd = now.astimezone(NY).date()
    nxt = next((d for d in FOMC_DECISIONS if d >= nyd.isoformat()), None)
    if not nxt:
        return "No Fed decision left on my calendar; it needs updating."
    d = datetime.fromisoformat(nxt).date()
    stmt = datetime(d.year, d.month, d.day, 14, 0, tzinfo=NY)
    if d == nyd:
        return (f"Fed decision TODAY: statement at 2:00 pm New York ({hm(stmt)} London). My rule doesn't change "
                f"on Fed days, so a trade opened at 11:00 London stays open through it until 16:00 New York.")
    days = (d - nyd).days
    return (f"Next Fed decision {stmt.strftime('%a %d %b %Y')}, 2:00 pm New York ({hm(stmt)} London), in {days} days. "
            f"Not a Fed day.")


def main():
    args = sys.argv[1:]
    state = json.load(open(args[0]))
    q = json.load(open(args[1])) if os.path.getsize(args[1]) > 2 else {}
    now = parse(args[2])
    out = args[3]
    ctx = load_ctx(args[4]) if len(args) > 4 else None
    os.makedirs(out, exist_ok=True)
    journal, trade, trace = [], None, []

    def log(kind, text, **kw):
        journal.append(dict(t=iso(now), kind=kind, text=text, **kw))

    def step(k, label, status, text, **kw):
        # status: ok (passed), info, wait (not time yet), act (traded), no (blocked / no trade), fail (data problem)
        trace.append(dict(k=k, label=label, status=status, text=text, **kw))

    if state.get("status") == "destroyed":
        json.dump(state, open(os.path.join(out, "state.json"), "w"))
        json.dump(journal, open(os.path.join(out, "journal.json"), "w"))
        print(json.dumps({"status": "destroyed", "note": "already destroyed; nothing to do"}))
        return

    # ---------------------------------------------------------------- rent
    paid = parse(state["rent_paid_through"])
    secs = max(0.0, (now - paid).total_seconds())
    rent = RENT_PER_DAY * secs / 86400.0
    state["cash"] -= rent
    state["rent_total"] = state.get("rent_total", 0.0) + rent
    state["rent_paid_through"] = iso(now)
    step("rent", "Pay the rent", "info",
         f"{money(rent)} for the {dur(secs)} since my last check ($300 a day, charged by the second). "
         f"Rent paid so far: {money(state['rent_total'])}.", usd=round(rent, 2))

    # ---------------------------------------------------------------- quote
    ok = all(k in q for k in ("bid", "ask", "low", "high", "quote_time_utc"))
    why_bad = "the price feed returned nothing" if not q else ("the quote was incomplete" if not ok else "")
    if ok:
        bid, ask, lo, hi = float(q["bid"]), float(q["ask"]), float(q["low"]), float(q["high"])
        qt = parse(q["quote_time_utc"])
        sane = 0 < bid < ask and ask - bid < 10 and lo <= hi and lo <= bid * 1.002 and hi >= ask * 0.998
        if not sane:
            why_bad = "the quote failed my sanity checks (bid, ask and day range don't fit together)"
        last = state.get("last_quote") or {}
        if sane and last.get("mid"):
            sane = abs((bid + ask) / 2 / last["mid"] - 1) < 0.12
            if not sane:
                why_bad = "the quote is more than 12% away from my last price"
        ok = sane
    age_min = None
    if not ok:
        log("data", "No usable live quote this check (feed error or failed sanity check). Rent still charged; no new trades.")
        stale = True
        mid = (state.get("last_quote") or {}).get("mid")
    else:
        mid = round((bid + ask) / 2, 2)
        age_min = (now - qt).total_seconds() / 60
        stale = age_min > STALE_MIN
        if stale:
            log("data", f"Quote is {age_min:.0f} minutes old: market closed or feed stalled. No new trades this check.")

    ldn, nyt = now.astimezone(LDN), now.astimezone(NY)
    lm, nm = ldn.hour * 60 + ldn.minute, nyt.hour * 60 + nyt.minute
    today = ldn.date().isoformat()
    day = state.get("day") or {}
    if day.get("date") != today:
        day = {"date": today, "open": None, "m_hi": None, "m_lo": None, "traded": False,
               "decided": False, "prev_hi": None, "prev_lo": None}

    new_hi = ok and day["prev_hi"] is not None and hi > day["prev_hi"]
    new_lo = ok and day["prev_lo"] is not None and lo < day["prev_lo"]

    # intraday price path from the feed, if any: [(utc datetime, price)], oldest first
    path = []
    if ok:
        for a, p in q.get("path") or []:
            try:
                ta = parse(a)
            except (TypeError, ValueError, AttributeError):
                continue
            if isinstance(p, (int, float)) and ta <= now and abs(p / mid - 1) < 0.12:
                path.append((ta, float(p)))
        path.sort()
    # the part of the path I haven't saved before (for redrawing the day on the page)
    thru = state.get("path_through")
    seg = [(a, p) for a, p in path if not thru or a > parse(thru)]
    if seg:
        state["path_through"] = iso(seg[-1][0])

    if not ok:
        lastp = f" Last known price ${mid:,.2f}." if mid else ""
        step("price", "Get the live gold price", "fail",
             f"No usable price: {why_bad}. Rent is still charged, and I can't open, measure or time an exit "
             f"without a price.{lastp}")
    else:
        src = q.get("source") or "the feed"
        pinfo = f" Intraday path: {len(path)} points, {len(seg)} new since my last check." if path else \
            " No intraday path this time, so I only see this snapshot and the day's high and low."
        step("price", "Get the live gold price", "ok" if not stale else "no",
             f"XAU/USD ${mid:,.2f} (bid ${bid:,.2f} / ask ${ask:,.2f}) from {src}, quoted at {hm(qt)} London. "
             f"Day range so far ${lo:,.2f} to ${hi:,.2f}.{pinfo}", price=mid)
        step("fresh", "Is the price live?", "ok" if not stale else "no",
             f"It is {age_min:.0f} min old; my limit is {STALE_MIN} min. " +
             ("Live, so I can act on it." if not stale else
              "Too old (a stored copy, a stalled feed or a closed market): no new trade and no timed exit at this "
              "price. Stops are still checked against it."), age=round(age_min, 1))

    step("context", "Scan the wider market (watched, not traded)", "info",
         ctx_text(ctx) if ctx else "No market context this check (the market data read failed or was skipped). "
                                   "It never changes a decision anyway.")
    step("fed", "Check the Fed calendar (watched, not traded)", "info", fed_text(now))

    def at_ldn(hh):
        d = ldn.date()
        return datetime(d.year, d.month, d.day, hh, 0, tzinfo=LDN).astimezone(timezone.utc)

    # ---------------------------------------------------------------- open position
    pos = state.get("position")

    def close(px, why, when=None):
        nonlocal trade, pos
        side, oz, entry = pos["side"], pos["oz"], pos["entry"]
        fill = round(px - side * HALF_COST, 2)
        pnl = round(side * (fill - entry) * oz, 2)
        risk_usd = pos["risk_usd"]
        state["cash"] += pnl
        state["realized_pnl"] = state.get("realized_pnl", 0.0) + pnl
        state["trades"] = state.get("trades", 0) + 1
        state["wins"] = state.get("wins", 0) + (1 if pnl > 0 else 0)
        trade = dict(id=pos["id"], side="long" if side == 1 else "short", oz=oz, entry=entry, exit=fill,
                     stop=pos["stop"], opened=pos["opened"], closed=iso(when or now), pnl=pnl,
                     r=round(pnl / risk_usd, 2) if risk_usd else None, reason=why)
        if pos.get("demo"):
            trade["demo"] = True
        log("exit", f"Closed {trade['side']} {oz:g} oz at ${fill:,.2f} ({why}). "
                    f"Result {money(pnl)} ({trade['r']:+.2f}R).", pnl=pnl, price=fill)
        step("close", "Close the trade", "act",
             f"Closed {trade['side']} {oz:g} oz at ${fill:,.2f} ({why}), entry was ${entry:,.2f}. "
             f"Result {money(pnl)}, {trade['r']:+.2f} times what I risked.", price=fill)
        pos = None

    held = bool(pos)
    if not pos:
        step("position", "Check my open position", "info", "No open position.")
    else:
        sd = "long" if pos["side"] == 1 else "short"
        step("position", "Check my open position", "info",
             f"{sd.capitalize()} {pos['oz']} oz from ${pos['entry']:,.2f} ({pos['id']}), stop ${pos['stop']:,.2f}.")
    if pos and ok:
        side, stop = pos["side"], pos["stop"]
        od = parse(pos["opened"]).astimezone(NY).date()
        exit_t = datetime(od.year, od.month, od.day, 16, 0, tzinfo=NY).astimezone(timezone.utc)
        since = parse(pos.get("checked_utc", pos["opened"]))
        seg_p = [(a, p) for a, p in path if since < a <= now]
        if len(seg_p) >= 2:
            # replay the real path since my last check: first touch of the stop, else the 16:00 NY price
            for a, p in seg_p:
                if a >= exit_t:
                    close(p, "16:00 New York exit", a)
                    break
                if (side == 1 and p <= stop) or (side == -1 and p >= stop):
                    close(min(p, stop - SLIP) if side == 1 else max(p, stop + SLIP),
                          f"stop hit at {a.astimezone(LDN).strftime('%H:%M')} London", a)
                    break
            how = f"replayed {len(seg_p)} path prices since {hm(since)} London"
        else:
            lo_e, hi_e = pos.get("lo_at_entry", lo), pos.get("hi_at_entry", hi)
            # no path: a stop fills at the stop minus slippage, or at the current price if it gapped through
            if side == 1 and (mid <= stop or (lo < lo_e and lo <= stop)):
                close(min(mid, stop - SLIP), "stop hit")
            elif side == -1 and (mid >= stop or (hi > hi_e and hi >= stop)):
                close(max(mid, stop + SLIP), "stop hit")
            how = "checked the price now and any new day high or low"
        if pos:
            room = (mid - stop) * side
            step("stop", "Is my stop safe?", "ok",
                 f"Yes: I {how}, and the stop was never touched. Price ${mid:,.2f} is ${room:,.2f} "
                 f"{'above' if side == 1 else 'below'} my stop ${stop:,.2f}.")
            pos["lo_at_entry"] = min(pos.get("lo_at_entry", lo), lo)
            pos["hi_at_entry"] = max(pos.get("hi_at_entry", hi), hi)
            pos["checked_utc"] = iso(now)
    elif pos:
        step("stop", "Is my stop safe?", "no", "Can't tell without a price; I'll check again at my next run.")
    if pos and pos.get("demo") and ok and not stale and now >= parse(pos["exit_after"]):
        close(mid, "demo trade: closed at the planned check")
    if pos and ok and not stale and (nm >= 16 * 60 or nyt.date() > parse(pos["opened"]).astimezone(NY).date()):
        close(mid, "16:00 New York exit" if nm >= 16 * 60 else "overdue exit (missed yesterday's 16:00 check)")
    if pos and nyt.weekday() == 4 and nm >= 16 * 60:
        px = mid if mid else pos["entry"]
        close(px, "flat for the weekend")
    if pos and pos.get("demo"):
        ex = parse(pos["exit_after"])
        step("exit_time", "Time to close the demo trade?", "wait",
             f"Not yet: I close it at my first live check after {hm(ex)} London"
             + (f", {dur((ex - now).total_seconds())} from now." if ex > now else ", and this price isn't live."))
    elif pos:
        left = 16 * 60 - nm
        overdue = nyt.date() > parse(pos["opened"]).astimezone(NY).date()
        step("exit_time", "Time to exit? (16:00 New York)", "wait" if left > 0 and not overdue else "no",
             f"It's {nyt.strftime('%H:%M')} in New York. " +
             ("I missed the 16:00 exit (no live price then), so I close at the next live price." if overdue else
              f"I exit at the first check after 16:00, {dur(left * 60)} from now." if left > 0 else
              "Exit time has passed, but the price isn't live, so I wait for a live one."))

    # ---------------------------------------------------------------- demo order (asked for by Prashan; not a rule signal)
    order = state.get("demo_order")
    if order:
        if not pos and ok and not stale:
            side, oz = int(order["side"]), float(order["oz"])
            entry = round(mid + side * HALF_COST, 2)
            stop = round(entry - side * float(order["stop_dist"]), 2)
            per_oz = abs(entry - stop) + SLIP
            n = state.get("demo_count", 0) + 1
            state["demo_count"] = n
            ex = parse(order["exit_after"])
            pos = dict(id=f"D{n:03d}", side=side, oz=oz, entry=entry, stop=stop, opened=iso(now),
                       risk_usd=round(oz * per_oz, 2), lo_at_entry=lo, hi_at_entry=hi, checked_utc=iso(now),
                       demo=True, exit_after=order["exit_after"], why=order.get("why") or "demo trade")
            state["demo_order"] = None
            log("entry", f"DEMO {'BUY' if side == 1 else 'SELL'} {oz:g} oz at ${entry:,.2f}, a demo trade Prashan asked for, "
                         f"not a signal from my rule. Stop ${stop:,.2f}, about {money(pos['risk_usd'])} at risk. "
                         f"I close it at my first live check after {hm(ex)} London.", price=entry, side=side, demo=True)
            step("demo", "Demo trade you asked for", "act",
                 f"Opened {'long' if side == 1 else 'short'} {oz:g} oz at ${entry:,.2f} (live price ${mid:,.2f} plus "
                 f"${HALF_COST:.3f} costs). Stop ${stop:,.2f}, ${abs(entry - stop):,.2f} away, so about "
                 f"{money(pos['risk_usd'])} at risk. Not a signal from my rule: I close it at my first live check "
                 f"after {hm(ex)} London.")
        else:
            step("demo", "Demo trade you asked for", "wait",
                 "Queued: " + ("I already hold a position." if pos else
                               "no live price this check, so it fills at the next live one."))

    # ---------------------------------------------------------------- London morning + decision
    from_path = False
    decided_now = False
    if ok and not stale and path and lm >= 8 * 60 and not day["decided"]:
        # measure the London morning from the real price path (08:00 London to now, capped at 11:00)
        t8, t11 = at_ldn(8), at_ldn(11)
        first = next(((a, p) for a, p in path if t8 <= a <= t8 + timedelta(minutes=20)), None)
        morn = [p for a, p in path if t8 <= a <= min(now, t11)]
        if first and len(morn) >= 3:
            from_path = True
            if lm < 12 * 60:
                morn.append(mid)
            if day.get("open") is None:
                log("watch", f"London open was ${first[1]:,.2f} at {first[0].astimezone(LDN).strftime('%H:%M')} London "
                             f"(from the live price path). Watching the morning until 11:00.", price=first[1])
            day["open"], day["m_hi"], day["m_lo"], day["src"] = first[1], max(morn), min(morn), "path"
            day["open_t"] = iso(first[0])
    if ok and not stale:
        if from_path:
            pass
        elif 8 * 60 <= lm < 9 * 60 and day["open"] is None:
            day["open"], day["m_hi"], day["m_lo"] = mid, mid, mid
            day["open_t"], day["src"] = iso(now), "hourly"
            log("watch", f"London open recorded at ${mid:,.2f}. Watching the morning until 11:00.", price=mid)
        elif day["open"] is not None and lm < 12 * 60 and not day["decided"]:
            day["m_hi"] = max(day["m_hi"], mid, hi if new_hi else -math.inf)
            day["m_lo"] = min(day["m_lo"], mid, lo if new_lo else math.inf)
        if 11 * 60 <= lm < 12 * 60 and not day["decided"] and not pos:
            day["decided"] = True
            decided_now = True
            if day["open"] is None:
                day["decision"] = dict(t=iso(now), verdict="missed")
                log("skip", "Missed the London open sample today, so no clean morning to measure. No trade.")
            else:
                move = mid - day["open"]
                rng = day["m_hi"] - day["m_lo"]
                dec = dict(t=iso(now), price=mid, move=round(move, 2), rng=round(rng, 2), thr=round(MIN_FRAC * rng, 2))
                if rng <= 0 or abs(move) < MIN_FRAC * rng:
                    dec["verdict"] = "none"
                    log("skip", f"London morning moved {money(move)} inside a ${rng:,.2f} range: not decisive "
                                f"(needs half the range, ${MIN_FRAC * rng:,.2f}). No trade today.", price=mid)
                else:
                    side = 1 if move > 0 else -1
                    entry = round(mid + side * HALF_COST, 2)
                    stop = round(day["m_lo"] - BUF, 2) if side == 1 else round(day["m_hi"] + BUF, 2)
                    per_oz = abs(entry - stop) + SLIP
                    equity = state["cash"]
                    oz_risk = math.floor(RISK_PCT * equity / per_oz)
                    oz_cap = math.floor(MAX_LEVERAGE * equity / entry)
                    oz = min(oz_risk, oz_cap)
                    dec.update(side=side, entry=entry, stop=stop, per_oz=round(per_oz, 2), oz=oz,
                               budget=round(RISK_PCT * equity, 2), oz_cap=oz_cap)
                    if oz < 1:
                        dec["verdict"] = "too_wide"
                        log("skip", f"Signal {'long' if side == 1 else 'short'}, but the stop is ${per_oz:,.2f} away: "
                                    f"even 1 oz would risk more than 2% of equity. No trade.", price=mid)
                    else:
                        dec["verdict"] = "long" if side == 1 else "short"
                        pid = f"T{state.get('trades', 0) - state.get('demo_count', 0) + 1:03d}"
                        risk_usd = round(oz * per_oz, 2)
                        pos = dict(id=pid, side=side, oz=oz, entry=entry, stop=stop, opened=iso(now),
                                   risk_usd=risk_usd, lo_at_entry=lo, hi_at_entry=hi,
                                   why=f"London morning {money(move)} vs range ${rng:,.2f}")
                        day["traded"] = True
                        log("entry", f"{'BUY' if side == 1 else 'SELL'} {oz} oz at ${entry:,.2f}. London morning moved "
                                     f"{money(move)} out of a ${rng:,.2f} range, so I go with it. Stop ${stop:,.2f} "
                                     f"(risk {money(risk_usd)}, 2% of equity). Exit at 16:00 New York.",
                            price=entry, side=side)
                day["decision"] = dec

    # trace: the London morning and the 11:00 decision
    if day.get("open") is not None:
        rng_now = day["m_hi"] - day["m_lo"]
        how = "from the live price path" if day.get("src") == "path" else "from my price checks"
        ot = f" at {hm(parse(day['open_t']))}" if day.get("open_t") else ""
        now_txt = f" Now ${mid:,.2f}, {signed(mid - day['open'])} from the open." if mid and not day["decided"] else ""
        step("morning", "Measure the London morning (08:00-11:00)", "ok",
             f"Open ${day['open']:,.2f}{ot}, high ${day['m_hi']:,.2f}, low ${day['m_lo']:,.2f}, so the range is "
             f"${rng_now:,.2f} ({how}).{now_txt}",
             open=day["open"], hi=day["m_hi"], lo=day["m_lo"])
    elif lm < 8 * 60:
        step("morning", "Measure the London morning (08:00-11:00)", "wait",
             f"It's {ldn.strftime('%H:%M')} in London; the morning I measure starts at 08:00.")
    else:
        step("morning", "Measure the London morning (08:00-11:00)", "wait" if lm < 9 * 60 else "no",
             "No London open recorded yet today: I need a live price between 08:00 and 09:00 London "
             "(or the intraday path) to mark it." if lm < 12 * 60 else
             "No London open was recorded today (no live price in time), so there was no clean morning to measure.")

    dec = day.get("decision")
    if decided_now and dec:
        v = dec["verdict"]
        if v == "missed":
            step("decide", "11:00 decision", "no", "Decision time, but I never got the London open. No trade today.")
        else:
            math_txt = (f"Moved {signed(dec['move'])} from the open; half the morning range is ${dec['thr']:,.2f}. ")
            if v == "none":
                step("decide", "11:00 decision", "no",
                     math_txt + "The move is smaller than half the range: no clear direction. No trade today.", **dec)
            elif v == "too_wide":
                step("decide", "11:00 decision", "no",
                     math_txt + f"That's a {'buy' if dec['side'] == 1 else 'sell'} signal, but the stop would be "
                                f"${dec['per_oz']:,.2f} away: even 1 oz would risk more than 2%. No trade.", **dec)
            else:
                step("decide", "11:00 decision", "act",
                     math_txt + f"The move is bigger, so I {'BUY' if v == 'long' else 'SELL'} with it at "
                                f"${dec['entry']:,.2f}, stop ${dec['stop']:,.2f} beyond the morning "
                                f"{'low' if v == 'long' else 'high'}.", **dec)
                step("size", "Size the trade (2% risk)", "act",
                     f"2% of equity is ${dec['budget']:,.2f}. Entry to stop is ${abs(dec['entry'] - dec['stop']):,.2f}, "
                     f"plus ${SLIP:.2f} slippage = ${dec['per_oz']:,.2f} at risk per ounce, so {dec['oz']} oz "
                     f"(leverage cap {dec['oz_cap']} oz). Exit at 16:00 New York or the stop.")
    elif day.get("decided"):
        when = f" at {hm(parse(dec['t']))}" if dec and dec.get("t") else ""
        v = (dec or {}).get("verdict")
        txt = {"long": "bought", "short": "sold", "none": "no trade (move under half the range)",
               "too_wide": "no trade (stop too wide for 2% risk)", "missed": "no trade (missed the open)"}.get(v, "done")
        step("decide", "11:00 decision", "info", f"Already decided today{when}: {txt}. One decision a day.")
    elif lm < 11 * 60:
        prev = ""
        if day.get("open") is not None and mid:
            rr, mv = day["m_hi"] - day["m_lo"], mid - day["open"]
            would = ("buy" if mv > 0 else "sell") if rr > 0 and abs(mv) >= MIN_FRAC * rr else "no trade"
            prev = (f" If it were 11:00 now: moved {signed(mv)} vs half-range ${MIN_FRAC * rr:,.2f}, "
                    f"so {would}.")
        mins = 11 * 60 - lm
        step("decide", "11:00 decision", "wait",
             f"I decide at my first check after 11:00 London ({dur(mins * 60)} from now). Rule: trade only if gold "
             f"has moved at least half the morning's range away from the 08:00 open, in that direction.{prev}")
    elif lm < 12 * 60:
        step("decide", "11:00 decision", "no",
             "It's decision time, but " + ("I already hold a position." if pos else
                                            "I don't have a live price, so I can't decide at this run."))
    else:
        step("decide", "11:00 decision", "no",
             "The decision window (11:00-11:59 London) passed without a live price. No trade today.")

    # ---------------------------------------------------------------- mark to market, death check
    upnl = round(pos["side"] * ((mid or pos["entry"]) - pos["side"] * HALF_COST - pos["entry"]) * pos["oz"], 2) if pos else 0.0
    equity = round(state["cash"] + upnl, 2)
    if ok:
        day["prev_hi"], day["prev_lo"] = hi, lo
        state["last_quote"] = dict(bid=bid, ask=ask, mid=mid, low=lo, high=hi, quote_time_utc=q["quote_time_utc"],
                                   source=q.get("source", ""))
    state["day"] = day
    state["position"] = pos
    state["unrealized_pnl"] = upnl
    state["equity"] = equity
    state["last_run_utc"] = iso(now)
    state["runs"] = state.get("runs", 0) + 1
    state["peak_equity"] = max(state.get("peak_equity", equity), equity)
    if equity <= 0:
        if pos:
            close(mid or pos["entry"], "account wiped out")
        state["status"] = "destroyed"
        state["destroyed_utc"] = iso(now)
        state["equity"] = round(state["cash"], 2)
        state["position"] = None
        log("death", f"Equity reached {money(state['equity'])}. I can't pay the rent. Self-destructing: "
                     f"switching my schedule off.")
    elif not journal:
        if pos:
            log("hold", f"Holding {pos['oz']} oz {'long' if pos['side'] == 1 else 'short'} from ${pos['entry']:,.2f}, "
                        f"stop ${pos['stop']:,.2f}. Open result {money(upnl)}.", price=mid)
        else:
            log("watch", f"Flat. Gold ${mid:,.2f}." if mid else "Flat.", price=mid)
    nxt = None
    if state.get("cadence_min"):
        # GitHub Actions schedule: minutes 3, 13, ... 53 of 06:00-21:59 UTC, Monday to Friday (runs can start late)
        c = now.astimezone(timezone.utc).replace(second=0, microsecond=0)
        for _ in range(7 * 24 * 60):
            c += timedelta(minutes=1)
            if c.minute % 10 == 3 and c.weekday() < 5 and 6 <= c.hour <= 21:
                nxt = c
                break
    else:
        # hourly at the same minute, 07:00-21:59 London, Monday to Friday
        mm = int(state.get("schedule_minute", now.minute))
        cand = now.replace(minute=mm, second=0, microsecond=0)
        for k in range(1, 100):
            c = cand.astimezone(timezone.utc) + timedelta(hours=k)
            cl = c.astimezone(LDN)
            if cl.weekday() < 5 and 7 <= cl.hour <= 21:
                nxt = c
                break
    state["next_check_utc"] = iso(nxt) if nxt and state["status"] != "destroyed" else None
    runway_days = equity / RENT_PER_DAY if equity > 0 else 0
    if state["status"] == "destroyed":
        step("account", "Mark the account", "fail",
             f"Equity {money(state['equity'])}: I can't pay the rent. Self-destruct: my schedule switches off.")
    else:
        step("account", "Mark the account", "ok",
             f"Equity ${equity:,.2f} = cash ${state['cash']:,.2f} + open {money(upnl)}. That's {runway_days:.1f} days "
             f"of rent left if I never make another dollar.")
        if nxt:
            step("next", "Next check", "info", f"{nxt.astimezone(LDN).strftime('%a %H:%M')} London.")

    tick = dict(t=iso(now), bid=bid if ok else None, ask=ask if ok else None, mid=mid, low=lo if ok else None,
                high=hi if ok else None, equity=equity, cash=round(state["cash"], 2), upnl=upnl,
                rent_total=round(state["rent_total"], 2), stale=bool(stale),
                ok=bool(ok), src=(q.get("source") or "") if ok else None,
                qt=q.get("quote_time_utc") if ok else None, age=round(age_min, 1) if age_min is not None else None,
                lim=STALE_MIN,
                day={k: day.get(k) for k in ("date", "open", "open_t", "m_hi", "m_lo", "src", "decided", "traded",
                                             "decision")},
                pos={k: pos[k] for k in ("id", "side", "oz", "entry", "stop", "opened")} if pos else None,
                kinds=[j["kind"] for j in journal], trace=trace, ctx=ctx,
                seg=[[iso(a), round(p, 2)] for a, p in seg] or None)
    for j in journal:
        j.setdefault("equity", equity)
    json.dump(state, open(os.path.join(out, "state.json"), "w"))
    json.dump(tick, open(os.path.join(out, "tick.json"), "w"))
    json.dump(journal, open(os.path.join(out, "journal.json"), "w"))
    if trade:
        json.dump(trade, open(os.path.join(out, "trade.json"), "w"))
    print(json.dumps(dict(status=state["status"], equity=equity, runway_days=round(runway_days, 2),
                          rent_this_run=round(rent, 2), position=pos, trade=trade,
                          journal=[j["text"] for j in journal])))


if __name__ == "__main__":
    main()
