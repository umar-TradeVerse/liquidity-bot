"""Liquidity Bot test suite — run before EVERY deploy.

    python tests/run_tests.py

No network, no exchange, no Telegram: everything external is faked, and
all state files go to a throwaway temp folder. Exit code 0 = all passed.

Covers: imports, the full decision flow (every veto path and its alert
behaviour), INR sizing tiers, the daily loss halt, delayed entry, the
Liquidity Map exit rules, duplicate-close protection, snapshot saving,
and off-hours trade management.
"""
import asyncio
import os
import sys
import tempfile
import time
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
os.environ["PERSIST_DIR"] = tempfile.mkdtemp(prefix="bot_tests_")
os.environ.setdefault("TRADE_SIZE_USD", "75")
for k in ("COINDCX_API_KEY", "COINDCX_API_SECRET", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
    os.environ.setdefault(k, "test")
for k in ("POOL_EQUAL_MODE", "POOL_SESSION_MODE", "LIQMAP_MODE", "TRADING_MODE", "CANDLE_SOURCE", "BOOK_RECORDER", "ENTRY_MODEL", "SMC_STOP"):
    os.environ.pop(k, None)

RESULTS = []


class legacy:
    """Run a block with SIMPLE_MODE off -- for tests of the old behaviours,
    which Railway SIMPLE_MODE=off can still bring back."""
    def __enter__(self):
        from core import simple_mode
        self.prev = simple_mode.ON; simple_mode.ON = False
    def __exit__(self, *a):
        from core import simple_mode
        simple_mode.ON = self.prev


def test(fn):
    RESULTS.append(fn)
    return fn


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


# ── shared fakes ───────────────────────────────────────────────────────
class FakeTelegram:
    def __init__(self):
        self.sent = []

    async def send_alert(self, m):
        self.sent.append(m)


class FakeExchange:
    def __init__(self):
        self.orders, self.tp, self.sl = 0, None, None

    async def place_market_order(self, **k):
        self.orders += 1
        self.sl = k.get("sl_price")
        return {"id": "test", "quantity": k["quantity"]}

    async def update_position_tpsl(self, sym, tp_price=None, **k):
        self.tp = tp_price
        return True

    async def get_open_positions(self):
        return {}

    async def close_position_market(self, *a):
        return True


def make_monitor(regime="NEUTRAL", bias="NONE", confirms=0, auto=False, halted=False,
                 symbol="ETHUSD", pdh=2743.0, pdl=2600.0):
    from core.monitor import MarketMonitor
    from core.state import BotState, DailyLevel
    from core.agents.risk_agent import RiskAgent
    from core.agents.pattern_agent import PatternAgent
    m = MarketMonitor.__new__(MarketMonitor)
    m.state = BotState()
    lv = DailyLevel(pdh=pdh, pdl=pdl)
    lv.trend_bias, lv.counter_trend_confirms, lv.auto_traded_today = bias, confirms, auto
    m.state.levels[symbol] = lv
    m.state.get_regime = lambda: regime
    m.state.get_level = lambda s: m.state.levels.get(s)
    m.telegram, m.coindcx = FakeTelegram(), FakeExchange()
    m.risk = RiskAgent()
    m.risk.realised_usd = -30.0 if halted else 0.0
    m.risk.day_dir = {}        # each test starts a fresh trading day (no inherited direction)
    m.pattern = PatternAgent()
    m._last_obi, m._open_positions, m._trailing = {}, {}, {}
    m._position_lock = asyncio.Lock()
    m._log_close = lambda *a, **k: None
    return m


def main_signal(side="SELL", reject=None, counter=False):
    from core.strategy import Signal
    return Signal("ETHUSD", side, 2700.0, 2716.0 if side == "SELL" else 2684.0, 2743.0, 2600.0,
                  counter_trend=counter, trend_mode=False, swept_level=2743.0,
                  reject_reason=reject, use_staged_entry=False)


def run(coro):
    return asyncio.run(coro)


# ── tests ──────────────────────────────────────────────────────────────
@test
def imports_and_startup_modules():
    import main  # noqa: F401
    from core.agents import context_agent, decision, risk_agent, pattern_agent  # noqa: F401
    from core.agents import pool_agent, liquidity_map_agent  # noqa: F401


@test
def no_undefined_names():
    try:
        import pyflakes.api, pyflakes.reporter, io
    except ImportError:
        print("      (pyflakes not installed — skipped; pip install pyflakes)")
        return
    out = io.StringIO()
    rep = pyflakes.reporter.Reporter(out, out)
    for d in ("core", "exchange", "utils"):
        pyflakes.api.checkRecursive([d], rep)
    pyflakes.api.checkPath("main.py", rep)
    bad = [l for l in out.getvalue().splitlines() if "undefined name" in l or "may be undefined" in l]
    check(not bad, "undefined names:\n" + "\n".join(bad))


@test
def decision_flow_every_path():
    with legacy():
        cases = [  # name, monitor kwargs, signal kwargs, expected (alerts, order placed)
            ("hard-rule rejection", {}, {"reject": "R:R low"}, (1, False)),
            ("already traded today", {"auto": True}, {}, (1, False)),
            ("trend stability (log only)", {"bias": "UPTREND", "confirms": 2}, {}, (0, False)),
            ("counter-trend (log only)", {"bias": "UPTREND"}, {"counter": True}, (0, False)),
            ("BTC regime (log only)", {"regime": "BULLISH"}, {}, (0, False)),
            ("daily loss halt", {"halted": True}, {}, (1, False)),
            ("clean setup trades", {}, {}, (2, True)),
        ]
        for name, mk, sk, exp in cases:
            m = make_monitor(**mk)
            try:
                run(m._handle_signal(main_signal(**sk)))
            except Exception:
                pass
            got = (len(m.telegram.sent), m.coindcx.orders > 0)
            check(got == exp, f"{name}: expected (alerts, order)={exp}, got {got}")


@test
def inr_tiers():
    from core.agents.risk_agent import RiskAgent
    for e, sl, exp in ((0.5709, 0.5837, "SKIP"), (1.3727, 1.3947, "STAGED"), (100.0, 100.5, "FULL")):
        tier, _, inr = RiskAgent.inr_tier(e, sl, 80, 10, 800, 1300, 88.0)
        check(tier == exp, f"entry {e} sl {sl}: expected {exp}, got {tier} (Rs{inr:.0f})")


@test
def inr_rate_single_source():
    import core.monitor as M
    import core.agents.risk_agent as R
    check(R.USD_TO_INR_RATE == 99.51, f"rate is {R.USD_TO_INR_RATE}, expected CoinDCX 99.51")
    check(M.USD_TO_INR_RATE is R.USD_TO_INR_RATE, "monitor must use risk_agent's rate, not its own copy")
    # ZAMAUSD 02-Oct real fill: entry 0.07885, SL 0.07993, 75 USDT x10 -> CoinDCX showed Rs1,018
    tier, usd, inr = R.RiskAgent.inr_tier(0.07885, 0.07993, 75, 10, 800, 1300, R.USD_TO_INR_RATE)
    check(tier == "STAGED" and 1000 < inr < 1040, f"ZAMA fill must be STAGED near Rs1,018 (got {tier} Rs{inr:.0f})")


@test
def daily_halt_and_persistence():
    from core.agents.risk_agent import RiskAgent, DAILY_LOSS_LIMIT_USD
    check(DAILY_LOSS_LIMIT_USD == 20.10, f"limit is {DAILY_LOSS_LIMIT_USD} (Rs2000 / 99.51)")
    r = RiskAgent(); r.realised_usd = 0.0; r.seen = []
    for i, (e, x, q) in enumerate(((0.3545, 0.3612, 1128.3), (0.0906, 0.0897, 8830), (304.72, 306.59, 2.625))):
        side = "SELL" if i != 1 else "BUY"
        r.record_close("T", side, e, x, q, key=f"halt-test-{i}")
    check(r.halted, f"three losses (${r.realised_usd:.2f}) should halt")
    check(RiskAgent().halted, "halt must survive a restart")


@test
def duplicate_close_ignored():
    from core.monitor import MarketMonitor
    from core.agents.risk_agent import RiskAgent

    class P:
        n = 0

        def record(self, *a):
            P.n += 1
    tr = {"side": "SELL", "entry": 120.29, "sl": 120.51, "qty_open": 6.23,
          "opened_at": f"dup-{time.time()}", "features": {"sl": "tight<1%"}}
    totals = []
    for _ in range(3):   # original exit + two restart replays
        m = MarketMonitor.__new__(MarketMonitor)
        m.risk, m.pattern = RiskAgent(), P()
        m._log_close("SOLUSD", dict(tr), exit_price=119.466, reason="x", qty=6.23)
        totals.append(round(m.risk.realised_usd, 4))
    check(totals[0] == totals[1] == totals[2], f"P&L changed on replay: {totals}")
    check(P.n == 1, f"pattern memory learned {P.n}x, expected 1")


@test
def snapshot_saved_when_position_closes():
    import core.monitor as M
    saves, orig = [], M.persistence.save_state
    M.persistence.save_state = lambda st, trl, *a: saves.append(sorted(trl))
    try:
        m = M.MarketMonitor.__new__(M.MarketMonitor)
        m.state, m._saved_open, m._loops_since_save, m._trailing = None, ["SOLUSD"], 1, {}
        m._save_if_positions_changed()
        m._save_if_positions_changed()
    finally:
        M.persistence.save_state = orig
    check(saves == [[]], f"expected exactly one save without SOLUSD, got {saves}")


@test
def delayed_entry_fires_on_configured_candle():
    from core.state import BotState, DailyLevel
    from core.strategy import StrategyEngine, ENTRY_DELAY_CANDLES
    st = BotState(); st.levels["ETHUSD"] = DailyLevel(pdh=2800.0, pdl=2600.0)
    eng = StrategyEngine(object(), st)
    st.levels["ETHUSD"].pending_entry = {
        "side": "SELL", "sl": 2789.0, "pdh": 2800.0, "pdl": 2600.0, "effective_level": 2800.0,
        "sweep_extreme": 2789.0, "target": 2600.0, "counter_trend": False,
        "pattern": "Liquidity Sweep", "candles_remaining": ENTRY_DELAY_CANDLES}
    fired = None
    for i in range(1, ENTRY_DELAY_CANDLES + 2):
        c = 2770 - i * 4
        if eng.process_candle("ETHUSD", {"time": i, "open": c + 2, "high": c + 5, "low": c - 5, "close": c}):
            fired = fired or i
    check(fired == ENTRY_DELAY_CANDLES, f"fired on candle {fired}, expected {ENTRY_DELAY_CANDLES}")


@test
def liquidity_map_option2_tao_example():
    import core.agents.liquidity_map_agent as LM
    from core.state import DailyLevel
    lv = DailyLevel(pdh=310.0, pdl=290.0)
    a = LM.LiquidityMapAgent(None); a._level["TAOUSD"] = lv
    a.levels = {"TAOUSD": [
        {"k": "low", "p": 298.92, "zone": 299.2, "t": 0, "touch": [1, 2], "inz": False},
        {"k": "low", "p": 296.50, "zone": 296.8, "t": 0, "touch": [], "inz": False},
        {"k": "high", "p": 305.86, "zone": 305.5, "t": 0, "touch": [], "inz": False}]}
    # a GENUINE sweep: wick to 297.90 = 0.34% past 298.92 (the real 30-Sep wick of
    # 0.11% is now skipped as noise -- see liquidity_map_min_sweep_depth)
    sig = a._step("TAOUSD", [{"open": 300.73, "high": 301.27, "low": 297.90, "close": 298.98, "time": 10 ** 7}])
    check(sig is not None, "no signal on the proven-level sweep")
    check(sig.sl_price == 296.50 and sig.target == 305.86 and sig.invalidate_level == 298.92,
          f"sl/target/invalidate = {sig.sl_price}/{sig.target}/{sig.invalidate_level}")
    m = make_monitor(symbol="TAOUSD", pdh=310.0, pdl=290.0, regime="BEARISH")
    run(m._handle_signal(sig))
    check("TAOUSD" in m._trailing, "Liquidity Map trade did not open (Context must be skipped)")
    check(m.coindcx.sl == 296.50 and m.coindcx.tp == 305.86, f"exchange SL/TP {m.coindcx.sl}/{m.coindcx.tp}")
    check("tp1_price" not in m._trailing["TAOUSD"], "TP ladder must not be seeded")

    async def exits():
        # wick to 297.46 but CLOSE 299.06 above the level -> stays open
        await m._check_exit_conditions("TAOUSD", {"open": 299.07, "high": 299.4, "low": 297.46, "close": 299.06, "time": 1}, None)
        check("TAOUSD" in m._trailing, "wick below the level must NOT exit")
        await m._check_exit_conditions("TAOUSD", {"open": 303.9, "high": 305.9, "low": 303.4, "close": 305.5, "time": 2}, None)
        check("TAOUSD" not in m._trailing, "reaching the pool must exit")
    run(exits())


@test
def off_hours_manages_but_never_enters():
    import core.monitor as M
    from core.state import BotState, DailyLevel
    calls = {"exit": 0, "engine": 0}

    class Eng:
        def process_candle(self, *a):
            calls["engine"] += 1

    class CDX:
        t = 0

        async def get_latest_15m_candle(self, sym):
            CDX.t += 900000
            return {"time": CDX.t, "open": 1, "high": 1, "low": 1, "close": 1}
    m = M.MarketMonitor.__new__(M.MarketMonitor)
    m.state = BotState(); m.state.levels["SOLUSD"] = DailyLevel(pdh=121.0, pdl=117.0)
    m.state.levels_ready = lambda: True
    m.coindcx, m.engine, m._offhours_logged, m._saved_open = CDX(), Eng(), False, None
    m._trailing = {"SOLUSD": {"side": "BUY", "entry": 119.0, "sl": 118.0, "live_sl": 118.0}}
    m._last_candle_time, m._last_candle, m._loops_since_save, m._SAVE_EVERY_N_LOOPS = {"SOLUSD": None}, {}, 0, 999
    m._is_trading_hours = lambda: False

    async def ex(*a):
        calls["exit"] += 1

    async def rc():
        pass
    m._check_exit_conditions, m._reconcile_positions = ex, rc
    orig_poll, orig_save = M.POLL_INTERVAL_SECONDS, M.persistence.save_state
    M.POLL_INTERVAL_SECONDS, M.persistence.save_state = 0.01, (lambda *a: None)

    async def go():
        try:
            await asyncio.wait_for(m.run(), timeout=0.1)
        except asyncio.TimeoutError:
            pass
    try:
        run(go())
    finally:
        M.POLL_INTERVAL_SECONDS, M.persistence.save_state = orig_poll, orig_save
    check(calls["exit"] > 0, "open trade not managed overnight")
    check(calls["engine"] == 0, "strategy engine ran overnight (new entries possible)")


@test
def trend_trail_no_same_candle_exit():
    with legacy():
        """Regression: 01-Oct XRPUSD. A candle must never hit the trail it just
        created (its low came BEFORE its high). Exit only on a later candle."""
        m = make_monitor(symbol="XRPUSD", pdh=1.5443, pdl=1.4852)

        class X(FakeExchange):
            async def update_stop_loss(self, sym, new_sl_price=None):
                return True

            async def get_open_positions(self):
                return {"XRPUSD": 100.0}

            async def get_position_details(self, sym):
                return {"roe": 0.0}
        m.coindcx = X()
        m._trailing["XRPUSD"] = {"side": "BUY", "entry": 1.4814, "sl": 1.4744, "live_sl": 1.4744,
                                 "mfe": 1.4814, "tp": 1.5443, "qty_open": 100, "opened_at": "t"}
        m._open_positions["XRPUSD"] = 100

        async def go():
            await m._check_exit_conditions("XRPUSD", {"open": 1.4814, "high": 1.4923, "low": 1.4810,
                                                      "close": 1.4918, "time": 1}, None)
            check("XRPUSD" in m._trailing, "exited on the same candle that set the trail (look-ahead bug)")
            check(abs(m._trailing["XRPUSD"].get("trail_sl", 0) - 1.4902) < 1e-4, "trail not set to 1.4902")
            await m._check_exit_conditions("XRPUSD", {"open": 1.4918, "high": 1.4920, "low": 1.4895,
                                                      "close": 1.4900, "time": 2}, None)
            check("XRPUSD" not in m._trailing, "a later candle through the trail must exit")
        run(go())


def _obi_monitor(obi_seq):
    """ZAMAUSD SHORT at 0.07916 (02-Oct), fake book returning OBI values in order."""
    m = make_monitor(symbol="ZAMAUSD", pdh=0.0850, pdl=0.0724)

    class X(FakeExchange):
        seq = list(obi_seq)

        next_obi = 0.0

        async def get_orderbook(self, sym, depth=20):
            v = self.next_obi
            if v is None:
                raise RuntimeError("api timeout")
            b, a = (1 + v) * 50, (1 - v) * 50          # (b-a)/(b+a) = v
            return {"bids": {0.0790: b}, "asks": {0.0791: a}}

        async def get_open_positions(self):
            return {"ZAMAUSD": 9474.0}

        async def get_position_details(self, sym):
            return {"roe": 0.0}

        async def update_stop_loss(self, *a, **k):
            return True
    m.coindcx = X()
    m._trailing["ZAMAUSD"] = {"side": "SELL", "entry": 0.07916, "sl": 0.07993, "live_sl": 0.07993,
                              "mfe": 0.07916, "tp": 0.0760, "qty_open": 9474, "opened_at": "t",
                              "simple_exit": True, "invalidate_level": 0.0795}
    m._open_positions["ZAMAUSD"] = 9474
    return m


def _candle(close, t):
    return {"open": close, "high": close + 0.00002, "low": close - 0.00002, "close": close, "time": t}


def _feed(m, sym, readings_and_closes):
    out = []
    for t, (obi, close) in enumerate(readings_and_closes, 1):
        m.coindcx.next_obi = obi
        run(m._check_exit_conditions(sym, _candle(close, t), None))
        out.append(sym in m._trailing)
    return out


@test
def obi_escalation_umars_example_exits():
    with legacy():
        # SHORT at 0.07916; book pressure 0.46 -> 0.55 -> 0.60 -> 0.70 -> 0.82, trade losing
        m = _obi_monitor([])
        open_ = _feed(m, "ZAMAUSD", [(0.46, 0.07920), (0.55, 0.07925), (0.60, 0.07930),
                                     (0.70, 0.07935), (0.82, 0.07940)])
        check(open_ == [True, True, True, True, False],
              f"must stay open through the rise and exit when it passes 0.80 on the 4th rise: {open_}")


@test
def obi_escalation_pullback_continues():
    # 0.46 -> 0.55 -> 0.60 -> 0.70 -> 0.55 (drop = pullback) -> keep trading, count restarts
    m = _obi_monitor([])
    open_ = _feed(m, "ZAMAUSD", [(0.46, 0.07920), (0.55, 0.07925), (0.60, 0.07930),
                                 (0.70, 0.07935), (0.55, 0.07935), (0.82, 0.07940)])
    check(all(open_), f"a drop must reset the count, so 0.82 right after it must NOT exit: {open_}")
    check(m._trailing["ZAMAUSD"]["obi_rise"] == 1, "count must have restarted after the drop")


@test
def obi_escalation_needs_level_and_losing():
    m = _obi_monitor([])
    open_ = _feed(m, "ZAMAUSD", [(-0.60, 0.07920), (-0.50, 0.07925), (-0.40, 0.07930),
                                 (-0.30, 0.07935), (-0.20, 0.07940)])
    check(all(open_), "rising but book still ON the SHORT's side (negative) must not exit")
    m = _obi_monitor([])
    open_ = _feed(m, "ZAMAUSD", [(0.10, 0.07920), (0.20, 0.07925), (0.30, 0.07930), (0.40, 0.07935)])
    check(all(open_), "only 3 rises must not exit")
    m = _obi_monitor([])
    open_ = _feed(m, "ZAMAUSD", [(0.46, 0.0789), (0.55, 0.0788), (0.60, 0.0787),
                                 (0.70, 0.0786), (0.85, 0.0785)])
    check(all(open_), "a SHORT in profit must never be closed, however strong the book")


@test
def obi_escalation_long_mirror_and_safety():
    with legacy():
        m = _obi_monitor([])
        m._trailing["ZAMAUSD"].update({"side": "BUY", "sl": 0.0784, "live_sl": 0.0784, "tp": 0.0820,
                                       "invalidate_level": 0.0785})
        open_ = _feed(m, "ZAMAUSD", [(-0.46, 0.0790), (-0.55, 0.0789), (-0.60, 0.0789),
                                     (-0.70, 0.0788), (-0.85, 0.0788)])
        check(open_[-1] is False, f"LONG: rising sell-side pressure past 0.80 while losing must exit: {open_}")
        m = _obi_monitor([])
        open_ = _feed(m, "ZAMAUSD", [(0.46, 0.07920), (None, 0.07925), (0.60, 0.07930)])
        check(all(open_), "an order-book API failure must never close the trade")
        import core.trade_manager as TM   # the OBI rule lives in the Trade Manager since the 02-Oct split
        orig = TM.OBI_EXIT_MODE; TM.OBI_EXIT_MODE = "off"
        try:
            m = _obi_monitor([])
            open_ = _feed(m, "ZAMAUSD", [(0.46, 0.07920), (0.55, 0.07925), (0.60, 0.07930),
                                         (0.70, 0.07935), (0.82, 0.07940)])
            check(all(open_), "OBI_EXIT_MODE=off must log only, never exit")
        finally:
            TM.OBI_EXIT_MODE = orig


@test
def candle_store_shared_and_failsafe():
    from core.candle_store import CandleStore
    import core.agents.pool_agent as PA
    import core.agents.liquidity_map_agent as LM

    class CDX:
        calls, fail = 0, False

        async def fetch_candles(self, params):
            CDX.calls += 1
            if CDX.fail:
                raise RuntimeError("api down")
            return [{"time": i * 900000, "open": 1, "high": 1, "low": 1, "close": 1} for i in range(1, 12)]
    cdx = CDX(); st = CandleStore(cdx)
    pa, lm = PA.PoolAgent(cdx, 75, 10, store=st), LM.LiquidityMapAgent(cdx, store=st)
    c = {"time": 11 * 900000, "open": 1, "high": 1, "low": 1, "close": 1}
    run(pa.on_candle("XRPUSD", c, None)); run(lm.on_candle("XRPUSD", c, None))
    check(CDX.calls == 1, f"two agents on the same candle must share ONE download (got {CDX.calls})")
    check(pa.store is lm.store, "both agents must use the same store")
    # a failed reload must never wipe the Liquidity Map's saved levels
    lm.levels["XRPUSD"] = [{"k": "low", "p": 0.9, "zone": 0.95, "t": 0, "touch": [1, 2], "inz": False}]
    CDX.fail = True
    gap = {"time": 40 * 900000, "open": 1, "high": 1, "low": 1, "close": 1}
    run(pa.on_candle("XRPUSD", gap, None)); run(lm.on_candle("XRPUSD", gap, None))
    check(len(lm.levels["XRPUSD"]) == 1, "a failed history download must keep existing levels")


@test
def liquidity_map_min_sweep_depth():
    import core.agents.liquidity_map_agent as LM
    from core.state import DailyLevel
    def agent(level, deeper, pool):
        a = LM.LiquidityMapAgent(None); a._level["X"] = DailyLevel(pdh=2.0, pdl=1.0)
        a.levels = {"X": [{"k": "high", "p": level, "zone": level * 0.999, "t": 0, "touch": [1, 2], "inz": False},
                          {"k": "high", "p": deeper, "zone": deeper * 0.999, "t": 0, "touch": [], "inz": False},
                          {"k": "low", "p": pool, "zone": pool * 1.001, "t": 0, "touch": [], "inz": False}]}
        return a
    # XRPUSD 02-Oct live loser: level 1.5094, wick to 1.5099 = 0.03% -> must be skipped
    a = agent(1.5094, 1.5200, 1.4700)
    sig = a._step("X", [{"open": 1.5080, "high": 1.5099, "low": 1.5070, "close": 1.5087, "time": 10 ** 7}])
    check(sig is None, "a 0.03% sweep must be skipped as noise")
    # RIFUSD 02-Oct: level 0.0837, wick to 0.0841 = 0.48% -> passes the depth rule
    a = agent(0.0837, 0.0850, 0.0800)
    sig = a._step("X", [{"open": 0.0836, "high": 0.0841, "low": 0.0834, "close": 0.0836, "time": 10 ** 7}])
    check(sig is not None, "a 0.48% sweep must be allowed")


@test
def candle_patterns_classified():
    from core.candle_patterns import classify
    cases = [
        ({"open": 10.0, "high": 10.05, "low": 9.00, "close": 10.02}, None, "hammer"),
        ({"open": 10.0, "high": 11.00, "low": 9.97, "close": 9.98}, None, "shooting_star"),
        ({"open": 10.0, "high": 10.50, "low": 9.50, "close": 10.01}, None, "doji"),
        ({"open": 10.0, "high": 11.02, "low": 9.99, "close": 11.00}, None, "bull_marubozu"),
        ({"open": 9.80, "high": 10.60, "low": 9.75, "close": 10.50}, {"open": 10.3, "high": 10.35, "low": 9.85, "close": 9.9}, "bull_engulfing"),
        ({"open": 10.0, "high": 10.20, "low": 9.90, "close": 10.15}, {"open": 9.8, "high": 10.5, "low": 9.6, "close": 10.3}, "inside_bar"),
    ]
    for c, prev, want in cases:
        got = classify(c, prev)
        check(want in got.split("+"), f"expected {want}, got {got} for {c}")


@test
def entry_candle_saved_on_trade():
    from core.strategy import Signal
    m = make_monitor()
    m._last_pattern = {"ETHUSD": "shooting_star"}
    run(m._handle_signal(main_signal()))
    check(m._trailing.get("ETHUSD", {}).get("entry_candle") == "shooting_star",
          "entry candle pattern must be saved on the trade record")


@test
def orderflow_volume_and_profile():
    from core.orderflow import VolumeTracker, volume_profile
    vt = VolumeTracker()
    for _ in range(5):
        vt.add("X", 100.0)
    check(abs(vt.add("X", 300.0) - 3.0) < 1e-9, "rvol of 300 vs average 100 must be 3.0x")
    check(VolumeTracker().add("Y", 50.0) is None, "rvol needs at least 5 earlier candles")
    # restart sequence: 1st candle before history loads -> n/a; history loads;
    # the very next candle must already have rvol (not wait ~75 minutes)
    late = VolumeTracker()
    late.seed("Z", [])
    check(late.add("Z", 100.0) is None, "no history yet -> rvol n/a on the first candle")
    late.seed("Z", [{"volume": 100.0}] * 20)
    check(abs(late.add("Z", 200.0) - 2.0) < 1e-9, "2nd candle after restart must use loaded history (2.0x)")
    cs = [{"high": 101, "low": 99, "volume": 1000}] * 6 + [{"high": 110, "low": 90, "volume": 50}] * 6
    vp = volume_profile(cs)
    check(vp and 99 <= vp["vpoc"] <= 101, f"VPOC must sit where most volume traded: {vp}")
    check(vp["val"] < vp["vpoc"] < vp["vah"], "value area must surround the VPOC")


@test
def orderflow_trade_feed_delta_cvd():
    from core.orderflow import TradeFlow
    T0 = 1790000000000 // 900000 * 900000

    class CDX:
        batch, base_works = [], True

        async def _get_base(self, path, params=None):
            return [dict(t) for t in CDX.batch] if CDX.base_works else None

        async def _get(self, path, params=None):
            return {"data": [dict(t) for t in CDX.batch]}
    tr = lambda ms, q, maker: {"timestamp": T0 + ms, "price": 1.5, "quantity": q, "is_maker": maker}
    f = TradeFlow(CDX())
    CDX.batch = [tr(1000, 10, False), tr(2000, 4, True)]            # buy 10, sell 4
    run(f.poll("KAITOUSD"))
    CDX.batch = [tr(2000, 4, True), tr(3000, 6, False)]             # overlap + new buy 6
    run(f.poll("KAITOUSD"))
    d = f.candle("KAITOUSD", T0)
    check(d["n"] == 3 and abs(d["delta"] - 12) < 1e-9, f"dedupe/delta wrong: {d}")
    check(not d["gap"], "overlapping polls must not be flagged as a gap")
    CDX.batch = [tr(900000 + 5000, 5, True)]                         # next candle, but jumps past what we saw
    run(f.poll("KAITOUSD"))
    CDX.batch = [tr(900000 + 600000, 1, True)]                       # oldest newer than last seen -> GAP
    run(f.poll("KAITOUSD"))
    d2 = f.candle("KAITOUSD", T0 + 900000)
    check(d2["gap"] and abs(d2["cvd"] - (12 - 6)) < 1e-9, f"gap flag / CVD wrong: {d2}")
    nxt = (T0 // 86400000 + 1) * 86400000
    CDX.batch = [{"timestamp": nxt + 1000, "price": 1.5, "quantity": 2, "is_maker": False}]
    run(f.poll("KAITOUSD"))
    check(abs(f.candle("KAITOUSD", nxt)["cvd"] - 2) < 1e-9, "CVD must reset on a new day")
    g = TradeFlow(CDX()); CDX.base_works = False; CDX.batch = [tr(1000, 3, False)]
    run(g.poll("KAITOUSD"))
    check(g.endpoint == ("public", "/market_data/v3/trade_history"), "must fall back to the 2nd endpoint")

    class Dead:
        async def _get_base(self, *a, **k): return None
        async def _get(self, *a, **k): raise RuntimeError("404")
    h = TradeFlow(Dead())
    try:
        run(h.poll("KAITOUSD"))
    except Exception:
        pass
    check(h.disabled_until > 0 and h.candle("KAITOUSD", T0) is None,
          "no working endpoint must disable delta quietly, never crash")
    h.disabled_until = 0                         # an hour later: retry fails again...
    run(h.poll("KAITOUSD"))
    check(h.disabled_until > time.time() + 3000, "a failed hourly retry must back off again")


@test
def orderflow_on_candle_line_and_trade_record():
    m = make_monitor()
    from core.orderflow import VolumeTracker, TradeFlow
    from core.candle_store import CandleStore
    m.vol, m.flow, m.candles, m._last_flow = VolumeTracker(), TradeFlow(None), CandleStore(None), {}
    base = 1790000000000 // 86400000 * 86400000          # start of a UTC day (05:30 IST)
    m.candles.hist["ETHUSD"] = [{"time": base + i * 900000, "open": 1, "high": 2, "low": 1, "close": 1.5,
                                 "volume": 100.0} for i in range(5)]
    for i in range(5, 11):
        txt = m._update_flow("ETHUSD", {"time": base + i * 900000, "open": 1, "high": 2,
                                        "low": 1, "close": 1.5, "volume": 100.0 * (3 if i == 10 else 1)})
    check("rvol 3.00x" in txt, f"candle line must carry volume and rvol: {txt}")
    check(m._last_flow["ETHUSD"]["vp"] is not None, "volume profile must be computed")
    m._last_pattern = {"ETHUSD": "hammer"}
    run(m._handle_signal(main_signal()))
    check(m._trailing["ETHUSD"].get("entry_flow", {}).get("rvol") is not None,
          "entry order-flow context must be saved on the trade record")


@test
def breakout_guard_cancels_accepted_sweeps():
    from core.state import BotState, DailyLevel
    from core.strategy import StrategyEngine
    def fire(close):
        st = BotState(); st.levels["ZAMAUSD"] = DailyLevel(pdh=0.0840, pdl=0.0780)
        eng = StrategyEngine(object(), st)
        st.levels["ZAMAUSD"].pending_entry = {
            "side": "SELL", "sl": 0.0864, "pdh": 0.0840, "pdl": 0.0780, "effective_level": 0.0840,
            "sweep_extreme": 0.0864, "target": 0.0780, "counter_trend": False,
            "pattern": "Liquidity Sweep", "candles_remaining": 1}
        return eng.process_candle("ZAMAUSD", {"time": 1, "open": close + 0.0002, "high": close + 0.0003,
                                              "low": close - 0.0003, "close": close})
    # ZAMAUSD 03-Oct 10:45 pm: entry candle closed 0.0864, still ABOVE the swept 0.0840 -> breakout
    check(fire(0.0864) is None, "a SHORT whose entry candle closes above the swept level must be cancelled")
    sig = fire(0.0832)   # closed back BELOW 0.0840 -> guard passes; normal rules then decide
    check(sig is not None and sig.entry_price == 0.0832,
          "a close back inside the level must reach the normal entry rules, not be cancelled by the guard")


def _bo_agent():
    import tempfile, os
    from core.candle_store import CandleStore
    import core.agents.breakout_agent as B
    from core.agents.breakout_agent import BreakoutAgent
    d = tempfile.mkdtemp()                       # fresh state per agent: tests can't leak into each other
    B._STATE, B._RESULTS = os.path.join(d, "state.json"), os.path.join(d, "paper.jsonl")

    class Dead:
        async def _get(self, *a, **k):
            raise RuntimeError("offline")
    return BreakoutAgent(CandleStore(Dead()), 50, 10)


def _bo_feed(ag, closes, level, start=1790035200000):
    from core.state import DailyLevel
    lv = DailyLevel(pdh=level[0], pdl=level[1])
    for i, (o, h, l, c) in enumerate(closes):
        run(ag.on_candle("XRPUSD", {"time": start + i * 900000, "open": o, "high": h, "low": l, "close": c}, lv,
                         {"rvol": 3.9 if i == 1 else 1.0, "vol": 1000.0, "delta": None, "vp": None}))


@test
def breakout_agent_paper_entry_and_result():
    import json, os
    ag = _bo_agent()
    check(not hasattr(ag, "cdx") and not hasattr(ag, "coindcx"), "breakout agent must have NO exchange access")
    # 1.49 (below 1.50) -> 1.51 break -> 1.52 hold -> entry; SL = min low 1.505; R = 0.015; TP = 1.565
    _bo_feed(ag, [(1.48, 1.495, 1.47, 1.49), (1.49, 1.512, 1.505, 1.51), (1.51, 1.522, 1.506, 1.52)], (1.50, 1.40))
    pos = ag.open.get("XRPUSD")
    check(pos and pos["side"] == "BUY" and pos["entry"] == 1.52 and pos["sl"] == 1.505,
          f"fresh break + hold must open a paper LONG: {pos}")
    check(pos["break_rvol"] == 3.9, "the breakout candle's rvol must be recorded")
    _bo_feed(ag, [(1.52, 1.53, 1.515, 1.528), (1.528, 1.57, 1.52, 1.566)], (1.50, 1.40), start=1790035200000 + 3 * 900000)
    check("XRPUSD" not in ag.open, "reaching 3R must close the paper trade")
    import core.agents.breakout_agent as B
    rows = [json.loads(x) for x in open(B._RESULTS)]
    last = rows[-1]
    check(last["why"] == "target" and abs(last["r"] - 3.0) < 1e-6 and last["mfe_r"] >= 3.0,
          f"result must record outcome, R and best R reached: {last}")


@test
def breakout_agent_needs_fresh_break_and_can_be_off():
    import core.agents.breakout_agent as B
    ag = _bo_agent()
    # already above the level before the "break" -> not a fresh breakout -> no entry
    _bo_feed(ag, [(1.51, 1.52, 1.505, 1.51), (1.51, 1.53, 1.508, 1.52), (1.52, 1.53, 1.51, 1.525)], (1.50, 1.40))
    check("XRPUSD" not in ag.open, "a close that was already beyond the level is not a fresh breakout")
    orig = B.BREAKOUT_MODE; B.BREAKOUT_MODE = "off"
    try:
        ag2 = _bo_agent()
        _bo_feed(ag2, [(1.48, 1.495, 1.47, 1.49), (1.49, 1.512, 1.505, 1.51), (1.51, 1.522, 1.506, 1.52)], (1.50, 1.40))
        check(not ag2.open, "BREAKOUT_MODE=off must do nothing")
    finally:
        B.BREAKOUT_MODE = orig


@test
def breakout_agent_never_touches_live_trading():
    # the monitor's breakout hook must not create real positions or orders
    m = make_monitor()
    from core.candle_store import CandleStore
    ag = _bo_agent(); m.breakout = ag
    _bo_feed(ag, [(1.48, 1.495, 1.47, 1.49), (1.49, 1.512, 1.505, 1.51), (1.51, 1.522, 1.506, 1.52)], (1.50, 1.40))
    check("XRPUSD" in ag.open and not m._trailing and m.coindcx.orders == 0,
          "a paper breakout must never create a real position or order")


@test
def simple_mode_counter_trend_allowed_regime_still_blocks():
    from core import simple_mode
    check(simple_mode.ON, "SIMPLE_MODE must default ON")
    m = make_monitor(bias="UPTREND")
    run(m._handle_signal(main_signal(counter=True)))
    check(m.coindcx.orders == 1, "SIMPLE: a PDH-sweep SHORT in an 'uptrend' must now trade (trend block off)")
    m = make_monitor(regime="BULLISH")
    run(m._handle_signal(main_signal()))
    check(m.coindcx.orders == 0, "SIMPLE: the BTC-regime block must still apply")


@test
def simple_mode_exits_one_stop_one_target():
    from core import simple_mode

    class X(FakeExchange):
        moves = []
        async def update_stop_loss(self, sym, new_sl_price=None):
            X.moves.append(new_sl_price); return True
        async def get_open_positions(self): return {"TAOUSD": 1.0} if self.orders else {}
        async def get_position_details(self, sym): return {"roe": 0.0}
        async def get_orderbook(self, *a, **k): raise RuntimeError("no book in test")
    m = make_monitor(symbol="TAOUSD", pdh=308.0, pdl=288.0)
    m.coindcx = X()
    from core.strategy import Signal
    sig = Signal("TAOUSD", "SELL", 305.74, 310.59, 308.0, 288.0, swept_level=308.0)   # TAO 04-Oct short
    run(m._handle_signal(sig))
    tr = m._trailing["TAOUSD"]
    check(abs(tr["tp"] - (305.74 - 1.5 * 4.85)) < 1e-9 and abs(m.coindcx.tp - tr["tp"]) < 1e-9,
          f"SIMPLE: exchange TP must be exactly 1.5R (got {m.coindcx.tp})")
    check("tp1_price" not in tr, "SIMPLE: no TP ladder")
    c = lambda h, l, cl, t: {"open": cl, "high": h, "low": l, "close": cl, "time": t}
    # +1R reached (low 300.89) on a candle whose high is ABOVE entry: must NOT exit on that same candle
    run(m._check_exit_conditions("TAOUSD", c(306.0, 300.80, 301.5, 1), None))
    check("TAOUSD" in m._trailing and tr["live_sl"] == 305.74 and X.moves == [305.74],
          "SIMPLE: at +1R the stop moves to entry once, effective from the next candle")
    run(m._check_exit_conditions("TAOUSD", c(303.0, 298.40, 298.6, 2), None))
    check("TAOUSD" not in m._trailing, "SIMPLE: reaching 1.5R (298.465) must close at the target")


@test
def simple_mode_one_direction_per_coin_per_day():
    m = make_monitor()
    m.risk.record_direction("ETHUSD", "SELL")
    run(m._handle_signal(main_signal(side="BUY")))
    check(m.coindcx.orders == 0, "SIMPLE: after today's first ETH trade was SELL, a BUY must be vetoed")
    m2 = make_monitor()
    m2.risk.record_direction("ETHUSD", "SELL")
    m2.state.levels["ETHUSD"].auto_traded_today = False
    run(m2._handle_signal(main_signal(side="SELL")))
    check(m2.coindcx.orders == 1, "SIMPLE: same direction is still allowed")


@test
def unpriced_close_is_estimated_and_counted():
    from core.monitor import MarketMonitor
    from core.agents.risk_agent import RiskAgent

    class NoFill:
        async def get_last_fill(self, sym): return None
    def mon(last_close):
        m = MarketMonitor.__new__(MarketMonitor)
        m.coindcx, m.risk = NoFill(), RiskAgent()
        m.risk.realised_usd, m.risk.seen = 0.0, []
        m._last_candle = {"RIFUSD": {"open": 1, "high": 1, "low": 1, "close": last_close}}
        m._trailing = {"RIFUSD": {"side": "SELL", "entry": 0.085, "sl": 0.0859, "live_sl": 0.0859,
                                  "tp": 0.08365, "qty_open": 5882.0, "opened_at": f"rif-{last_close}"}}
        return m
    # RIFUSD 12-Oct: exchange returned no fill. Price above the stop -> book the stop.
    m = mon(0.0861)
    reason = run(m._classify_reconciled_exit("RIFUSD"))
    check("ESTIMATED" in reason and m._trailing["RIFUSD"]["_last_fill_price"] == 0.0859,
          f"price past the stop must be booked at the stop: {reason}")
    m._log_close("RIFUSD", m._trailing["RIFUSD"], exit_price=0.0859, reason=reason)
    check(m.risk.realised_usd < -5, f"the estimated loss must reach the daily halt (day ${m.risk.realised_usd:.2f})")
    # price between entry and stop -> the last close
    m = mon(0.0855)
    run(m._classify_reconciled_exit("RIFUSD"))
    check(m._trailing["RIFUSD"]["_last_fill_price"] == 0.0855, "between entry and stop -> last close")


@test
def orderflow_skips_gap_heavy_coins():
    from core.orderflow import TradeFlow, ORDERFLOW_SKIP
    check({"ETHUSD", "SOLUSD", "TAOUSD", "XRPUSD"} <= ORDERFLOW_SKIP, f"skip list: {ORDERFLOW_SKIP}")

    class CDX:
        calls = 0
        async def _get_base(self, *a, **k):
            CDX.calls += 1; return []
        async def _get(self, *a, **k):
            CDX.calls += 1; return []
    f = TradeFlow(CDX())
    run(f.poll("ETHUSD")); run(f.poll("XRPUSD"))
    check(CDX.calls == 0, "skipped coins must make no trade-feed API calls")
    run(f.poll("KAITOUSD"))
    check(CDX.calls > 0, "KAITOUSD (mostly complete) must still be polled")


@test
def ops_log_file_window_and_rotation():
    import tempfile, os
    from datetime import datetime
    import utils.logger as UL, core.ops_reports as OR
    d = tempfile.mkdtemp(); base = os.path.join(d, "bot.log")
    old_log = OR.COMBINED_LOG; OR.COMBINED_LOG = base
    try:
        open(base + ".1", "w").write("2026-11-04 10:00:00 | main | INFO | old line (30h ago)\n"
                                     "2026-11-05 09:00:00 | main | INFO | rotated recent line\n")
        open(base, "w").write("2026-11-05 14:00:00 | monitor | INFO | XRPUSD | Candle: O=1 H=1 L=1 C=1\n"
                              "2026-11-05 15:30:00 | monitor | ERROR | boom\n"
                              "Traceback (continuation line)\n")
        now = datetime(2026, 11, 5, 16, 0, 0)
        txt = open(OR.build_log_file(24, now=now)).read()
        check("old line" not in txt and "rotated recent line" in txt and "Candle:" in txt,
              "24h window must include rotated recent lines and exclude older ones")
        check("Traceback (continuation line)" in txt, "continuation lines must follow their entry")
        txt6 = open(OR.build_log_file(6, now=now)).read()
        check("rotated recent line" not in txt6 and "boom" in txt6, "a 6h window must only include the last 6 hours")
        check(txt.index("rotated recent line") < txt.index("Candle:"), "rotated (older) files must come first")
    finally:
        OR.COMBINED_LOG = old_log


@test
def ops_status_and_settings_never_leak_secrets():
    import os, core.ops_reports as OR
    os.environ["COINDCX_API_KEY"] = "SUPERSECRETKEY123"; os.environ["COINDCX_API_SECRET"] = "SUPERSECRETSECRET"
    os.environ["TELEGRAM_BOT_TOKEN"] = "123:SECRETTOKEN"; os.environ["TRADE_SIZE_USD"] = "50"
    st = OR.settings_text()
    check("SUPERSECRET" not in st and "SECRETTOKEN" not in st, "settings must never show secrets")
    check("`TRADE_SIZE_USD` = 50" in st and "Min sweep depth (main strategy): 0.00%" in st, f"settings content: {st}")

    class R:
        realised_usd, halted = -3.5, False
    class Mon:
        _trailing = {"TAOUSD": {"side": "SELL", "entry": 305.74, "sl": 310.59, "live_sl": 305.74, "tp": 298.47}}
        risk = R()
    txt = OR.status_text(Mon())
    check("TAOUSD SHORT @ 305.74" in txt and "$-3.50" in txt and "Running for" in txt, f"status content: {txt}")
    check("Open positions: none" in OR.status_text(type("M", (), {"_trailing": {}, "risk": R()})()), "empty positions")


@test
def ops_telegram_commands_dispatch():
    import asyncio, core.command_listener as CL

    class TG:
        chat_id = "6314805705"; sent = []; docs = []; calls = 0
        async def get_updates(self, offset=None, timeout=25):
            TG.calls += 1
            if TG.calls > 1:
                raise asyncio.CancelledError()
            mk = lambda t: {"update_id": len(t), "message": {"chat": {"id": 6314805705}, "text": t}}
            return [mk("/status"), mk("/settings"), mk("/logs 6"), mk("/help"),
                    {"update_id": 99, "message": {"chat": {"id": 1}, "text": "/status"}}]   # stranger: ignored
        async def send_alert(self, m, parse_mode="Markdown"):
            TG.sent.append(m); return True
        async def send_document(self, path, caption=None):
            TG.docs.append(caption); return True
    try:
        run(CL.run_command_listener(TG(), None))
    except asyncio.CancelledError:
        pass
    check(any("Bot status" in m for m in TG.sent), "/status must reply")
    check(any("Active settings" in m for m in TG.sent), "/settings must reply")
    check(any("/logs" in m for m in TG.sent), "/help must list /logs")
    check(sum("Bot status" in m for m in TG.sent) == 1, "a stranger's /status must be ignored")


@test
def main_strategy_min_sweep_removed():
    import core.strategy as S
    check(S.MIN_LIQUIDITY_SWEEP_PCT == 0.0, f"minimum sweep depth must be removed (got {S.MIN_LIQUIDITY_SWEEP_PCT})")
    check(S.MAX_LIQUIDITY_SWEEP_PCT > 0, "the 'too deep' limit must stay")


@test
def all_strategies_default_live():
    from core.agents.pool_agent import POOL_MODES
    import core.agents.liquidity_map_agent as LM
    from core.agents.pattern_agent import PATTERN_VETO_ENABLED
    check(POOL_MODES == {"EQUAL": "live", "SESSION": "live"}, f"pool modes {POOL_MODES}")
    check(LM.LIQMAP_MODE == "off", f"liquidity map is OFF by default since 2026-12-20 (got {LM.LIQMAP_MODE})")
    check(PATTERN_VETO_ENABLED is False, "pattern agent must stay advisory")
    import core.agents.breakout_agent as B
    check(B.BREAKOUT_MODE == "paper", f"breakout agent must default to PAPER (got {B.BREAKOUT_MODE})")


# ── 2026-11-05 robustness fixes ────────────────────────────────────────
def _candle_monitor(candles, signal=None, trailing=None):
    """A monitor whose exchange returns `candles` in order and whose engine
    returns `signal` every time. Records engine and _handle_signal calls."""
    import core.monitor as M
    from core.state import BotState, DailyLevel
    calls = {"engine": [], "handled": []}

    class Eng:
        pending_expiry_alerts = []

        def __init__(self):
            self._last_candle = {}

        def process_candle(self, sym, c):
            calls["engine"].append(c["time"])
            return signal

    class CDX:
        def __init__(self):
            self.queue = list(candles)

        async def get_latest_15m_candle(self, sym):
            return self.queue.pop(0)

    class Flow:
        async def poll(self, sym):
            pass

    m = M.MarketMonitor.__new__(M.MarketMonitor)
    m.state = BotState(); m.state.levels["ETHUSD"] = DailyLevel(pdh=2743.0, pdl=2600.0)
    m.coindcx, m.engine, m.flow, m.telegram = CDX(), Eng(), Flow(), FakeTelegram()
    m._trailing = trailing or {}
    m._last_candle_time, m._last_candle = {"ETHUSD": None}, {}
    m._update_flow = lambda *a: "flow n/a"

    async def handled(sig):
        calls["handled"].append(sig.side)

    async def no_exit(*a):
        pass
    m._handle_signal, m._check_exit_conditions = handled, no_exit
    return m, calls


def _c(t):
    return {"time": t, "open": 2700.0, "high": 2701.0, "low": 2699.0, "close": 2700.0}


@test
def main_signal_never_doubles_an_open_position():
    # ETH long still open across the 05:30 reset; a morning SHORT signal must not
    # become a second live order on the same coin (it would net/flip the long).
    import main as MAIN
    from core.state import BotState
    m, calls = _candle_monitor([_c(900000)], signal=main_signal("SELL"),
                               trailing={"ETHUSD": {"side": "BUY", "entry": 2650.0, "sl": 2630.0}})
    run(m._process_symbol("ETHUSD"))
    check(calls["handled"] == [], f"main signal on a coin already in a trade must be skipped: {calls}")

    st = BotState()

    class Eng:
        async def fetch_and_set_levels(self):
            for s in list(st.levels):
                st.set_levels(s, pdh=2743.0, pdl=2600.0)
            return True
    mon = type("Mon", (), {"_trailing": {"ETHUSD": {"side": "BUY"}}, "candle_memory": lambda self: {}})()
    orig = MAIN.persistence.save_state
    MAIN.persistence.save_state = lambda *a, **k: None
    try:
        run(MAIN.daily_reset(st, Eng(), FakeTelegram(), mon))
    finally:
        MAIN.persistence.save_state = orig
    check(st.levels["ETHUSD"].in_trade is True, "daily reset must keep an open coin marked in_trade")
    others = [s for s, lv in st.levels.items() if s != "ETHUSD" and lv and lv.in_trade]
    check(others == [], f"only the open coin is marked in_trade, got {others}")


@test
def older_candle_is_not_processed_again():
    m, calls = _candle_monitor([_c(1800000), _c(900000), _c(1800000), _c(2700000)])
    for _ in range(4):
        run(m._process_symbol("ETHUSD"))
    check(calls["engine"] == [1800000, 2700000],
          f"an older or repeated candle must never reach the strategy again: {calls['engine']}")


@test
def restart_does_not_replay_the_last_candle():
    # Before a restart the 11:15 candle was processed (and the snapshot saved).
    # After it, the exchange returns that same closed candle again.
    import json
    m1, _ = _candle_monitor([_c(900000)])
    run(m1._process_symbol("ETHUSD"))
    m1.engine._last_candle = {"ETHUSD": _c(900000)}
    mem = json.loads(json.dumps(m1.candle_memory()))
    m2, c2 = _candle_monitor([_c(900000), _c(1800000)])
    m2.restore_candles(mem)
    run(m2._process_symbol("ETHUSD"))
    run(m2._process_symbol("ETHUSD"))
    check(c2["engine"] == [1800000], f"the already-processed candle must not run again: {c2['engine']}")
    check(m2.engine._last_candle.get("ETHUSD", {}).get("time") == 900000,
          "the strategy's previous candle (inside-bar check) is restored")


@test
def failed_positions_call_never_closes_trades():
    from exchange.coindcx import CoinDCXClient, PositionsUnavailable
    cdx = CoinDCXClient.__new__(CoinDCXClient)
    cdx.last_error = "Request timed out"

    async def fail(*a):
        return None
    cdx._post = fail
    try:
        run(cdx.get_open_positions())
        raised = False
    except PositionsUnavailable:
        raised = True
    check(raised, "a failed positions call must raise, not return {} (= 'nothing open')")

    # reconcile and the exit path must keep the trade when positions are unknown
    from core.agents.risk_agent import RiskAgent
    m = make_monitor(symbol="SOLUSD", pdh=121.0, pdl=117.0)

    class X(FakeExchange):
        async def get_open_positions(self):
            raise PositionsUnavailable("timeout")
    m.coindcx = X()
    m.risk = RiskAgent(); m.risk.realised_usd, m.risk.seen = 0.0, []
    tr = {"side": "BUY", "entry": 119.0, "sl": 118.0, "live_sl": 118.0, "tp": 120.5,
          "qty_open": 4.2, "opened_at": "sol-1"}
    m._trailing = {"SOLUSD": tr}
    m._orphan_alerted = set()
    run(m._reconcile_positions())
    check("SOLUSD" in m._trailing and m.risk.realised_usd == 0.0,
          "reconcile with unknown positions must not close or book anything")
    run(m._exit_position("SOLUSD", tr, exit_price=118.0, reason="sl_hit", label="Stop"))
    check("SOLUSD" in m._trailing and tr.get("retry_close", {}).get("reason") == "sl_hit"
          and m.risk.realised_usd == 0.0, "exit with unknown positions is postponed, not booked")


@test
def failed_close_keeps_tracking_and_retries():
    from core.agents.risk_agent import RiskAgent
    m = make_monitor(symbol="SOLUSD", pdh=121.0, pdl=117.0)

    class X(FakeExchange):
        ok = False
        async def get_open_positions(self):
            return {"SOLUSD": 4.2}
        async def close_position_market(self, *a):
            return X.ok
        async def get_orderbook(self, *a, **k):
            raise RuntimeError("no book in test")
    m.coindcx = X()
    m.risk = RiskAgent(); m.risk.realised_usd, m.risk.seen = 0.0, []
    logged = []
    m._log_close = lambda *a, **k: logged.append(k.get("reason"))
    tr = {"side": "BUY", "entry": 119.0, "sl": 118.0, "live_sl": 118.0, "tp": 120.5,
          "qty_open": 4.2, "opened_at": "sol-2"}
    m._trailing = {"SOLUSD": tr}
    run(m._exit_position("SOLUSD", tr, exit_price=118.95, reason="timeout", label="Closed — 24h"))
    check("SOLUSD" in m._trailing and logged == [],
          "a failed market close must keep the position tracked and book nothing")
    X.ok = True
    c = {"open": 119.0, "high": 119.2, "low": 118.9, "close": 119.0, "time": 5}
    run(m._check_exit_conditions("SOLUSD", c, None))
    check("SOLUSD" not in m._trailing and logged == ["timeout"],
          f"the postponed exit is retried on the next candle (logged {logged})")


@test
def telegram_poll_backs_off_after_errors():
    import notifications.telegram as T
    slept = []
    orig_sleep, orig_cs = T.asyncio.sleep, T.aiohttp.ClientSession

    async def fake_sleep(s):
        slept.append(s)

    class Boom:
        def __init__(self, *a, **k):
            raise OSError("Temporary failure in name resolution")
    T.asyncio.sleep, T.aiohttp.ClientSession = fake_sleep, Boom
    try:
        bot = T.TelegramBot.__new__(T.TelegramBot)
        bot.token, bot.chat_id = "test", "1"
        bot.base_url = "http://invalid"
        for _ in range(3):
            run(bot.get_updates(offset=None, timeout=1))
    finally:
        T.asyncio.sleep, T.aiohttp.ClientSession = orig_sleep, orig_cs
    check(len(slept) == 3 and slept[0] >= 1 and slept[2] > slept[0],
          f"each failed poll must wait, increasingly (slept {slept})")


@test
def open_trades_managed_while_levels_missing():
    import core.monitor as M
    from core.state import BotState
    managed = []
    m = M.MarketMonitor.__new__(M.MarketMonitor)
    m.state = BotState()                    # levels never loaded (05:30 fetch failed)
    m.state.paused = True
    m._trailing = {"SOLUSD": {"side": "BUY"}}
    m._saved_open = ["SOLUSD"]

    async def proc(sym, entries_allowed=True):
        managed.append((sym, entries_allowed))

    async def rc():
        managed.append("reconcile")
    m._process_symbol, m._reconcile_positions = proc, rc
    orig_save = M.persistence.save_state
    M.persistence.save_state = lambda *a, **k: None

    async def go():
        try:
            await asyncio.wait_for(m.run(), timeout=0.05)
        except asyncio.TimeoutError:
            pass
    try:
        run(go())
    finally:
        M.persistence.save_state = orig_save
    check("reconcile" in managed and ("SOLUSD", False) in managed,
          f"paused / no levels: open trades are still reconciled and managed, never entered ({managed})")


@test
def yesterdays_snapshot_keeps_open_positions():
    import json
    import core.persistence as P
    with open(P.STATE_SNAPSHOT_PATH, "w") as f:
        json.dump({"date_ist": "2000-01-01", "levels": {"ETHUSD": None},
                   "trailing": {"ETHUSD": {"side": "BUY", "entry": 2650.0}}}, f)
    r = P.load_state()
    check(r is not None and "ETHUSD" in r["trailing"] and r["levels"] == {} and r["same_day"] is False,
          f"a stale snapshot drops its levels but keeps open positions: {r}")
    os.remove(P.STATE_SNAPSHOT_PATH)


# ── paper trading switch (2026-11-05) ─────────────────────────────────
@test
def trading_mode_defaults_live_and_typos_are_paper():
    import importlib
    import core.paper_exchange as PX
    check(PX.TRADING_MODE == "live" and PX.PAPER is False, "unset TRADING_MODE must stay LIVE")
    try:
        for raw, want in (("paper", "paper"), (" Paper ", "paper"), ("live", "live"),
                          ("LIVE", "live"), ("papr", "paper"), ("", "paper")):
            os.environ["TRADING_MODE"] = raw
            importlib.reload(PX)
            check(PX.TRADING_MODE == want, f"TRADING_MODE={raw!r} must mean {want}, got {PX.TRADING_MODE}")
    finally:
        os.environ.pop("TRADING_MODE", None)
        importlib.reload(PX)


@test
def paper_covers_every_account_call():
    # Every CoinDCX method that sends a signed (account) request must be
    # simulated -- so a method added later can't silently trade real money.
    import inspect
    from exchange.coindcx import CoinDCXClient
    from core.paper_exchange import PaperExchange
    signed = [n for n, f in inspect.getmembers(CoinDCXClient, inspect.isfunction)
              if n != "_post" and "self._post(" in inspect.getsource(f)]
    missing = [n for n in signed if n not in PaperExchange.__dict__]
    check(len(signed) >= 10 and not missing, f"paper mode does not simulate: {missing}")


class _RealNoPost:
    """Stands in for CoinDCXClient: market data works, any signed POST is recorded."""
    def __init__(self):
        self.posts = []

    async def _post(self, endpoint, data=None):
        self.posts.append(endpoint)
        return None

    async def get_latest_15m_candle(self, sym):
        return {"time": 1, "open": 2700.0, "high": 2701.0, "low": 2699.0, "close": 2700.0}

    async def get_orderbook(self, *a, **k):
        raise RuntimeError("no book in test")


@test
def paper_trade_full_cycle_never_touches_the_account():
    import tempfile as _t
    from core.paper_exchange import PaperExchange
    from core.agents.risk_agent import RiskAgent
    from core.monitor import MarketMonitor
    path = os.path.join(_t.mkdtemp(), "paper_positions.json")
    real = _RealNoPost()
    px = PaperExchange(real, path=path)
    run(px.get_latest_15m_candle("ETHUSD"))
    m = make_monitor()
    m.coindcx = px
    m.risk = RiskAgent(); m.risk.realised_usd, m.risk.seen, m.risk.day_dir = 0.0, [], {}
    m._log_close = MarketMonitor._log_close.__get__(m)
    m._orphan_alerted = set()
    run(m._handle_signal(main_signal("SELL")))           # SELL 2700, SL 2716 -> TP 2676
    tr = m._trailing.get("ETHUSD")
    check(tr and abs(tr["tp"] - 2676.0) < 1e-9, f"paper entry tracked with the 1.5R target: {tr}")
    pos = run(px.get_open_positions())
    check(pos.get("ETHUSD", 0) < 0 and px.positions["ETHUSD"]["tp"] == tr["tp"],
          f"simulated SHORT position with exchange-side TP recorded: {px.positions}")
    check(PaperExchange(_RealNoPost(), path=path).positions.get("ETHUSD"),
          "simulated positions survive a restart")
    run(m._reconcile_positions())
    check("ETHUSD" in m._trailing, "reconcile sees the paper position as open")
    c = {"open": 2690.0, "high": 2692.0, "low": 2675.0, "close": 2680.0, "time": 2}
    run(m._check_exit_conditions("ETHUSD", c, None))
    check("ETHUSD" not in m._trailing and run(px.get_open_positions()) == {},
          "target reached -> paper position closed")
    check(m.risk.realised_usd > 0, f"paper P&L booked for the daily halt: {m.risk.realised_usd}")
    check(real.posts == [], f"paper mode must never send a signed request: {real.posts}")
    run(real._post("/exchange/v1/derivatives/futures/orders/create", {}))
    check(real.posts == [], "the real client's signed POST is disabled outright in paper mode")


@test
def paper_mode_is_visible_in_status_and_settings():
    import core.paper_exchange as PX
    from core import ops_reports
    PX.TRADING_MODE = "paper"
    try:
        check("PAPER" in ops_reports.status_text() and "PAPER" in ops_reports.settings_text(),
              "/status and /settings must say PAPER")
    finally:
        PX.TRADING_MODE = "live"
    check("LIVE" in ops_reports.status_text(), "/status says LIVE by default")


@test
def status_uptime_counts_from_bot_start():
    import inspect
    import main as MAIN
    src = inspect.getsource(MAIN.main)
    check("ops_reports.STARTED = time.time()" in src,
          "main() must start the /status uptime clock (it showed 0:00:00 on the first /status)")


# ── 2026-11-05 (2): futures prices, order safety, small fixes ──────────
def _cdx_with(get):
    from exchange.coindcx import CoinDCXClient
    c = CoinDCXClient.__new__(CoinDCXClient)
    c._get = get
    return c


@test
def futures_price_source_switch():
    import exchange.coindcx as X
    check(X.CANDLE_SOURCE == "spot", "spot stays the default (futures signals replayed worse in both halves)")
    X.CANDLE_SOURCE = "futures"
    try:
        _futures_price_source_checks()
    finally:
        X.CANDLE_SOURCE = "spot"


def _futures_price_source_checks():
    calls = []
    now = int(time.time() * 1000) // 900000 * 900000

    async def get(path, params=None):
        calls.append((path, params))
        if path == "/market_data/candlesticks":
            # forming candle (now) included, unsorted
            return {"s": "ok", "data": [{"time": now - 900000, "open": 1, "high": 2, "low": 0.5, "close": 1.5},
                                        {"time": now, "open": 1.5, "high": 1.6, "low": 1.4, "close": 1.55},
                                        {"time": now - 1800000, "open": 1, "high": 1, "low": 1, "close": 1}]}
        return {"ts": 1, "bids": {"99": "1", "98": "1", "97": "1"}, "asks": {"101": "1", "100": "2", "102": "1"}}
    c = _cdx_with(get)
    k = run(c.get_latest_15m_candle("ETHUSD"))
    path, prm = calls[0]
    check(path == "/market_data/candlesticks" and prm["pcode"] == "f" and prm["resolution"] == "15"
          and prm["from"] < 10 ** 11, f"futures candlesticks, seconds not ms: {calls[0]}")
    check(k and k["time"] == now - 900000 and k["close"] == 1.5, f"last CLOSED candle, never the forming one: {k}")
    b = run(c.get_orderbook("ETHUSD", depth=2))
    check(calls[-1][0] == "/market_data/v3/orderbook/B-ETH_USDT-futures/10", f"futures order book: {calls[-1][0]}")
    check(b["bids"] == {99.0: 1.0, 98.0: 1.0} and b["asks"] == {100.0: 2.0, 101.0: 1.0},
          f"nearest levels each side, trimmed to depth: {b}")


@test
def latest_candle_chosen_by_time_not_position():
    # Reply WITHOUT the new forming candle: "second-to-last" would be stale.
    now = int(time.time() * 1000) // 900000 * 900000

    async def get(path, params=None):
        return [{"time": now - 1800000, "open": 1, "high": 1, "low": 1, "close": 1},
                {"time": now - 900000, "open": 2, "high": 2, "low": 2, "close": 2}]
    k = run(_cdx_with(get).get_latest_15m_candle("ETHUSD"))
    check(k and k["time"] == now - 900000, f"must return the newest closed candle: {k}")


@test
def breakeven_retried_on_exchange_until_set():
    from core.strategy import Signal

    class X(FakeExchange):
        ok, moves = False, []
        async def update_stop_loss(self, sym, new_sl_price=None):
            X.moves.append(new_sl_price); return X.ok
        async def get_open_positions(self): return {"TAOUSD": 1.0} if self.orders else {}
        async def get_orderbook(self, *a, **k): raise RuntimeError("no book in test")
    m = make_monitor(symbol="TAOUSD", pdh=308.0, pdl=288.0)
    m.coindcx = X()
    run(m._handle_signal(Signal("TAOUSD", "SELL", 305.74, 310.59, 308.0, 288.0, swept_level=308.0)))
    c = lambda h, l, cl, t: {"open": cl, "high": h, "low": l, "close": cl, "time": t}
    run(m._check_exit_conditions("TAOUSD", c(306.0, 300.80, 301.5, 1), None))    # +1R, exchange fails
    tr = m._trailing["TAOUSD"]
    check(tr["live_sl"] == 305.74 and tr.get("be_exchange_pending"), "failed exchange breakeven is remembered")
    X.ok = True
    run(m._check_exit_conditions("TAOUSD", c(303.0, 300.0, 301.0, 2), None))
    check(X.moves == [305.74, 305.74] and not tr.get("be_exchange_pending"),
          f"breakeven retried on the next candle until the exchange accepts it: {X.moves}")


@test
def unclear_order_reply_is_checked_on_the_exchange():
    import core.execution as E
    orig_sleep = E.asyncio.sleep

    async def no_wait(*a):
        pass
    E.asyncio.sleep = no_wait
    try:
        for err, appears, want in (("Request timed out", True, 1), ("Request timed out", False, 0),
                                   ('{"code":400,"message":"Insufficient funds"}', True, 0)):
            class X(FakeExchange):
                calls = 0
                async def place_market_order(self, **k):
                    return {"id": None, "error": err}
                async def get_open_positions(self):
                    X.calls += 1
                    return {"ETHUSD": -0.18} if (appears and X.calls > 1) else {}
            m = make_monitor()
            m.coindcx = X()
            run(m._handle_signal(main_signal("SELL")))
            check(len(m._trailing) == want,
                  f"order reply {err!r}, position {'appeared' if appears else 'absent'}: "
                  f"tracked {len(m._trailing)}, expected {want}")
            if want:
                check(m.coindcx.tp is not None, "an unconfirmed fill still gets its TP set")
    finally:
        E.asyncio.sleep = orig_sleep


@test
def setup_alert_does_not_delay_the_order():
    events = []

    class SlowTG(FakeTelegram):
        async def send_alert(self, msg):
            if "Setup Detected" in msg:
                await asyncio.sleep(0.2)
            events.append("alert:" + msg.split("*")[1] if "*" in msg else msg[:10])

    class X(FakeExchange):
        async def place_market_order(self, **k):
            events.append("order")
            return {"id": "t", "quantity": k["quantity"]}
    m = make_monitor()
    m.coindcx, m.telegram = X(), SlowTG()

    async def go():
        await m._handle_signal(main_signal("SELL"))
        await asyncio.sleep(0.3)
    run(go())
    check(events.index("order") < events.index("alert:Setup Detected"),
          f"the order must not wait for the Setup Detected alert: {events}")


@test
def risk_tier_exactly_800_is_full_size():
    from core.agents.risk_agent import RiskAgent
    # binary-exact numbers: (2/128) x $40 x 10 = $6.25, x 128 INR/$ = exactly ₹800
    tier, _, inr = RiskAgent.inr_tier(128.0, 126.0, 40, 10, 800, 1300, 128.0)
    check(inr == 800 and tier == "FULL", f"₹800 is full size (spec: <= ₹800), got {tier} at ₹{inr}")
    tier, _, _ = RiskAgent.inr_tier(128.0, 125.99, 40, 10, 800, 1300, 128.0)
    check(tier == "STAGED", "just above ₹800 is half size")


@test
def commands_with_bot_name_work():
    src = open(os.path.join(ROOT, "core", "command_listener.py")).read()
    check('text == "/trades"' not in src and 'text == "/state"' not in src and 'text == "/help"' not in src,
          "/trades@Bot, /state@Bot and /help@Bot must match (compare cmd, not text)")


@test
def todays_trade_flag_saved_immediately():
    import core.execution as E
    saved = []
    orig = E.persistence.save_state
    E.persistence.save_state = lambda st, *a, **k: saved.append(st.levels["ETHUSD"].auto_traded_today)
    try:
        class X(FakeExchange):
            async def place_market_order(self, **k):
                return {"id": None, "error": '{"code":400,"message":"Insufficient funds"}'}
        m = make_monitor()
        m.coindcx = X()
        run(m._handle_signal(main_signal("SELL")))
    finally:
        E.persistence.save_state = orig
    check(True in saved, "the used-today flag is saved before the order goes out")


# ── order-book recorder (2026-11-06, log-only) ─────────────────────────
class _BookCDX:
    def __init__(self, fail=False):
        self.calls, self.fail = 0, fail

    async def get_futures_book(self, sym):
        self.calls += 1
        if self.fail:
            raise RuntimeError("api down")
        return {"bids": {99.0: 5.0, 99.5: 1.0}, "asks": {100.5: 2.0, 100.0: 300.0}, "ts": 1}


def _read_books(d):
    import gzip, json
    rows = []
    for name in sorted(os.listdir(d)):
        with gzip.open(os.path.join(d, name), "rt") as f:
            rows += [json.loads(x) for x in f]
    return rows


@test
def book_recorder_records_only_near_levels():
    import tempfile as _t
    import core.book_recorder as BR
    check(BR.BOOK_RECORDER is True, "recorder is on by default (log-only)")
    tmp = _t.mkdtemp()
    cdx = _BookCDX()
    rec = BR.BookRecorder(cdx, persist_dir=tmp)

    async def go():
        rec.maybe_record("SOLUSD", 100.0, [("PDH", 105.0), ("PDL", 90.0)])     # 5% away: nothing
        rec.maybe_record("SOLUSD", 100.0, [("PDH", 100.8), ("LM-low", 99.5)])  # within 1%: record
        rec.maybe_record("SOLUSD", 100.0, [("PDH", 100.8)])                    # in flight: skipped
        await asyncio.sleep(0.05)
    run(go())
    rows = _read_books(os.path.join(tmp, "orderbook"))
    check(cdx.calls == 1 and len(rows) == 1, f"one fetch, one snapshot (calls {cdx.calls}, rows {len(rows)})")
    r = rows[0]
    check(r["s"] == "SOLUSD" and r["c"] == 100.0 and r["lv"] == [["PDH", 100.8], ["LM-low", 99.5]],
          f"snapshot names the nearby levels: {r}")
    check(r["b"][0] == [99.5, 1.0] and r["a"][0] == [100.0, 300.0],
          "book stored best price first on each side (walls visible as big qty)")


@test
def book_recorder_never_breaks_the_bot():
    import tempfile as _t
    import core.book_recorder as BR
    rec = BR.BookRecorder(_BookCDX(fail=True), persist_dir=_t.mkdtemp())

    async def go():
        rec.maybe_record("RIFUSD", 0.06, [("PDL", 0.0601)])
        await asyncio.sleep(0.05)
        rec.maybe_record("RIFUSD", 0.06, [("PDL", 0.0601)])                    # free again after a failure
        await asyncio.sleep(0.05)
    run(go())
    check(rec.failures == 2 and not rec._busy, "a failed fetch is counted and skipped, nothing raised")
    BR.BOOK_RECORDER = False
    try:
        cdx = _BookCDX(); rec2 = BR.BookRecorder(cdx, persist_dir=_t.mkdtemp())

        async def go2():
            rec2.maybe_record("RIFUSD", 0.06, [("PDL", 0.0601)])
            await asyncio.sleep(0.02)
        run(go2())
        check(cdx.calls == 0, "BOOK_RECORDER=off records nothing")
    finally:
        BR.BOOK_RECORDER = True


@test
def book_recorder_keeps_45_days():
    import tempfile as _t
    import core.book_recorder as BR
    tmp = _t.mkdtemp(); d = os.path.join(tmp, "orderbook"); os.makedirs(d)
    for name in ("2020-01-01.jsonl.gz", "2099-01-01.jsonl.gz"):
        open(os.path.join(d, name), "w").close()
    rec = BR.BookRecorder(_BookCDX(), persist_dir=tmp)
    rec._write(int(time.time() * 1000), {"t": 1})
    left = sorted(os.listdir(d))
    check("2020-01-01.jsonl.gz" not in left and "2099-01-01.jsonl.gz" in left and len(left) == 2,
          f"files older than 45 days are deleted, newer kept: {left}")


@test
def monitor_feeds_recorder_its_levels():
    m, _ = _candle_monitor([_c(900000)])
    seen = []
    m.books = type("B", (), {"maybe_record": lambda self, *a: seen.append(a)})()
    m.liqmap = type("L", (), {"levels": {"ETHUSD": [{"k": "high", "p": 2710.0}]}})()
    import core.agents.liquidity_map_agent as LM
    run(m._process_symbol("ETHUSD"))
    check(seen and seen[0][0] == "ETHUSD" and seen[0][1] == 2700.0
          and seen[0][2] == [("PDH", 2743.0), ("PDL", 2600.0)],
          f"Liquidity Map off: the recorder gets PDH/PDL only, never its stale levels: {seen}")
    LM.LIQMAP_MODE = "live"
    try:
        m2, _ = _candle_monitor([_c(900000)])
        m2.books, m2.liqmap = m.books, m.liqmap
        seen.clear()
        run(m2._process_symbol("ETHUSD"))
    finally:
        LM.LIQMAP_MODE = "off"
    check(seen and seen[0][2] == [("PDH", 2743.0), ("PDL", 2600.0), ("LM-high", 2710.0)],
          f"Liquidity Map live: its levels are tracked too: {seen}")


@test
def overnight_polls_every_coin_but_never_enters():
    # 23:00-05:30 IST with NO open trade: every coin is still polled (candle log +
    # order-book recorder), the strategy and sub-agents never run.
    import core.monitor as M
    from core.state import BotState, DailyLevel
    calls = {"engine": 0, "handled": 0, "recorded": set()}

    class Eng:
        _last_candle, pending_expiry_alerts = {}, []

        def process_candle(self, *a):
            calls["engine"] += 1

    class CDX:
        t = 0

        async def get_latest_15m_candle(self, sym):
            CDX.t += 900000
            return {"time": CDX.t, "open": 1, "high": 1, "low": 1, "close": 1.0}

    class Flow:
        async def poll(self, sym):
            pass
    m = M.MarketMonitor.__new__(M.MarketMonitor)
    m.state = BotState()
    for s in M.SYMBOLS:
        m.state.levels[s] = DailyLevel(pdh=1.005, pdl=0.9)
    m.coindcx, m.engine, m.flow, m._offhours_logged, m._saved_open = CDX(), Eng(), Flow(), False, []
    m._trailing, m._last_candle_time, m._last_candle = {}, {}, {}
    m._loops_since_save, m._SAVE_EVERY_N_LOOPS = 0, 999
    m._update_flow = lambda *a: "flow n/a"
    m.books = type("B", (), {"maybe_record": lambda self, sym, *a: calls["recorded"].add(sym)})()
    m._is_trading_hours = lambda: False

    async def handled(*a):
        calls["handled"] += 1
    m._handle_signal = handled
    orig_poll, orig_save = M.POLL_INTERVAL_SECONDS, M.persistence.save_state
    M.POLL_INTERVAL_SECONDS, M.persistence.save_state = 0.01, (lambda *a, **k: None)

    async def go():
        try:
            await asyncio.wait_for(m.run(), timeout=0.1)
        except asyncio.TimeoutError:
            pass
    try:
        run(go())
    finally:
        M.POLL_INTERVAL_SECONDS, M.persistence.save_state = orig_poll, orig_save
    check(calls["recorded"] == set(M.SYMBOLS), f"every coin polled overnight: {sorted(calls['recorded'])}")
    check(calls["engine"] == 0 and calls["handled"] == 0, "no strategy, no entries overnight")


# ── SMC entry model (2026-12-19, owner's reel) ─────────────────────────
def _smc_candles(retest):
    """The reel's long: range under 104, sweep below PDL 100, rally that breaks
    the range high (BOS) leaving an FVG 102-103, then `retest`."""
    k = lambda o, h, l, c: {"open": o, "high": h, "low": l, "close": c}
    cs = [k(102, 104, 101, 103) if i % 2 else k(103, 103.5, 101.5, 102) for i in range(10)]
    cs += [k(101.5, 101.5, 99.5, 100.5),       # sweep: 0.5% below PDL, closes back above
           k(100.5, 102, 100.2, 101.8),
           k(101.8, 103.5, 101.6, 103.3),
           k(103.3, 106, 103.0, 105.8),          # BOS: close above range high 104; FVG 102-103
           retest]
    for i, c in enumerate(cs):
        c["time"] = (i + 1) * 900000
    return cs


def _smc_run(tier, candles, mirror=False, stop="tight", rules="strict"):
    import core.smc_engine as SE
    from core.smc_engine import SmcEngine
    SE.SMC_STOP, SE.SMC_RULES = stop, rules
    from core.state import BotState, DailyLevel
    st = BotState(); st.levels["SOLUSD"] = DailyLevel(pdh=120.0, pdl=100.0)
    if mirror:   # same chart flipped around 110: PDH 120 <-> PDL 100, a SHORT setup
        candles = [{"open": 220 - c["open"], "high": 220 - c["low"], "low": 220 - c["high"],
                    "close": 220 - c["close"], "time": c["time"]} for c in candles]
    eng = SmcEngine(None, st, tier=tier)
    out = []
    for i, c in enumerate(candles):
        sig = eng.process_candle("SOLUSD", c)
        if sig:
            out.append((i, sig))
    return out


@test
def smc_tiers_fire_where_the_reel_says():
    fvg_retest = {"open": 105.8, "high": 106, "low": 102.8, "close": 103.5}
    level_retest = {"open": 105.8, "high": 106, "low": 103.9, "close": 104.6}
    t1 = _smc_run(1, _smc_candles(fvg_retest))
    check(len(t1) == 1 and t1[0][0] == 10 and t1[0][1].entry_price == 100.5 and t1[0][1].sl_price == 99.5
          and t1[0][1].tp_r == 2.0, f"tier 1: sweep candle close, stop at sweep low, 1:2 — {t1}")
    t2 = _smc_run(2, _smc_candles(fvg_retest))
    check(len(t2) == 1 and t2[0][0] == 13 and t2[0][1].entry_price == 105.8 and t2[0][1].sl_price == 99.5,
          f"tier 2: BOS candle close, stop at sweep low — {t2}")
    t3 = _smc_run(3, _smc_candles(level_retest))
    check(len(t3) == 1 and t3[0][0] == 14 and t3[0][1].entry_price == 104.6 and t3[0][1].sl_price == 103.9
          and t3[0][1].tp_r == 3.0, f"tier 3: retest of the broken range high, tight stop, 1:3 — {t3}")
    check(_smc_run(3, _smc_candles(fvg_retest)) == [], "tier 3: a close back below the level is no retest")
    t4 = _smc_run(4, _smc_candles(fvg_retest))
    check(len(t4) == 1 and t4[0][0] == 14 and t4[0][1].entry_price == 103.5 and t4[0][1].sl_price == 102.0
          and t4[0][1].side == "BUY" and t4[0][1].no_breakeven,
          f"tier 4: retest INTO the FVG 102-103, stop below the FVG, 1:3, no breakeven — {t4}")
    check(_smc_run(4, _smc_candles(level_retest)) == [], "tier 4: no entry unless price trades into the FVG")


@test
def smc_short_mirrors_long_and_needs_bos():
    fvg_retest = {"open": 105.8, "high": 106, "low": 102.8, "close": 103.5}
    s4 = _smc_run(4, _smc_candles(fvg_retest), mirror=True)
    check(len(s4) == 1 and s4[0][1].side == "SELL" and abs(s4[0][1].entry_price - 116.5) < 1e-9
          and abs(s4[0][1].sl_price - 118.0) < 1e-9, f"short = exact mirror of the long — {s4}")
    no_bos = _smc_candles(fvg_retest)
    no_bos[13] = {"open": 103.3, "high": 103.9, "low": 103.0, "close": 103.8, "time": no_bos[13]["time"]}
    no_bos[14] = {"open": 103.8, "high": 103.9, "low": 102.8, "close": 103.5, "time": no_bos[14]["time"]}
    for tier in (2, 3, 4):
        check(_smc_run(tier, no_bos) == [], f"tier {tier}: no break of structure, no trade")


@test
def smc_defaults_and_sweep_stop():
    import core.smc_engine as SE
    import importlib
    importlib.reload(SE)
    check(SE.ENTRY_MODEL == "smc4" and SE.SMC_STOP == "sweep" and SE.SMC_RULES == "relaxed",
          f"defaults: tier 4, relaxed rules, stop at the sweep extreme "
          f"(got {SE.ENTRY_MODEL}/{SE.SMC_RULES}/{SE.SMC_STOP})")
    level_retest = {"open": 105.8, "high": 106, "low": 103.9, "close": 104.6}
    t3 = _smc_run(3, _smc_candles(level_retest), stop="sweep")
    check(len(t3) == 1 and t3[0][1].sl_price == 99.5, f"sweep stop = the sweep low 99.5 — {t3}")


@test
def smc_order_uses_tier_target_and_no_breakeven():
    m = make_monitor(symbol="SOLUSD", pdh=120.0, pdl=100.0)
    from core.strategy import Signal
    sig = Signal("SOLUSD", "BUY", 103.5, 102.0, 120.0, 100.0, swept_level=100.0)
    sig.tp_r, sig.no_breakeven = 3.0, True
    run(m._handle_signal(sig))
    tr = m._trailing["SOLUSD"]
    check(abs(tr["tp"] - 108.0) < 1e-9 and abs(m.coindcx.tp - 108.0) < 1e-9,
          f"1:3 target on the exchange: {tr['tp']}")
    check(tr["be_done"] is True, "SMC trades never move the stop to breakeven")


@test
def smc_windows_count_time_not_history_position():
    # Regression: windows were counted by position in a rolling 64-candle
    # history, which stops moving once full -- setups never expired.
    k = lambda o, h, l, c: {"open": o, "high": h, "low": l, "close": c}
    cs = [k(102, 104, 101, 103) if i % 2 else k(103, 103.5, 101.5, 102) for i in range(70)]
    cs += [k(101.5, 101.5, 99.5, 100.5)]                          # sweep
    cs += [k(100.6, 101.0, 100.4, 100.8) for _ in range(20)]      # 20 quiet candles: > BOS_WINDOW
    cs += [k(100.8, 106, 100.7, 105.8)]                           # late "BOS"
    for i, c in enumerate(cs):
        c["time"] = (i + 1) * 900000
    check(_smc_run(2, cs) == [], "a BOS after the 16-candle window must not trade")
    early = cs[:72] + [k(100.8, 106, 100.7, 105.8) | {"time": 73 * 900000}]
    check(len(_smc_run(2, early)) == 1, "a BOS inside the window still trades (history already full)")


def _relaxed_candles(quiet=0, deeper=False):
    """A long on PDL 100 that only RELAXED rules take: swing high 104.5 (candle 4),
    a sweep just 0.05% below PDL, BOS close 105.0, retest of 104.5."""
    k = lambda o, h, l, c: {"open": o, "high": h, "low": l, "close": c}
    cs = [k(101, 101.5, 100.8, 101.3), k(101.3, 102, 101.1, 101.9), k(101.9, 103, 101.8, 102.8),
          k(102.8, 103.6, 102.5, 103.4), k(103.4, 104.5, 103.2, 103.6),          # swing high 104.5
          k(103.6, 103.8, 102.4, 102.6), k(102.6, 102.9, 101.6, 101.8), k(101.8, 102.0, 100.9, 101.1),
          k(101.1, 101.3, 100.4, 100.6),
          k(100.6, 100.8, 99.95, 100.3)]                                          # sweep: only 0.05%
    cs += [k(100.3, 100.6, 100.1, 100.4) for _ in range(quiet)]                    # > 4 h of nothing
    cs += [k(100.3, 101.5, 100.2, 101.4), k(101.4, 103.0, 101.3, 102.9),
           k(102.9, 105.2, 102.6, 105.0)]                                         # BOS above 104.5
    if deeper:                                                                    # new low after BOS
        cs += [k(105.0, 105.1, 99.7, 100.2), k(100.2, 103.0, 100.1, 102.9), k(102.9, 105.0, 102.7, 104.9)]
    cs += [k(105.0, 105.3, 104.3, 104.8)]                                         # retest of 104.5
    for i, c in enumerate(cs):
        c["time"] = (i + 1) * 900000
    return cs


@test
def smc_relaxed_rules():
    r = _smc_run(3, _relaxed_candles(), stop="sweep", rules="relaxed")
    check(len(r) == 1 and r[0][1].entry_price == 104.8 and r[0][1].sl_price == 99.95,
          f"relaxed: a 0.05% sweep counts, structure = swing high 104.5, retest entry — {r}")
    check(_smc_run(3, _relaxed_candles(), stop="sweep", rules="strict") == [],
          "strict: the same 0.05% sweep is below the 0.2% minimum, no trade")
    r = _smc_run(3, _relaxed_candles(quiet=20), stop="sweep", rules="relaxed")
    check(len(r) == 1, f"relaxed: no time window — BOS 20+ candles after the sweep still trades — {r}")
    r = _smc_run(3, _relaxed_candles(deeper=True), stop="sweep", rules="relaxed")
    check(len(r) == 1 and r[0][1].sl_price == 99.7 and r[0][1].entry_price == 104.8,
          f"relaxed: a lower low after the BOS restarts the setup from it (stop 99.7), no cancel — {r}")
    s = _smc_run(3, _relaxed_candles(), mirror=True, stop="sweep", rules="relaxed")
    check(len(s) == 1 and s[0][1].side == "SELL" and abs(s[0][1].sl_price - 120.05) < 1e-9,
          f"relaxed short mirrors the long — {s}")


# ── runner ─────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import logging
    logging.disable(logging.CRITICAL)
    failed = 0
    for fn in RESULTS:
        try:
            fn()
            print(f"  PASS  {fn.__name__}")
        except Exception as e:
            failed += 1
            print(f"  FAIL  {fn.__name__}: {e}")
            if not isinstance(e, AssertionError):
                traceback.print_exc()
    print(f"\n{len(RESULTS) - failed}/{len(RESULTS)} passed")
    sys.exit(1 if failed else 0)
