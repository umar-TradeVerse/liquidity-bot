import dataclasses
"""
Liquidity Strategy Bot — CoinDCX
Entry point: starts scheduler + monitoring loop
"""
import asyncio
import time
import sys
import os
from typing import Optional
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
import pytz
from core.state import BotState, DailyLevel, SYMBOLS
from core.strategy import StrategyEngine
from core.paper_exchange import PAPER, TRADING_MODE, PaperExchange
from core.smc_engine import ENTRY_MODEL, SmcEngine
from core.monitor import MarketMonitor
from core import persistence, ops_reports
from core.command_listener import run_command_listener
from notifications.telegram import TelegramBot
from exchange.coindcx import CoinDCXClient
from utils.logger import setup_logger
logger = setup_logger("main")
IST = pytz.timezone("Asia/Kolkata")

# Set to True only if you want to force an immediate PDH/PDL fetch on
# startup regardless of time (useful for off-hours testing).
TESTING_FORCE_IMMEDIATE_FETCH = False


async def daily_reset(state: BotState, engine: StrategyEngine, telegram: TelegramBot,
                       monitor: Optional["MarketMonitor"] = None):
    """Runs at 5:30 AM IST — fetch PDH/PDL and reset daily counters."""
    logger.info("=== Daily Reset at 5:30 AM IST ===")

    # If a symbol was removed from SYMBOLS (watchlist restructuring) but
    # still has an open position, save its level BEFORE reset_daily()
    # wipes it — reset_daily() rebuilds state.levels using only the
    # current SYMBOLS list, so a de-listed symbol's data would otherwise
    # vanish here even though monitor._trailing (and the union-based
    # iteration in monitor.run()/_reconcile_positions) still expects it
    # to have a valid level to check exit conditions against.
    preserved_levels = {}
    if monitor is not None:
        for sym in monitor._trailing.keys():
            if sym not in SYMBOLS:
                existing = state.get_level(sym)
                if existing is not None:
                    preserved_levels[sym] = existing

    state.reset_daily()

    for sym, level in preserved_levels.items():
        state.levels[sym] = level
        logger.info(f"{sym} | De-listed but still open — preserved its level data across "
                   f"daily reset so exit monitoring keeps working until it closes.")

    success = await engine.fetch_and_set_levels()
    if not success:
        # Retry once
        logger.warning("PDH/PDL fetch failed — retrying in 30 seconds")
        await asyncio.sleep(30)
        success = await engine.fetch_and_set_levels()
        if not success:
            await telegram.send_alert(
                "⚠️ CRITICAL: Failed to fetch PDH/PDL after retry.\n"
                "Bot is paused for today. Manual intervention required."
            )
            state.paused = True
            return
    # 2026-11-05: a trade still open from yesterday keeps its symbol marked
    # in_trade -- reset_daily() rebuilt every level with in_trade=False, which
    # let the strategy arm and fire a second entry on a coin already in a trade.
    if monitor is not None:
        for sym in monitor._trailing:
            state.mark_in_trade(sym)
    # Snapshot immediately so a restart later today never reloads yesterday's
    # (now stale) state instead of today's freshly-reset levels.
    if monitor is not None:
        persistence.save_state(state, monitor._trailing, monitor.candle_memory())
    await telegram.send_alert(
        f"✅ Daily levels set:\n"
        f"{'='*30}\n" +
        "\n".join([
    f"*{sym}* | PDH: {lvl.pdh:.4f} | PDL: {lvl.pdl:.4f}"
    for sym, lvl in state.levels.items()
])
    )
    logger.info(f"Levels set: {state.levels}")


async def main():
    logger.info("Starting Liquidity Bot...")
    ops_reports.STARTED = time.time()   # /status uptime counts from here, not from the first /status
    # Init components
    coindcx = CoinDCXClient(
        api_key=os.getenv('COINDCX_API_KEY'),
        api_secret=os.getenv('COINDCX_API_SECRET')
    )
    if PAPER:
        # 2026-11-05: TRADING_MODE=paper -- no order ever reaches CoinDCX
        coindcx = PaperExchange(coindcx)
        logger.info("TRADING_MODE=paper — orders are SIMULATED, nothing is sent to CoinDCX")
    telegram = TelegramBot()
    if PAPER:
        telegram.prefix = "📝 PAPER — "
    state = BotState()
    # 2026-12-19: ENTRY_MODEL=classic keeps the original sweep->trigger->confirm
    # engine; smc1-4 use the sweep/BOS/retest/FVG model (core/smc_engine.py).
    engine = StrategyEngine(coindcx, state) if ENTRY_MODEL == "classic" else SmcEngine(coindcx, state)
    logger.info(f"Entry model: {ENTRY_MODEL}")
    monitor = MarketMonitor(coindcx, engine, state, telegram)
    # Test connections
    if not await telegram.test_connection():
        logger.error("Telegram connection failed — check BOT_TOKEN and CHAT_ID")
        sys.exit(1)
    await telegram.send_alert(f"🤖 Liquidity Bot started successfully ({TRADING_MODE.upper()} trading).")
    # Scheduler for 5:30 AM IST daily reset (runs every day, weekends included)
    scheduler = AsyncIOScheduler(timezone=IST)
    scheduler.add_job(
        daily_reset,
        CronTrigger(hour=5, minute=30, timezone=IST),
        args=[state, engine, telegram, monitor],
        id="daily_reset",
        replace_existing=True
    )
    # 2026-11-05: nightly log report to Telegram at 11:00 pm IST (no console needed)
    from core.command_listener import send_logs
    scheduler.add_job(
        send_logs,
        CronTrigger(hour=23, minute=0, timezone=IST),
        args=[telegram, 24, "Nightly report — "],
        id="nightly_logs",
        replace_existing=True
    )
    scheduler.start()
    # Restart recovery: if a same-day state snapshot exists (mounted volume,
    # see core/persistence.py), restore levels + in-flight trailing (SL/TP/
    # MFE-MAE tracking) BEFORE deciding whether to run daily_reset. This is
    # what stops a Railway restart mid-day from wiping sweep-in-progress
    # state and losing exit-condition tracking on any open position.
    restored = persistence.load_state()
    if restored:
        for sym, level_dict in restored["levels"].items():
            # Drop keys that no longer exist on DailyLevel (e.g. fields removed
            # in a later version) so an older snapshot on the volume can never
            # crash startup with an unexpected-keyword TypeError.
            if level_dict is not None:
                _known = {f.name for f in dataclasses.fields(DailyLevel)}
                level_dict = {k: v for k, v in level_dict.items() if k in _known}
            state.levels[sym] = DailyLevel(**level_dict) if level_dict is not None else None
        monitor.restore_trailing(restored["trailing"])
        monitor.restore_candles(restored.get("candles"))
        await telegram.send_alert(
            f"♻️ Restored today's state from snapshot "
            f"({len(restored['trailing'])} open position(s) reattached)."
        )

    # Run initial fetch if bot starts after 5:30 AM (or if testing override is on)
    # and we didn't just restore a same-day snapshot — a successful restore
    # already has today's levels, so re-fetching would be redundant (and
    # harmless, but noisy) rather than wrong.
    from datetime import datetime
    now = datetime.now(IST)
    started_after_530 = now.hour >= 5 and (now.hour > 5 or now.minute >= 30)
    if restored and state.levels_ready():
        logger.info("Same-day snapshot restored — skipping immediate daily_reset fetch")
    elif started_after_530:
        logger.info("Bot started after 5:30 AM — fetching today's levels immediately")
        await daily_reset(state, engine, telegram, monitor)
    elif TESTING_FORCE_IMMEDIATE_FETCH:
        logger.info("TESTING_FORCE_IMMEDIATE_FETCH is True — fetching levels immediately "
                    "even though it's before 5:30 AM IST")
        await daily_reset(state, engine, telegram, monitor)
    # Start monitoring loop + Telegram command listener (/trades, /state)
    # concurrently. The listener runs independently so a slow getUpdates
    # long-poll never delays candle processing.
    try:
        await asyncio.gather(
            monitor.run(),
            run_command_listener(telegram, monitor),
        )
    except KeyboardInterrupt:
        logger.info("Bot stopped by user")
    finally:
        scheduler.shutdown()
        await telegram.send_alert("🔴 Liquidity Bot stopped.")


if __name__ == "__main__":
    asyncio.run(main())
