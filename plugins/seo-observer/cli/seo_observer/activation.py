"""Offline engagement/account evidence. Never constructs a cross-population funnel."""
from __future__ import annotations

import datetime as dt
import hashlib
import html
import json
import math
import re
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from seo_observer.config import ConfigError, _parse_project

MAX_INPUT_BYTES = 16 * 1024 * 1024
LIMITATIONS = [
    "Measured visits depend on consent and blockers; accounts cover a different population.",
    "Goal visits/reaches are not people, ordered steps or confirmed account creation.",
    "Server accounts include technical/soft-deleted accounts; not unique people or verified signups.",
    "Account creation is not attributed to a landing page, counter or search channel.",
    "No totals are added across counters/properties; no conversion or causal effect is computed.",
    "This is a replay of stored artifacts, not a fresh provider/API check.",
]


def _read(path: Path) -> tuple[dict[str, Any], str]:
    try:
        with path.open('rb') as stream:
            raw = stream.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise ValueError('Oversized input')
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError('Expected object')  # noqa: TRY004 - preserve ValueError for invalid serialized input
        return value, hashlib.sha256(raw).hexdigest()
    except (OSError, ValueError, RecursionError) as exc:
        raise ConfigError('ACTIVATION_INPUT_INVALID', 'Cannot read a bounded JSON evidence artifact.') from exc


def _count(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def _metric(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 2**53 - 1:
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _quality(table: dict[str, Any]) -> dict[str, Any]:
    metadata = table.get('metadata')
    metadata = metadata if isinstance(metadata, dict) else {}
    return {'sampled': metadata.get('sampled') if type(metadata.get('sampled')) is bool else None,
            'sample_share': _metric(metadata.get('sample_share')) if _metric(metadata.get('sample_share')) is not None and metadata['sample_share'] <= 1 else None,
            'data_lag_seconds': _metric(metadata.get('data_lag_seconds')),
            'pagination_complete': metadata.get('pagination_complete') is True}


def _timestamp(value: Any) -> str | None:
    try:
        parsed = dt.datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed > dt.datetime.now(dt.UTC) + dt.timedelta(minutes=5):
            return None
        return parsed.isoformat()
    except (TypeError, ValueError):
        return None


def build_activation_report(*, behavior_path: Path, accounts_path: Path, output_dir: Path) -> dict[str, Any]:
    behavior, behavior_hash = _read(behavior_path)
    accounts, accounts_hash = _read(accounts_path)
    try:
        period = behavior['period']
        start, end = dt.date.fromisoformat(period['start']), dt.date.fromisoformat(period['end'])
        identity = _parse_project(behavior, behavior_path)
        timezone = identity.timezone
        today = dt.datetime.now(ZoneInfo(timezone)).date()
        project = identity.namespace
        if (behavior.get('schema_version') != 1 or behavior.get('command') != 'behavior'
                or start.isoformat() != period['start'] or end.isoformat() != period['end']
                or not 1 <= (end - start).days + 1 <= 366 or end >= today):
            raise ValueError('Invalid behavior identity')
        raw_counters = behavior['counters']
        if not isinstance(raw_counters, list) or not 1 <= len(raw_counters) <= 10:
            raise ValueError('Invalid counters')
    except (KeyError, TypeError, ValueError) as exc:
        raise ConfigError('ACTIVATION_BEHAVIOR_INVALID', 'Behavior identity or completed-day period is invalid.') from exc
    counters = []
    seen = set()
    for counter in raw_counters:
        if not isinstance(counter, dict):
            raise ConfigError('ACTIVATION_BEHAVIOR_INVALID', 'Invalid behavior counter.')
        counter_id = counter.get('counter_id')
        if not isinstance(counter_id, str) or not re.fullmatch(r'[0-9]{1,20}', counter_id) or counter_id in seen:
            raise ConfigError('ACTIVATION_BEHAVIOR_INVALID', 'Counter IDs must be unique numeric IDs.')
        seen.add(counter_id)
        reports = counter.get('reports', {})
        if not isinstance(reports, dict):
            raise ConfigError('ACTIVATION_BEHAVIOR_INVALID', 'Invalid behavior reports.')
        totals = reports.get('totals') or {}
        goals = reports.get('goal_visits') or {}
        if not isinstance(totals, dict) or not isinstance(goals, dict):
            raise ConfigError('ACTIVATION_BEHAVIOR_INVALID', 'Invalid behavior totals.')
        # Use provider totals only, never sum row-level users/goals or sanitized URL groups.
        total_values = totals.get('totals')
        visits = _metric(total_values.get('ym:s:visits')) if isinstance(total_values, dict) else None
        metrics = goals.get('totals')
        metrics = metrics if isinstance(metrics, dict) else {}
        goal_counts = {key: _metric(value) for key, value in metrics.items()
                       if isinstance(key, str) and re.fullmatch(r'ym:s:goal[0-9]{1,20}(visits|reaches)', key)}
        totals_status = totals.get('status') if isinstance(totals.get('status'), str) and totals.get('status') in {'complete', 'sampled', 'partial', 'unavailable'} else 'unknown'
        goals_status = goals.get('status') if isinstance(goals.get('status'), str) and goals.get('status') in {'complete', 'sampled', 'partial', 'unavailable', 'not_requested'} else 'unknown'
        counters.append({'counter_id': counter_id, 'visits_status': totals_status,
                         'visits': visits if totals_status in {'complete', 'sampled', 'partial'} else None,
                         'goals_status': goals_status,
                         'totals_quality': _quality(totals), 'goals_quality': _quality(goals),
                         'goal_visits_and_reaches': goal_counts if goals_status in {'complete', 'sampled', 'partial'} else {}})
    warnings = []
    account_period = accounts.get('period')
    population = accounts.get('population')
    count = _count(accounts.get('count'))
    checked_at = _timestamp(accounts.get('checked_at'))
    # Legacy audit did not record project/timezone: expose that uncertainty explicitly.
    account_project = accounts.get('project')
    account_timezone = accounts.get('timezone')
    if account_project is None:
        warnings.append('account_project_not_recorded_in_source')
    if account_timezone is None:
        warnings.append('account_timezone_not_recorded_in_source')
    matches = account_period == {'date1': period['start'], 'date2': period['end']}
    valid = (accounts.get('ok') is True and count is not None and checked_at is not None and matches
             and isinstance(population, str) and re.fullmatch(r'[a-zA-Z0-9_:-]{1,100}', population)
             and accounts.get('counting_unit') == 'account_row' and accounts.get('attribution') == 'unknown'
             and account_project in (None, project) and account_timezone in (None, timezone))
    if not valid:
        warnings.append('account_audit_unavailable_invalid_or_mismatched')
    server = {'status': 'observed' if valid else 'unknown', 'count': count if valid else None,
              'population': population if valid else None, 'counting_unit': 'account_row',
              'attribution': 'unknown', 'source_checked_at': checked_at if valid else None,
              'project_recorded': account_project == project, 'timezone_recorded': account_timezone == timezone}
    generated_at = dt.datetime.now(dt.UTC).isoformat()
    payload = {'schema_version': 1, 'command': 'activation-report', 'ok': True,
               'project': project, 'period': {'start': start.isoformat(), 'end': end.isoformat()},
               'timezone': timezone, 'generated_at': generated_at,
               'mode': 'offline_artifact_replay', 'quality': 'partial' if warnings or behavior.get('ok') is not True or any(
                   c['visits_status'] != 'complete' or c['visits'] is None or
                   any(q['sampled'] is not False or q['sample_share'] is None or q['data_lag_seconds'] is None or not q['pagination_complete'] for q in (c['totals_quality'], c['goals_quality'])) or
                   c['goals_status'] != 'complete' or not c['goal_visits_and_reaches'] or
                   any(v is None for v in c['goal_visits_and_reaches'].values()) for c in counters
               ) or _timestamp(behavior.get('generated_at')) is None else 'available_with_population_limits',
               'behavior_generated_at': _timestamp(behavior.get('generated_at')),
               'recent_days_provisional': behavior.get('recent_days_provisional') is not False,
               'measured_counters': counters, 'server_account_creation': server,
               'conversion': None, 'ordered_funnel': None, 'warnings': warnings, 'limitations': LIMITATIONS,
               'input_sha256': {'behavior': behavior_hash, 'accounts': accounts_hash}}
    # Markdown never exports exact business counts, including observed zero/small cells.
    server_label = 'observed; count withheld' if valid else 'unknown'
    project_label = ''.join('\\' + char if char in r'\`*_[]()' else char for char in html.escape(project)).replace('\n', ' ').replace('\r', ' ')
    lines = ['# Engagement and server account evidence', '',
             f'Project: {project_label}; period: {start} — {end}; timezone: {timezone}',
             f'Quality: {payload["quality"]}; mode: offline artifact replay.',
             f'Behavior collected at: {payload["behavior_generated_at"]}; recent days provisional: {payload["recent_days_provisional"]}',
             '', '## Server account creation (separate population)',
             f'Created account rows: {server_label} (exact count stays in private JSON).',
             f'Source checked at: {server["source_checked_at"]}',
             'Includes all platform apps, technical and soft-deleted accounts. Attribution unknown.',
             'Legacy missing project/timezone metadata are warnings, not inferred bindings.',
             '', '## Measured visits and goals']
    for c in counters:
        lines += [f'- Counter {c["counter_id"]}: visits {c["visits"]} ({c["visits_status"]}); goals {c["goals_status"]}.',
                  '  Goal counts stay in private JSON; visits/reaches are distinct and not an ordered funnel.',
                  '  Totals sampling/lag/pagination: ' + json.dumps(c['totals_quality']),
                  '  Goals sampling/lag/pagination: ' + json.dumps(c['goals_quality'])]
    lines += ['', *('- ' + item for item in LIMITATIONS), '', *('- Warning: ' + item for item in warnings)]
    try:
        json_path, report_path = output_dir / 'activation.json', output_dir / 'activation.md'
        if any(out.resolve() == source.resolve() for out in (json_path, report_path)
               for source in (behavior_path, accounts_path)):
            raise ConfigError('ACTIVATION_OUTPUT_CONFLICT', 'Output must not overwrite source evidence.')
        output_dir.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        report_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    except OSError as exc:
        raise ConfigError('ACTIVATION_OUTPUT_FAILED', 'Cannot write activation evidence artifacts.') from exc
    return {**payload, 'artifacts': {'json_path': str(json_path), 'report_path': str(report_path)}}
