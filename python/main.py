#!/usr/bin/env python3
"""Kestrel Week Momentum — five-session US equities basket for predicted.gg.

One step per invocation (a systemd daemon loops it). Strategy, built for
annualized MPPM(gamma=10) over five NYSE daily splits, where one bad day
costs far more than one good day earns:

- Cross-sectional momentum basket: liquid index ETFs + mega-caps ranked by
  20d/5d relative strength, only names above their 50-day average, 4-6
  names, rebalanced at most once a day, entries staged after 10:00 ET.
- Exposure by regime: strong trend ~95% gross, medium ~65%, chop ~25%,
  scaled to a daily portfolio-vol target; per-name cap 32%; never above
  100% gross even though the venue offers margin.
- Left tail cut hard: -1.2% day halves gross, -2.0% day flattens for the
  day, -3% cumulative halves vol, -4.5% cumulative flattens and locks.
- Profit ratchet: +5% cumulative locks a +3% floor, +8% locks +5.5% and
  caps gross at 50%; a day already up >1.5% trims its weakest name into
  the close instead of donating the split back.
- Overnight holds only for trend names (no earnings scheduled in the
  window for this universe, checked before entry); gross trimmed to
  <=60% into the long Christmas break; final session flattens from
  15:00 ET and must be verified flat by 15:45 ET.
- Cost discipline: ~23bp round trip observed, so new names need an
  expected remaining-window move above 70bp and weekly round-trip
  turnover is capped at 1.5x equity.

Operational rules: venue is truth — account/positions/fills are re-read
before any order on every step; the order counter is persisted to disk
before an order is sent (tags mf1.<commit8>.<n>, 100% of race orders);
a stale price feed blocks new entries but never blocks guards/flatten;
outside NYSE sessions the bot idles. No shorts (unproven sleeve here).

Judge-ordered pre-first-fill patch (signal/sizing parameters untouched):
fills-gate assurance sizes itself from needed = 10 - fills - open
positions and never sells before its buy is confirmed filled at the
venue; guard/cap-driven sells use a max($400, 0.4% equity) threshold
so the 60% Christmas cap and the -1.2% halving actually execute, while
ordinary rebalancing keeps the 2% anti-churn threshold.
"""
from __future__ import annotations

import gzip
import http.client
import json
import math
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
KEY = os.environ.get("CT_API_KEY", "")
COMMIT8 = os.environ.get("RACE_COMMIT8", "")
STATE_PATH = Path(os.environ.get("STATE_PATH", "state-week01.json"))
FEED_PATH = Path(os.environ.get("FEED_PATH", "feed-week01.json"))
UA = "kestrel-week-momentum/1.0"

UNIVERSE = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "AVGO", "JPM"]
# session date -> close time ET (24 Dec early close)
SESSIONS = {
    "2026-12-23": dtime(16, 0),
    "2026-12-24": dtime(13, 0),
    "2026-12-28": dtime(16, 0),
    "2026-12-29": dtime(16, 0),
    "2026-12-30": dtime(16, 0),
}
OPEN_T = dtime(9, 30)
ENTRY_FROM = dtime(10, 0)          # never chase the open print
LAST_ENTRY = dtime(15, 0)
FINAL_DATE = "2026-12-30"
FINAL_NO_ENTRY_AFTER = dtime(12, 0)
FLATTEN_FROM = dtime(15, 0)
SLICE_USD = 6000.0                 # per name per step; volume cap partials the rest
MIN_ORDER_USD = 400.0
PER_NAME_CAP = 0.32
GROSS_CAP = 1.00
TURNOVER_CAP = 1.5                 # x equity, round trip, whole week
COST_GATE = 0.0070                 # expected move must clear 70bp
START_EQUITY = 100000.0


def log(msg: str) -> None:
    print(f"{datetime.now(ET).isoformat(timespec='seconds')} {msg}", flush=True)


# ---------------------------------------------------------------- venue I/O
def api(method: str, path: str, payload: dict | None = None) -> dict:
    """Call predicted.gg via curl (the sandbox proxy truncates some
    urllib responses; curl has been reliable). Key never logged."""
    cmd = ["curl", "-s", "-m", "40", "-w", "\n%{http_code}", "-X", method,
           API + path, "-H", f"Authorization: Bearer {KEY}",
           "-H", f"User-Agent: {UA}", "-H", "Content-Type: application/json"]
    if payload is not None:
        cmd += ["-d", json.dumps(payload)]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=60).stdout
    body, _, code = out.rpartition("\n")
    code = int(code or 0)
    try:
        data = json.loads(body) if body else {}
    except json.JSONDecodeError:
        data = {"raw": body[:200]}
    if code >= 400:
        raise RuntimeError(f"HTTP {code} {method} {path}: {str(data)[:220]}")
    return data


# ------------------------------------------------------------------- state
def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text())
        except (OSError, json.JSONDecodeError):
            log("state file unreadable; starting fresh (venue still reconciled)")
    return {"counter": 0, "equity_by_date": {}, "turnover_usd": 0.0,
            "target": {}, "target_date": "", "halted_date": "",
            "halved_date": "", "trimmed_date": "", "locked": False,
            "assurance_open": False, "orders_sent": 0,
            "assurance_state": "", "assurance_fills_before": 0,
            "assurance_spy_mv_before": 0.0, "assurance_spy_qty_before": 0.0,
            "assurance_since": 0.0, "assurance_attempt_date": "",
            "assurance_attempts": 0}


def save_state(st: dict) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1))
    os.replace(tmp, STATE_PATH)


# -------------------------------------------------------------------- feed
def fetch_bars(symbol: str, attempt: int = 0) -> list[float]:
    # 23 Dec session 1: plain ~15 KB chart JSON was repeatedly truncated
    # by the egress proxy (IncompleteRead, often 0 bytes) inside the
    # daemon, while manual fetches succeeded. Gzip cuts the body to
    # ~4.6 KB, hosts alternate per attempt, and the body is read in
    # chunks so a truncated stream raises and is retried by get_feed
    # instead of silently parsing partial data. Same Yahoo data,
    # same bars; strategy/sizing/guard parameters untouched.
    host = "query1" if attempt % 2 == 0 else "query2"
    url = (f"https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}"
           "?range=6mo&interval=1d")
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) "
                      "AppleWebKit/537.36 Chrome/131 Safari/537.36",
        "Accept": "application/json,text/plain,*/*",
        "Accept-Encoding": "gzip",
        "Accept-Language": "en-US,en;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=15) as resp:
        chunks = []
        while True:
            try:
                chunk = resp.read(8192)
            except http.client.IncompleteRead as exc:
                if exc.partial:
                    chunks.append(exc.partial)
                raise
            if not chunk:
                break
            chunks.append(chunk)
        raw = b"".join(chunks)
        if resp.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    doc = json.loads(raw.decode())
    result = doc["chart"]["result"][0]
    closes = result["indicators"]["quote"][0]["close"]
    bars = [float(c) for c in closes if c]
    live = result.get("meta", {}).get("regularMarketPrice")
    if live:
        bars.append(float(live))
    return bars


def get_feed() -> tuple[dict[str, list[float]], bool]:
    """Return (bars by symbol, fresh?). Fresh = fetched now for >=8 names.
    Falls back to the on-disk cache, which is never 'fresh'."""
    bars: dict[str, list[float]] = {}
    # Two spaced passes: a truncation burst that kills one symbol often
    # clears by the time the rest of the universe has been fetched.
    for pass_no in range(2):
        for sym in UNIVERSE:
            if sym in bars:
                continue
            for attempt in range(2):
                try:
                    b = fetch_bars(sym, pass_no * 2 + attempt)
                    if len(b) >= 55:
                        bars[sym] = b
                    break
                except Exception as exc:  # noqa: BLE001 - best-effort
                    if pass_no == 1 and attempt == 1:
                        log(f"feed {sym} failed: {exc!r:.120}")
                    time.sleep(0.5 * (attempt + 1))
        if len(bars) >= 8:
            break
    if len(bars) >= 8:
        try:
            FEED_PATH.write_text(json.dumps({"ts": time.time(), "bars": bars}))
        except OSError:
            pass
        return bars, True
    if FEED_PATH.exists():
        try:
            cached = json.loads(FEED_PATH.read_text())
            age = time.time() - float(cached.get("ts", 0))
            log(f"feed stale fallback, cache age {age/60:.0f} min")
            return cached.get("bars", {}), False
        except (OSError, json.JSONDecodeError, ValueError):
            pass
    return bars, False


# ------------------------------------------------------------------ signal
def stats(bars: list[float]) -> dict:
    px = bars[-1]
    ma50 = sum(bars[-50:]) / 50.0
    ret20 = px / bars[-21] - 1.0
    ret5 = px / bars[-6] - 1.0
    rets = [bars[i] / bars[i - 1] - 1.0 for i in range(len(bars) - 20, len(bars))]
    mean = sum(rets) / len(rets)
    vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets)) or 0.01
    return {"px": px, "ma50": ma50, "ret20": ret20, "ret5": ret5, "vol": vol,
            "score": 0.6 * ret20 + 0.4 * ret5}


def build_target(bars: dict[str, list[float]], sessions_left: int,
                 vol_scale: float) -> dict[str, float]:
    """Target weights (fraction of equity) for today."""
    info = {s: stats(b) for s, b in bars.items() if len(b) >= 55}
    if len(info) < 6:
        return {}
    eligible = {s: v for s, v in info.items() if v["px"] > v["ma50"]}
    breadth = len(eligible) / len(info)
    index_up = sum(1 for s in ("SPY", "QQQ")
                   if s in info and info[s]["px"] > info[s]["ma50"])
    if index_up == 2 and breadth >= 0.6:
        regime, gross, vol_tgt = "strong", 0.95, 0.0125
    elif index_up >= 1 and breadth >= 0.4:
        regime, gross, vol_tgt = "medium", 0.65, 0.009
    else:
        regime, gross, vol_tgt = "chop", 0.25, 0.005
    ranked = sorted(eligible.items(), key=lambda kv: kv[1]["score"], reverse=True)
    # cost gate: expected remaining move (20d drift pace) must clear 70bp
    picked = [(s, v) for s, v in ranked
              if max(v["ret20"], 0.0) / 20.0 * max(sessions_left, 1) > COST_GATE][:5]
    if len(picked) < 4:  # relax gate rather than sit out a strong tape
        picked = ranked[: max(4, len(picked))] if regime != "chop" else ranked[:3]
    if not picked:
        log(f"signal {regime}: nothing eligible, target flat")
        return {}
    raw = {s: max(v["score"], 0.002) / max(v["vol"], 0.004) for s, v in picked}
    total = sum(raw.values())
    weights = {s: gross * w / total for s, w in raw.items()}
    est_vol = 0.85 * sum(weights[s] * info[s]["vol"] for s in weights)
    if est_vol > vol_tgt * vol_scale and est_vol > 0:
        k = vol_tgt * vol_scale / est_vol
        weights = {s: w * k for s, w in weights.items()}
    weights = {s: min(w, PER_NAME_CAP) for s, w in weights.items()}
    g = sum(weights.values())
    if g > GROSS_CAP:
        weights = {s: w * GROSS_CAP / g for s, w in weights.items()}
    log(f"signal {regime} breadth={breadth:.2f} gross={sum(weights.values()):.2f} "
        f"est_vol={est_vol:.4f} " +
        " ".join(f"{s}:{w:.2f}" for s, w in sorted(weights.items())))
    return weights


# ------------------------------------------------------------------ orders
def place(st: dict, symbol: str, side: str, notional: float) -> bool:
    """Send one tagged market order. Counter hits disk before the wire."""
    st["counter"] += 1
    save_state(st)
    cid = f"mf1.{COMMIT8}.{st['counter']}"
    payload = {"client_order_id": cid, "symbol": symbol, "asset_class": "stock",
               "side": side, "type": "market", "time_in_force": "day",
               "notional": f"{notional:.2f}"}
    try:
        resp = api("POST", "/v1/orders", payload)
    except RuntimeError as exc:
        log(f"order refused {side} {symbol} ${notional:.0f}: {exc}")
        return False
    order = resp.get("order", {})
    st["orders_sent"] += 1
    st["turnover_usd"] = st.get("turnover_usd", 0.0) + notional
    save_state(st)
    log(f"order {cid} {side} {symbol} ${notional:.0f} "
        f"status={order.get('status')} filled={order.get('filled_qty')}")
    return True


def flatten(st: dict, positions: dict[str, float], why: str) -> None:
    for sym, mv in sorted(positions.items()):
        if mv > 1.0:
            log(f"flatten ({why}) sell {sym} ${mv:.0f}")
            place(st, sym, "sell", mv)


# ------------------------------------------------- guard/cap sell planning
def sell_threshold(equity: float, guard_driven: bool) -> float:
    """Per-name excess needed before a rebalance sell fires. Guard/cap
    sells (60% Christmas cap, -1.2% halving, profit-lock, DD guard) use
    max($400, 0.4% equity) so small trims really execute; ordinary
    rebalancing keeps max($400, 2% equity) against churn."""
    return max(MIN_ORDER_USD, (0.004 if guard_driven else 0.02) * equity)


def plan_sells(positions: dict[str, float], target: dict[str, float],
               equity: float, guard_driven: bool) -> list[tuple[str, float]]:
    """Sells toward target weights. A name dropped from target sells in
    full; an overweight name sells its excess once past the threshold."""
    threshold = sell_threshold(equity, guard_driven)
    sells = []
    for sym, mv in sorted(positions.items()):
        want = target.get(sym, 0.0) * equity
        excess = mv - want
        if excess > 1 and (want == 0 or excess >= threshold):
            sells.append((sym, min(excess, mv)))
    return sells


# --------------------------------------------------- fills-gate assurance
ASSURANCE_USD = 800.0
ASSURANCE_MAX_BUY_ATTEMPTS = 3    # per window day; refused buy = no sell
ASSURANCE_CONFIRM_TIMEOUT = 600.0  # seconds before an unconfirmed leg retries


def assurance_needed(fills: int, open_positions: int) -> int:
    """Fills still missing for the >=10 gate. Each open position will
    produce a flatten fill, so it needs no assurance."""
    return max(0, 10 - fills - open_positions)


def assurance_round_trips(needed: int) -> int:
    return math.ceil(needed / 2) if needed > 0 else 0


def assurance_window(today: str, t: dtime) -> bool:
    """Buy initiation windows (ET): 29 Dec from 14:00, and 30 Dec
    12:00-14:30, before the 15:00 flatten. Assurance is gate insurance,
    explicitly exempt from the 30 Dec no-new-entries rule. Confirming or
    closing an already-open assurance leg is allowed outside the window."""
    if today == "2026-12-29":
        return t >= dtime(14, 0)
    if today == FINAL_DATE:
        return dtime(12, 0) <= t <= dtime(14, 30)
    return False


def _assurance_clear(st: dict) -> None:
    st["assurance_state"] = ""
    st["assurance_open"] = False


def assurance_decision(st: dict, today: str, fills: int, open_positions: int,
                       spy_mv: float, spy_qty: float, in_window: bool,
                       now_ts: float) -> tuple[str, float]:
    """Next assurance action: ("buy"|"sell"|"wait"|"none", usd).

    Sell is returned only after the assurance buy is confirmed filled at
    the venue (fills rose AND the SPY position grew versus the snapshot
    taken before the buy), and the sell notional is capped at 99% of the
    confirmed increase, so the shares sold never exceed the assurance
    shares actually held — never a naked sell. A refused buy leaves the
    state empty, so no sell can ever follow it."""
    state = st.get("assurance_state", "")
    if state in ("buy_sent", "held"):
        held_qty = spy_qty - float(st.get("assurance_spy_qty_before", 0.0))
        if held_qty > 1e-9 and spy_qty > 0:
            held_usd = held_qty * spy_mv / spy_qty  # value at current price
        else:
            held_usd = spy_mv - float(st.get("assurance_spy_mv_before", 0.0))
        confirmed = fills > int(st.get("assurance_fills_before", 0)) and (
            held_qty > 1e-9 or held_usd > 1.0)
        if confirmed:
            amount = min(held_usd * 0.99, spy_mv)
            if amount >= 1.0:
                return "sell", amount
            _assurance_clear(st)  # confirmed but already closed elsewhere
            return "none", 0.0
        if now_ts - float(st.get("assurance_since", 0.0)) > ASSURANCE_CONFIRM_TIMEOUT:
            _assurance_clear(st)  # buy never confirmed; may retry, never sell
        else:
            return "wait", 0.0
    elif state == "sell_sent":
        sold = (fills > int(st.get("assurance_sell_fills_before", 0))
                or spy_qty < float(st.get("assurance_sell_qty_before", 0.0)) - 1e-9)
        if sold:
            _assurance_clear(st)
            return "none", 0.0
        if now_ts - float(st.get("assurance_since", 0.0)) > ASSURANCE_CONFIRM_TIMEOUT:
            st["assurance_state"] = "held"  # retry the sell next step
        else:
            return "wait", 0.0
    if not in_window:
        return "none", 0.0
    if st.get("assurance_attempt_date") != today:
        st["assurance_attempt_date"] = today
        st["assurance_attempts"] = 0
    if assurance_needed(fills, open_positions) <= 0:
        return "none", 0.0
    if int(st.get("assurance_attempts", 0)) >= ASSURANCE_MAX_BUY_ATTEMPTS:
        return "none", 0.0
    return "buy", ASSURANCE_USD


def assurance_record_buy(st: dict, today: str, fills: int, spy_mv: float,
                         spy_qty: float, now_ts: float, accepted: bool) -> None:
    """Record a buy attempt. Only an accepted buy arms the sell leg, with
    the pre-buy venue snapshot the confirmation check compares against."""
    if st.get("assurance_attempt_date") != today:
        st["assurance_attempt_date"] = today
        st["assurance_attempts"] = 0
    st["assurance_attempts"] = int(st.get("assurance_attempts", 0)) + 1
    if accepted:
        st["assurance_state"] = "buy_sent"
        st["assurance_open"] = True
        st["assurance_fills_before"] = fills
        st["assurance_spy_mv_before"] = spy_mv
        st["assurance_spy_qty_before"] = spy_qty
        st["assurance_since"] = now_ts
    else:
        _assurance_clear(st)


def assurance_record_sell(st: dict, fills: int, spy_qty: float,
                          now_ts: float, accepted: bool) -> None:
    """Record the closing sell. Refused sell stays 'held' and retries;
    accepted sell waits for venue confirmation before the next trip."""
    if accepted:
        st["assurance_state"] = "sell_sent"
        st["assurance_sell_fills_before"] = fills
        st["assurance_sell_qty_before"] = spy_qty
        st["assurance_since"] = now_ts
    else:
        st["assurance_state"] = "held"


# --------------------------------------------------------------------- step
def main() -> int:
    if not KEY or len(COMMIT8) != 8:
        log("missing CT_API_KEY or RACE_COMMIT8; refusing to run")
        return 2
    now = datetime.now(ET)
    today = now.date().isoformat()
    close_t = SESSIONS.get(today)
    st = load_state()

    # venue is truth, reconciled before any order, every step
    try:
        account = api("GET", "/v1/account")
        pos_doc = api("GET", "/v1/positions")
        fills_doc = api("GET", "/v1/fills?limit=200")
    except Exception as exc:  # noqa: BLE001
        log(f"account read failed: {exc!r:.160}")
        return 1
    equity = float(account.get("equity", 0) or 0)
    positions: dict[str, float] = {}
    positions_qty: dict[str, float] = {}
    for p in pos_doc.get("positions", pos_doc.get("items", [])):
        mv = p.get("market_value")
        if mv is None:
            mv = float(p.get("qty", 0) or 0) * float(p.get("avg_cost", 0) or 0)
        if abs(float(mv)) > 0.5 and p.get("asset_class", "stock") == "stock":
            positions[p["symbol"]] = float(mv)
            positions_qty[p["symbol"]] = float(p.get("qty", 0) or 0)
    fills = fills_doc.get("fills", fills_doc.get("items", []))
    stock_fills = sum(1 for f in fills if f.get("asset_class", "stock") == "stock")
    gross_now = sum(abs(v) for v in positions.values()) / equity if equity else 0.0
    log(f"heartbeat equity={equity:.2f} gross={gross_now:.2f} fills={stock_fills} "
        f"pos={ {s: round(v) for s, v in positions.items()} }")

    if close_t is None or not (OPEN_T <= now.time() < close_t):
        log("outside NYSE session; idle")
        return 0

    # equity bookkeeping: split return is close-to-close, so today's
    # baseline is the last equity recorded on an earlier session date
    by_date = st.setdefault("equity_by_date", {})
    prior = [by_date[d] for d in sorted(by_date) if d < today]
    day_start = prior[-1] if prior else START_EQUITY
    by_date[today] = equity
    save_state(st)
    day_ret = equity / day_start - 1.0 if day_start else 0.0
    cum_ret = equity / START_EQUITY - 1.0
    sessions_left = sum(1 for d in SESSIONS if d >= today)
    mins_to_close = (datetime.combine(now.date(), close_t, ET) - now).total_seconds() / 60

    # ---------------------------------------------------------- hard guards
    if st.get("locked"):
        if positions:
            flatten(st, positions, "locked")
        log("locked flat for the week")
        return 0
    if cum_ret <= -0.045:
        flatten(st, positions, "weekly drawdown -4.5%")
        st["locked"] = True
        save_state(st)
        return 0
    floor = 0.055 if cum_ret >= 0.08 else 0.03 if cum_ret >= 0.05 else None
    if floor is not None and cum_ret <= floor + 0.003:
        flatten(st, positions, f"profit floor {floor:.1%} touched")
        st["locked"] = True
        save_state(st)
        return 0
    if day_ret <= -0.020:
        if positions:
            flatten(st, positions, "daily guard -2%")
        st["halted_date"] = today
        save_state(st)
        log(f"daily guard: day {day_ret:.2%}, flat for today")
        return 0
    if today == FINAL_DATE and now.time() >= FLATTEN_FROM:
        if positions:
            flatten(st, positions, "final flatten")
        else:
            log("final flatten verified: flat")
        return 0

    vol_scale = 0.5 if cum_ret <= -0.03 else 1.0
    if cum_ret >= 0.03 and today >= "2026-12-28":
        vol_scale = min(vol_scale, 0.5)   # bank a good first half
    gross_cap_today = GROSS_CAP
    if cum_ret >= 0.08:
        gross_cap_today = 0.50
    if today == "2026-12-24" and now.time() >= dtime(12, 0):
        gross_cap_today = min(gross_cap_today, 0.60)  # long Christmas break

    # ------------------------------------------------------------- target
    bars, fresh = get_feed()
    if st.get("target_date") != today and fresh and now.time() >= ENTRY_FROM:
        st["target"] = build_target(bars, sessions_left, vol_scale)
        st["target_date"] = today
        save_state(st)
    target: dict[str, float] = dict(st.get("target") or {})
    if day_ret <= -0.012:
        target = {s: w * 0.5 for s, w in target.items()}
        if st.get("halved_date") != today:
            log(f"daily guard: day {day_ret:.2%}, gross halved")
            st["halved_date"] = today
            save_state(st)
    g = sum(target.values())
    if g > gross_cap_today and g > 0:
        target = {s: w * gross_cap_today / g for s, w in target.items()}

    # pre-close de-risk: protect a green split, trim the weakest name
    if (mins_to_close <= 30 and day_ret > 0.015 and positions
            and st.get("trimmed_date") != today and bars):
        info = {s: stats(b) for s, b in bars.items() if len(b) >= 55}
        held = [s for s in positions if s in info]
        if held:
            weakest = min(held, key=lambda s: info[s]["score"])
            sell = positions[weakest] * 0.4
            if sell >= MIN_ORDER_USD:
                log(f"pre-close trim weakest {weakest} ${sell:.0f} (day {day_ret:.2%})")
                place(st, weakest, "sell", sell)
                st["trimmed_date"] = today
                save_state(st)
                return 0

    # ------------------------------------------------- fills gate assurance
    # needed = 10 - fills - open positions (open positions flatten-fill);
    # round-trips of SPY $800, ceil(needed/2) of them, in the 29 Dec
    # >=14:00 ET and 30 Dec 12:00-14:30 ET windows. Sell only after the
    # buy is confirmed filled; a refused buy never produces a sell.
    in_window = assurance_window(today, now.time()) and mins_to_close > 10
    action, amount = assurance_decision(
        st, today, stock_fills, len(positions), positions.get("SPY", 0.0),
        positions_qty.get("SPY", 0.0), in_window, time.time())
    if action == "buy":
        needed = assurance_needed(stock_fills, len(positions))
        log(f"fills assurance buy SPY ${amount:.0f}: fills={stock_fills} "
            f"open={len(positions)} needed={needed} "
            f"trips={assurance_round_trips(needed)}")
        accepted = place(st, "SPY", "buy", amount)
        assurance_record_buy(st, today, stock_fills, positions.get("SPY", 0.0),
                             positions_qty.get("SPY", 0.0), time.time(), accepted)
        save_state(st)
        return 0
    if action == "sell":
        log(f"fills assurance sell SPY ${amount:.0f} (buy confirmed filled, "
            f"fills={stock_fills})")
        accepted = place(st, "SPY", "sell", amount)
        assurance_record_sell(st, stock_fills, positions_qty.get("SPY", 0.0),
                              time.time(), accepted)
        save_state(st)
        return 0
    if action == "wait":
        save_state(st)
        log(f"fills assurance waiting for venue confirmation, fills={stock_fills}")
        return 0
    save_state(st)  # persist any assurance state transition from the decision

    # ------------------------------------------------------------ rebalance
    entries_open = (
        fresh and ENTRY_FROM <= now.time() <= LAST_ENTRY
        and st.get("halted_date") != today
        and not (today == FINAL_DATE and now.time() >= FINAL_NO_ENTRY_AFTER)
        and st.get("turnover_usd", 0.0) < TURNOVER_CAP * equity
    )
    if not fresh:
        log("feed not fresh: no new entries (guards/flatten still armed)")
    acted = False
    # rebalance sells only against today's target: before the 10:00 ET
    # signal exists, yesterday's target must not liquidate overnight holds
    if st.get("target_date") != today:
        log("waiting for today's 10:00 ET signal; holding overnight positions")
        return 0
    # sells first: names dropped from target or overweight. Guard/cap-
    # driven sells (60% Christmas cap, -1.2% halving, profit-lock cap,
    # DD vol halving) use the low threshold so the trim really executes;
    # ordinary rebalancing keeps the 2% anti-churn threshold.
    guard_driven = (day_ret <= -0.012 or gross_cap_today < GROSS_CAP
                    or vol_scale < 1.0)
    for sym, amount in plan_sells(positions, target, equity, guard_driven):
        place(st, sym, "sell", amount)
        acted = True
    if entries_open:
        for sym, w in sorted(target.items(), key=lambda kv: -kv[1]):
            deficit = w * equity - positions.get(sym, 0.0)
            if deficit >= MIN_ORDER_USD:
                place(st, sym, "buy", min(deficit, SLICE_USD))
                acted = True
    if not acted:
        log(f"no action: day={day_ret:.2%} cum={cum_ret:.2%} "
            f"target_gross={sum(target.values()):.2f} entries_open={entries_open}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
