"""SMC entry model for the PDH/PDL liquidity strategy (2026-12-19).

From the owner's reel ("liquidity sweep + break of structure + retest + fair
value gap"): a sweep alone is not a trade. Each tier adds one confirmation:

  tier 1  sweep                          enter on the sweep candle's close     1:2
  tier 2  sweep + BOS                    enter on the BOS candle's close       1:2
  tier 3  sweep + BOS + retest           enter when price retests the broken
                                         structure level and holds             1:3
  tier 4  sweep + BOS + retest + FVG     enter when price retests INTO the
                                         fair value gap left by the BOS move   1:3

ENTRY_MODEL selects the engine: classic (core/strategy.py, unchanged) or
smc1 / smc2 / smc3 / smc4 (this file, one tier each). SMC_STOP picks the stop
for tiers 3-4: "tight" (beyond the retest candle / FVG, as drawn in the reel)
or "sweep" (beyond the sweep extreme, like tiers 1-2).

Exact rules, long side (the short side is the same logic on mirrored prices):
  * Sweep: a candle trades MIN_SWEEP_DEPTH_PCT (0.2%) below PDL and closes back
    above PDL. Structure level = highest high of the STRUCT_LOOKBACK (8)
    candles before the sweep candle -- the range high the reel marks "BOS".
  * BOS: within BOS_WINDOW (16) candles of the sweep, a candle CLOSES above the
    structure level. A new low below the sweep extreme before that deepens the
    sweep; a close below the sweep extreme kills the setup.
  * FVG: in the move from the sweep-extreme candle to the BOS candle, the last
    3-candle gap where candle[i-2].high < candle[i].low; zone = that gap.
  * Retest (tier 3): within RETEST_WINDOW (16) candles after the BOS, a candle's
    low touches the structure level and it closes back above it.
  * Retest (tier 4): needs an FVG; a candle's low enters the FVG (low <= top)
    and it closes above the FVG bottom. A close below the FVG bottom cancels.
  * Stop: tiers 1-2 the sweep extreme; tiers 3-4 "tight" = the lower of the
    retest candle's low and the zone bottom, never closer than MIN_R_PCT
    (0.2%) -- a stop inside fee range is pointless.
  * One setup per side at a time; the bot's normal Risk / Context / INR / daily
    halt / one-trade-per-coin-per-day rules apply to every signal.
"""
import os
from collections import deque
from typing import Optional

from core.strategy import Signal
from utils.logger import setup_logger

logger = setup_logger("smc")

# Defaults (owner, 20 Dec 2026: relaxed rules + tier 4) = the best variant on
# the replay 6 Oct 2025 - 18 Dec 2026 (main strategy, fees incl.): tier 4,
# relaxed rules, stop at the sweep extreme: +Rs19,214 on 157 trades, positive
# in both halves and all three thirds. NOT proven: swing size 1 or 3 loses the
# first half, 8 of 15 months lose, and without its 10 best trades it is
# -Rs1,528. Tight stops (as drawn in the reel) cost ~0.22R per trade in fees.
# Classic engine: -23,667. See scripts/replay/README.md.
ENTRY_MODEL = os.getenv("ENTRY_MODEL", "smc4").strip().lower()
if ENTRY_MODEL not in ("classic", "smc1", "smc2", "smc3", "smc4"):
    logger.warning(f"ENTRY_MODEL={ENTRY_MODEL!r} not recognised — using smc4")
    ENTRY_MODEL = "smc4"
SMC_STOP = os.getenv("SMC_STOP", "sweep").strip().lower()
# 2026-12-20 (owner): SMC_RULES=relaxed drops the numeric limits --
#   * any trade beyond PDL/PDH is a sweep (no 0.2% minimum)
#   * structure level = the last SWING high before the sweep (a candle whose
#     high is above the 2 candles each side), not the 8-candle max
#   * no BOS / retest time windows: a setup lives until it triggers or the
#     day's levels reset at 05:30 IST
#   * no cancel on a new low: a lower low simply becomes the new sweep and
#     the setup restarts from it (structure = last swing high before it)
# strict = the 19-Dec rules above (0.2%, 8 candles, 4 h windows, cancel).
SMC_RULES = os.getenv("SMC_RULES", "relaxed").strip().lower()

MIN_SWEEP_DEPTH_PCT = 0.002
STRUCT_LOOKBACK = 8
BOS_WINDOW = 16
RETEST_WINDOW = 16
MIN_R_PCT = 0.002
TIER_RR = {1: 2.0, 2: 2.0, 3: 3.0, 4: 3.0}
HISTORY = 160          # > one trading day of 15m candles (relaxed setups can last all day)
SWING = 2              # swing high = high above the SWING candles on each side
CANDLE_MS = 900 * 1000


def _mirror(c):
    """Short side = long logic on negated prices (high <-> low swap)."""
    return {"open": -c["open"], "high": -c["low"], "low": -c["high"], "close": -c["close"],
            "time": c["time"]}


class _Side:
    """State machine for one side (always written as a LONG on PDL)."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.phase = "WAIT"
        self.sweep_low = self.structure = None
        self.sweep_t = self.bos_t = None     # candle times (ms): windows are measured in time,
        self.fvg = None                      # never by position in the rolling history

    @staticmethod
    def _swing_high(cs):
        """High of the most recent swing high before the newest candle (its
        right-hand neighbours may include the newest candle), or None."""
        for k in range(len(cs) - 1 - SWING, SWING - 1, -1):
            h = cs[k]["high"]
            if all(h > cs[k + d]["high"] and h > cs[k - d]["high"] for d in range(1, SWING + 1)):
                return h
        return None

    def step(self, cs, level, tier):
        """cs: history (mirrored for shorts), newest last. Returns
        (entry, stop, (kind, *prices)) for a trade, else None."""
        c = cs[-1]
        relaxed = SMC_RULES == "relaxed"
        age = lambda t0: (int(c["time"]) - int(t0)) // CANDLE_MS      # candles since t0
        if self.phase == "WAIT":
            if relaxed:
                swept = c["low"] < level
                structure = self._swing_high(cs) if swept else None
                if swept and structure is None:
                    return None                    # no swing high in memory yet
            else:
                swept = c["low"] <= level * (1 - MIN_SWEEP_DEPTH_PCT) and len(cs) > STRUCT_LOOKBACK
                structure = max(x["high"] for x in cs[-1 - STRUCT_LOOKBACK:-1]) if swept else None
            if swept:
                self.structure = structure
                self.sweep_low, self.sweep_t, self.phase = c["low"], c["time"], "SWEPT"
                if tier == 1 and c["close"] > level:
                    self.reset()
                    return c["close"], c["low"], ("sweep",)
                if c["close"] > self.structure:            # sweep and BOS on one candle
                    return self._bos(cs, tier)
            return None

        if self.phase == "SWEPT":
            if not relaxed and age(self.sweep_t) > BOS_WINDOW:
                self.reset(); return None
            if tier == 1:
                self.reset(); return None
            if c["low"] < self.sweep_low:
                self.sweep_low, self.sweep_t = c["low"], c["time"]
            if c["close"] > self.structure:
                return self._bos(cs, tier)
            return None

        if self.phase == "BOS":
            if relaxed and c["low"] < self.sweep_low:
                # deeper sweep: restart from the new low, structure = last swing high before it
                structure = self._swing_high(cs)
                if structure is None:
                    self.reset(); return None
                self.phase, self.structure, self.fvg = "SWEPT", structure, None
                self.sweep_low, self.sweep_t = c["low"], c["time"]
                if c["close"] > self.structure:
                    return self._bos(cs, tier)
                return None
            if not relaxed and (age(self.bos_t) > RETEST_WINDOW or c["close"] < self.sweep_low):
                self.reset(); return None
            if tier == 4:
                if self.fvg is None:
                    self.reset(); return None
                lo, hi = self.fvg
                if c["close"] < lo:
                    self.reset(); return None
                if c["low"] <= hi and c["close"] > lo:
                    stop = self._stop(c["close"], min(c["low"], lo))
                    self.reset()
                    return c["close"], stop, ("fvg", lo, hi)
            else:   # tier 3
                if c["low"] <= self.structure and c["close"] > self.structure:
                    stop = self._stop(c["close"], c["low"])
                    lvl = self.structure
                    self.reset()
                    return c["close"], stop, ("level", lvl)
        return None

    def _bos(self, cs, tier):
        if tier == 2:
            entry, stop = cs[-1]["close"], self.sweep_low
            self.reset()
            return entry, stop, ("bos",)
        self.phase, self.bos_t, self.fvg = "BOS", cs[-1]["time"], None
        start = next((k for k in range(len(cs)) if cs[k]["time"] >= self.sweep_t), 0)
        for k in range(max(2, start), len(cs)):    # last bullish FVG in the BOS move
            if cs[k - 2]["high"] < cs[k]["low"]:
                self.fvg = (cs[k - 2]["high"], cs[k]["low"])
        return None

    def _stop(self, entry, tight):
        if SMC_STOP == "sweep":
            return self.sweep_low
        return min(tight, entry * (1 - MIN_R_PCT))


class SmcEngine:
    """Drop-in for StrategyEngine.process_candle when ENTRY_MODEL is smc1-4."""

    def __init__(self, coindcx, state, tier: Optional[int] = None):
        self.coindcx, self.state = coindcx, state
        self.tier = tier or int(ENTRY_MODEL[-1])
        self.hist = {}
        self.sides = {}
        self._last_candle = {}
        self.pending_expiry_alerts = []
        self._levels_seen = {}

    # daily levels come from the classic engine's fetch (shared BotState)
    async def fetch_and_set_levels(self):
        from core.strategy import StrategyEngine
        return await StrategyEngine(self.coindcx, self.state).fetch_and_set_levels()

    def process_candle(self, symbol: str, candle: dict) -> Optional[Signal]:
        level = self.state.get_level(symbol)
        self._last_candle[symbol] = candle
        h = self.hist.setdefault(symbol, deque(maxlen=HISTORY))
        if h and int(candle["time"]) <= int(h[-1]["time"]):
            return None
        h.append({k: float(candle[k]) for k in ("open", "high", "low", "close")} | {"time": candle["time"]})
        if not level:
            return None
        key = (level.pdh, level.pdl)
        if self._levels_seen.get(symbol) != key:          # new day's levels: fresh setups
            self._levels_seen[symbol] = key
            self.sides[symbol] = {"BUY": _Side(), "SELL": _Side()}
        if level.in_trade:
            return None
        cs = list(h)
        out = None
        for side in ("BUY", "SELL"):
            st = self.sides[symbol][side]
            sign = 1 if side == "BUY" else -1
            r = st.step(cs if sign == 1 else [_mirror(x) for x in cs],
                        level.pdl if sign == 1 else -level.pdh, self.tier)
            if r:
                entry, stop, (kind, *px) = sign * r[0], sign * r[1], r[2]
                px = sorted(sign * p for p in px)
                why = {"sweep": "sweep candle closed back inside",
                       "bos": "break of structure",
                       "level": "retest of broken structure {0:.6g}",
                       "fvg": "retest into FVG {0:.6g}-{1:.6g}"}[kind].format(*px)
            if r and out is None and abs(entry - stop) > 0:
                out = Signal(symbol, side, entry, stop, level.pdh, level.pdl,
                             swept_level=level.pdl if side == "BUY" else level.pdh)
                out.tp_r = TIER_RR[self.tier]
                out.no_breakeven = True
                out.scenario = f"smc_tier{self.tier}"
                out.pattern = f"SMC tier {self.tier} — {why}"
                logger.info(f"{symbol} | SMC tier {self.tier} {side} — {why} | entry {entry:.6g} "
                            f"SL {stop:.6g} | target 1:{TIER_RR[self.tier]:g}")
        return out
