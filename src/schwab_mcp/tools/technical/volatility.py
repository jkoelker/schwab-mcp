"""Volatility indicator tools: expected move, historical volatility."""

from __future__ import annotations

import datetime as _dt
import math
from collections.abc import Callable, Mapping
from typing import Annotated, Any, cast

import numpy as np
import pandas as pd
from mcp.server.mcpserver import MCPServer

from schwab_mcp.context import SchwabContext
from schwab_mcp.tools._registration import register_tool
from schwab_mcp.tools.utils import JSONType, call

from .base import (
    EndTime,
    Interval,
    StartTime,
    Symbol,
    ensure_columns,
    fetch_price_frame,
    history_details,
    normalize_interval,
)

__all__ = ["register"]

_WEEK_DAYS = 5
_MONTH_DAYS = 21
_YEAR_DAYS = 252
_YEAR_WEEKS = 52
_INTRADAY_REFERENCE_SESSIONS = 5
_REGULAR_OPEN = 9 * 60 + 30
_REGULAR_CLOSE = 16 * 60


def _volatility_regime(annualized_pct: float) -> str:
    if annualized_pct < 10:
        return "very_low"
    if annualized_pct < 15:
        return "low"
    if annualized_pct < 20:
        return "normal"
    if annualized_pct < 30:
        return "elevated"
    if annualized_pct < 50:
        return "high"
    return "extreme"


def _compute_percentile(vol_series: pd.Series, latest: float) -> float:
    if vol_series.empty:
        return 50.0
    below = (vol_series < latest).sum()
    return float(below / len(vol_series) * 100.0)


def _round(value: float, digits: int = 2) -> float:
    return float(round(value, digits))


def _regular_session_index(index: pd.Index, bar_minutes: int) -> pd.DatetimeIndex:
    if not isinstance(index, pd.DatetimeIndex) or index.tz is None or index.hasnans or not index.is_unique:
        raise ValueError("Intraday volatility requires unique, timezone-aware candle timestamps.")

    eastern = index.tz_convert("America/New_York").to_series().dt
    minutes = eastern.hour * 60 + eastern.minute
    if ((eastern.dayofweek >= 5) | (minutes < _REGULAR_OPEN) | (minutes + bar_minutes > _REGULAR_CLOSE)).any():
        raise ValueError("Intraday volatility requires US equity regular-session candles (09:30–16:00 Eastern).")

    return index


def _validate_prices(prices: pd.Series | pd.DataFrame) -> None:
    values = prices.to_numpy(dtype=float, na_value=np.nan)
    if not np.isfinite(values).all() or (values <= 0).any():
        raise ValueError("Historical volatility requires positive, finite prices.")


async def historical_volatility(
    ctx: SchwabContext,
    symbol: Symbol,
    period: Annotated[int, "Rolling window size in bar observations"] = 20,
    interval: Interval = "1d",
    start: StartTime = None,
    end: EndTime = None,
    bars: Annotated[
        int | None,
        "Optional automatic candle target. A smaller target can leave the percentile reference incomplete.",
    ] = None,
    annualize_factor: Annotated[
        int | None,
        "Optional observations per year for annualized outputs. Defaults to 252 for daily bars, "
        "52 for weekly bars, or 252 full US equity regular sessions for intraday bars.",
    ] = None,
    method: Annotated[
        str,
        "Volatility method: close_to_close (default), log_returns, or parkinson.",
    ] = "close_to_close",
    percentile_lookback: Annotated[
        int | None,
        "Recent realized-volatility observations used for rank and historical min/max/mean, including the latest. "
        "Defaults to 252 daily observations, 52 weekly observations, or five nominal regular sessions of intraday bars.",
    ] = None,
) -> JSONType:
    """Estimate historical volatility by bar interval using square-root-of-time scaling.

    Values are percentage points. Intraday estimates use regular-session bars
    and exclude returns across gaps. The horizons are historical approximations.
    The percentile is the share of the reference sample strictly below the
    latest realized volatility. The reference includes the latest observation.
    """
    if period <= 1:
        raise ValueError("period must be greater than 1")
    if bars is not None and (type(bars) is not int or bars <= 0):
        raise ValueError("bars must be a positive integer")
    if percentile_lookback is not None and (type(percentile_lookback) is not int or percentile_lookback <= 0):
        raise ValueError("percentile_lookback must be a positive integer")
    if annualize_factor is not None and (type(annualize_factor) is not int or annualize_factor <= 0):
        raise ValueError("annualize_factor must be positive and an integer")

    method_key = method.strip().lower()
    valid_methods = {"close_to_close", "log_returns", "parkinson"}
    if method_key not in valid_methods:
        raise ValueError("Invalid method. Choose from close_to_close, log_returns, or parkinson.")

    interval_key = normalize_interval(interval)
    bar_minutes = int(interval_key[:-1]) if interval_key.endswith("m") else None
    if bar_minutes is not None:
        bars_per_day = (_REGULAR_CLOSE - _REGULAR_OPEN) / bar_minutes
        default_annualize_factor = int(_YEAR_DAYS * bars_per_day)
        default_lookback = _INTRADAY_REFERENCE_SESSIONS * int(bars_per_day)
        session_basis = "US equity regular session, 390 minutes per full day, 252 sessions per year"
    elif interval_key == "1w":
        bars_per_day = 1 / _WEEK_DAYS
        default_annualize_factor = _YEAR_WEEKS
        default_lookback = _YEAR_WEEKS
        session_basis = "52 weekly bars per year, 5 trading days per week"
    else:
        bars_per_day = 1.0
        default_annualize_factor = _YEAR_DAYS
        default_lookback = _YEAR_DAYS
        session_basis = "252 daily bars per year"
    effective_factor = annualize_factor if annualize_factor is not None else default_annualize_factor
    lookback = percentile_lookback if percentile_lookback is not None else default_lookback

    required_points = period + 1 if method_key != "parkinson" else period
    if bars is not None:
        window = max(bars, required_points)
    else:
        window = required_points + lookback - 1
        if bar_minutes is not None and method_key != "parkinson":
            # Consecutive returns within each full session use one extra candle.
            returns_needed = window - 1
            returns_per_session = int(bars_per_day) - 1
            window += (returns_needed - 1) // returns_per_session

    frame, metadata = await fetch_price_frame(
        ctx,
        symbol,
        interval=interval_key,
        start=start,
        end=end,
        bars=window,
        extended_hours=False if bar_minutes is not None else None,
        minimum_bars=required_points,
        required_columns=("high", "low") if method_key == "parkinson" else ("close",),
    )

    if frame.empty:
        raise ValueError("Price history request returned no data.")

    intraday_index = _regular_session_index(frame.index, bar_minutes) if bar_minutes is not None else None

    if method_key == "parkinson":
        ensure_columns(frame, ("high", "low"))
        working = frame[["high", "low"]]
        _validate_prices(working)
        if (working["high"] < working["low"]).any():
            raise ValueError("Parkinson volatility requires high prices at or above low prices.")
        if len(working) < required_points:
            raise ValueError("Not enough high/low data to compute Parkinson volatility for the requested period.")

        hl_ratio = np.log(working["high"] / working["low"])
        hl_ratio_sq = hl_ratio.pow(2)
        rolling_sum = hl_ratio_sq.rolling(window=period, min_periods=period).sum()
        vol_series = (rolling_sum / (period * 4.0 * math.log(2.0))).pow(0.5)
        vol_series = cast(pd.Series, vol_series)
    else:
        ensure_columns(frame, ("close",))
        closes = frame["close"]
        _validate_prices(closes)
        if len(closes) < required_points:
            raise ValueError("Not enough closing prices to compute historical volatility for the requested period.")

        returns = np.log(closes / closes.shift(1)) if method_key == "log_returns" else closes.pct_change()

        if intraday_index is not None and bar_minutes is not None:
            consecutive = intraday_index.to_series().diff().eq(pd.Timedelta(minutes=bar_minutes))
            returns = returns.loc[consecutive]
        returns = returns.dropna()
        if not np.isfinite(returns.to_numpy()).all():
            raise ValueError("Historical volatility requires finite returns.")
        if len(returns) < period:
            raise ValueError("Not enough return values to compute historical volatility for the requested period.")

        vol_series = returns.rolling(window=period, min_periods=period).std()
        vol_series = cast(pd.Series, vol_series)

    vol_series = vol_series.dropna()
    if vol_series.empty:
        raise ValueError("Unable to compute historical volatility with the provided inputs.")

    bar_vol = float(vol_series.iloc[-1])
    bar_vol_pct = bar_vol * 100.0
    annualized_vol_pct = bar_vol * math.sqrt(effective_factor) * 100.0
    reference = vol_series.tail(lookback)
    scaled = reference * math.sqrt(effective_factor) * 100.0

    # Scaling every observation by the same positive factor preserves its rank.
    percentile_rank = _compute_percentile(reference, bar_vol)
    observed = len(reference)
    reference_start, reference_end = reference.index[0], reference.index[-1]
    reference_details = {
        "kind": "realized_volatility",
        "lookback": lookback,
        "observations": observed,
        "start": reference_start.isoformat() if isinstance(reference_start, _dt.datetime) else None,
        "end": reference_end.isoformat() if isinstance(reference_end, _dt.datetime) else None,
    }
    if observed < lookback:
        reference_details["warning"] = f"Percentile reference is incomplete: {observed} of {lookback} observations."

    return {
        "symbol": metadata["symbol"],
        "interval": metadata["interval"],
        "start": metadata["start"],
        "end": metadata["end"],
        "candles": metadata["candles_returned"],
        "period": period,
        "annualize_factor": effective_factor,
        "annualize_factor_overridden": annualize_factor is not None,
        "session_basis": session_basis,
        "method": method_key,
        "bar_vol": _round(bar_vol_pct, 6),
        "daily_vol": _round(bar_vol_pct * math.sqrt(bars_per_day)),
        "weekly_vol": _round(bar_vol_pct * math.sqrt(_WEEK_DAYS * bars_per_day)),
        "monthly_vol": _round(bar_vol_pct * math.sqrt(_MONTH_DAYS * bars_per_day)),
        "annualized_vol": _round(annualized_vol_pct),
        "percentile_rank": _round(percentile_rank, 1),
        "percentile_reference": reference_details,
        "regime": _volatility_regime(annualized_vol_pct),
        "min_vol": _round(float(scaled.min())),
        "max_vol": _round(float(scaled.max())),
        "mean_vol": _round(float(scaled.mean())),
        "history": history_details(metadata),
    }


async def expected_move(
    ctx: SchwabContext,
    symbol: Symbol,
    call_price: Annotated[float | None, "At-the-money call option premium"] = None,
    put_price: Annotated[float | None, "At-the-money put option premium"] = None,
    interval: Interval = "1d",
    underlying_price: Annotated[
        float | None,
        "Optional underlying price. If omitted, fetches the most recent close.",
    ] = None,
    multiplier: Annotated[
        float,
        "Adjustment multiplier for the straddle (default 0.85 for ~1 std dev).",
    ] = 0.85,
) -> JSONType:
    """Calculate the option-priced ±1 standard deviation move."""
    chain: Mapping[str, Any] | None = None
    metadata: dict[str, Any] | None = None

    if call_price is not None and call_price <= 0:
        raise ValueError("call_price must be a positive value")
    if put_price is not None and put_price <= 0:
        raise ValueError("put_price must be a positive value")
    if multiplier <= 0:
        raise ValueError("multiplier must be a positive value")

    underlying = underlying_price

    needs_chain = call_price is None or put_price is None
    if needs_chain:
        chain = await _fetch_option_chain(ctx, symbol)

        chain_underlying = chain.get("underlyingPrice") if chain else None
        if underlying is None and chain_underlying is not None:
            underlying = float(chain_underlying)

    if underlying is None:
        frame, metadata = await fetch_price_frame(
            ctx,
            symbol,
            interval=interval,
            bars=1,
            minimum_bars=1,
            required_columns=("close",),
        )

        if frame.empty or "close" not in frame.columns:
            raise ValueError("Unable to determine the underlying price from price history.")

        underlying = float(frame["close"].iloc[-1])

    if underlying <= 0:
        raise ValueError("underlying_price must be positive")

    if needs_chain:
        call_contract, put_contract = _select_atm_contracts(chain, underlying)
        if call_price is None:
            call_price = _option_price(call_contract)
        if put_price is None:
            put_price = _option_price(put_contract)

    if call_price is None or put_price is None:
        raise ValueError("Unable to determine ATM call and put premiums.")

    if call_price <= 0 or put_price <= 0:
        raise ValueError("call_price and put_price must be positive values")

    straddle_price = float(call_price) + float(put_price)
    move_percent = straddle_price / float(underlying)
    adjusted_move = straddle_price * float(multiplier)
    adjusted_move_percent = adjusted_move / float(underlying)

    boundaries = {
        "upper_1x": _round(float(underlying) + adjusted_move, 6),
        "lower_1x": _round(float(underlying) - adjusted_move, 6),
        "upper_2x": _round(float(underlying) + (adjusted_move * 2.0), 6),
        "lower_2x": _round(float(underlying) - (adjusted_move * 2.0), 6),
    }

    response: dict[str, JSONType] = {
        "symbol": symbol.upper(),
        "call_price": _round(float(call_price), 6),
        "put_price": _round(float(put_price), 6),
        "underlying_price": _round(float(underlying), 6),
        "expected_move": _round(straddle_price, 6),
        "expected_move_percent": _round(move_percent, 6),
        "multiplier": float(multiplier),
        "adjusted_move": _round(adjusted_move, 6),
        "adjusted_move_percent": _round(adjusted_move_percent, 6),
        "boundaries": boundaries,
    }

    if metadata is not None:
        response.update(
            {
                "interval": metadata["interval"],
                "start": metadata["start"],
                "end": metadata["end"],
                "candles": metadata["candles_returned"],
                "history": history_details(metadata),
            }
        )
    else:
        response["interval"] = interval

    return response


def register(
    server: MCPServer,
    *,
    allow_write: bool,
    result_transform: Callable[[Any], Any] | None = None,
) -> None:
    """Register volatility indicator tools with the MCP server."""
    _ = allow_write
    register_tool(server, expected_move, result_transform=result_transform)
    register_tool(server, historical_volatility, result_transform=result_transform)


async def _fetch_option_chain(ctx: SchwabContext, symbol: str) -> Mapping[str, Any]:
    response = await call(
        ctx.options.get_option_chain,
        symbol,
        contract_type=None,
        strike_count=10,
        include_underlying_quote=True,
    )

    if not isinstance(response, Mapping):
        raise TypeError("Unexpected option chain response type")

    return cast(Mapping[str, Any], response)


def _select_atm_contracts(
    chain: Mapping[str, Any] | None, underlying: float
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    if not chain:
        raise ValueError("Option chain response missing")

    call_map = chain.get("callExpDateMap") or {}
    put_map = chain.get("putExpDateMap") or {}

    best: tuple[float, _dt.date, float, Mapping[str, Any], Mapping[str, Any]] | None = None

    for exp_key, strikes in call_map.items():
        exp_date = _parse_expiration(exp_key)
        for strike_key, contracts in strikes.items():
            if not contracts:
                continue
            strike = _to_float(strike_key)
            call_contract = contracts[0]
            put_contract = _get_contract(put_map, exp_key, strike_key)
            if put_contract is None:
                continue

            diff = abs(strike - underlying)
            if best is None or (diff, exp_date, strike) < (best[0], best[1], best[2]):
                best = (diff, exp_date, strike, call_contract, put_contract)

    if best is None:
        raise ValueError("Unable to locate at-the-money call and put contracts.")

    return best[3], best[4]


def _get_contract(exp_map: Mapping[str, Any], exp_key: str, strike_key: str) -> Mapping[str, Any] | None:
    strikes = exp_map.get(exp_key)
    if not strikes:
        return None
    contracts = strikes.get(strike_key)
    if not contracts:
        return None
    return contracts[0]


def _option_price(contract: Mapping[str, Any]) -> float:
    for key in ("mark", "markPrice", "mark_price"):
        value = contract.get(key)
        if _is_positive_number(value):
            return _to_float(value)

    bid = contract.get("bid")
    ask = contract.get("ask")
    if _is_positive_number(bid) and _is_positive_number(ask):
        return (_to_float(bid) + _to_float(ask)) / 2.0

    for key in ("last", "lastPrice", "closePrice"):
        value = contract.get(key)
        if _is_positive_number(value):
            return _to_float(value)

    raise ValueError("Option contract missing price information")


def _parse_expiration(value: str) -> _dt.date:
    date_part = value.split(":", 1)[0]
    return _dt.date.fromisoformat(date_part)


def _to_float(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    return float(str(value))


def _is_positive_number(value: Any) -> bool:
    try:
        return value is not None and float(value) > 0
    except (TypeError, ValueError):
        return False
