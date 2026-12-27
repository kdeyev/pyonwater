"""EyeOnWater API integration."""

from __future__ import annotations

import asyncio
import csv
import datetime
from functools import partial
import json
import logging
import time
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlparse

from pydantic import ValidationError
import pytz
from pytz.tzinfo import BaseTzInfo

from .exceptions import (
    EyeOnWaterAPIError,
    EyeOnWaterResponseIsEmpty,
    EyeOnWaterUnitError,
)
from .models import DataPoint, HistoricalData, MeterInfo
from .models.units import AggregationLevel, EOWUnits, NativeUnits, RequestUnits
from .units import convert_to_native, deduce_native_units

if TYPE_CHECKING:  # pragma: no cover
    from .client import Client

SEARCH_ENDPOINT = "/api/2/residential/new_search"
CONSUMPTION_ENDPOINT = "/api/2/residential/consumption?eow=True"
EXPORT_INIT_ENDPOINT = "/reports/export_initiate"
EXPORT_STATUS_ENDPOINT = "/reports/export_check_status/"

# Fallback units when the caller does not specify a preference.
DEFAULT_REQUEST_UNITS = "cm"

_FIXED_AGGREGATION_DURATIONS = {
    AggregationLevel.QUARTER_HOURLY: datetime.timedelta(minutes=15),
    AggregationLevel.HOURLY: datetime.timedelta(hours=1),
}

_EXPORT_RESOLUTION_DURATIONS = {
    AggregationLevel.QUARTER_HOURLY.value: datetime.timedelta(minutes=15),
    AggregationLevel.HOURLY.value: datetime.timedelta(hours=1),
}

_LOGGER = logging.getLogger(__name__)

_DECIMAL_SEPARATORS = (".", ",")
_DIGIT_GROUP_SIZE = 3

# Export columns that are safe to log; others identify the account or meter.
_LOGGABLE_EXPORT_COLUMNS = frozenset(
    {
        "Read_Time",
        "Read Time",
        "Timezone",
        "Read",
        "Read_Unit",
        "Read Unit",
        "Unit",
        "Flow",
    }
)


def _describe_validation_error(error: ValidationError) -> str:
    """Summarise a validation error by field and problem, without input values.

    Callers log exception messages, and users paste those logs into bug reports,
    so the messages must not contain account data from the API response.
    """
    return "; ".join(
        f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}"
        for err in error.errors(
            include_url=False, include_context=False, include_input=False
        )
    )


def _normalize_export_number(value: str) -> str:
    """Drop whitespace, including non-breaking spaces used as digit grouping."""
    return "".join(value.split())


def _other_separator(separator: str) -> str:
    return "," if separator == "." else "."


def _is_grouped_integer(digits: str, grouping: str) -> bool:
    """Return True if digits form a valid thousands-grouped integer."""
    groups = digits.split(grouping)
    return (
        1 <= len(groups[0]) <= _DIGIT_GROUP_SIZE
        and all(len(group) == _DIGIT_GROUP_SIZE for group in groups[1:])
        and all(group.isdigit() for group in groups)
    )


def _decimal_separator_evidence(value: str) -> str | None:
    """Return the decimal separator a single export number proves, if any.

    ``1,234.5``, ``1.234.567``, ``0,012``, ``12,5`` and ``1234,567`` are
    unambiguous. ``11,265`` is not: it is 11.265 with a decimal comma or 11265
    with a grouping comma.
    """
    digits = value.lstrip("+-")
    if "." in digits and "," in digits:
        return "." if digits.rfind(".") > digits.rfind(",") else ","
    separator = next((sep for sep in _DECIMAL_SEPARATORS if sep in digits), None)
    if separator is None:
        return None
    if digits.count(separator) > 1:
        if _is_grouped_integer(digits, separator):
            return _other_separator(separator)
        return None
    integer = digits.split(separator)[0]
    if not _is_grouped_integer(digits, separator) or integer.strip("0") == "":
        return separator
    return None


def _parse_export_number(value: str, decimal_separator: str | None) -> float:
    """Parse an export number using the detected decimal separator.

    With no detected separator, keep the historical behaviour of ``float()``:
    ``.`` is the decimal point and values containing ``,`` are rejected.
    """
    text = _normalize_export_number(value)
    if decimal_separator is None:
        return float(text)
    grouping = _other_separator(decimal_separator)
    integer, _, fraction = text.partition(decimal_separator)
    if grouping in fraction or decimal_separator in fraction:
        msg = f"Invalid export number: {value}"
        raise ValueError(msg)
    if grouping in integer:
        sign = integer[0] if integer[:1] in ("+", "-") else ""
        digits = integer[len(sign) :]
        if not _is_grouped_integer(digits, grouping):
            msg = f"Invalid export number: {value}"
            raise ValueError(msg)
        integer = sign + digits.replace(grouping, "")
    return float(f"{integer}.{fraction}" if fraction else integer)


def _distance_to_reference(value: float, unit: str, reference: DataPoint) -> float:
    """Return |value - reference| after converting both to the same unit."""
    try:
        native_unit = NativeUnits(reference.unit)
        reference_value = reference.reading
    except ValueError:
        reference_unit = EOWUnits(reference.unit)
        native_unit = deduce_native_units(reference_unit)
        reference_value = convert_to_native(
            native_unit, reference_unit, reference.reading
        )
    native_value = convert_to_native(native_unit, EOWUnits(unit), value)
    return abs(native_value - reference_value)


class MeterReader:
    """Class represents meter reader."""

    def __init__(
        self,
        meter_uuid: str,
        meter_id: str,
        timezone: str | None = None,
    ) -> None:
        """Initialize the meter.

        Args:
            meter_uuid: The unique identifier for the meter (cannot be empty).
            meter_id: The meter ID (cannot be empty).
            timezone: Olson/IANA name of the meter timezone (e.g. "US/Central").
                Used to decide which calendar day is "today" when requesting
                historical data.  Falls back to UTC when omitted or unknown.

        Raises:
            ValueError: If meter_uuid or meter_id is empty/None.
        """
        if not meter_uuid or not meter_uuid.strip():
            msg = "meter_uuid cannot be empty"
            raise ValueError(msg)
        if not meter_id or not meter_id.strip():
            msg = "meter_id cannot be empty"
            raise ValueError(msg)

        self.meter_uuid = meter_uuid.strip()
        self.meter_id: str = meter_id.strip()
        self.timezone: str | None = timezone

    def _tzinfo(self) -> datetime.tzinfo:
        """Return the meter timezone, falling back to UTC.

        The meter timezone decides which calendar day is "today".  Using UTC
        for a meter west of Greenwich requests tomorrow's (empty) data late in
        the local day; for a meter east of Greenwich it never requests today.
        """
        if self.timezone:
            try:
                return pytz.timezone(self.timezone)
            except pytz.UnknownTimeZoneError:
                _LOGGER.warning(
                    "Unknown meter timezone %r for meter %s - falling back to UTC",
                    self.timezone,
                    self.meter_uuid,
                )
        return pytz.UTC

    async def read_meter_info(self, client: Client) -> MeterInfo:
        """Triggers an on-demand meter read and returns it when complete."""
        _LOGGER.debug("Requesting meter reading")

        query = {"query": {"terms": {"meter.meter_uuid": [self.meter_uuid]}}}
        data = await client.request(path=SEARCH_ENDPOINT, method="post", json=query)
        data = json.loads(data)
        meters = data["elastic_results"]["hits"]["hits"]
        if len(meters) > 1:
            msg = "More than one meter reading found"
            raise EyeOnWaterAPIError(msg)

        try:
            meter_info = MeterInfo.model_validate(meters[0]["_source"])
        except ValidationError as e:
            _LOGGER.debug("Meter info that failed validation: %s", meters[0]["_source"])
            msg = f"Unexpected EOW response: {_describe_validation_error(e)}"
            # "from None": a chained ValidationError would print the input values
            # in tracebacks.
            raise EyeOnWaterAPIError(msg) from None

        return meter_info

    async def read_historical_data(
        self,
        client: Client,
        days_to_load: int,
        aggregation: AggregationLevel = AggregationLevel.HOURLY,
        units: RequestUnits | None = None,
    ) -> list[DataPoint]:
        """Retrieve historical data for today and past N days.

        Args:
            client: The authenticated API client.
            days_to_load: Number of days of history to retrieve (must be positive).
            aggregation: Granularity level for data (default: HOURLY).
                         Use QUARTER_HOURLY for 15-minute resolution.
            units: Preferred units for response data (optional).

        Raises:
            ValueError: If days_to_load is not positive.
        """
        if days_to_load < 1:
            msg = f"days_to_load must be at least 1, got {days_to_load}"
            raise ValueError(msg)

        loop = asyncio.get_running_loop()
        timezone = await loop.run_in_executor(None, self._tzinfo)
        today = datetime.datetime.now(tz=timezone).replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )

        date_list: list[datetime.datetime] = [
            today - datetime.timedelta(days=x) for x in range(0, days_to_load)
        ]
        date_list.reverse()

        _LOGGER.debug(
            "requesting historical statistics for %s on %s",
            self.meter_uuid,
            [d.isoformat() for d in date_list],
        )

        statistics: list[DataPoint] = []

        for date in date_list:
            _LOGGER.debug(
                "Fetching data for %s on %s",
                self.meter_uuid,
                date,
            )
            try:
                statistics += await self.read_historical_data_one_day(
                    client=client,
                    date=date,
                    aggregation=aggregation,
                    units=units,
                )
            except EyeOnWaterResponseIsEmpty:
                # Today's readings are posted hours after midnight, so an empty
                # response for today is expected on every early poll.
                _LOGGER.log(
                    logging.DEBUG if date == today else logging.WARNING,
                    "Empty response from API for meter %s on %s - skipping this date",
                    self.meter_uuid,
                    date,
                )
                continue

        return statistics

    @staticmethod
    def _localize_datetime(
        value: datetime.datetime, timezone: BaseTzInfo
    ) -> datetime.datetime:
        """Return a datetime localized to the meter timezone."""
        if value.tzinfo is not None:
            return value.astimezone(timezone)
        return timezone.localize(value)

    @classmethod
    def _interval_bounds(
        cls,
        date: datetime.datetime,
        end_date: datetime.datetime | None,
        timezone: BaseTzInfo,
        aggregation: AggregationLevel,
    ) -> tuple[datetime.datetime, datetime.datetime | None]:
        """Return an inclusive start and exclusive end for an API interval."""
        label = cls._localize_datetime(date, timezone)
        duration = _FIXED_AGGREGATION_DURATIONS.get(aggregation)
        if duration is None:
            return label, None

        if end_date is not None:
            inclusive_end = cls._localize_datetime(end_date, timezone)
            exclusive_end = timezone.normalize(
                inclusive_end + datetime.timedelta(seconds=1)
            )
            duration_minutes = int(duration.total_seconds() // 60)
            if (
                exclusive_end.second == 0
                and exclusive_end.microsecond == 0
                and exclusive_end.minute % duration_minutes == 0
            ):
                start = timezone.normalize(exclusive_end - duration)
                return start, exclusive_end

        duration_minutes = int(duration.total_seconds() // 60)
        if (
            label.second == 0
            and label.microsecond == 0
            and (label.minute + 1) % duration_minutes == 0
        ):
            exclusive_end = timezone.normalize(label + datetime.timedelta(minutes=1))
            start = timezone.normalize(exclusive_end - duration)
            return start, exclusive_end

        return label, timezone.normalize(label + duration)

    def convert(
        self,
        data: HistoricalData,
        key: str,
        aggregation: AggregationLevel = AggregationLevel.HOURLY,
    ) -> list[DataPoint]:
        """Convert the raw data into a list of DataPoint objects."""

        timezones = data.hit.meter_timezone
        timezone = pytz.timezone(timezones[0])

        ts = data.timeseries[key].series
        statistics: list[DataPoint] = []

        _LOGGER.debug("Converting %d total data points from API response", len(ts))

        skipped_count = 0
        for d in ts:
            if d.bill_read is None or d.display_unit is None:
                skipped_count += 1
                continue

            start_dt, end_dt = self._interval_bounds(
                d.date,
                d.end_date,
                timezone,
                aggregation,
            )

            statistics.append(
                DataPoint(
                    dt=start_dt,
                    reading=d.bill_read,
                    unit=d.display_unit,
                    flow_value=d.value,
                    end_dt=end_dt,
                ),
            )

        _LOGGER.debug(
            "After filtering: %d valid points "
            "(skipped %d points due to missing bill_read or display_unit)",
            len(statistics),
            skipped_count,
        )
        statistics.sort(key=lambda d: d.dt)

        return statistics

    async def read_historical_data_one_day(
        self,
        client: Client,
        date: datetime.datetime,
        aggregation: AggregationLevel = AggregationLevel.HOURLY,
        units: RequestUnits | None = None,
    ) -> list[DataPoint]:
        """Retrieve historical water readings for a requested day.

        Args:
            client: The authenticated API client.
            date: The date to retrieve data for.
            aggregation: Granularity level (default: HOURLY).
                         Use QUARTER_HOURLY for 15-minute resolution.
            units: Preferred units for response (e.g., RequestUnits.GALLONS).
        """
        params: dict[str, str | bool] = {
            "source": "barnacle",
            "aggregate": aggregation.value,
            "combine": "true",
            "perspective": "billing",
            "display_minutes": True,
            "display_hours": True,
            "display_days": True,
            "date": date.strftime("%m/%d/%Y"),
            "furthest_zoom": "hr",
            "display_weeks": True,
            "units": (units.value if units is not None else DEFAULT_REQUEST_UNITS),
        }

        query: dict[str, object] = {
            "params": params,
            "query": {"query": {"terms": {"meter.meter_uuid": [self.meter_uuid]}}},
        }
        raw_data = await client.request(
            path=CONSUMPTION_ENDPOINT,
            method="post",
            json=query,
        )

        _LOGGER.debug(
            "API Response for %s: %d bytes",
            date.strftime("%Y-%m-%d"),
            len(raw_data) if raw_data else 0,
        )
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                "Raw response (first 1000 chars): %s",
                raw_data[:1000] if raw_data else "None",
            )

        # The API signals "no data for this date" in three ways:
        #   '' or whitespace-only, '""' (JSON-encoded empty string), or 'null'.
        # All three are treated as empty so the daily loop can skip them cleanly.
        stripped = raw_data.strip() if raw_data else ""
        if not stripped or stripped in ('""', "null"):
            date_str = date.strftime("%Y-%m-%d")
            msg = f"Empty/null response from Eye on Water API for {date_str}"
            raise EyeOnWaterResponseIsEmpty(msg)

        _LOGGER.debug("Received %d bytes from API for date %s", len(raw_data), date)

        try:
            data = HistoricalData.model_validate_json(raw_data)
        except ValidationError as e:
            # A json_invalid error with empty input means the API returned an
            # empty or null body that slipped past the stripped-string check above.
            # ErrorDetails (pydantic_core TypedDict) has Any-typed fields; annotate
            # errors explicitly so pyright resolves .get() calls.
            errors: list[dict[str, Any]] = cast(list[dict[str, Any]], e.errors())
            if (
                errors
                and errors[0].get("type") == "json_invalid"
                and not errors[0].get("input", "SENTINEL")
            ):
                msg = (
                    f"Empty/null JSON from Eye on Water API for "
                    f"{date.strftime('%Y-%m-%d')}"
                )
                _LOGGER.debug(msg)
                raise EyeOnWaterResponseIsEmpty(msg) from e
            _LOGGER.error(
                "Pydantic validation error for %s: %s",
                date.strftime("%Y-%m-%d"),
                _describe_validation_error(e),
            )
            if _LOGGER.isEnabledFor(logging.DEBUG):
                _LOGGER.debug(
                    "Raw API response (first 1000 chars): %s",
                    raw_data[:1000] if raw_data else "None",
                )
            msg = f"Unexpected EOW response: {_describe_validation_error(e)}"
            raise EyeOnWaterAPIError(msg) from None

        key = f"{self.meter_uuid},0"
        if key not in data.timeseries:
            available_keys = list(data.timeseries.keys())
            msg = f"Meter {key} not found in timeseries keys: {available_keys}"
            _LOGGER.debug(msg)
            raise EyeOnWaterResponseIsEmpty(msg)

        _LOGGER.debug(
            "Found timeseries for %s, series has %d points",
            key,
            len(data.timeseries[key].series),
        )

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.convert, data, key, aggregation)

    async def read_historical_data_range_export(
        self,
        client: Client,
        days_to_load: int,
        *,
        include_today: bool = True,
        export_resolution: str = "hourly",
        export_unit: str = "Gallons",
        max_retries: int = 30,
        poll_interval: float = 2.0,
        reference_reading: DataPoint | None = None,
    ) -> list[DataPoint]:
        """Retrieve historical data via the export range API.

        ``reference_reading`` is the meter's latest reading, used to resolve an
        ambiguous decimal separator in the export (see ``parse_export_csv``).
        """
        if days_to_load < 1:
            msg = f"days_to_load must be at least 1, got {days_to_load}"
            raise ValueError(msg)
        if max_retries < 1:
            msg = f"max_retries must be at least 1, got {max_retries}"
            raise ValueError(msg)
        if poll_interval < 0:
            msg = f"poll_interval must be non-negative, got {poll_interval}"
            raise ValueError(msg)

        loop = asyncio.get_running_loop()
        timezone = await loop.run_in_executor(None, self._tzinfo)
        today = datetime.datetime.now(tz=timezone).replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )
        if include_today:
            end_date = today
            start_date = today - datetime.timedelta(days=max(days_to_load - 1, 0))
        else:
            end_date = today - datetime.timedelta(days=1)
            start_date = end_date - datetime.timedelta(days=max(days_to_load - 1, 0))

        params: dict[str, str | int] = {
            "export_unit": export_unit,
            "site": "residential",
            "export_resolution": export_resolution,
            "start-date": start_date.strftime("%m/%d/%Y"),
            "end-date": end_date.strftime("%m/%d/%Y"),
            "meter_uuid": self.meter_uuid,
            "row-format": "range",
            "export_all": "false",
            "_": int(time.time() * 1000),
        }

        raw = await client.request(
            path=EXPORT_INIT_ENDPOINT,
            method="get",
            params=params,
        )
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            _LOGGER.debug("Unexpected export initiate response: %s", raw[:200])
            msg = "Unexpected export initiate response (not JSON)"
            raise EyeOnWaterAPIError(msg) from exc

        task_id = payload.get("task_id")
        if not task_id:
            _LOGGER.debug("Export initiate response without task id: %s", payload)
            msg = f"Export task id not found in response (keys: {sorted(payload)})"
            raise EyeOnWaterAPIError(msg)
        _LOGGER.debug(
            "Initiated export for meter %s with task_id %s",
            self.meter_uuid,
            task_id,
        )

        status = await self._poll_export_task(
            client, task_id, max_retries, poll_interval
        )

        result = status.get("result")
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except (json.JSONDecodeError, ValueError):
                result = None
        if not isinstance(result, dict) or "url" not in result:
            _LOGGER.debug("Export result without URL: %s", status)
            msg = "Export result missing URL"
            raise EyeOnWaterAPIError(msg)

        export_path = self.normalize_export_path(cast(str, result["url"]))
        raw_csv = await client.request(path=export_path, method="get")
        _LOGGER.debug(
            "Downloaded export CSV for task %s: %d bytes", task_id, len(raw_csv)
        )
        points = await loop.run_in_executor(
            None,
            partial(
                self.parse_export_csv,
                raw_csv,
                export_resolution=export_resolution,
                reference_reading=reference_reading,
            ),
        )
        _LOGGER.debug("Parsed %d export data points for task %s", len(points), task_id)
        return points

    async def _poll_export_task(
        self,
        client: Client,
        task_id: str,
        max_retries: int,
        poll_interval: float,
    ) -> dict[str, Any]:
        """Poll export task until done, error, or timeout."""
        status: dict[str, Any] | None = None
        for attempt in range(max_retries):
            if attempt:
                await asyncio.sleep(poll_interval)
            status_raw = await client.request(
                path=f"{EXPORT_STATUS_ENDPOINT}{task_id}",
                method="get",
                params={"_": int(time.time() * 1000)},
            )
            try:
                status = json.loads(status_raw)
            except (json.JSONDecodeError, ValueError):
                status = None
            state = status.get("state") if isinstance(status, dict) else None
            _LOGGER.debug(
                "Export poll %d/%d for task %s returned state %s",
                attempt + 1,
                max_retries,
                task_id,
                state,
            )
            if not status:
                continue
            if state == "done":
                return status
            if state == "error":
                _LOGGER.debug("Export task error: %s", status.get("message"))
                msg = "Export task error"
                raise EyeOnWaterAPIError(msg)

        _LOGGER.debug("Export task did not complete, last status: %s", status)
        state = status.get("state") if isinstance(status, dict) else None
        msg = f"Export task did not complete (last state: {state})"
        raise EyeOnWaterAPIError(msg)

    @staticmethod
    def normalize_export_path(export_url: str) -> str:
        """Normalize export URLs into a request path."""
        if export_url.startswith("/"):
            return export_url
        if export_url.startswith(("http://", "https://")):
            parsed = urlparse(export_url)
            if parsed.path:
                path = parsed.path
                if parsed.query:
                    path = f"{path}?{parsed.query}"
                return path
        _LOGGER.debug("Unsupported export url: %s", export_url)
        msg = "Unsupported export url format"
        raise EyeOnWaterAPIError(msg)

    @classmethod
    def _export_interval_bounds(
        cls,
        date: datetime.datetime,
        timezone: BaseTzInfo,
        export_resolution: str | None,
    ) -> tuple[datetime.datetime, datetime.datetime | None]:
        """Normalize an export's end label to inclusive start/exclusive end."""
        label = cls._localize_datetime(date, timezone)
        if export_resolution is None:
            return label, None

        duration = _EXPORT_RESOLUTION_DURATIONS.get(
            export_resolution.strip().casefold()
        )
        if duration is None or label.second != 0 or label.microsecond != 0:
            return label, None

        duration_minutes = int(duration.total_seconds() // 60)
        if (label.minute + 1) % duration_minutes == 0:
            exclusive_end = timezone.normalize(label + datetime.timedelta(minutes=1))
        elif label.minute % duration_minutes == 0:
            exclusive_end = label
        else:
            return label, None

        start = timezone.normalize(exclusive_end - duration)
        return start, exclusive_end

    def parse_export_csv(
        self,
        raw_csv: str,
        *,
        export_resolution: str | None = "hourly",
        reference_reading: DataPoint | None = None,
    ) -> list[DataPoint]:
        """Parse range export CSV into data points.

        The decimal separator is detected from the whole file, because some
        accounts export ``11,265`` meaning 11.265. When every value is
        ambiguous, ``reference_reading`` (the meter's latest reading) picks the
        interpretation closest to it; without one, values containing ``,`` are
        skipped rather than guessed.
        """
        if not raw_csv:
            return []

        rows = list(csv.DictReader(raw_csv.splitlines()))
        decimal_separator = self._export_decimal_separator(rows, reference_reading)
        points: list[DataPoint] = []
        for row in rows:
            read_time = row.get("Read_Time") or row.get("Read Time")
            timezone_name = row.get("Timezone") or "UTC"
            read_value = row.get("Read")
            read_unit = row.get("Read_Unit") or row.get("Read Unit") or row.get("Unit")
            flow_value = row.get("Flow")
            if not read_time or read_value is None or not read_unit:
                continue
            try:
                dt_value = self.parse_export_datetime(read_time)
                timezone = pytz.timezone(timezone_name)
                reading = _parse_export_number(read_value, decimal_separator)
                flow_str = (
                    flow_value if isinstance(flow_value, str) and flow_value else None
                )
                flow = (
                    _parse_export_number(flow_str, decimal_separator)
                    if flow_str is not None
                    else None
                )
                start_dt, end_dt = self._export_interval_bounds(
                    dt_value,
                    timezone,
                    export_resolution,
                )
            except (ValueError, KeyError, pytz.UnknownTimeZoneError):
                _LOGGER.warning(
                    "Skipping unparsable CSV row: %s",
                    {k: v for k, v in row.items() if k in _LOGGABLE_EXPORT_COLUMNS},
                )
                continue
            points.append(
                DataPoint(
                    dt=start_dt,
                    reading=reading,
                    unit=read_unit,
                    flow_value=flow,
                    end_dt=end_dt,
                )
            )

        points.sort(key=lambda d: d.dt)
        return points

    def _export_decimal_separator(
        self,
        rows: list[dict[str, str | None]],
        reference_reading: DataPoint | None,
    ) -> str | None:
        """Detect the export's decimal separator, or None if undetermined."""
        votes = dict.fromkeys(_DECIMAL_SEPARATORS, 0)
        for row in rows:
            for key in ("Read", "Flow"):
                value = row.get(key)
                if not isinstance(value, str) or not value:
                    continue
                evidence = _decimal_separator_evidence(_normalize_export_number(value))
                if evidence is not None:
                    votes[evidence] += 1

        proven = [sep for sep in _DECIMAL_SEPARATORS if votes[sep]]
        if len(proven) == 1:
            _LOGGER.debug("Export CSV uses %r as the decimal separator", proven[0])
            return proven[0]
        if proven:
            _LOGGER.warning(
                "Export CSV mixes decimal separators (%d values use '.', %d use ',')",
                votes["."],
                votes[","],
            )

        separator = self._decimal_separator_from_reference(rows, reference_reading)
        if separator is not None:
            _LOGGER.debug(
                "Export CSV uses %r as the decimal separator (closest to the "
                "latest meter reading)",
                separator,
            )
        return separator

    def _decimal_separator_from_reference(
        self,
        rows: list[dict[str, str | None]],
        reference_reading: DataPoint | None,
    ) -> str | None:
        """Pick the separator that puts the latest read closest to the reference."""
        if reference_reading is None:
            return None
        latest = self._latest_read_with_separator(rows)
        if latest is None:
            return None

        read_value, read_unit = latest
        distances: dict[str, float] = {}
        for separator in _DECIMAL_SEPARATORS:
            try:
                value = _parse_export_number(read_value, separator)
                distances[separator] = _distance_to_reference(
                    value, read_unit, reference_reading
                )
            except (ValueError, EyeOnWaterUnitError):
                continue
        if not distances:
            return None
        return min(distances, key=lambda sep: distances[sep])

    def _latest_read_with_separator(
        self,
        rows: list[dict[str, str | None]],
    ) -> tuple[str, str] | None:
        """Return (read, unit) of the newest row whose read has a separator."""
        latest: tuple[datetime.datetime, str, str] | None = None
        for row in rows:
            read_time = row.get("Read_Time") or row.get("Read Time")
            read_value = row.get("Read")
            read_unit = row.get("Read_Unit") or row.get("Read Unit") or row.get("Unit")
            if not read_time or not read_value or not read_unit:
                continue
            if not any(sep in read_value for sep in _DECIMAL_SEPARATORS):
                continue
            try:
                dt_value = self.parse_export_datetime(read_time).replace(tzinfo=None)
            except ValueError:
                continue
            if latest is None or dt_value >= latest[0]:
                latest = (dt_value, read_value, read_unit)
        return None if latest is None else (latest[1], latest[2])

    @staticmethod
    def parse_export_datetime(value: str) -> datetime.datetime:
        """Parse export timestamps with the formats observed in EOW exports."""
        for fmt in ("%m/%d/%Y %H:%M", "%m/%d/%Y %I:%M %p"):
            try:
                return datetime.datetime.strptime(value, fmt)
            except ValueError:
                continue
        try:
            return datetime.datetime.fromisoformat(value)
        except ValueError as exc:
            msg = f"Unrecognized export datetime: {value}"
            raise ValueError(msg) from exc
