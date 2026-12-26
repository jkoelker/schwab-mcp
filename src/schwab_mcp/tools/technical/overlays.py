"""Overlay indicator tools: VWAP, pivot points, Bollinger Bands."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, cast

import pandas as pd
from mcp.server.mcpserver import MCPServer

from schwab_mcp.context import SchwabContext
from schwab_mcp.tools._registration import register_tool
from schwab_mcp.tools.utils import JSONType

from .base import (
    EndTime,
    Interval,
    Points,
    StartTime,
    Symbol,
    compute_frame_indicator,
    compute_window,
    ensure_columns,
    fetch_price_frame,
    history_details,
    normalize_interval,
    pandas_ta,
    requested_points,
    series_to_json,
)

__all__ = ["register"]

# pandas_ta_classic (the pinned indicator library, aliased as `pandas_ta` in
# .base) has no `pivot_points` attribute under any version we've run against
# (confirmed empty on 0.3.59 — no top-level function, no submodule), so the
# indicator is computed directly below instead.

_PIVOT_METHODS = ("standard", "fibonacci", "camarilla", "woodie", "demark")
_VWAP_COLUMNS = ("high", "low", "close", "volume")
_SESSION_TZ = "America/New_York"
_SESSION_OPEN = 9 * 60 + 30
_SESSION_CLOSE = 16 * 60


def _compute_pivot_points(frame: pd.DataFrame, *, method: str, lookback: int | None) -> pd.DataFrame:
    """Compute floor-trader pivot levels from the prior period's H/L/C."""
    method = method.lower()
    if method not in _PIVOT_METHODS:
        raise ValueError(f"Unsupported pivot method '{method}'. Choose from: {', '.join(_PIVOT_METHODS)}.")

    window = lookback if lookback and lookback > 0 else 1
    high = frame["high"].rolling(window=window).max().shift(1)
    low = frame["low"].rolling(window=window).min().shift(1)
    close = frame["close"].shift(1)
    diff = high - low

    result = pd.DataFrame(index=frame.index)

    if method == "standard":
        pp = (high + low + close) / 3
        result["PP"] = pp
        result["R1"] = 2 * pp - low
        result["S1"] = 2 * pp - high
        result["R2"] = pp + diff
        result["S2"] = pp - diff
        result["R3"] = high + 2 * (pp - low)
        result["S3"] = low - 2 * (high - pp)
    elif method == "fibonacci":
        pp = (high + low + close) / 3
        result["PP"] = pp
        result["R1"] = pp + 0.382 * diff
        result["S1"] = pp - 0.382 * diff
        result["R2"] = pp + 0.618 * diff
        result["S2"] = pp - 0.618 * diff
        result["R3"] = pp + diff
        result["S3"] = pp - diff
    elif method == "camarilla":
        result["PP"] = (high + low + close) / 3
        result["R1"] = close + diff * 1.1 / 12
        result["S1"] = close - diff * 1.1 / 12
        result["R2"] = close + diff * 1.1 / 6
        result["S2"] = close - diff * 1.1 / 6
        result["R3"] = close + diff * 1.1 / 4
        result["S3"] = close - diff * 1.1 / 4
        result["R4"] = close + diff * 1.1 / 2
        result["S4"] = close - diff * 1.1 / 2
    elif method == "woodie":
        pp = (high + low + 2 * close) / 4
        result["PP"] = pp
        result["R1"] = 2 * pp - low
        result["S1"] = 2 * pp - high
        result["R2"] = pp + diff
        result["S2"] = pp - diff
    else:  # demark
        if "open" not in frame.columns:
            raise ValueError("demark pivot method requires an 'open' column in price history.")
        open_ = frame["open"].shift(1)
        x = high + low + 2 * close  # close == open case
        x = x.mask(close < open_, high + 2 * low + close)
        x = x.mask(close > open_, 2 * high + low + close)
        pp = x / 4
        result["PP"] = pp
        result["R1"] = x / 2 - low
        result["S1"] = x / 2 - high

    return result


async def vwap(
    ctx: SchwabContext,
    symbol: Symbol,
    length: Annotated[
        int | None, "Rolling window in bars. Omit for session VWAP intraday or per-bar HLC3 otherwise."
    ] = None,
    interval: Interval = "1d",
    start: StartTime = None,
    end: EndTime = None,
    points: Points = None,
) -> JSONType:
    """Compute HLC3 volume-weighted prices from Schwab candles.

    Intraday values use US equity regular hours (09:30–16:00 Eastern).
    Rolling windows can cross sessions. Default intraday VWAP resets at the
    session open and reports when the available candles leave it incomplete.
    """
    if length is not None and (type(length) is not int or length <= 0):
        raise ValueError("length must be positive when provided")

    limit = requested_points(points)
    interval_key = normalize_interval(interval)
    bar_minutes = int(interval_key[:-1]) if interval_key.endswith("m") else None
    if length is not None:
        mode = "rolling"
        bars = length + limit - 1
    elif bar_minutes is not None:
        mode = "session"
        # Budget a full session before the requested points so the first
        # output can usually be calculated from the actual session open.
        bars = (_SESSION_CLOSE - _SESSION_OPEN) // bar_minutes + limit - 1
    else:
        mode = "bar"
        bars = limit

    frame, metadata = await fetch_price_frame(
        ctx,
        symbol,
        interval=interval_key,
        start=start,
        end=end,
        bars=bars,
        extended_hours=False if bar_minutes is not None else None,
        minimum_bars=length or 1,
        preserve_empty_candles=True,
    )

    session_dates = open_bar = None
    if bar_minutes is not None:
        if not isinstance(frame.index, pd.DatetimeIndex) or frame.index.tz is None:
            raise ValueError("Intraday VWAP requires timezone-aware candle timestamps.")
        eastern = frame.index.tz_convert(_SESSION_TZ)
        clock = eastern.to_series(index=frame.index).dt
        minutes = clock.hour * 60 + clock.minute
        regular = (clock.dayofweek < 5) & (minutes >= _SESSION_OPEN) & (minutes + bar_minutes <= _SESSION_CLOSE)
        frame = frame.loc[regular]
        session_dates = clock.date.loc[regular]
        open_bar = minutes.loc[regular].eq(_SESSION_OPEN) & clock.second.loc[regular].eq(0)

    if frame.empty:
        raise ValueError("No price history is available for the requested VWAP session or interval.")
    if length is not None and len(frame) < length:
        raise ValueError(f"Not enough price history to compute a {length}-bar rolling VWAP.")
    ensure_columns(frame, _VWAP_COLUMNS)

    prices = frame[list(_VWAP_COLUMNS)].replace([float("inf"), float("-inf")], float("nan"))
    high = cast(pd.Series, prices["high"])
    low = cast(pd.Series, prices["low"])
    close = cast(pd.Series, prices["close"])
    volume = cast(pd.Series, prices["volume"])
    valid = prices.notna().all(axis=1) & volume.ge(0) & high.ge(low)
    volume = volume.where(valid)
    if not volume.gt(0).any():
        raise ValueError("Price history includes no positive volume on valid bars, so VWAP cannot be computed.")
    typical = high.add(low).add(close).div(3)
    weighted = typical.mul(volume)

    complete = None
    if length is not None:
        weight_sum = cast(pd.Series, volume.rolling(length, min_periods=length).sum())
        price_sum = cast(pd.Series, weighted.rolling(length, min_periods=length).sum())
    elif session_dates is not None and open_bar is not None and bar_minutes is not None:
        weight_sum = cast(pd.Series, volume.groupby(session_dates).cumsum())
        price_sum = cast(pd.Series, weighted.groupby(session_dates).cumsum())
        adjacent = frame.index.to_series().diff().eq(pd.Timedelta(minutes=bar_minutes))
        from_open = adjacent.where(session_dates.duplicated(), open_bar) & valid
        complete = from_open.groupby(session_dates).cummin()
    else:
        weight_sum, price_sum = volume, weighted

    vwap_series = cast(pd.Series, price_sum.div(weight_sum.where(weight_sum.gt(0))))
    vwap_series = vwap_series.replace([float("inf"), float("-inf")], float("nan"))
    values = series_to_json(vwap_series, limit=limit, value_key="vwap")
    if not values:
        raise ValueError("Not enough valid price history to compute VWAP with positive volume in its window.")

    history = history_details({**metadata, "usable_bars": int(valid.sum())}, points=limit, returned=len(values))
    if complete is not None:
        for row in values:
            row["complete_from_open"] = bool(complete.loc[pd.Timestamp(row["timestamp"])])
        if any(not row["complete_from_open"] for row in values):
            history.setdefault("warnings", []).append(
                "Session VWAP includes partial values due to missing or invalid bars since the regular open."
            )

    return {
        "symbol": metadata["symbol"],
        "interval": metadata["interval"],
        "length": length,
        "mode": mode,
        "anchor": "session_open" if mode == "session" else None,
        "session": "us_equity_regular" if bar_minutes is not None else "provider_bars",
        "session_timezone": _SESSION_TZ if bar_minutes is not None else None,
        "price_basis": "hlc3",
        "volume_basis": "bar_volume",
        "start": metadata["start"],
        "end": metadata["end"],
        "values": values,
        "candles": metadata["candles_returned"],
        "history": history,
    }


async def pivot_points(
    ctx: SchwabContext,
    symbol: Symbol,
    method: Annotated[
        str,
        "Pivot calculation method (standard, fibonacci, camarilla, woodie, demark).",
    ] = "standard",
    lookback: Annotated[int | None, "Number of prior periods to consider"] = None,
    interval: Interval = "1d",
    start: StartTime = None,
    end: EndTime = None,
    points: Points = None,
) -> JSONType:
    """Compute pivot point support and resistance levels."""
    if lookback is not None and lookback <= 0:
        raise ValueError("lookback must be positive when provided")

    minimum_bars = (lookback or 1) + 1
    columns = ("high", "low", "close", "open") if method.lower() == "demark" else ("high", "low", "close")

    return await compute_frame_indicator(
        ctx,
        symbol,
        indicator_fn=lambda frame: _compute_pivot_points(frame, method=method, lookback=lookback),
        indicator_name="pivot_points",
        interval=interval,
        start=start,
        end=end,
        bars=minimum_bars,
        minimum_bars=minimum_bars,
        points=points,
        required_columns=columns,
        extra_metadata={"method": method, "lookback": lookback},
    )


async def bollinger_bands(
    ctx: SchwabContext,
    symbol: Symbol,
    length: Annotated[int, "Number of periods used to compute the middle band"] = 20,
    std_dev: Annotated[float, "Standard deviation multiplier"] = 2.0,
    ma_mode: Annotated[str, "Moving average mode (e.g. sma, ema)"] = "sma",
    interval: Interval = "1d",
    start: StartTime = None,
    end: EndTime = None,
    points: Points = None,
) -> JSONType:
    """Compute Bollinger Bands for Schwab price history."""
    if length <= 1:
        raise ValueError("length must be greater than 1 for Bollinger Bands")
    if std_dev <= 0:
        raise ValueError("std_dev must be positive")

    return await compute_frame_indicator(
        ctx,
        symbol,
        indicator_fn=lambda frame: pandas_ta.bbands(
            frame["close"],
            length=length,
            std=std_dev,
            mamode=ma_mode,
        ),
        indicator_name="bbands",
        interval=interval,
        start=start,
        end=end,
        bars=compute_window(length, multiplier=3, min_padding=20),
        minimum_bars=length,
        points=points,
        extra_metadata={"length": length, "std_dev": std_dev, "ma_mode": ma_mode},
    )


def register(
    server: MCPServer,
    *,
    allow_write: bool,
    result_transform: Callable[[Any], Any] | None = None,
) -> None:
    """Register overlay indicator tools with the MCP server."""
    _ = allow_write
    register_tool(server, vwap, result_transform=result_transform)
    register_tool(server, pivot_points, result_transform=result_transform)
    register_tool(server, bollinger_bands, result_transform=result_transform)
