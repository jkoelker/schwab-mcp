"""Shared helpers for technical indicator computation and price-frame fetching."""

from __future__ import annotations

import datetime as _dt
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Final, Literal, TypeAlias, cast
from zoneinfo import ZoneInfo

import pandas as pd

from schwab_mcp.context import SchwabContext
from schwab_mcp.tools.utils import JSONType, call

from . import pandas_ta as _pandas_ta

__all__ = [
    "normalize_interval",
    "fetch_price_frame",
    "series_to_json",
    "frame_to_json",
    "ensure_columns",
    "compute_window",
    "history_details",
    "requested_points",
    "usable_price_rows",
    "compute_series_indicator",
    "compute_frame_indicator",
    "pandas_ta",
    "Symbol",
    "Interval",
    "StartTime",
    "EndTime",
    "Points",
    "DEFAULT_POINTS",
]

Symbol: TypeAlias = Annotated[str, "Symbol of the security"]

Interval: TypeAlias = Annotated[
    str,
    "Price interval. Supported values: 1m, 5m, 10m, 15m, 30m, 1d, 1w.",
]

StartTime: TypeAlias = Annotated[
    str | None,
    (
        "Optional ISO-8601 timestamp for the first candle used in the calculation. "
        "When omitted, the tool seeks enough completed bars for the requested parameters."
    ),
]

EndTime: TypeAlias = Annotated[
    str | None,
    "Optional ISO-8601 timestamp for the final candle (defaults to now in UTC).",
]

DEFAULT_POINTS: Final[int] = 3

Points: TypeAlias = Annotated[
    int | None,
    (
        "Maximum number of rows to return. Automatic lookbacks budget history for this count. "
        f"When omitted, defaults to up to {DEFAULT_POINTS} most-recent rows "
        "(fewer if less data is available). "
        "Pass points=1 for the latest value. "
        "A larger length does NOT by itself increase the number of returned rows."
    ),
]


@dataclass(frozen=True)
class _IntervalConfig:
    method_name: str
    bar_size: _dt.timedelta


_INTERVAL_CONFIGS: dict[str, _IntervalConfig] = {
    "1m": _IntervalConfig(
        method_name="get_price_history_every_minute",
        bar_size=_dt.timedelta(minutes=1),
    ),
    "5m": _IntervalConfig(
        method_name="get_price_history_every_five_minutes",
        bar_size=_dt.timedelta(minutes=5),
    ),
    "10m": _IntervalConfig(
        method_name="get_price_history_every_ten_minutes",
        bar_size=_dt.timedelta(minutes=10),
    ),
    "15m": _IntervalConfig(
        method_name="get_price_history_every_fifteen_minutes",
        bar_size=_dt.timedelta(minutes=15),
    ),
    "30m": _IntervalConfig(
        method_name="get_price_history_every_thirty_minutes",
        bar_size=_dt.timedelta(minutes=30),
    ),
    "1d": _IntervalConfig(
        method_name="get_price_history_every_day",
        bar_size=_dt.timedelta(days=1),
    ),
    "1w": _IntervalConfig(
        method_name="get_price_history_every_week",
        bar_size=_dt.timedelta(days=7),
    ),
}


def normalize_interval(value: str) -> str:
    """Return canonical short form (e.g., 1d, 15m) for the supplied interval."""
    normalized = value.strip().lower()
    if normalized in _INTERVAL_CONFIGS:
        return normalized
    raise ValueError(f"Unsupported interval '{value}'. Choose from: {', '.join(sorted(_INTERVAL_CONFIGS))}")


def _add_utc_timezone(value: _dt.datetime) -> _dt.datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=_dt.timezone.utc)
    return value.astimezone(_dt.timezone.utc)


def _parse_timestamp(value: str | _dt.datetime | None) -> _dt.datetime | None:
    if value is None:
        return None
    if isinstance(value, _dt.datetime):
        return _add_utc_timezone(value)
    return _add_utc_timezone(_dt.datetime.fromisoformat(value))


_DAY = _dt.timedelta(days=1)
_MAX_FETCH_ATTEMPTS = 4
_EASTERN = ZoneInfo("America/New_York")


def _automatic_lookbacks(interval: str, bars: int) -> Iterable[_dt.timedelta]:
    if interval.endswith("m"):
        cap = 30 if interval == "1m" else 180
        # Budget regular-session capacity even when Schwab includes extended hours.
        bars_per_session = 390 // int(interval[:-1])
    elif interval == "1d":
        cap, bars_per_session = 3650, 1
    else:
        cap, bars_per_session = 3650, 0

    if bars_per_session:
        sessions = (bars + bars_per_session - 1) // bars_per_session
        days = max(4, (sessions * 7 + 4) // 5 + 2)
    else:
        days = bars * 7 + 7

    for _ in range(_MAX_FETCH_ATTEMPTS):
        yield _dt.timedelta(days=min(days, cap))
        if days >= cap:
            break
        days *= 2


def _clip_candles(
    frame: pd.DataFrame, start: _dt.datetime | None, end: _dt.datetime, config: _IntervalConfig, *, automatic: bool
) -> pd.DataFrame:
    if frame.empty:
        return frame

    frame = frame.loc[:end] if start is None else frame.loc[start:end]
    if not automatic:
        return frame

    if config.bar_size < _DAY:
        return frame.loc[: end - config.bar_size]

    eastern_end = end.astimezone(_EASTERN)
    cutoff_date = eastern_end.date()
    # Allow the current daily/weekly candle only after the end of the nominal
    # US equity extended session. Treat midnight date stamps as session labels.
    after_close = eastern_end.hour >= 20
    if config.bar_size > _DAY:
        weekday = cutoff_date.weekday()
        if weekday > 4 or (weekday == 4 and after_close):
            return frame
        cutoff_date -= _dt.timedelta(days=weekday)
    elif after_close:
        cutoff_date += _DAY

    cutoff = _dt.datetime.combine(cutoff_date, _dt.time.min, tzinfo=_dt.timezone.utc)
    return frame.loc[frame.index < cutoff]


def _candles_to_dataframe(
    candles: Iterable[Mapping[str, Any]], *, preserve_empty_candles: bool = False
) -> pd.DataFrame:
    frame = pd.DataFrame.from_records(candles)
    if frame.empty:
        return frame

    if "datetime" not in frame.columns:
        return frame.iloc[:0]
    frame["datetime"] = pd.to_datetime(frame["datetime"], unit="ms", utc=True, errors="coerce")
    frame = frame.dropna(subset=["datetime"]).set_index("datetime")
    frame = frame.loc[~frame.index.duplicated(keep="last")]

    numeric_columns = [column for column in ("open", "high", "low", "close", "volume") if column in frame.columns]
    if numeric_columns:
        frame[numeric_columns] = (
            frame[numeric_columns]
            .apply(pd.to_numeric, errors="coerce")
            .replace([float("inf"), float("-inf")], float("nan"))
        )

    frame = frame.sort_index()
    return frame if preserve_empty_candles else frame.dropna(how="all")


def ensure_columns(frame: pd.DataFrame, columns: Iterable[str]) -> None:
    """Raise ValueError if any of *columns* are absent from *frame*."""
    missing = [column for column in columns if column not in frame.columns]
    if missing:
        raise ValueError("Price history missing required columns: " + ", ".join(sorted(missing)))


def usable_price_rows(frame: pd.DataFrame, columns: tuple[str, ...]) -> pd.DataFrame:
    """Keep rows with every required price field and positive volume when used."""
    if frame.empty or not columns:
        return frame
    ensure_columns(frame, columns)
    usable = frame.dropna(subset=list(columns))
    return usable.loc[usable["volume"] > 0] if "volume" in columns else usable


def requested_points(points: int | None) -> int:
    """Resolve and validate the requested number of output rows."""
    if points is None:
        return DEFAULT_POINTS
    if type(points) is not int or points <= 0:
        raise ValueError("points must be a positive integer")
    return points


def compute_window(length: int, *, multiplier: int = 3, min_padding: int = 20) -> int:
    """Return a padded target for one output point, including warm-up observations."""
    return max(length * multiplier, length + min_padding)


IndicatorFn = Callable[[pd.DataFrame], pd.Series | pd.DataFrame | None]
_IndicatorOutput: TypeAlias = Literal["series", "frame"]


def _validate_indicator_input(
    frame: pd.DataFrame,
    required_columns: tuple[str, ...],
) -> None:
    """Validate the price data required by an indicator calculation."""
    if required_columns:
        ensure_columns(frame, required_columns)
    if frame.empty:
        raise ValueError("No price data returned for the requested inputs.")


def _require_indicator_result(
    result: pd.Series | pd.DataFrame | None,
    indicator_name: str,
) -> pd.Series | pd.DataFrame:
    """Return an indicator result or raise when the calculation returned nothing."""
    if result is None:
        raise RuntimeError(f"pandas_ta_classic.{indicator_name} returned no values.")
    return result


def _serialize_series_result(
    result: pd.Series | pd.DataFrame,
    indicator_name: str,
    limit: int,
    value_key: str | None,
) -> list[dict[str, Any]]:
    """Validate and serialize a single-series indicator result."""
    if isinstance(result, pd.DataFrame):
        raise TypeError(f"Expected Series from {indicator_name}, got DataFrame. Use compute_frame_indicator instead.")
    result = result.replace([float("inf"), float("-inf")], float("nan")).dropna()
    if result.empty:
        raise ValueError(f"Not enough price history to compute {indicator_name}.")
    return series_to_json(result, limit=limit, value_key=value_key)


def _serialize_frame_result(
    result: pd.Series | pd.DataFrame,
    indicator_name: str,
    limit: int,
) -> list[dict[str, Any]]:
    """Validate and serialize a multi-column indicator result."""
    if isinstance(result, pd.Series):
        raise TypeError(f"Expected DataFrame from {indicator_name}, got Series. Use compute_series_indicator instead.")
    result = result.replace([float("inf"), float("-inf")], float("nan")).dropna()
    if result.empty:
        raise ValueError(f"Not enough price history to compute {indicator_name}.")
    return frame_to_json(result, limit=limit)


def _serialize_indicator_result(
    result: pd.Series | pd.DataFrame,
    indicator_name: str,
    output: _IndicatorOutput,
    limit: int,
    value_key: str | None,
) -> list[dict[str, Any]]:
    """Serialize an indicator result according to its declared output type."""
    if output == "series":
        return _serialize_series_result(result, indicator_name, limit, value_key)
    return _serialize_frame_result(result, indicator_name, limit)


def _build_indicator_response(
    metadata: Mapping[str, Any],
    values: list[dict[str, Any]],
    extra_metadata: dict[str, Any] | None,
    limit: int,
) -> JSONType:
    """Build the common response payload for an indicator calculation."""
    response: dict[str, Any] = {
        "symbol": metadata["symbol"],
        "interval": metadata["interval"],
        "start": metadata["start"],
        "end": metadata["end"],
        "values": values,
        "candles": metadata["candles_returned"],
        "history": history_details(metadata, points=limit, returned=len(values)),
    }
    if extra_metadata:
        response.update(extra_metadata)
    return response


async def _compute_indicator(
    ctx: SchwabContext,
    symbol: str,
    *,
    indicator_fn: IndicatorFn,
    indicator_name: str,
    interval: str,
    start: str | None,
    end: str | None,
    bars: int,
    minimum_bars: int | None,
    points: int | None,
    output: _IndicatorOutput,
    value_key: str | None = None,
    required_columns: tuple[str, ...] = ("close",),
    extra_metadata: dict[str, Any] | None = None,
) -> JSONType:
    """Fetch price history, compute an indicator, and serialize its values."""
    limit = requested_points(points)
    frame, metadata = await fetch_price_frame(
        ctx,
        symbol,
        interval=interval,
        start=start,
        end=end,
        bars=bars + limit - 1,
        minimum_bars=minimum_bars,
        required_columns=required_columns,
    )
    _validate_indicator_input(frame, required_columns)
    frame = usable_price_rows(frame, required_columns)
    result = _require_indicator_result(indicator_fn(frame), indicator_name)
    values = _serialize_indicator_result(result, indicator_name, output, limit, value_key)
    return _build_indicator_response(metadata, values, extra_metadata, limit)


async def compute_series_indicator(
    ctx: SchwabContext,
    symbol: str,
    *,
    indicator_fn: IndicatorFn,
    indicator_name: str,
    interval: str,
    start: str | None,
    end: str | None,
    bars: int,
    points: int | None,
    value_key: str,
    minimum_bars: int | None = None,
    required_columns: tuple[str, ...] = ("close",),
    extra_metadata: dict[str, Any] | None = None,
) -> JSONType:
    """Fetch price history for *symbol* and compute a single-series indicator."""
    return await _compute_indicator(
        ctx,
        symbol,
        indicator_fn=indicator_fn,
        indicator_name=indicator_name,
        interval=interval,
        start=start,
        end=end,
        bars=bars,
        minimum_bars=minimum_bars,
        points=points,
        output="series",
        value_key=value_key,
        required_columns=required_columns,
        extra_metadata=extra_metadata,
    )


async def compute_frame_indicator(
    ctx: SchwabContext,
    symbol: str,
    *,
    indicator_fn: IndicatorFn,
    indicator_name: str,
    interval: str,
    start: str | None,
    end: str | None,
    bars: int,
    points: int | None,
    minimum_bars: int | None = None,
    required_columns: tuple[str, ...] = ("close",),
    extra_metadata: dict[str, Any] | None = None,
) -> JSONType:
    """Fetch price history for *symbol* and compute a multi-column indicator."""
    return await _compute_indicator(
        ctx,
        symbol,
        indicator_fn=indicator_fn,
        indicator_name=indicator_name,
        interval=interval,
        start=start,
        end=end,
        bars=bars,
        minimum_bars=minimum_bars,
        points=points,
        output="frame",
        required_columns=required_columns,
        extra_metadata=extra_metadata,
    )


async def fetch_price_frame(
    ctx: SchwabContext,
    symbol: str,
    *,
    interval: str,
    start: str | None = None,
    end: str | None = None,
    bars: int | None = None,
    extended_hours: bool | None = None,
    minimum_bars: int | None = None,
    required_columns: tuple[str, ...] = (),
    preserve_empty_candles: bool = False,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Fetch candles, widening only automatic ranges that miss a usable-bar target."""
    interval_key = normalize_interval(interval)
    config = _INTERVAL_CONFIGS[interval_key]

    now = _dt.datetime.now(tz=_dt.timezone.utc)
    end_dt = _parse_timestamp(end) or now
    explicit_start = _parse_timestamp(start)
    if explicit_start is not None and explicit_start > end_dt:
        raise ValueError("start must be on or before end")
    if bars is not None and (type(bars) is not int or bars <= 0):
        raise ValueError("bars must be a positive integer")
    automatic = explicit_start is None and bars is not None
    data_end = min(end_dt, now)
    if explicit_start is None and bars is not None:
        starts = (data_end - span for span in _automatic_lookbacks(interval_key, bars))
    else:
        starts = iter((explicit_start,))

    fetcher = getattr(ctx.price_history, config.method_name)
    session_kwargs: dict[str, Any] = {} if extended_hours is None else {"need_extended_hours_data": extended_hours}
    best_frame = pd.DataFrame()
    best_start = explicit_start
    best_symbol = symbol
    best_count = -1
    attempts = 0
    for start_dt in starts:
        attempts += 1
        response = await call(
            fetcher,
            symbol,
            start_datetime=start_dt,
            end_datetime=data_end if automatic else end_dt,
            **session_kwargs,
        )
        if not isinstance(response, Mapping):
            raise TypeError("Unexpected response type for price history payload")

        frame = (
            _candles_to_dataframe(response.get("candles", []), preserve_empty_candles=preserve_empty_candles)
            if not response.get("empty")
            else pd.DataFrame()
        )
        frame = _clip_candles(frame, start_dt, data_end, config, automatic=automatic)
        usable_count = len(usable_price_rows(frame, required_columns)) if not frame.empty else 0
        if usable_count <= best_count:
            break
        best_frame, best_count, best_start = frame, usable_count, start_dt
        best_symbol = str(response.get("symbol", symbol))
        if bars is None or best_count >= bars:
            break

    if minimum_bars is not None and best_count < minimum_bars:
        raise ValueError(
            f"Not enough price history for {symbol} ({interval_key}): "
            f"found {best_count} usable candles, need at least {minimum_bars}."
        )

    metadata = {
        "symbol": best_symbol.upper(),
        "interval": interval_key,
        "start": best_start.isoformat() if best_start else None,
        "end": end_dt.isoformat(),
        "bars_requested": bars,
        "empty": best_frame.empty,
        "candles_returned": len(best_frame),
        "usable_bars": best_count,
        "minimum_bars": minimum_bars,
        "fetch_attempts": attempts,
        "candle_policy": "completed_only" if automatic else "provider_bars_within_range",
    }
    return best_frame, metadata


def history_details(
    metadata: Mapping[str, Any], *, points: int | None = None, returned: int | None = None
) -> dict[str, Any]:
    """Describe the calculation sample and any shortfall without changing existing fields."""
    target = metadata.get("bars_requested")
    usable = metadata.get("usable_bars", metadata["candles_returned"])
    details = {"usable_bars": usable}
    for key in ("minimum_bars", "fetch_attempts", "candle_policy"):
        if metadata.get(key) is not None:
            details[key] = metadata[key]
    warnings = []
    if target is not None:
        details["target_bars"] = target
        if usable < target:
            warnings.append(f"Warm-up and output history target not met: {usable} of {target} usable candles.")
    if points is not None and returned is not None:
        details.update(requested_points=points, returned_points=returned)
        if returned < points:
            warnings.append(f"Only {returned} of {points} requested output points could be computed.")
    if warnings:
        details["warnings"] = warnings
    return details


def series_to_json(
    series: pd.Series,
    *,
    limit: int | None = None,
    value_key: str | None = None,
) -> list[dict[str, Any]]:
    """Convert a pandas Series indexed by timestamps into JSON serializable rows."""
    if series.empty:
        return []

    series = series.dropna()
    if series.empty:
        return []

    if limit is not None and limit > 0:
        series = series.tail(limit)

    value_key = value_key or (str(series.name) if series.name else "value")

    index = _normalize_index(series.index)
    values = series.to_numpy()

    rows: list[dict[str, Any]] = []
    for timestamp, value in zip(index, values, strict=True):
        if pd.isna(timestamp) or pd.isna(value):
            continue

        rows.append({"timestamp": timestamp.isoformat(), value_key: round(float(value), 6)})

    return rows


def frame_to_json(
    frame: pd.DataFrame,
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Convert a pandas DataFrame indexed by timestamps into JSON rows."""
    if frame.empty:
        return []

    numeric = frame.apply(pd.to_numeric, errors="coerce")
    numeric = numeric.dropna(how="all")
    if numeric.empty:
        return []

    if limit is not None and limit > 0:
        numeric = numeric.tail(limit)

    index = _normalize_index(numeric.index)
    rows: list[dict[str, Any]] = []
    for timestamp, (_, row) in zip(index, numeric.iterrows(), strict=True):
        valid_items = {str(column): round(float(value), 6) for column, value in row.items() if pd.notna(value)}
        if not valid_items:
            continue
        rows.append({"timestamp": timestamp.isoformat(), **valid_items})

    return rows


def _normalize_index(index: pd.Index) -> pd.DatetimeIndex:
    if isinstance(index, pd.DatetimeIndex):
        if index.tz is None:
            return index.tz_localize("UTC")
        return index.tz_convert("UTC")

    converted = pd.to_datetime(index, utc=True, errors="coerce")
    if not isinstance(converted, pd.DatetimeIndex):
        converted = pd.DatetimeIndex(converted)
    return converted


# Re-export the optional dependency so submodules can share the import guard.
pandas_ta = cast(Any, _pandas_ta)
