"""Liquidity Map Agent — trades sweeps of PROVEN liquidity levels only.

Idea (from live observation, XRPUSD 30-Sep): a level price has already
respected is where stops pile up. When that proven level finally gets
swept — even shallowly — and price closes back, it tends to travel to the
next pool of liquidity on the other side.

No fixed sweep-depth percentage: the level's own history decides.

  LEVEL     a MAJOR swing high/low — the extreme of the surrounding 2 hours
            on both sides (8 x 15m candles each side). Kept for 5 days.
  ZONE      the pivot candle's wick (for a low: low -> body bottom).
  RESPECTED price re-enters the zone without breaking the level and closes
            back on the level's side. Each separate visit counts once.
  SWEPT     wick through the level, close back on its side. If the level
            was respected >= MIN_RESPECTED times -> trade signal.
  BROKEN    candle CLOSES beyond the level -> level retired (accepted).
  ENTRY     close of the sweep candle.
  EXIT      a candle CLOSING back beyond the swept level (option 2, chosen
            2026-09-30). Hard stop on the exchange at the next liquidity
            level beyond the sweep (fallback: same distance again past the
            sweep extreme). Tested -Rs3,133 vs +Rs21,077 for the sweep-candle
            stop over 10 weeks; chosen deliberately -- revert if live agrees.
  TARGET    the nearest still-active opposite-side level (the next pool).
            Trade only if that pool is at least 1R away.
  EXITS     SIMPLE, as tested: SL or target only (no breakeven, trail, TP
            ladder or early-failure — those were not part of the test).

Backtest (10 weeks, 8 symbols, 75 USDT, fees, SL/target exits only):
  respected 2+ times : 165 trades, +Rs16,359 (both halves positive)
  never respected    : 287 trades, -Rs13,982
Hit rate is low (~19%): many small losses, fewer large wins.

Level memory is saved to PERSIST_DIR/liquidity_map.json so a restart keeps
every level's history. Mode: LIQMAP_MODE = live / off (default OFF since
2026-12-20: replays lose in both halves, even before fees, and it made the
SMC model worse when run alongside it -- scripts/replay/README.md).
"""
import json
import os
from datetime import datetime, timezone

from utils.logger import setup_logger
from core.strategy import Signal
from core.candle_store import CandleStore

logger = setup_logger("liquidity_map")

LIQMAP_MODE = os.getenv("LIQMAP_MODE", "off").strip().lower()
SWING = 8            # 2 hours each side on 15m = a MAJOR swing
MAX_AGE = 480        # 5 days of 15m candles
MIN_RESPECTED = 2
# 2026-10-03: minimum sweep depth past the level. The 8 losing live trades
# (30-Sep to 02-Oct) were nearly all wicks of 0.02-0.12% -- noise around the
# level, not stops actually taken. 10-week replay: sweeps < 0.30% lost
# Rs13,099 (102 trades, both halves negative); >= 0.30% made Rs9,741
# (18 trades, 50% win, both halves positive). Every cut-off 0.25-0.40% was
# positive. Railway: LIQMAP_MIN_SWEEP_PCT.
MIN_SWEEP_PCT = float(os.getenv("LIQMAP_MIN_SWEEP_PCT", "0.30"))
HISTORY = 500
_PATH = os.path.join(os.getenv("PERSIST_DIR", "/data"), "liquidity_map.json")


def _ist(ms):
    from datetime import timedelta
    return (datetime.fromtimestamp(ms / 1000, timezone.utc) + timedelta(hours=5, minutes=30)).strftime("%d-%b %I:%M %p IST")


class LiquidityMapAgent:
    def __init__(self, coindcx, store=None):
        self.store = store or CandleStore(coindcx)   # shared candle history (2026-10-02)
        self._gen, self._last_t = {}, {}
        self.cdx = coindcx
        self.levels = {}    # symbol -> [level dicts]
        self._level = {}    # symbol -> today's DailyLevel (for alert text)
        self._load()
        logger.info(f"Liquidity map mode: {LIQMAP_MODE} — {sum(len(v) for v in self.levels.values())} "
                    f"levels restored")

    # ── persistence ────────────────────────────────────────────────────
    def _load(self):
        try:
            with open(_PATH) as f:
                self.levels = json.load(f)
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.error(f"Liquidity map load failed: {e}")

    def _save(self):
        try:
            os.makedirs(os.path.dirname(_PATH), exist_ok=True)
            with open(_PATH, "w") as f:
                json.dump(self.levels, f)
        except Exception as e:
            logger.error(f"Liquidity map save failed: {e}")

    # ── history ────────────────────────────────────────────────────────
    def _rebuild(self, symbol, cs):
        """Replay history to rebuild levels exactly (no trades)."""
        self.levels[symbol] = []
        for i in range(len(cs)):
            self._step(symbol, cs[:i + 1], trade=False)
        self._save()

    # ── core: one candle ──────────────────────────────────────────────
    def _step(self, symbol, cs, trade=True):
        L = self.levels.setdefault(symbol, [])
        i = len(cs) - 1
        c = cs[i]
        j = i - SWING
        if j >= SWING:
            win = cs[j - SWING:j + SWING + 1]
            p = cs[j]
            if p["low"] == min(x["low"] for x in win):
                L.append({"k": "low", "p": p["low"], "zone": min(p["open"], p["close"]),
                          "t": p["time"], "touch": [], "inz": False})
            if p["high"] == max(x["high"] for x in win):
                L.append({"k": "high", "p": p["high"], "zone": max(p["open"], p["close"]),
                          "t": p["time"], "touch": [], "inz": False})
        L[:] = [v for v in L if c["time"] - v["t"] <= MAX_AGE * 900 * 1000]
        signal = None
        keep = []
        for v in L:
            if c["time"] - v["t"] <= SWING * 900 * 1000:
                keep.append(v); continue          # not confirmed yet
            state = "active"
            if v["k"] == "low":
                inz = v["p"] <= c["low"] <= v["zone"]
                if inz and c["close"] > v["p"] and not v["inz"]:
                    v["touch"].append(c["time"])
                v["inz"] = inz
                if c["low"] < v["p"] and c["close"] > v["p"]:
                    state = "swept"
                    if trade and signal is None and len(v["touch"]) >= MIN_RESPECTED:
                        signal = self._build(symbol, v, c, "BUY", L)
                elif c["close"] < v["p"]:
                    state = "broken"
            else:
                inz = v["zone"] <= c["high"] <= v["p"]
                if inz and c["close"] < v["p"] and not v["inz"]:
                    v["touch"].append(c["time"])
                v["inz"] = inz
                if c["high"] > v["p"] and c["close"] < v["p"]:
                    state = "swept"
                    if trade and signal is None and len(v["touch"]) >= MIN_RESPECTED:
                        signal = self._build(symbol, v, c, "SELL", L)
                elif c["close"] > v["p"]:
                    state = "broken"
            if state == "active":
                keep.append(v)
        L[:] = keep
        return signal

    def _build(self, symbol, v, c, side, L):
        e = c["close"]
        sweep = c["low"] if side == "BUY" else c["high"]
        # 2026-09-30 (option 2): invalidation is a CLOSE back beyond the swept
        # level, not a wick -- a wick through is still the hunt. The hard stop
        # (placed on the exchange for safety) sits at the next liquidity level
        # beyond the sweep; if none exists, the same distance again past the
        # sweep extreme.
        deeper = [x["p"] for x in L if x is not v and x["k"] == ("low" if side == "BUY" else "high")
                  and ((x["p"] < sweep) if side == "BUY" else (x["p"] > sweep))]
        if deeper:
            sl = max(deeper) if side == "BUY" else min(deeper)
        else:
            sl = sweep - (e - sweep) if side == "BUY" else sweep + (sweep - e)
        pools = sorted((x["p"] for x in L if x["k"] == ("high" if side == "BUY" else "low")
                        and x is not v and ((x["p"] > e) if side == "BUY" else (x["p"] < e))),
                       reverse=(side == "SELL"))
        story = (f"level {v['p']:.6g} formed {_ist(v['t'])}, respected {len(v['touch'])}x "
                 f"({', '.join(_ist(t) for t in v['touch'][-3:])}), swept {_ist(c['time'])} "
                 f"to {sweep:.6g}, closed back {e:.6g} | exit on a close "
                 f"{'below' if side == 'BUY' else 'above'} {v['p']:.6g}, hard stop {sl:.6g}")
        depth = abs(sweep - v["p"]) / v["p"] * 100
        if depth < MIN_SWEEP_PCT:
            logger.info(f"{symbol} | LIQMAP {side} skipped — {story} — sweep only {depth:.2f}% past "
                        f"the level (< {MIN_SWEEP_PCT:.2f}%): stops not genuinely taken")
            return None
        if not pools:
            logger.info(f"{symbol} | LIQMAP {side} skipped — {story} — no pool ahead to target")
            return None
        tp, R = pools[0], abs(e - sl)
        if R <= 0 or abs(tp - e) < R:
            logger.info(f"{symbol} | LIQMAP {side} skipped — {story} — next pool {tp:.6g} "
                        f"is less than 1R away")
            return None
        lv = self._level.get(symbol)
        sig = Signal(symbol, side, e, sl, getattr(lv, "pdh", None) or tp,
                     getattr(lv, "pdl", None) or tp, swept_level=v["p"])
        sig.target = tp              # next pool; monitor uses this as the TP
        sig.pattern = f"Liquidity Map — proven level (respected {len(v['touch'])}x)"
        sig.source = "pool"          # own daily slot, like the pool agent
        sig.simple_exit = True       # hard SL / close-invalidation / next-pool target
        sig.invalidate_level = v["p"]  # exit on a candle CLOSE beyond this level
        sig.skip_context = True      # tested without trend/regime blocks
        sig.liqmap_story = story
        sig.liqmap_pools = pools[:3]
        logger.info(f"{symbol} | LIQMAP {side} SIGNAL — {story} | target pool {tp:.6g} "
                    f"(stack: {', '.join(f'{p:.6g}' for p in pools[:3])})")
        return sig

    async def on_candle(self, symbol, candle, level=None):
        self._level[symbol] = level
        if LIQMAP_MODE != "live":
            return []
        cs = await self.store.update(symbol, candle)
        t = int(candle["time"])
        g = self.store.gen.get(symbol, 0)
        reloaded, self._gen[symbol] = self._gen.get(symbol) != g, g
        if self._last_t.get(symbol, -1) >= t:
            return []                     # this candle was already processed
        self._last_t[symbol] = t
        if reloaded and self.store.ok.get(symbol):
            # rebuild level memory from the reloaded history, exactly as before:
            # including this candle only if the reload already contained it
            self._rebuild(symbol, cs if self.store.from_backfill.get(symbol) else cs[:-1])
            logger.info(f"{symbol} | Liquidity map: {len(cs)} candles, "
                        f"{len(self.levels.get(symbol, []))} active levels")
        if reloaded and self.store.from_backfill.get(symbol):
            return []                     # candle already inside the reloaded history
        sig = self._step(symbol, cs)
        self._save()
        return [sig] if sig else []
