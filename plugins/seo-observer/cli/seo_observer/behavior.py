"""Bounded, read-only Metrica behavior reports, separate from SEO storage."""
from __future__ import annotations

import datetime as dt
import json
import math
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from seo_observer.config import ConfigError

LIMITATIONS = [
    "Only measured visits: consent, blockers and collection failures limit coverage.",
    "One counter may cover multiple properties; totals are never summed across properties.",
    "Users are not additive across report rows or counters.",
    "Entry/exit pages do not reconstruct paths or prove a usability problem.",
    "Goal visits/reaches are not an ordered funnel, new accounts or confirmed purchases.",
    "No Webvisor recordings, JavaScript error collection or row-level visitor export.",
    "Provider lag=0 does not establish completeness during upstream incidents.",
]
ENGAGEMENT = ("ym:s:visits", "ym:s:users", "ym:s:pageviews", "ym:s:bounceRate", "ym:s:avgVisitDurationSeconds")
REPORTS = {
    "totals": ((), ENGAGEMENT),
    "entry_device": (("ym:s:startURL", "ym:s:deviceCategory"), ENGAGEMENT),
    "exit_pages": (("ym:s:endURL",), ("ym:s:visits", "ym:s:users")),
    "source_device": (("ym:s:lastTrafficSource", "ym:s:deviceCategory"), ENGAGEMENT),
}


def safe_page(value: str) -> str:
    """Keep host and path context; strip queries, fragments and opaque path values."""
    try:
        u = urlsplit(value)
        if u.scheme not in ("http", "https") or not u.hostname:
            return "[unavailable]"
        segments = []
        for part in u.path.split("/"):
            decoded = unquote(part)
            opaque = ("@" in decoded or len(decoded) > 80 or re.fullmatch(r"[0-9]{6,}", decoded) or
                      re.search(r"[0-9a-f]{8}-[0-9a-f-]{27,}", decoded, re.IGNORECASE) or
                      re.fullmatch(r"[0-9a-f]{20,}", decoded, re.IGNORECASE))
            segments.append(":redacted" if opaque else part)
        return urlunsplit((u.scheme, u.hostname, "/".join(segments), "", ""))
    except ValueError:
        return "[unavailable]"


def _switch(value: Any) -> bool | None:
    return bool(value) if isinstance(value, (bool, int)) and value in (0, 1) else None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def _table(transport: Any, headers: dict[str, str], counter: str, start: str, end: str,
           dimensions: tuple[str, ...], metrics: tuple[str, ...], max_rows: int) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    sampled = False
    sampling_known = True
    lag: float | None = None
    shares: list[float] = []
    total_rows: int | None = None
    totals: list[float | None] | None = None
    complete = False
    offset = 1
    while len(rows) < max_rows:
        limit = min(1000, max_rows - len(rows))
        payload = transport.get_json('/stat/v1/data', params={
            'ids': counter, 'date1': start, 'date2': end, 'accuracy': 'full',
            'dimensions': ','.join(dimensions), 'metrics': ','.join(metrics),
            'limit': limit, 'offset': offset,
        }, headers=headers)
        data = payload.get('data')
        total_rows = payload.get('total_rows')
        if not isinstance(data, list) or type(total_rows) is not int:
            raise ValueError('Malformed behavior table')
        if total_rows < 0 or len(data) > limit:
            raise ValueError('Invalid behavior pagination')
        sampling_known = sampling_known and isinstance(payload.get('sampled'), bool)
        sampled = sampled or payload.get('sampled') is True
        if _number(payload.get('sample_share')) is not None:
            shares.append(payload['sample_share'])
        if _number(payload.get('data_lag')) is not None:
            lag = max(lag or 0, payload['data_lag'])
        if totals is None and isinstance(payload.get('totals'), list):
            totals = [_number(v) for v in payload['totals']]
        for row in data[:limit]:
            dims = row.get('dimensions', [])
            values = row.get('metrics', [])
            if len(dims) != len(dimensions) or len(values) != len(metrics):
                raise ValueError('Malformed behavior row')
            clean_dims = {}
            for key, dim in zip(dimensions, dims):
                raw = str(dim.get('id') or dim.get('name') or '')
                if key in ('ym:s:startURL', 'ym:s:endURL'):
                    clean_dims[key] = safe_page(raw)
                else:
                    # IDs for these fixed device/source dimensions are short enums.
                    clean_dims[key] = raw if re.fullmatch(r'[a-zA-Z0-9_-]{1,40}', raw) else '[unknown]'
            rows.append({'dimensions': clean_dims, 'metrics': dict(zip(metrics, map(_number, values)))})
        offset += len(data)
        if offset > total_rows:
            complete = True
            break
        if not data:
            break
    return {
        'status': 'sampled' if sampled else ('complete' if complete and sampling_known else 'partial'),
        'dimensions': list(dimensions), 'metrics': list(metrics),
        'rows': rows, 'totals': dict(zip(metrics, totals)) if totals is not None else None,
        'metadata': {'sampled': sampled if sampling_known else None, 'sample_share': min(shares) if shares else None,
                     'data_lag_seconds': lag, 'rows_received': len(rows), 'total_rows': total_rows,
                     'pagination_complete': complete, 'row_limit': max_rows},
        'note': 'Sanitized URL rows can have the same label; do not sum their users or average rates.',
    }


def collect_behavior(config: Any, *, start: str, end: str, output_dir: Path,
                     env: dict[str, str], transport_factory: Callable[[str], Any],
                     goal_ids: tuple[int, ...] = (), max_rows: int = 10000,
                     now: dt.datetime | None = None) -> dict[str, Any]:
    try:
        first, last = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
        today = (now or dt.datetime.now(dt.UTC)).astimezone(ZoneInfo(config.project.timezone)).date()
    except (ValueError, KeyError) as exc:
        raise ConfigError('BEHAVIOR_PERIOD_INVALID', 'Use valid ISO dates and project timezone.') from exc
    if first.isoformat() != start or last.isoformat() != end or first > last or last >= today or (last - first).days >= 366:
        raise ConfigError('BEHAVIOR_PERIOD_INVALID', 'Use at most 366 completed days, ordered start through end.')
    if not 1 <= max_rows <= 10000 or len(goal_ids) > 10 or any(g <= 0 for g in goal_ids):
        raise ConfigError('BEHAVIOR_LIMIT_INVALID', 'Use 1..10000 rows and at most ten positive goal IDs.')
    source = config.sources.get('yandex_metrica')
    if source is None or not source.enabled:
        raise ConfigError('METRICA_DISABLED', 'Enable the configured Metrica source.')
    token = env.get(str(source.fields.get('credential_env') or ''))
    if not token:
        raise ConfigError('METRICA_CREDENTIAL_MISSING', 'Configured Metrica credential is unavailable.')
    counters: dict[str, set[str]] = {}
    for binding in config.source_bindings:
        if binding.source == 'yandex_metrica':
            if not re.fullmatch(r'[0-9]+', binding.remote_id):
                raise ConfigError('METRICA_COUNTER_INVALID', 'Metrica bindings require numeric counter IDs.')
            counters.setdefault(binding.remote_id, set()).update(binding.properties)
    if not counters:
        raise ConfigError('METRICA_BINDING_MISSING', 'Configure at least one Metrica counter binding.')
    if len(counters) > 10:
        raise ConfigError('BEHAVIOR_LIMIT_INVALID', 'At most ten counters per behavior report.')
    results = []
    for counter, properties in sorted(counters.items()):
        transport = transport_factory('https://api-metrika.yandex.net')
        headers = {'Authorization': f'OAuth {token}'}
        reports = {}
        settings: dict[str, Any]
        try:
            raw = transport.get_json(f'/management/v1/counter/{counter}', params={}, headers=headers)['counter']
            options = raw.get('code_options', {})
            timezone = raw.get('time_zone_name')
            settings = {'status': 'available',
                        'webvisor_enabled': _switch(options.get('visor')),
                        'clickmap_enabled': _switch(options.get('clickmap')),
                        'timezone_matches_project': timezone == config.project.timezone}
        except Exception:  # noqa: BLE001 - isolate transport failures without leaking credentials
            # Never propagate raw provider text, URLs or tokens into artifacts.
            settings = {'status': 'unavailable', 'webvisor_enabled': None, 'clickmap_enabled': None}
        specs = dict(REPORTS)
        if goal_ids:
            specs['goal_visits'] = ((), tuple(m for g in dict.fromkeys(goal_ids) for m in
                                               (f'ym:s:goal{g}visits', f'ym:s:goal{g}reaches')))
            specs['goal_entry_device'] = (("ym:s:startURL", "ym:s:deviceCategory"),
                                          ("ym:s:visits",) + tuple(f'ym:s:goal{g}visits' for g in dict.fromkeys(goal_ids)))
        for name, (dimensions, metrics) in specs.items():
            try:
                reports[name] = _table(transport, headers, counter, start, end, dimensions, metrics, max_rows)
            except Exception:  # noqa: BLE001 - isolate transport failures without leaking credentials
                reports[name] = {'status': 'unavailable', 'totals': None, 'rows': [],
                                 'error_code': 'METRICA_REPORT_UNAVAILABLE'}
        if not goal_ids:
            reports['goal_visits'] = {'status': 'not_requested', 'totals': None, 'rows': []}
        results.append({'counter_id': counter, 'properties': sorted(properties), 'settings': settings,
                        'reports': reports})
    good = all(c['settings']['status'] == 'available' and
               c['settings'].get('timezone_matches_project') is True for c in results) and all(report['status'] == 'complete' for c in results for report in c['reports'].values()
               if report['status'] != 'not_requested')
    payload = {'schema_version': 1, 'ok': good, 'command': 'behavior',
               'project': config.project.namespace, 'period': {'start': start, 'end': end},
               'timezone': config.project.timezone, 'generated_at': dt.datetime.now(dt.UTC).isoformat(),
               'recent_days_provisional': last >= today - dt.timedelta(days=3),
               'population': 'measured visits, all channels, each unique counter once',
               'quality': 'complete_reports_not_proof_of_population_coverage' if good else 'partial_or_unavailable',
               'counters': results, 'limitations': LIMITATIONS,
               'confirmed_new_accounts': None, 'confirmed_purchases': None}
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / 'behavior.json'
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        report_path = output_dir / 'behavior.md'
        lines = ['# Visitor behavior evidence', '', f'Period: {start} — {end}',
                 f'Overall quality: {payload["quality"]}; accepted: {good}',
                 f'Recent days provisional: {payload["recent_days_provisional"]}',
                 'Calendar dates follow the counter timezone; mismatch or unknown settings require investigation.',
                 '', *('- ' + s for s in LIMITATIONS)]
        for c in results:
            lines += ['', f'## Counter {c["counter_id"]}', '', 'Bound properties: ' + ', '.join(c['properties']),
                      'Counter settings and timezone check:', '```json',
                      json.dumps(c['settings'], ensure_ascii=False, indent=2), '```']
            for name, report in c['reports'].items():
                lines += ['', f'### {name}: {report["status"]}', '', '```json',
                          json.dumps(report, ensure_ascii=False, indent=2), '```']
        report_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    except OSError as exc:
        raise ConfigError('BEHAVIOR_OUTPUT_FAILED', 'Cannot write behavior artifacts.') from exc
    return {**payload, 'artifacts': {'report_path': str(report_path), 'json_path': str(path)}}
