"""Convert public catalyst recommendations using private, completed market evidence."""

from datetime import datetime, timedelta
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from math import isfinite

from ..data.provider import DataProviderError
from ..strategies.orb_vwap import OrbVwapConfig
from .trading_plan import TradingPlan

WATCH_DATA_REASONS = {
    "AI_WATCH_INDICATOR_WARMUP": "Warming up volume (21 completed session candles required)",
    "AI_WATCH_MISSING_CANDLES": "Missing completed session candles",
    "AI_WATCH_STALE_CANDLES": "Latest completed candle is stale",
    "AI_WATCH_INVALID_CANDLES": "Invalid candle values or timestamps",
    "AI_WATCH_COMPLETED_DATA_UNAVAILABLE": "Completed data unavailable (unspecified)",
}


def watch_condition(candidate, bars, session, at, *, volume_threshold=None):
    if at >= datetime.fromisoformat(candidate["expires_at"]):
        return "AI_PLAN_EXPIRED"
    if not session.is_before_entry_cutoff(at):
        return "AI_PLAN_ENTRY_CUTOFF"
    condition = candidate.get("condition")
    if condition not in {"BREAKOUT", "VWAP_PULLBACK", "MOMENTUM"}:
        return "AI_WATCH_ADVISORY_ONLY"
    step = timedelta(minutes=5)
    index = bars.index.tz_convert(session.zone)
    local = at.astimezone(session.zone)
    day = bars.loc[(index.date == local.date()) & (index.time >= session.market_open)
                   & (bars.index <= at - step)]
    window = OrbVwapConfig().volume_ma_window

    def unavailable(reason):
        return ("AI_WATCH_" + reason if session.timezone in {"Asia/Kolkata", "Asia/Calcutta"}
                else "AI_WATCH_COMPLETED_DATA_UNAVAILABLE")

    opening = datetime.combine(local.date(), session.market_open, session.zone)
    expected = (local - opening) // step
    if day.empty:
        return unavailable("INDICATOR_WARMUP" if expected < 1 else "MISSING_CANDLES")
    values = day[["high", "low", "close", "volume"]]
    if (not day.index.is_monotonic_increasing or day.index.has_duplicates
            or (values <= 0).any().any() or not all(isfinite(v) for row in values.to_numpy() for v in row)):
        return unavailable("INVALID_CANDLES")
    if not day.index.to_series().diff().dropna().eq(step).all():
        return unavailable("MISSING_CANDLES")
    if not step <= at - day.index[-1] < 2 * step:
        return unavailable("STALE_CANDLES")
    if len(day) < window + 1:
        return unavailable("MISSING_CANDLES" if len(day) < expected else "INDICATOR_WARMUP")
    now, previous = day.iloc[-1], day.iloc[-2]
    threshold = OrbVwapConfig().volume_spike_threshold if volume_threshold is None else volume_threshold
    if now.volume < day.volume.iloc[-window-1:-1].mean() * threshold:
        return "AI_WATCH_VOLUME_UNCONFIRMED"
    buy = candidate["direction"] == "LONG"
    if condition == "BREAKOUT":
        trigger = day.iloc[-4:-1]
        passed = now.close > trigger.high.max() if buy else now.close < trigger.low.min()
    elif condition == "MOMENTUM":
        earlier = day.close.iloc[-3]
        passed = now.close > previous.close > earlier if buy else now.close < previous.close < earlier
    else:
        cumulative_vwap = (((day.high + day.low + day.close) / 3 * day.volume).cumsum()
                           / day.volume.cumsum())
        passed = (previous.low <= cumulative_vwap.iloc[-2] < now.close and now.close > cumulative_vwap.iloc[-1]
                  if buy else previous.high >= cumulative_vwap.iloc[-2] > now.close
                  and now.close < cumulative_vwap.iloc[-1])
    return None if passed else "AI_WATCH_WAITING_FOR_TRIGGER"


def direct_plan(candidate, instrument, provider, clock, *, slippage_bps, book_provider="upstox"):
    if candidate["decision"] not in {"BUY", "SHORT"}:
        return None, "AI_" + candidate["decision"]
    buy = candidate["decision"] == "BUY"
    if not buy and instrument.shortable is not True:
        return None, "AI_PLAN_SHORT_UNAVAILABLE"
    expiry = datetime.fromisoformat(candidate["expires_at"])
    try:
        quote = provider.get_quote(instrument)
    except DataProviderError:
        return None, f"{book_provider.upper()}_EVIDENCE_UNAVAILABLE"
    now = clock()
    if now >= expiry:
        return None, "AI_PLAN_EXPIRED"
    if (quote.provider != book_provider or not timedelta() <= now - quote.timestamp <= timedelta(seconds=30)
            or not all(value is not None and isfinite(value) for value in (quote.bid, quote.ask, quote.price))
            or not (0 < quote.bid <= quote.ask and quote.price > 0)):
        return None, f"{book_provider.upper()}_BOOK_UNAVAILABLE_OR_STALE"
    tick = Decimal(str(instrument.tick_size))

    def rounded(value, rounding):
        return float((value / tick).to_integral_value(rounding=rounding) * tick)

    sign = 1 if buy else -1
    slip = Decimal(str(slippage_bps)) / 10_000
    book = Decimal(str(quote.ask if buy else quote.bid))
    last = Decimal(str(quote.price))
    fill = book * (1 + sign * slip)
    stop_pct = Decimal(str(OrbVwapConfig().stop_loss_pct))
    stop = rounded(last * (1 - sign * stop_pct), ROUND_UP if buy else ROUND_DOWN)
    low = rounded(min(last, fill), ROUND_DOWN)
    high = rounded(max(last, fill), ROUND_UP)
    if not (0 < stop < low if buy else 0 < low <= high < stop):
        return None, "DIRECT_STOP_OFFSIDE"
    target_pct = candidate.get("target_pct")
    target = None
    if isinstance(target_pct, (int, float)) and not isinstance(target_pct, bool) and 0 < target_pct <= 10:
        edge = Decimal(str(high if buy else low))
        target = rounded(edge * (1 + sign * Decimal(str(target_pct)) / 100),
                         ROUND_UP if buy else ROUND_DOWN)
    return TradingPlan(
        entry_low=low, entry_high=high, worst_executable_entry=high if buy else low,
        stop=stop, target=target, expires_at=expiry, holding_minutes=120,
        confirmations=[{"kind": "LAST_AT_OR_ABOVE" if buy else "LAST_AT_OR_BELOW",
                        "level": low if buy else high}],
        invalidation=["Local intraday protective stop reached"], invalidate_last_at=stop,
    ), None


def relative_plan(candidate, instrument, provider, clock, *, slippage_bps):
    if candidate["decision"] == "WAIT":
        return None, "AI_WAIT"
    expiry = datetime.fromisoformat(candidate["expires_at"])
    end = clock()
    if end >= expiry:
        return None, "AI_PLAN_EXPIRED"
    buy = candidate["decision"] == "BUY"
    if not buy and instrument.shortable is not True:
        return None, "AI_PLAN_SHORT_UNAVAILABLE"
    try:
        bars = provider.get_ohlcv(instrument, "5m", end - timedelta(minutes=25), end)
        quote = provider.get_quote(instrument)
    except DataProviderError:
        return None, "UPSTOX_EVIDENCE_UNAVAILABLE"
    now = clock()
    if now >= expiry:
        return None, "AI_PLAN_EXPIRED"
    interval = timedelta(minutes=5)
    bars = bars.loc[bars.index <= end - interval].sort_index().tail(4)
    if (len(bars) != 4 or not interval <= now - bars.index[-1] < 2 * interval
            or any(bars.index[i] - bars.index[i - 1] != interval for i in range(1, 4))
            or any(not isfinite(value) or value <= 0 for row in bars[["high", "low", "close", "volume"]]
                   .to_numpy() for value in row)):
        return None, "COMPLETED_CANDLE_EVIDENCE_UNAVAILABLE"
    if (quote.provider != "upstox" or not timedelta() <= now - quote.timestamp <= timedelta(seconds=30)
            or not all(value is not None and isfinite(value) for value in (quote.bid, quote.ask, quote.price))
            or not (0 < quote.bid <= quote.ask and quote.price > 0)):
        return None, "UPSTOX_BOOK_UNAVAILABLE_OR_STALE"
    recent, signal = bars.iloc[:-1], bars.iloc[-1]
    level = float(recent.high.max() if buy else recent.low.min())
    anchor = float(signal.close)
    sign = 1 if buy else -1
    if sign * (anchor - level) <= 0:
        return None, "RELATIVE_BREAK_NOT_CONFIRMED"
    if signal.volume / recent.volume.mean() < candidate["relative_volume_min"]:
        return None, "RELATIVE_VOLUME_BELOW_THRESHOLD"
    chase = candidate["max_chase_pct"] / 100
    if sign * (anchor / level - 1) > chase:
        return None, "RELATIVE_MOVE_EXCESSIVE"
    slip = slippage_bps / 10_000
    executable = (quote.ask if buy else quote.bid) * (1 + sign * slip)
    if sign * (executable / level - 1) > chase:
        return None, "RELATIVE_MOVE_EXCESSIVE"

    tick = Decimal(str(instrument.tick_size))

    def rounded(price, *, up):
        return float((Decimal(str(price)) / tick).to_integral_value(
            rounding=ROUND_UP if up else ROUND_DOWN) * tick)

    trigger = rounded(level, up=buy)
    worst = rounded(Decimal(str(level)) * (1 + sign * Decimal(str(candidate["max_chase_pct"])) / 100),
                    up=not buy)
    low, high = sorted((trigger, worst))
    if not low <= executable <= high or sign * (worst - trigger) < 0:
        return None, "RELATIVE_EXECUTABLE_PRICE_OUTSIDE_RANGE"
    reference = Decimal(str(anchor))
    target = rounded(reference * (1 + sign * Decimal(str(candidate["target_pct"])) / 100), up=not buy)
    stop = rounded(reference * (1 - sign * Decimal(str(candidate["stop_pct"])) / 100), up=buy)
    if not (0 < stop < low <= high < target if buy else 0 < target < low <= high < stop):
        return None, "RELATIVE_TICK_BRACKET_INVALID"
    plan = TradingPlan(
        entry_low=low, entry_high=high, worst_executable_entry=worst, target=target,
        stop=stop, holding_minutes=candidate["holding_minutes"], expires_at=expiry,
        confirmations=[{"kind": "LAST_AT_OR_ABOVE" if buy else "LAST_AT_OR_BELOW", "level": trigger}],
        invalidation=candidate["failure_conditions"], invalidate_last_at=stop,
    )
    return plan, None
