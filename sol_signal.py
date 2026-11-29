#!/usr/bin/env python3
"""
SOL signal system (daily candles). No keys, no trading, no real money. Stdlib only.

Each day, after the daily candle closes (00:00 UTC), it reads the market and says:
  BUY   a confirmed breakout ("pump") is happening      -> only way it ever says BUY
  SELL  downtrend, or a relief bounce inside a downtrend, or trend breaking down
  HOLD  you hold SOL and the trend is fine
  WAIT  you are in cash and there is nothing worth buying

Regimes: BREAKOUT / UPTREND / NEUTRAL / DOWNTREND / RELIEF_BOUNCE.

Run modes:
  python3 sol_signal.py            today's signal + paper portfolio + push alert
  python3 sol_signal.py backtest   tests this exact logic on SOL history first

It cannot predict a pump. It recognises one once price breaks out with volume.
Signals use the daily close, so they can lag a fast crash by up to a day.
"""
import csv, json, os, sys, time, urllib.request
from datetime import datetime, timezone

FEE, SLIP = 0.001, 0.0005
COST = FEE + SLIP
START_UNITS = 40.0          # the SOL you hold; the paper portfolio mirrors it
MODE = "A"                  # A: buy only on a confirmed breakout (your rule). B: also buy a fresh uptrend.
START_MS = 1597104000000
SPLIT_MS = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
HOSTS = ["https://data-api.binance.vision", "https://data.binance.com", "https://api.binance.com"]
STATE_FILE, LOG_FILE = "state_signal.json", "signals_log.csv"
NOTES = []


# ---------- data ----------
def http(url, data=None, headers=None):
    h = {"User-Agent": "sol-signal/1.0"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def fetch_daily():
    for host in HOSTS:
        try:
            rows, start = [], START_MS
            while True:
                part = json.loads(http(f"{host}/api/v3/klines?symbol=SOLUSDT&interval=1d"
                                       f"&startTime={start}&limit=1000"))
                if not part:
                    break
                rows += part
                start = part[-1][0] + 1
                if len(part) < 1000:
                    break
                time.sleep(0.15)
            now = time.time() * 1000
            cs = [dict(t=r[0], o=float(r[1]), h=float(r[2]), l=float(r[3]), c=float(r[4]), v=float(r[5]))
                  for r in rows if r[6] < now]
            if cs:
                return cs
        except Exception as e:
            NOTES.append(f"{host}: {e}")
    try:  # fallback: Kraken keeps only ~720 days
        d = json.loads(http("https://api.kraken.com/0/public/OHLC?pair=SOLUSD&interval=1440"))
        key = [k for k in d["result"] if k != "last"][0]
        return [dict(t=int(r[0]) * 1000, o=float(r[1]), h=float(r[2]), l=float(r[3]), c=float(r[4]),
                     v=float(r[6])) for r in d["result"][key][:-1]]
    except Exception as e:
        NOTES.append(f"kraken: {e}")
    return None


def sma(x, n):
    out, s = [None] * len(x), 0.0
    for i, v in enumerate(x):
        s += v
        if i >= n:
            s -= x[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


# ---------- the brain ----------
def analyze(cs, i, m50):
    if i < 60 or m50[i] is None or m50[i - 5] is None:
        return dict(regime="WARMUP")
    c = cs[i]["c"]
    slope = m50[i] / m50[i - 5] - 1                 # is the 50-day average rising or falling?
    hi20 = max(x["h"] for x in cs[i - 20:i])        # prior 20-day high
    lo10 = min(x["l"] for x in cs[i - 10:i])        # prior 10-day low
    lo7 = min(x["l"] for x in cs[i - 6:i + 1])
    vavg = sum(x["v"] for x in cs[i - 20:i]) / 20
    vr = cs[i]["v"] / vavg if vavg else 0.0         # today's volume vs normal
    below = c < m50[i]
    down = below and slope < 0
    up = (not below) and slope > 0
    breakout = (not below) and slope > -0.01 and c > hi20 and vr >= 1.5
    bounce = down and c >= lo7 * 1.08               # 8%+ bounce, but still under the 50-day average
    if breakout: reg = "BREAKOUT"
    elif bounce: reg = "RELIEF_BOUNCE"
    elif down: reg = "DOWNTREND"
    elif up: reg = "UPTREND"
    else: reg = "NEUTRAL"
    return dict(regime=reg, c=c, sma50=m50[i], slope=slope, hi20=hi20, lo10=lo10, vr=vr,
                bounce=c / lo7 - 1, broke_low10=c < lo10)


def decide(r, holding, mode=MODE):
    reg = r["regime"]
    if reg == "WARMUP":
        return ("HOLD" if holding else "WAIT"), "Not enough history yet."
    c, m = r["c"], r["sma50"]
    if holding:
        if reg == "DOWNTREND":
            return "SELL", f"Downtrend: price ${c:.2f} is under the 50-day average ${m:.2f} and that average is falling."
        if reg == "RELIEF_BOUNCE":
            return "SELL", (f"Relief bounce inside a downtrend (+{r['bounce']:.0%} off the 7-day low, still under "
                            f"the 50-day average ${m:.2f}). Sell into the bounce; don't chase it.")
        if reg == "NEUTRAL" and r["broke_low10"]:
            return "SELL", f"Price ${c:.2f} broke below its 10-day low ${r['lo10']:.2f} with no uptrend behind it."
        if reg == "BREAKOUT":
            return "HOLD", f"Breakout in progress ({r['vr']:.1f}x normal volume). Ride it."
        if reg == "UPTREND":
            return "HOLD", f"Uptrend intact: price ${c:.2f} above a rising 50-day average ${m:.2f}."
        return "HOLD", "No clear trend, but no breakdown either. Stay put to avoid whipsaws."
    if reg == "BREAKOUT":
        return "BUY", (f"Breakout confirmed: price ${c:.2f} cleared its 20-day high ${r['hi20']:.2f} on "
                       f"{r['vr']:.1f}x normal volume, above the 50-day average ${m:.2f}.")
    if reg == "UPTREND" and mode == "B":
        return "BUY", f"Uptrend: price ${c:.2f} above a rising 50-day average ${m:.2f}."
    why = {"DOWNTREND": "Downtrend: stay out.",
           "RELIEF_BOUNCE": "Bounce inside a downtrend. Do NOT buy this.",
           "UPTREND": "Uptrend, but no fresh breakout. Waiting for one.",
           "NEUTRAL": "No clear trend. Stay out."}[reg]
    return "WAIT", why


# ---------- backtest of this exact logic ----------
def targets(cs, mode):
    m50 = sma([x["c"] for x in cs], 50)
    holding, out, regs = True, [], []
    for i in range(len(cs)):
        r = analyze(cs, i, m50)
        regs.append(r["regime"])
        a, _ = decide(r, holding, mode) if r["regime"] != "WARMUP" else ("HOLD", "")
        if a == "BUY": holding = True
        elif a == "SELL": holding = False
        out.append(None if r["regime"] == "WARMUP" else int(holding))
    return out, regs


def simulate(cs, target, i0, i1):
    sol, cash, trades, peak, mdd = 1.0, 0.0, 0, 0.0, 0.0
    p0 = cs[i0]["o"]
    for i in range(i0, i1 + 1):
        tg = target[i - 1] if i >= 1 else None
        px = cs[i]["o"]
        if tg == 1 and cash > 0:
            sol, cash, trades = cash * (1 - COST) / px, 0.0, trades + 1
        elif tg == 0 and sol > 0:
            cash, sol, trades = sol * px * (1 - COST), 0.0, trades + 1
        eq = sol * cs[i]["c"] + cash
        peak = max(peak, eq)
        mdd = max(mdd, (peak - eq) / peak)
    pl = cs[i1]["c"]
    return dict(sol_end=sol + cash / pl, usd=(sol * pl + cash) / p0 - 1, mdd=mdd, trades=trades)


def day(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d")


def backtest(cs):
    out = [f"SOL SIGNAL SYSTEM BACKTEST | {len(cs)} daily candles {day(cs[0]['t'])} to {day(cs[-1]['t'])}",
           "SOL_end: start with 1.00 SOL, 0.10% fee + 0.05% slippage per trade. Above 1.00x beats holding.",
           "Signals use the daily close and trade at the next open."]
    ta, regs = targets(cs, "A")
    tb, _ = targets(cs, "B")
    c = [x["c"] for x in cs]
    m = sma(c, 50)
    tsma = [None if m[i] is None else int(c[i] > m[i]) for i in range(len(cs))]
    strategies = [("HOLD", [1] * len(cs)), ("SMA50_TREND(ref)", tsma),
                  ("SIGNAL_A buy-breakout", ta), ("SIGNAL_B +uptrend", tb)]
    i_split = next((i for i, x in enumerate(cs) if x["t"] >= SPLIT_MS), None)
    windows = [("ALL", 0, len(cs) - 1)]
    if i_split and i_split > 200 and len(cs) - i_split > 200:
        windows = [("BEFORE 2025", 0, i_split - 1), ("2025 ON", i_split, len(cs) - 1)] + windows
    res = {}
    for wn, a, b in windows:
        out.append(f"\n[{wn}] {day(cs[a]['t'])} -> {day(cs[b]['t'])}  SOL ${cs[a]['o']:.2f} -> ${cs[b]['c']:.2f}")
        out.append(f"{'strategy':<22}{'SOL_end':>8}{'USD':>9}{'maxDD':>7}{'trades':>8}")
        for name, tg in strategies:
            r = simulate(cs, tg, a, b)
            out.append(f"{name:<22}{r['sol_end']:>7.2f}x{r['usd'] * 100:>+8.0f}%{r['mdd'] * 100:>6.0f}%{r['trades']:>8}")
            res.setdefault(name, {})[wn] = r["sol_end"]
    # does each regime actually say anything about what happens next?
    out.append("\nDoes the label mean anything? SOL's next-10-day move after each regime:")
    out.append(f"{'regime':<15}{'days':>6}{'avg 10d':>9}{'% up':>7}")
    groups = {}
    for i in range(len(cs) - 10):
        groups.setdefault(regs[i], []).append(c[i + 10] / c[i] - 1)
    for k in ("BREAKOUT", "UPTREND", "NEUTRAL", "DOWNTREND", "RELIEF_BOUNCE"):
        g = groups.get(k)
        if g:
            out.append(f"{k:<15}{len(g):>6}{sum(g) / len(g) * 100:>+8.1f}%{sum(1 for x in g if x > 0) / len(g):>7.0%}")
    out.append("\nRULE (set in advance): a SIGNAL version is only credible if SOL_end > 1.00x in BOTH")
    out.append("'BEFORE 2025' and '2025 ON'. BREAKOUT should show a clearly better next-10-day record than")
    out.append("RELIEF_BOUNCE and DOWNTREND, or the 'pump' label isn't worth trusting.")
    for name in ("SIGNAL_A buy-breakout", "SIGNAL_B +uptrend"):
        w = res.get(name, {})
        if "BEFORE 2025" in w:
            ok = w["BEFORE 2025"] > 1 and w["2025 ON"] > 1
            out.append(f"  {name:<22}{'PASSES' if ok else 'fails'} ({w['BEFORE 2025']:.2f}x / {w['2025 ON']:.2f}x)")
    return "\n".join(out)


# ---------- live signal ----------
def notify(title, body, high):
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        return False
    try:
        http(f"https://ntfy.sh/{topic}", data=body.encode("utf-8"),
             headers={"Title": title, "Priority": "high" if high else "default"})
        return True
    except Exception as e:
        NOTES.append(f"ntfy: {e}")
        return False


def live(cs):
    i = len(cs) - 1
    m50 = sma([x["c"] for x in cs], 50)
    r = analyze(cs, i, m50)
    c, t = cs[i]["c"], cs[i]["t"]
    st = json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else None
    if st is None:
        st = dict(holding=True, units=START_UNITS, cash=0.0, start_price=c, start_date=day(t),
                  last_t=None, last_regime=None, last_action="HOLD")
    if st["last_t"] == t:  # this candle was already handled: show the same call again
        action, why = st["last_action"], st.get("last_why", "")
    else:                  # a new daily candle: decide and act once
        action, why = decide(r, st["holding"])
        if action == "SELL" and st["holding"]:
            st["cash"], st["units"], st["holding"] = st["units"] * c * (1 - COST), 0.0, False
        elif action == "BUY" and not st["holding"]:
            st["units"], st["cash"], st["holding"] = st["cash"] * (1 - COST) / c, 0.0, True
        changed = r["regime"] != st["last_regime"]
        new = not os.path.exists(LOG_FILE)
        with open(LOG_FILE, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["candle_date", "price", "regime", "action", "holding_after"])
            w.writerow([day(t), round(c, 2), r["regime"], action, st["holding"]])
        if action in ("BUY", "SELL") or changed:
            head = {"BUY": "BUY SOL", "SELL": "SELL SOL"}.get(action, f"Regime: {r['regime']}")
            notify(f"SOL: {head}", f"{why}\nPrice ${c:.2f} (candle closed {day(t)} UTC)", action in ("BUY", "SELL"))
        st["last_t"], st["last_regime"], st["last_action"], st["last_why"] = t, r["regime"], action, why
    value = st["units"] * c + st["cash"]
    lines = [f"SOL SIGNAL | daily candle closed {day(t)} UTC | price ${c:.2f}",
             f"ACTION: {action}", f"Regime: {r['regime']}", f"Why: {why}"]
    if r["regime"] != "WARMUP":
        lines.append(f"50-day avg ${r['sma50']:.2f} ({r['slope'] * 100:+.1f}% over 5 days) | 20-day high "
                     f"${r['hi20']:.2f} | volume {r['vr']:.1f}x normal")
    pos = f"{st['units']:.2f} SOL" if st["holding"] else f"USDT ${st['cash']:,.0f}"
    lines += ["", f"Paper portfolio (started {st['start_date']} with {START_UNITS:.0f} SOL at ${st['start_price']:.2f}):",
              f"  now holding {pos} | worth ${value:,.0f} = {value / c:.1f} SOL-equivalent",
              f"  just holding {START_UNITS:.0f} SOL would be ${START_UNITS * c:,.0f}",
              "", "Not financial advice. Signals use the daily close and can lag fast moves."]
    if os.path.exists(LOG_FILE):
        rows = list(csv.reader(open(LOG_FILE)))[1:][-8:]
        lines += ["", "Recent days: " + " | ".join(f"{a[0][5:]} {a[3]}" for a in rows)]
    json.dump(st, open(STATE_FILE, "w"))
    open("SIGNAL.txt", "w").write("\n".join(lines) + "\n")
    return "\n".join(lines)


if __name__ == "__main__":
    data = fetch_daily()
    if not data:
        print("DATA UNAVAILABLE", NOTES)
        sys.exit(0)
    if len(sys.argv) > 1 and sys.argv[1] == "backtest":
        print(backtest(data))
    else:
        print(live(data))
    if NOTES:
        print("Notes:", " | ".join(NOTES[:4]))
