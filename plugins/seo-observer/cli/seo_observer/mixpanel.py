"""Mixpanel Raw Export -> daily outcome counters by traffic channel.

Reads the /api/2.0/export stream (one JSON event per line) and aggregates
events into (day, outcome_id, channel) buckets. ``distinct_id`` values are
used only as in-memory unique-actor sets and never reach the output.

For projects created since 2023 the export API cuts ``from_date``/``to_date``
in UTC, whatever the project's reporting timezone is; older projects use the
project timezone. A ``to_date`` later than today is rejected. The adapter
therefore requests the UTC dates that cover the local days and keeps only
events whose local day is inside the period.
"""

from __future__ import annotations

import base64
import datetime
import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
import zoneinfo
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Protocol

from seo_observer.channels import event_channel

REGION_EXPORT_URLS = {
    "eu": "https://data-eu.mixpanel.com/api/2.0/export",
    "us": "https://data.mixpanel.com/api/2.0/export",
}
DEFAULT_EVENTS = {"Signup Completed": "registration"}

_STREAM_ERRORS = (OSError, http.client.IncompleteRead, urllib.error.URLError)


class MixpanelRequestError(ValueError):
    pass


@dataclass(frozen=True)
class MixpanelSource:
    project_id: str
    username: str
    secret: str
    region: str = "eu"
    events: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_EVENTS))
    timezone: str = "UTC"
    self_domains: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.project_id:
            raise MixpanelRequestError("project_id is required.")
        try:
            zoneinfo.ZoneInfo(self.timezone)
        except zoneinfo.ZoneInfoNotFoundError as exc:
            raise MixpanelRequestError(f"Unknown timezone {self.timezone!r}.") from exc


class MixpanelExportTransportProtocol(Protocol):
    def iter_lines(self, params: dict[str, str]) -> Iterator[str]:
        ...


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Basic-auth credentials must never be re-sent to a redirect target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise MixpanelRequestError(
            "Mixpanel export endpoint must not redirect; refusing to follow the redirect target."
        )


class MixpanelExportTransport:
    """Streams raw export lines from the Mixpanel export API (GET, basic auth)."""

    def __init__(self, base_url: str, username: str, secret: str, timeout: float = 120) -> None:
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.query or parsed.fragment:
            raise MixpanelRequestError(
                "Mixpanel export URL must not contain a query string or fragment; "
                "the request query is built from the export parameters only."
            )
        if parsed.username is not None or parsed.password is not None:
            raise MixpanelRequestError("Mixpanel export URL must not contain userinfo.")
        if (parsed.scheme or "").lower() != "https" or not parsed.hostname:
            raise MixpanelRequestError("Mixpanel export endpoint must use https.")
        self.base_url = base_url
        self.username = username
        self.secret = secret
        self.timeout = timeout
        self._opener = urllib.request.build_opener(_NoRedirectHandler())

    @classmethod
    def for_region(cls, region: str, username: str, secret: str) -> MixpanelExportTransport:
        base_url = REGION_EXPORT_URLS.get(region)
        if base_url is None:
            raise MixpanelRequestError(
                f"Unknown Mixpanel region {region!r}; expected one of {sorted(REGION_EXPORT_URLS)}."
            )
        return cls(base_url, username, secret)

    def iter_lines(self, params: dict[str, str]) -> Iterator[str]:
        query = urllib.parse.urlencode(params)
        credentials = base64.b64encode(f"{self.username}:{self.secret}".encode()).decode("ascii")
        request = urllib.request.Request(
            f"{self.base_url}?{query}",
            headers={
                "Authorization": f"Basic {credentials}",
                "Accept": "application/json",
            },
            method="GET",
        )
        with self._opener.open(request, timeout=self.timeout) as response:
            for raw in response:
                yield raw.decode("utf-8")


class MixpanelAdapter:
    def __init__(self, source: MixpanelSource, transport: MixpanelExportTransportProtocol) -> None:
        self.source = source
        self.transport = transport

    def fetch_daily_event_counts(self, start: str, end: str) -> dict[str, Any]:
        period_start, period_end = _validate_period(start, end)
        tz = zoneinfo.ZoneInfo(self.source.timezone)
        from_date, to_date = _export_window(period_start, period_end, tz)
        params = {
            "project_id": self.source.project_id,
            "from_date": from_date,
            "to_date": to_date,
            "event": json.dumps(list(self.source.events)),
        }
        counts: dict[tuple[str, str, str], int] = defaultdict(int)
        actors: dict[tuple[str, str, str], set[str]] = defaultdict(set)
        rows_received = 0
        rows_invalid = 0
        rows_outside_window = 0
        rows_duplicate = 0
        seen: set[tuple[str, str, str, str]] = set()
        stream_error: str | None = None
        try:
            for raw_line in self.transport.iter_lines(params):
                line = raw_line.strip()
                if not line:
                    continue
                rows_received += 1
                parsed = _parse_line(line, self.source.events, tz)
                if parsed is None:
                    rows_invalid += 1
                    continue
                day, event, props = parsed
                outcome_id = self.source.events[event]
                if not period_start <= day <= period_end:
                    # Expected tail of a neighbouring local day, not a defect.
                    rows_outside_window += 1
                    continue
                if not _has_valid_attribution(props):
                    rows_invalid += 1
                    continue
                identity = _event_identity(event, props)
                if identity is not None:
                    if identity in seen:
                        rows_duplicate += 1
                        continue
                    seen.add(identity)
                channel = event_channel(
                    props.get("utm_source"),
                    props.get("utm_medium"),
                    props.get("referrer_host") or props.get("$referring_domain"),
                    self_domains=self.source.self_domains,
                )
                key = (day, outcome_id, channel)
                counts[key] += 1
                distinct = props.get("distinct_id")
                if distinct is not None:
                    actors[key].add(str(distinct))
        except _STREAM_ERRORS as exc:
            if rows_received == 0:
                raise
            stream_error = type(exc).__name__
        coverage = "partial" if rows_invalid or stream_error else "complete"
        freshness_cutoff = (
            _utc_now().astimezone(tz).date() - datetime.timedelta(days=1)
        ).isoformat()
        observations = [
            {
                "project_id": "__pending__",
                "property_id": self.source.project_id,
                "source": "mixpanel",
                "source_request_id": (
                    f"mixpanel:{self.source.project_id}:{outcome_id}:{day}:{channel}"
                ),
                "outcome_id": outcome_id,
                "evidence_kind": "analytics_event",
                "counting_unit": "event",
                "dedupe_key": "event",
                "population_id": "mixpanel_project",
                "attribution_model": "first_touch_event",
                "attribution_scope": "__all__",
                "traffic_channel": channel,
                "count": count,
                "unique_actors": len(actors[key]),
                "period_start": day,
                "period_end": day,
                "grain_start": day,
                "timezone": self.source.timezone,
                "dataset_coverage": coverage,
                "freshness": "provisional" if day >= freshness_cutoff else "final",
            }
            for key, count in sorted(counts.items())
            for day, outcome_id, channel in [key]
        ]
        return {
            "collection": "outcome_metrics",
            "metadata": {
                "dataset_coverage": coverage,
                "rows_received": rows_received,
                "rows_invalid": rows_invalid,
                "rows_outside_window": rows_outside_window,
                "rows_duplicate": rows_duplicate,
                "stream_error": stream_error,
                "source": "mixpanel",
                "mixpanel_project_id": self.source.project_id,
            },
            "observations": observations,
        }


def _validate_period(start: str, end: str) -> tuple[str, str]:
    try:
        start_date = datetime.date.fromisoformat(start)
        end_date = datetime.date.fromisoformat(end)
    except ValueError as exc:
        raise MixpanelRequestError("fetch_daily_event_counts requires ISO start/end dates.") from exc
    if end_date < start_date:
        raise MixpanelRequestError("fetch_daily_event_counts requires start <= end.")
    return start, end


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _export_window(start: str, end: str, tz: zoneinfo.ZoneInfo) -> tuple[str, str]:
    """Return the UTC dates covering local days ``start``..``end``.

    ``to_date`` is capped at the current UTC date: the API answers 400 to a
    later one, and no events exist there yet. A period reaching a local day
    that has not started is rejected: capping it would report that day as a
    complete zero.
    """
    now = _utc_now()
    local_today = now.astimezone(tz).date()
    if datetime.date.fromisoformat(end) > local_today:
        raise MixpanelRequestError(
            f"Period end {end} is later than today ({local_today.isoformat()}) in {tz.key}."
        )
    midnight = datetime.time()
    first = datetime.datetime.combine(datetime.date.fromisoformat(start), midnight, tz)
    after_last = datetime.datetime.combine(
        datetime.date.fromisoformat(end) + datetime.timedelta(days=1), midnight, tz
    )
    from_date = first.astimezone(datetime.UTC).date()
    to_date = (after_last.astimezone(datetime.UTC) - datetime.timedelta(seconds=1)).date()
    return from_date.isoformat(), min(to_date, now.date()).isoformat()


def _has_valid_attribution(props: dict[str, Any]) -> bool:
    return all(
        props.get(name) is None or isinstance(props[name], str)
        for name in ("utm_source", "utm_medium", "referrer_host", "$referring_domain")
    )


def _event_identity(
    event: str, props: dict[str, Any]
) -> tuple[str, str, str, str] | None:
    """Mixpanel's own deduplication key; None when it cannot be established.

    Raw export skips the deduplication Mixpanel applies in its reports, and
    multi-day requests repeat stored rows.
    """
    insert_id = props.get("$insert_id")
    if not insert_id:
        return None
    return event, str(props.get("distinct_id")), str(props["time"]), str(insert_id)


def _parse_line(
    line: str,
    events: dict[str, str],
    tz: zoneinfo.ZoneInfo,
) -> tuple[str, str, dict[str, Any]] | None:
    try:
        record = json.loads(line)
    except ValueError:
        return None
    if not isinstance(record, dict):
        return None
    event = record.get("event")
    props = record.get("properties")
    if not isinstance(event, str) or not isinstance(props, dict):
        return None
    if event not in events:
        return None
    timestamp = props.get("time")
    if not isinstance(timestamp, int | float) or isinstance(timestamp, bool):
        return None
    try:
        day = datetime.datetime.fromtimestamp(timestamp, tz=tz).date().isoformat()
    except (OverflowError, OSError, ValueError):
        return None
    return day, event, props
