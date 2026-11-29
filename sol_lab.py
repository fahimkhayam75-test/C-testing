#!/usr/bin/env python3
"""
SOL spot strategy lab. No keys, no trading, no real money. Python 3.8+, stdlib only.

Downloads real SOL/USDT history and tests simple buy/sell rules against the
benchmark that matters to someone who already holds SOL: just keeping it.

Key number: SOL_end. You start with 1.00 SOL. If a strategy sells and rebuys,
SOL_end says how much SOL you hold at the end, in SOL terms. Above 1.00x means it
beat simply holding. Below 1.00x means holding was better.

Rules are FIXED standard settings (no tuning) and judged on two separate windows,
so one lucky period can't fool us. Signals use the candle close and trade at the NEXT
candle's open, with 0.10% fee + 0.05% slippage per trade.
"""
import json, sys, time, urllib.request
from datetime import datetime, timezone

FEE, SLIP = 0.001, 0.0005
COST = FEE + SLIP
START_MS = 1597104000000  # 2020-08-11, SOL's first Binance candles
SPLIT_MS = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
HOSTS = ["https://data-api.binance.vision", "https://data.binance.com", "https://api.binance.com"]
NOTES = []


# ---------- data ----------
def http(url):
    req = urllib.request.Request(url, headers={"User-Agent": "sol-lab/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def from_binance(interval):
    for host in HOSTS:
        try:
            rows, start = [], START_MS
            while True:
                part = http(f"{host}/api/v3/klines?symbol=SOLUSDT&interval={interval}"
                            f"&startTime={start}&limit=1000")
                if not part:
                    break
                rows += part
                start = part[-1][0] + 1
                if len(part) < 1000:
                    break
                time.sleep(0.15)
            now = time.time() * 1000
            c = [dict(t=r[0], o=float(r[1]), h=float(r[2]), l=float(r[3]), c=float(r[4]))
                 for r in rows if r[6] < now]
            if c:
                return c, "Binance " + host.split("//")[1]
        except Exception as e:
            NOTES.append(f"{host} failed ({interval}): {e}")
    return None, None


def from_kraken(minutes):
    try:
        d = http(f"https://api.kraken.com/0/public/OHLC?pair=SOLUSD&interval={minutes}")
        key = [k for k in d["result"] if k != "last"][0]
        rows = d["result"][key][:-1]  # drop the unfinished candle
        c = [dict(t=int(r[0]) * 1000, o=float(r[1]), h=float(r[2]), l=float(r[3]), c=float(r[4]))
             for r in rows]
        return c, "Kraken (only the most recent ~720 candles)"
    except Exception as e:
        NOTES.append(f"kraken failed: {e}")
        return None, None


def load(interval, minutes):
    c, src = from_binance(interval)
    if c is None and minutes >= 1440:  # hourly from Kraken is only ~30 days: useless
        c, src = from_kraken(minutes)
    return c, src


# ---------- indicators ----------
def sma(x, n):
    out, s = [None] * len(x), 0.0
    for i, v in enumerate(x):
        s += v
        if i >= n:
            s -= x[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def ema(x, n):
    k, e, out = 2 / (n + 1), None, [None] * len(x)
    for i, v in enumerate(x):
        e = v if e is None else v * k + e * (1 - k)
        if i >= n - 1:
            out[i] = e
    return out


def rsi(x, n=14):
    out = [None] * len(x)
    if len(x) <= n:
        return out
    g = sum(max(x[i] - x[i - 1], 0) for i in range(1, n + 1)) / n
    l = sum(max(x[i - 1] - x[i], 0) for i in range(1, n + 1)) / n
    out[n] = 100 if l == 0 else 100 - 100 / (1 + g / l)
    for i in range(n + 1, len(x)):
        d = x[i] - x[i - 1]
        g, l = (g * (n - 1) + max(d, 0)) / n, (l * (n - 1) + max(-d, 0)) / n
        out[i] = 100 if l == 0 else 100 - 100 / (1 + g / l)
    return out


# ---------- strategies: return 1 (hold SOL), 0 (hold USDT) or None (no opinion yet) ----------
def t_hold(cs):
    return [1] * len(cs)


def t_above_sma(cs, n):
    c = [x["c"] for x in cs]
    m = sma(c, n)
    return [None if m[i] is None else int(c[i] > m[i]) for i in range(len(c))]


def t_ema_cross(cs, a, b):
    c = [x["c"] for x in cs]
    ea, eb = ema(c, a), ema(c, b)
    return [None if eb[i] is None else int(ea[i] > eb[i]) for i in range(len(c))]


def t_breakout(cs, n_in, n_out):
    out, state = [None] * len(cs), 0
    for i in range(n_in, len(cs)):
        hh = max(x["h"] for x in cs[i - n_in:i])
        ll = min(x["l"] for x in cs[max(0, i - n_out):i])
        if state == 0 and cs[i]["c"] > hh:
            state = 1
        elif state == 1 and cs[i]["c"] < ll:
            state = 0
        out[i] = state
    return out


def t_rsi_dip(cs, lo, hi):
    r = rsi([x["c"] for x in cs])
    out, state = [None] * len(cs), 0
    for i, v in enumerate(r):
        if v is None:
            continue
        if state == 0 and v < lo:
            state = 1
        elif state == 1 and v > hi:
            state = 0
        out[i] = state
    return out


# ---------- simulation ----------
def simulate(cs, target, i0, i1):
    """Start with 1 SOL at the open of bar i0. Returns results through bar i1."""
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


# ---------- swing / "quick $2-5 wins" test ----------
NOTIONAL = 2800.0  # about 40 SOL at $70


def swing_signals(cs):
    c = [x["c"] for x in cs]
    r = rsi(c)
    e1, e2 = [False] * len(cs), [False] * len(cs)
    for i in range(24, len(cs)):
        if r[i] is not None and r[i] < 30:
            e1[i] = True
        if c[i] <= max(x["h"] for x in cs[i - 24:i]) * 0.96:
            e2[i] = True
    return [("RSI<30", e1), ("DIP4%", e2)]


def swing_run(cs, sig, tp, stop, maxh=720):
    """Buy at next open after a signal; sell at +tp (limit) or -stop; time exit after maxh hours.
    If stop and target are both touched in one candle, assume the stop hit first (pessimistic)."""
    n, trades, i = len(cs), [], 0
    while i < n - 2:
        if not sig[i]:
            i += 1
            continue
        k = i + 1
        ep = cs[k]["o"] * (1 + SLIP)
        tpx = ep * (1 + tp)
        sx = ep * (1 - stop) if stop else None
        j, ex = k, None
        while j < n:
            b = cs[j]
            if sx is not None and b["l"] <= sx:
                ex = sx * (1 - SLIP)
                break
            if b["h"] >= tpx:
                ex = tpx
                break
            if j - k >= maxh:
                ex = b["c"] * (1 - SLIP)
                break
            j += 1
        if ex is None:
            j = n - 1
            ex = cs[j]["c"] * (1 - SLIP)
        trades.append((cs[k]["t"], (ex * (1 - FEE)) / (ep * (1 + FEE)) - 1, j - k + 1))
        i = j + 1
    return trades


def swing_test(cs, out, results):
    out.append("\n##### SWING TEST: buy a dip, sell for a quick +3% or +5% (about $2 or $3.50 on $70 SOL)")
    out.append(f"Each trade uses ${NOTIONAL:,.0f} (about 40 SOL at $70), one trade at a time, hourly candles.")
    rt = NOTIONAL * (2 * FEE + SLIP)
    out.append(f"Fees+slippage cost about ${rt:.0f} per round trip. 'no stop' trades exit after 30 days if the target never hits.")
    months = max(1, (cs[-1]["t"] - cs[0]["t"]) / (1000 * 86400 * 30.4))
    for ename, sig in swing_signals(cs):
        for tp in (0.03, 0.05):
            for stop in (None, 0.04):
                tr = swing_run(cs, sig, tp, stop)
                if not tr:
                    continue
                pn = [p * NOTIONAL for _, p, _ in tr]
                w = [x for x in pn if x > 0]
                l = [x for x in pn if x <= 0]
                cum = peak = dd = 0.0
                for x in pn:
                    cum += x
                    peak = max(peak, cum)
                    dd = max(dd, peak - cum)
                aw = sum(w) / len(w) if w else 0.0
                al = sum(l) / len(l) if l else 0.0
                be = (-al / (aw - al) * 100) if (aw - al) else 0.0
                label = f"{ename} +{tp * 100:.0f}% / " + ("no stop" if stop is None else f"-{stop * 100:.0f}% stop")
                out.append(f"\n{label}")
                out.append(f"  trades {len(tr)} ({len(tr) / months:.1f}/mo) | win {len(w) / len(tr):.0%} "
                           f"(need {be:.0f}% to break even)")
                out.append(f"  avg win ${aw:+.0f} | avg loss ${al:+.0f} | worst ${min(pn):+.0f} | "
                           f"avg hold {sum(h for _, _, h in tr) / len(tr) / 24:.1f} days")
                out.append(f"  per trade ${sum(pn) / len(pn):+.1f} | TOTAL ${sum(pn):+,.0f} | max drawdown ${dd:,.0f}")
                yr = {}
                for t, p, _ in tr:
                    y = datetime.fromtimestamp(t / 1000, timezone.utc).year
                    yr.setdefault(y, [0, 0.0])
                    yr[y][0] += 1
                    yr[y][1] += p * NOTIONAL
                out.append("  by year: " + "  ".join(f"{y}:{v[1] / 1000:+.1f}k" for y, v in sorted(yr.items())))
                big = [v for v in yr.values() if v[0] >= 15]
                results[label] = bool(big) and all(v[1] > 0 for v in big) and sum(pn) > 0
    out.append("\n##### SWING VERDICT RULE (set in advance)")
    out.append("Interesting only if TOTAL > 0 AND every calendar year with 15+ trades is positive.")
    for k, ok in results.items():
        out.append(f"  {k:<28}{'PASSES' if ok else 'fails'}")


def day(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d")


def section(title, cs, strategies, out, results):
    i_split = next((i for i, x in enumerate(cs) if x["t"] >= SPLIT_MS), None)
    windows = [("ALL", 0, len(cs) - 1)]
    if i_split and i_split > 200 and len(cs) - i_split > 200:
        windows = [("BEFORE 2025", 0, i_split - 1), ("2025 ON (untouched)", i_split, len(cs) - 1)] + windows
    out.append(f"\n##### {title}: {len(cs)} candles, {day(cs[0]['t'])} to {day(cs[-1]['t'])}")
    for wname, a, b in windows:
        out.append(f"\n[{wname}] {day(cs[a]['t'])} -> {day(cs[b]['t'])}  "
                   f"SOL ${cs[a]['o']:.2f} -> ${cs[b]['c']:.2f}")
        out.append(f"{'strategy':<18}{'SOL_end':>8}{'USD':>9}{'maxDD':>7}{'trades':>8}")
        for name, tg in strategies:
            r = simulate(cs, tg, a, b)
            out.append(f"{name:<18}{r['sol_end']:>7.2f}x{r['usd'] * 100:>+8.0f}%"
                       f"{r['mdd'] * 100:>6.0f}%{r['trades']:>8}")
            results.setdefault(name, {})[wname] = r["sol_end"]


def main():
    out = [f"SOL STRATEGY LAB  |  run {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')} UTC",
           f"Costs: {FEE * 100:.2f}% fee + {SLIP * 100:.2f}% slippage per trade. "
           "SOL_end: start with 1.00 SOL; above 1.00x beats just holding."]
    results = {}
    daily, src = load("1d", 1440)
    if daily:
        out.append(f"Daily data: {src}")
        strategies = [("HOLD", t_hold(daily)),
                      ("SMA50_TREND", t_above_sma(daily, 50)),
                      ("SMA100_TREND", t_above_sma(daily, 100)),
                      ("EMA20_50_CROSS", t_ema_cross(daily, 20, 50)),
                      ("BREAKOUT_20_10", t_breakout(daily, 20, 10)),
                      ("RSI_DIP_DAILY", t_rsi_dip(daily, 30, 50))]
        section("DAILY candles (swing/trend rules)", daily, strategies, out, results)
    else:
        out.append("DAILY DATA UNAVAILABLE")
    hourly, src = load("1h", 60)
    if hourly:
        out.append(f"\nHourly data: {src}")
        strategies = [("HOLD", t_hold(hourly)),
                      ("RSI_DIP_1H", t_rsi_dip(hourly, 30, 50)),
                      ("SMA200_1H_TREND", t_above_sma(hourly, 200)),
                      ("EMA12_48_1H", t_ema_cross(hourly, 12, 48))]
        section("HOURLY candles (short-term 'quick money' rules)", hourly, strategies, out, results)
    else:
        out.append("\nHOURLY DATA UNAVAILABLE (needs Binance history)")
    swing_results = {}
    if hourly:
        swing_test(hourly, out, swing_results)
    # verdict
    out.append("\n##### VERDICT RULE (set in advance)")
    out.append("A strategy is only worth a forward paper test if SOL_end > 1.00x in BOTH")
    out.append("'BEFORE 2025' and '2025 ON', after costs. Passing is not proof; failing is a no.")
    for name, w in results.items():
        if name == "HOLD" or "BEFORE 2025" not in w:
            continue
        ok = w["BEFORE 2025"] > 1.0 and w["2025 ON (untouched)"] > 1.0
        out.append(f"  {name:<18}{'PASSES both windows' if ok else 'fails'}"
                   f"  ({w['BEFORE 2025']:.2f}x / {w['2025 ON (untouched)']:.2f}x)")
    if NOTES:
        out.append("\nNotes: " + " | ".join(NOTES[:6]))
    print("\n".join(out))


if __name__ == "__main__":
    main()
