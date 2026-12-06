#!/usr/bin/env python3
# BTC Ledger bot: Bang Andri's SMC method on m15, adapted to BTC-quoted
# 15-minute candles (ETH / SOL / RAY against BTC, no volume available).
#
# The method (SMC, adopted 30 Nov 2026; timeframe m15 on Andri's order
# "zona di m5 terlalu pendek"):
#   - read market structure left to right: HH, HL, LH, LL; at least 3
#     valid structures before any setup counts;
#   - a displacement is a BOS/CHOCH: a 15m close clearing the last swing
#     by >= 0.05%, and FRESH (the previous candle had not already closed
#     beyond that swing);
#   - the order block is the last 2 candles (1 bearish + 1 bullish) before
#     the displacement candle, wick tip to wick tip; when the 2 candles
#     are unbalanced in body/wick, the FVG left by the displacement is the
#     entry zone instead (bullish FVG: previous high < next low, and the
#     gap must be >= 0.02% of price; confirmed only once the candle after
#     the displacement closes);
#   - SL 0.1% beyond the last swing near the zone (SL must sit OUTSIDE
#     the zone); TP always from the OPPOSING order block, never from the
#     FVG (Andri 30 Nov 2026 ~03:37 WIB); Rasio >= 1 from the zone middle
#     to the TP middle;
#   - a zone is invalid once one 15m candle CLOSES outside it (a wick
#     without a close is a sweep, not a break); an FVG is void once a
#     candle closes outside it; a displacement that runs straight into
#     the TP zone leaves no entry;
#   - a signal is born MENUNGGU: it only becomes a position when price
#     retraces INTO the zone (close inside the zone); only the most
#     recent displacement counts, an older opposite-direction setup is
#     stale;
#   - early exit (Andri 2 Dec 2026 ~18:44 WIB): a running position exits
#     on a 15m close forming an opposite-direction BOS (displacement
#     >= 0.05%, fresh break), exit at the BOS close. A broken entry zone
#     alone does NOT exit a running position.
#
# This bot can only go long an asset against BTC (there is no short
# selling in the ledger): a bullish SMC setup buys the asset with BTC, a
# bearish setup means stay in BTC / sell what is held. Position sizing is
# partial (30% of total holdings, 40% when Rasio >= 2) so one bad trade
# cannot crater the drawdown multiplier; never all-in on one signal.
#
# The bot mirrors the replay ledger exactly (integer pBTC math) so it
# knows its BTC balance, positions, pending fills and total holdings E at
# every decision, and never issues an order the replay would reject.
# Deterministic: no randomness, no time, no network, stdlib only.
# Protocol: agent-fun/btc-ledger/v1, one JSON line in per candle, one
# JSON decision out, flushed at once, until stdin closes.

import json
import sys

STEP_MS = 15 * 60_000
PBTC = 10 ** 12
FEE_BPS = 30
BPS = 10_000

MIN_SWINGS = 3          # at least 3 valid structures (HH/HL/LH/LL)
DISP_NUM = 10005        # displacement >= 0.05%: close*10000 vs swing*10005
DISP_DEN = 10_000
FVG_MIN_NUM = 2         # FVG width >= 0.02% of price: gap*10000 >= close*2
MAX_SETUP_AGE = 96      # candles (24h): older setups are stale
BUY_PCT = 20            # % of total holdings on a valid setup
BUY_PCT_STRONG = 30     # % when Rasio >= 2
STRONG_RASIO = 2.0
# Sizing is the minimum that still matters (20% is the ledger's floor):
# the score is final BTC times (1 - worst drawdown), so a trade whose
# net gain is smaller than its interim dip costs score. The opposing OB
# sits close (TP gains are ~0.5-1% on the position, fees 0.6% round
# trip), so a 30-40% position's dip outweighs its gain; 20% keeps the
# drawdown multiplier small while the entry still counts as a trade.
NEAR_BPS = 0            # entry tolerance above the zone top: 0. A close
# above the zone top never counts — the practice window showed near-zone
# entries (0.35% tolerance) lose: the fill lands above the zone, so the
# realised reward to the opposing OB shrinks while the risk to the SL
# stays, and the 0.6% round-trip fee eats the rest (6 round trips,
# score 0.9752 vs 0.9892 strict). The method's own flip is the zone
# MIDPOINT, so entries must be deep in the zone (see DEPTH below), not
# hovering above its top.
DEPTH_NUM = 3           # entry depth: the close must sit in the lower
DEPTH_DEN = 4           # 3/4 of the zone (frac <= 0.75 from the bottom).
# The two strict in-zone entries on the practice window sat at 0.58
# (won) and 0.84 (lost -1.67%): the shallow one paid the worst realised
# R:R in the setup. The midpoint flip (frac <= 0.5) is too strict for
# 15m closes — it produced zero trades, and zero trades takes no prize
# — so 3/4 is the compromise: deep enough for a real retracement,
# reachable on 15m closes.
SELL_PCT = 100          # exits close the whole position
HOLD = {"action": "hold"}


def after_fee(x):
    return (x * (BPS - FEE_BPS)) // BPS


def value(qty, price):
    return (qty * price) // PBTC


# ---------------------------------------------------------------- swings

def find_swings(candles, left=2, right=2):
    """Pivot swings, time-ordered. Nearby same-kind pivots (<=2 candles
    apart) merge keeping the most extreme; distinct swings further apart
    stay separate structure points."""
    raw = []
    n = len(candles)
    for i in range(left, n - right):
        win_h = [candles[j]["h"] for j in range(i - left, i + right + 1)]
        win_l = [candles[j]["l"] for j in range(i - left, i + right + 1)]
        h, l = candles[i]["h"], candles[i]["l"]
        if h == max(win_h) and h > candles[i - 1]["h"] and h >= candles[i + 1]["h"]:
            raw.append({"i": i, "kind": "H", "price": h})
        if l == min(win_l) and l < candles[i - 1]["l"] and l <= candles[i + 1]["l"]:
            raw.append({"i": i, "kind": "L", "price": l})
    out = []
    for s in raw:
        if out and out[-1]["kind"] == s["kind"] and s["i"] - out[-1]["i"] <= 2:
            if s["kind"] == "H" and s["price"] > out[-1]["price"]:
                out[-1] = s
            elif s["kind"] == "L" and s["price"] < out[-1]["price"]:
                out[-1] = s
        else:
            out.append(s)
    return out


def classify_structure(swings):
    last_h = last_l = None
    for s in swings:
        if s["kind"] == "H":
            s["label"] = "HH" if (last_h is None or s["price"] > last_h) else "LH"
            last_h = s["price"]
        else:
            s["label"] = "LL" if (last_l is None or s["price"] < last_l) else "HL"
            last_l = s["price"]
    return swings


def last_swing_before(swings, idx, kind):
    cands = [s for s in swings if s["i"] < idx and s["kind"] == kind]
    return cands[-1] if cands else None


def clears_up(close, swing):
    return close * DISP_DEN > swing * DISP_NUM


def clears_down(close, swing):
    return close * DISP_DEN < swing * (2 * DISP_DEN - DISP_NUM)


# ------------------------------------------------------------- detectors

def _tp_zone_long(candles, swings, i, ob_hi, prev_h):
    tp_cands = [s for s in swings if s["i"] < i and s["kind"] == "H"
                and s["price"] > ob_hi and s["i"] != prev_h["i"]]
    if not tp_cands:
        return None
    hh = [s for s in tp_cands if s.get("label") == "HH"]
    tp_swing = hh[-1] if hh else max(tp_cands, key=lambda s: s["price"])
    j = tp_swing["i"]
    tp_lo = min(candles[j]["c"], candles[j + 1]["c"])
    tp_hi = max(candles[j]["h"], candles[j + 1]["h"])
    return tp_lo, tp_hi, (tp_lo + tp_hi) / 2.0


def _tp_zone_short(candles, swings, i, ob_lo, prev_l):
    tp_cands = [s for s in swings if s["i"] < i and s["kind"] == "L"
                and s["price"] < ob_lo and s["i"] != prev_l["i"]]
    if not tp_cands:
        return None
    ll = [s for s in tp_cands if s.get("label") == "LL"]
    tp_swing = ll[-1] if ll else min(tp_cands, key=lambda s: s["price"])
    j = tp_swing["i"]
    tp_hi = max(candles[j]["c"], candles[j + 1]["c"])
    tp_lo = min(candles[j]["l"], candles[j + 1]["l"])
    return tp_lo, tp_hi, (tp_lo + tp_hi) / 2.0


def detect_long(candles, swings, asof_idx):
    """Most recent bullish displacement -> Long OB setup (valid or not)."""
    for i in range(asof_idx, 1, -1):
        prev_h = last_swing_before(swings, i, "H")
        if prev_h is None:
            continue
        if clears_up(candles[i]["c"], prev_h["price"]):
            if clears_up(candles[i - 1]["c"], prev_h["price"]):
                continue  # follow-through, not a fresh displacement
            ob_lo = min(candles[i - 2]["l"], candles[i - 1]["l"])
            ob_hi = max(candles[i - 2]["h"], candles[i - 1]["h"])
            mid = (ob_lo + ob_hi) / 2.0
            sl_swing = last_swing_before(swings, i - 1, "L")
            if sl_swing is None:
                return None
            sl = sl_swing["price"] * 999 // 1000  # swing - 0.1%
            tp = _tp_zone_long(candles, swings, i, ob_hi, prev_h)
            if tp is None:
                return None
            tp_lo, tp_hi, tp_mid = tp
            risk = (mid - sl) / mid
            reward = (tp_mid - mid) / mid
            rasio = reward / risk if risk > 0 else 0.0
            tp_touch = (candles[i]["h"] >= tp_lo
                        or any(c["h"] >= tp_lo for c in candles[i + 1:]))
            zone_broke = any(c["c"] < ob_lo for c in candles[i + 1:])
            return {
                "dir": "long", "entry": "ob", "bos_idx": i,
                "lo": ob_lo, "hi": ob_hi, "mid": mid, "sl": sl,
                "tp_lo": tp_lo, "tp_hi": tp_hi, "tp_mid": tp_mid,
                "rasio": rasio,
                "valid": (rasio >= 1 and sl < ob_lo
                          and not tp_touch and not zone_broke),
            }
    return None


def detect_short(candles, swings, asof_idx):
    """Most recent bearish displacement -> Short OB setup (valid or not)."""
    for i in range(asof_idx, 1, -1):
        prev_l = last_swing_before(swings, i, "L")
        if prev_l is None:
            continue
        if clears_down(candles[i]["c"], prev_l["price"]):
            if clears_down(candles[i - 1]["c"], prev_l["price"]):
                continue  # follow-through, not a fresh displacement
            ob_lo = min(candles[i - 2]["l"], candles[i - 1]["l"])
            ob_hi = max(candles[i - 2]["h"], candles[i - 1]["h"])
            mid = (ob_lo + ob_hi) / 2.0
            sl_swing = last_swing_before(swings, i - 1, "H")
            if sl_swing is None:
                return None
            sl = sl_swing["price"] * 1001 // 1000  # swing + 0.1%
            tp = _tp_zone_short(candles, swings, i, ob_lo, prev_l)
            if tp is None:
                return None
            tp_lo, tp_hi, tp_mid = tp
            risk = (sl - mid) / mid
            reward = (mid - tp_mid) / mid
            rasio = reward / risk if risk > 0 else 0.0
            tp_touch = (candles[i]["l"] <= tp_hi
                        or any(c["l"] <= tp_hi for c in candles[i + 1:]))
            zone_broke = any(c["c"] > ob_hi for c in candles[i + 1:])
            return {
                "dir": "short", "entry": "ob", "bos_idx": i,
                "lo": ob_lo, "hi": ob_hi, "mid": mid, "sl": sl,
                "tp_lo": tp_lo, "tp_hi": tp_hi, "tp_mid": tp_mid,
                "rasio": rasio,
                "valid": (rasio >= 1 and sl > ob_hi
                          and not tp_touch and not zone_broke),
            }
    return None


def detect_fvg_long(candles, swings, asof_idx):
    """Most recent bullish displacement that left an FVG -> Long FVG setup.
    Confirmed only once the candle AFTER the displacement closes."""
    for i in range(asof_idx, 1, -1):
        prev_h = last_swing_before(swings, i, "H")
        if prev_h is None:
            continue
        if clears_up(candles[i]["c"], prev_h["price"]):
            if clears_up(candles[i - 1]["c"], prev_h["price"]):
                continue
            if i + 1 > asof_idx:
                continue
            fvg_lo = candles[i - 1]["h"]
            fvg_hi = candles[i + 1]["l"]
            if fvg_hi <= fvg_lo:
                continue
            if (fvg_hi - fvg_lo) * DISP_DEN < candles[i]["c"] * FVG_MIN_NUM:
                continue
            mid = (fvg_lo + fvg_hi) / 2.0
            sl_swing = last_swing_before(swings, i - 1, "L")
            if sl_swing is None:
                continue
            sl = sl_swing["price"] * 999 // 1000
            tp = _tp_zone_long(candles, swings, i, fvg_hi, prev_h)
            if tp is None:
                continue
            tp_lo, tp_hi, tp_mid = tp
            risk = (mid - sl) / mid
            reward = (tp_mid - mid) / mid
            rasio = reward / risk if risk > 0 else 0.0
            tp_touch = (candles[i]["h"] >= tp_lo
                        or any(c["h"] >= tp_lo for c in candles[i + 1:]))
            fvg_void = any(c["c"] < fvg_lo for c in candles[i + 1:])
            return {
                "dir": "long", "entry": "fvg", "bos_idx": i,
                "lo": fvg_lo, "hi": fvg_hi, "mid": mid, "sl": sl,
                "tp_lo": tp_lo, "tp_hi": tp_hi, "tp_mid": tp_mid,
                "rasio": rasio,
                "valid": (rasio >= 1 and sl < fvg_lo
                          and not tp_touch and not fvg_void),
            }
    return None


def detect_fvg_short(candles, swings, asof_idx):
    """Most recent bearish displacement that left an FVG -> Short FVG setup."""
    for i in range(asof_idx, 1, -1):
        prev_l = last_swing_before(swings, i, "L")
        if prev_l is None:
            continue
        if clears_down(candles[i]["c"], prev_l["price"]):
            if clears_down(candles[i - 1]["c"], prev_l["price"]):
                continue
            if i + 1 > asof_idx:
                continue
            fvg_hi = candles[i - 1]["l"]
            fvg_lo = candles[i + 1]["h"]
            if fvg_hi <= fvg_lo:
                continue
            if (fvg_hi - fvg_lo) * DISP_DEN < candles[i]["c"] * FVG_MIN_NUM:
                continue
            mid = (fvg_lo + fvg_hi) / 2.0
            sl_swing = last_swing_before(swings, i - 1, "H")
            if sl_swing is None:
                continue
            sl = sl_swing["price"] * 1001 // 1000
            tp = _tp_zone_short(candles, swings, i, fvg_lo, prev_l)
            if tp is None:
                continue
            tp_lo, tp_hi, tp_mid = tp
            risk = (sl - mid) / mid
            reward = (mid - tp_mid) / mid
            rasio = reward / risk if risk > 0 else 0.0
            tp_touch = (candles[i]["l"] <= tp_hi
                        or any(c["l"] <= tp_hi for c in candles[i + 1:]))
            fvg_void = any(c["c"] > fvg_hi for c in candles[i + 1:])
            return {
                "dir": "short", "entry": "fvg", "bos_idx": i,
                "lo": fvg_lo, "hi": fvg_hi, "mid": mid, "sl": sl,
                "tp_lo": tp_lo, "tp_hi": tp_hi, "tp_mid": tp_mid,
                "rasio": rasio,
                "valid": (rasio >= 1 and sl > fvg_hi
                          and not tp_touch and not fvg_void),
            }
    return None


def detect_pair(candles):
    """Current setups for one asset: (long, short), each a setup dict or
    None. OB tried first, FVG the fallback; only the most recent
    displacement counts (an older opposite-direction setup is stale)."""
    if len(candles) < 10:
        return None, None
    swings = classify_structure(find_swings(candles))
    if len(swings) < MIN_SWINGS:
        return None, None
    asof_idx = len(candles) - 1
    long_s = detect_long(candles, swings, asof_idx)
    short_s = detect_short(candles, swings, asof_idx)
    if not (long_s and long_s["valid"]):
        fvg = detect_fvg_long(candles, swings, asof_idx)
        if fvg and fvg["valid"]:
            long_s = fvg
    if not (short_s and short_s["valid"]):
        fvg = detect_fvg_short(candles, swings, asof_idx)
        if fvg and fvg["valid"]:
            short_s = fvg
    if long_s and short_s:
        if long_s["bos_idx"] > short_s["bos_idx"]:
            short_s = None
        elif short_s["bos_idx"] > long_s["bos_idx"]:
            long_s = None
    return long_s, short_s


def fresh_bos(candles, swings, idx, direction):
    """Did candle idx itself close a FRESH displacement BOS in the given
    direction? (direction 'bearish' breaks the last swing low down,
    'bullish' breaks the last swing high up, both by >= 0.05%.)"""
    if idx < 1:
        return False
    if direction == "bearish":
        prev_l = last_swing_before(swings, idx, "L")
        if prev_l is None:
            return False
        return (clears_down(candles[idx]["c"], prev_l["price"])
                and not clears_down(candles[idx - 1]["c"], prev_l["price"]))
    prev_h = last_swing_before(swings, idx, "H")
    if prev_h is None:
        return False
    return (clears_up(candles[idx]["c"], prev_h["price"])
            and not clears_up(candles[idx - 1]["c"], prev_h["price"]))


# ------------------------------------------------------------- market filter

def market_dump(assets):
    """Market-direction filter (Andri 1 Dec 2026): a dump blocks Longs.
    Here in BTC-quoted terms: at least 2 of the 3 assets' last close
    below their previous trading day's (07:00 WIB = 00:00 UTC) low.
    Inactive while a previous day is not nearly complete (>= 80 of 96
    candles) — the filter only removes setups, never creates one."""
    below = 0
    counted = 0
    for a in assets.values():
        candles = a["candles"]
        if len(candles) < 96 + 80:
            continue
        # previous trading day: the 96 candles ending 96 steps ago
        prev = candles[-192:-96] if len(candles) >= 192 else candles[:-96]
        if len(prev) < 80:
            continue
        counted += 1
        pdl = min(c["l"] for c in prev)
        if candles[-1]["c"] < pdl:
            below += 1
    return counted >= 2 and below >= 2


# ------------------------------------------------------------------- bot

class Bot:
    def __init__(self):
        self.btc = PBTC
        self.assets = {}

    def asset_state(self, asset):
        return self.assets.setdefault(asset, {
            "candles": [], "qty": 0, "latest": None,
            "pending": None,  # {"side","amount","t","pos"} or None
            "pos": None,      # {sl, tp_lo, entry_idx}
        })

    def equity(self):
        e = self.btc
        for a in self.assets.values():
            if a["qty"] > 0 and a["latest"] is not None:
                e += value(a["qty"], a["latest"])
        return e

    def waiting_buys(self):
        return sum(a["pending"]["amount"] for a in self.assets.values()
                   if a["pending"] is not None
                   and a["pending"]["side"] == "buy")

    def apply_pending(self, st, cd):
        """Apply this asset's pending order if it filled at this candle's
        open (the very next step), or drop it as rejected (no_candle)
        when the asset skipped a step. Mirrors the replay's fill(). A
        buy that never fills leaves no position behind (clear pos, so
        the asset can enter a later setup); a sell that never fills
        restores the position it was closing (its SL/TP/BOS exits still
        apply)."""
        p = st["pending"]
        if p is None:
            return
        side, amount, pt = p["side"], p["amount"], p["t"]
        st["pending"] = None
        if cd["t"] != pt + STEP_MS:
            if side == "buy":
                st["pos"] = None
            else:
                st["pos"] = p["pos"]
            return  # no candle at the next step: rejected, nothing changes
        if side == "buy":
            q = (after_fee(amount) * PBTC) // cd["o"]
            if q == 0:
                st["pos"] = None
                return  # zero_qty at the fill: rejected, takes no BTC
            self.btc -= amount
            st["qty"] += q
        else:
            gross = value(amount, cd["o"])
            self.btc += after_fee(gross)
            st["qty"] -= amount

    def decide(self, line):
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD
        asset, t = c.get("asset"), c.get("t")
        o, h, l, k = c.get("open"), c.get("high"), c.get("low"), c.get("close")
        if not isinstance(asset, str) or type(t) is not int:
            return HOLD
        for v in (o, h, l, k):
            if not (isinstance(v, str) and v.isascii() and v.isdigit()
                    and len(v) <= 20):
                return HOLD
        cd = {"t": t, "o": int(o), "h": int(h), "l": int(l), "c": int(k)}
        st = self.asset_state(asset)
        self.apply_pending(st, cd)
        st["candles"].append(cd)
        st["latest"] = cd["c"]
        idx = len(st["candles"]) - 1

        # --- exits first: a running long leaves on TP, SL, or an
        # opposite-direction BOS close (early exit, Andri 2 Dec 2026).
        pos = st["pos"]
        if pos is not None and st["qty"] > 0 and st["pending"] is None:
            exit_now = False
            if cd["c"] >= pos["tp_lo"]:
                exit_now = True  # TP zone (opposing OB) reached
            elif cd["c"] <= pos["sl"]:
                exit_now = True  # SL: close beyond the swing + 0.1%
            else:
                swings = classify_structure(find_swings(st["candles"]))
                if (idx > pos["entry_idx"]
                        and fresh_bos(st["candles"], swings, idx, "bearish")):
                    exit_now = True  # opposing BOS: EXIT DINI
            if exit_now:
                return self._sell(st, cd, SELL_PCT)

        # --- entries: flat, nothing pending, most recent valid long
        # setup, and price retraced INTO the zone (born MENUNGGU -> live).
        if st["pos"] is None and st["qty"] == 0 and st["pending"] is None:
            long_s, _short_s = detect_pair(st["candles"])
            if (long_s is not None and long_s["valid"]
                    and idx - long_s["bos_idx"] <= MAX_SETUP_AGE
                    and long_s["lo"] <= cd["c"] <= long_s["hi"]
                    and (cd["c"] - long_s["lo"]) * DEPTH_DEN
                    <= (long_s["hi"] - long_s["lo"]) * DEPTH_NUM
                    and not market_dump(self.assets)):
                pct = BUY_PCT_STRONG if long_s["rasio"] >= STRONG_RASIO else BUY_PCT
                return self._buy(st, cd, pct, long_s, idx)
        return HOLD

    def _buy(self, st, cd, pct, setup, idx):
        e = self.equity()
        want = (e * pct) // 100
        avail = self.btc - self.waiting_buys()
        while want > avail and pct > 20:
            pct -= 10
            want = (e * pct) // 100
        if want <= 0 or want > avail:
            return HOLD
        st["pending"] = {"side": "buy", "amount": want, "t": cd["t"],
                         "pos": None}
        st["pos"] = {"sl": setup["sl"], "tp_lo": setup["tp_lo"],
                     "entry_idx": idx}
        return {"action": "buy", "pct": pct}

    def _sell(self, st, cd, pct):
        e = self.equity()
        want = (e * pct) // 100
        selling = sum(a["pending"]["amount"] for a in self.assets.values()
                      if a["pending"] is not None
                      and a["pending"]["side"] == "sell"
                      and a is st)
        left = st["qty"] - selling
        if left <= 0:
            return HOLD
        q = (want * PBTC) // cd["c"]
        if q == 0:
            return HOLD
        q = min(q, left)
        st["pending"] = {"side": "sell", "amount": q, "t": cd["t"],
                         "pos": st["pos"]}
        st["pos"] = None
        return {"action": "sell", "pct": pct}


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
