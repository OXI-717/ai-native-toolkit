"""Inspect and migrate supported legacy GSC bundles without rewriting history."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
from collections import Counter, defaultdict
from dataclasses import asdict, fields
from pathlib import Path

from seo_observer.storage import (
    SearchPerformanceObservation,
    StorageError,
    _insert_search_observation,
    resolve_raw_artifact_path,
)

SOURCE = 'google_search_console'


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()



def _match_key(row):
    dimensions = ('query_text', 'page_id', 'page_url', 'device', 'country', 'region', 'segment_id')
    metrics = ('impressions', 'clicks', 'ctr', 'average_position')
    return tuple(row.get(k) or '__all__' for k in dimensions) + tuple(row.get(k) for k in metrics)


def _supported_protocol(row):
    dimensions = row.get('request_dimensions')
    filters = row.get('request_filters')
    if dimensions == ['query', 'page', 'device', 'country'] and filters == []:
        return False
    if dimensions == [] and row.get('query_text') == '__all__' and all(
        row.get(k) in (None, '__all__') for k in ('page_id', 'page_url', 'device', 'country', 'region')
    ):
        if row.get('segment_id') == 'total' and filters == []:
            return True
        if row.get('segment_id') == 'brand' and isinstance(filters, list) and len(filters) == 1:
            f = filters[0]
            if isinstance(f, dict) and f.get('dimension') == 'query' and f.get('operator') == 'includingRegex' and isinstance(f.get('expression'), str) and f['expression']:
                return True
    raise ValueError('unsupported_protocol')


def inspect(con, home: Path, project: str):
    """Read one database snapshot and verify all referenced GSC artifacts."""
    facts = [dict(r) for r in con.execute(
        'SELECT * FROM search_performance WHERE project_id=? AND source=? ORDER BY fact_id',
        (project, SOURCE))]
    current = [r for r in facts if r['is_current']]
    versions = {r['normalizer_version'] for r in current}
    blockers = []
    if versions - {'gsc-v1', 'gsc-v2'}:
        blockers.append('unsupported_current_version')
    if versions == {'gsc-v1', 'gsc-v2'}:
        blockers.append('mixed_current_versions')
    by_artifact = defaultdict(list)
    current_by_artifact = defaultdict(list)
    for fact in facts:
        by_artifact[fact['artifact_id']].append(fact)
        if fact['is_current'] and fact['normalizer_version'] == 'gsc-v1':
            current_by_artifact[fact['artifact_id']].append(fact)
    bundles = []
    archived_gaps = []
    replacements = []
    ids = sorted({r['artifact_id'] for r in facts})
    for artifact_id in ids:
        artifact = con.execute('SELECT * FROM raw_artifacts WHERE artifact_id=?', (artifact_id,)).fetchone()
        active = current_by_artifact[artifact_id]
        record = {'artifact_id': artifact_id, 'active_legacy_facts': len(active)}
        try:
            if artifact is None or artifact['compression'] != 'none':
                raise ValueError('unsupported_or_missing_artifact')
            path = resolve_raw_artifact_path(observer_home=home, project_id=project,
                                            relative_path=artifact['relative_path'])
            data = path.read_bytes()
            if len(data) != artifact['byte_size'] or hashlib.sha256(data).hexdigest() != artifact['sha256']:
                raise ValueError('artifact_digest_mismatch')
            payload = json.loads(data)
            rows = payload['observations']
            if not isinstance(rows, list):
                raise ValueError('invalid_observations')  # noqa: TRY004 - preserve ValueError for invalid serialized input
            record.update(sha256=artifact['sha256'], rows=len(rows), status='verified')
            if active:
                request = con.execute('SELECT * FROM source_requests WHERE request_id=?',
                                      (artifact['request_id'],)).fetchone()
                descriptor = json.loads(request['request_descriptor_json'])
                base = active[0]
                if request['property_id'] != base['property_id'] or descriptor.get('property_id') != base['property_id']:
                    raise ValueError('property_mismatch')
                if descriptor.get('period_start') != base['effective_start'] or descriptor.get('period_end') != base['effective_end']:
                    raise ValueError('period_mismatch')
                # These bundles must represent one attempt, not a union of attempts.
                historical = by_artifact[artifact_id]
                if len(historical) != len(rows):
                    raise ValueError('artifact_fact_count_mismatch')
                index = defaultdict(list)
                for fact in historical:
                    index[_match_key(fact)].append(fact)
                expected = []
                for row in rows:
                    aggregate = _supported_protocol(row)
                    if row.get('request_type') != 'web' or row.get('request_aggregation_type') != 'auto':
                        raise ValueError('unsupported_protocol')
                    if any(row.get(k) not in (None, '__all__') for k in ('date', 'hour', 'search_appearance')):
                        raise ValueError('unsupported_grain')
                    if row.get('normalizer_version') != 'gsc-v1' or not isinstance(row.get('query_text'), str) or not row['query_text'] or (row['query_text'] == '__all__' and not aggregate):
                        raise ValueError('missing_query_identity')
                    for k in ('property_id', 'effective_start', 'effective_end', 'source', 'source_timezone'):
                        if row.get(k) != base[k]:
                            raise ValueError('observation_scope_mismatch')
                    matching = index[_match_key(row)]
                    if len(matching) != 1:
                        raise ValueError('ambiguous_original_fact')
                    # Reuse stored canonical quality/time fields, not adapter vocabulary.
                    values = {f.name: matching[0][f.name] for f in fields(SearchPerformanceObservation)}
                    values['normalizer_version'] = 'gsc-v2'
                    values['query_id'] = '__all__' if aggregate else 'gsc-query:' + hashlib.sha256(row['query_text'].encode()).hexdigest()
                    obs = SearchPerformanceObservation(**values)
                    if obs.impressions < 0 or obs.clicks < 0 or obs.clicks > obs.impressions:
                        raise ValueError('invalid_metrics')
                    expected.append(obs)
                # Match raw metrics against every stored row of the attempt.
                if Counter(_match_key(r) for r in rows) != Counter(_match_key(r) for r in historical):
                    raise ValueError('artifact_fact_content_mismatch')
                replacements.extend(expected)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            # Never expose file paths, queries or source values in error messages.
            record['status'] = 'unavailable'
            record['reason'] = str(exc) if isinstance(exc, ValueError) and str(exc).isidentifier() else type(exc).__name__
            (blockers if active else archived_gaps).append({'artifact_id': artifact_id, 'reason': record['reason']})
        bundles.append(record)
    # Refuse multiple active attempts for the same scope: choosing one is a policy decision.
    scopes = {}
    for row in current:
        if row['normalizer_version'] != 'gsc-v1':
            continue
        scope = tuple(row[k] for k in ('logical_observation_key', 'effective_start', 'effective_end'))
        scopes.setdefault(scope, set()).add(row['artifact_id'])
    if any(len(v) > 1 for v in scopes.values()):
        blockers.append('multiple_active_attempts')
    identities = [tuple(asdict(r)[k] for k in ('logical_observation_key', 'effective_start', 'effective_end',
                  'query_id', 'page_id', 'device', 'country', 'region', 'segment_id')) for r in replacements]
    if len(set(identities)) != len(identities):
        blockers.append('duplicate_normalized_identity')
    report = {'project': project, 'legacy_current': sum(r['normalizer_version'] == 'gsc-v1' for r in current),
              'replacement_rows': len(replacements), 'blockers': blockers,
              'archived_gaps': archived_gaps, 'artifacts': bundles}
    report['fingerprint'] = _hash({'facts': facts, 'artifacts': bundles})
    return report, replacements


def _database_digest(con):
    tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    return _hash({t: sorted(_hash(dict(r)) for r in con.execute('SELECT * FROM "' + t.replace('"', '""') + '"')) for t in tables})


def run(db: Path, home: Path, project: str, *, apply=False, expected=None, backup=None):
    """Use SQLite's write lock for atomicity with every ordinary SQLite writer."""
    con = sqlite3.connect(db.resolve().as_uri() + ('?mode=rw' if apply else '?mode=ro'), uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    try:
        con.execute('PRAGMA foreign_keys=ON')
        backup_digest = None
        if apply:
            if backup is None or backup.resolve() == db.resolve():
                raise StorageError('GSC_MIGRATION_BACKUP_REQUIRED')
            # Exclusive creation prevents overwriting an earlier recovery point.
            os.close(os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            dest = sqlite3.connect(backup)
            dest.row_factory = sqlite3.Row
            try:
                con.backup(dest)
                if dest.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise StorageError('GSC_MIGRATION_BACKUP_INVALID')
                backup_digest = _database_digest(dest)
            finally:
                dest.close()
        con.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
        if apply and _database_digest(con) != backup_digest:
            raise StorageError('GSC_MIGRATION_BACKUP_STALE')
        report, rows = inspect(con, home, project)
        if apply:
            if expected != report['fingerprint']:
                raise StorageError('GSC_MIGRATION_PLAN_CHANGED')
            if report['blockers']:
                raise StorageError('GSC_MIGRATION_BLOCKED')
            if report['legacy_current']:
                con.execute('CREATE TABLE IF NOT EXISTS gsc_migrations (project_id TEXT PRIMARY KEY, manifest_json TEXT NOT NULL)')
                if con.execute('SELECT 1 FROM gsc_migrations WHERE project_id=?', (project,)).fetchone():
                    raise StorageError('GSC_MIGRATION_LEGACY_REAPPEARED')
                con.execute("UPDATE search_performance SET is_current=0 WHERE project_id=? AND source=? AND normalizer_version='gsc-v1' AND is_current=1", (project, SOURCE))
                for obs in rows:
                    _insert_search_observation(con, obs)
                con.execute('INSERT INTO gsc_migrations VALUES (?, ?)', (project, json.dumps(report, sort_keys=True)))
            if con.execute('PRAGMA foreign_key_check').fetchone():
                raise StorageError('GSC_MIGRATION_FOREIGN_KEY_ERROR')
            con.commit()
        return report
    finally:
        con.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--home', type=Path, required=True)
    parser.add_argument('--project', required=True)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--expected')
    parser.add_argument('--backup', type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(run(args.database, args.home, args.project, apply=args.apply, expected=args.expected, backup=args.backup), sort_keys=True))
    except (StorageError, sqlite3.Error, OSError) as exc:
        print(json.dumps({'error': type(exc).__name__, 'code': str(exc) if isinstance(exc, StorageError) else 'GSC_MIGRATION_IO_ERROR'}))
        return 2
    return 0




def readiness(db: Path, project: str):
    """Check the storage protocol before spending a provider request."""
    if not db.exists():
        return {'ok': True, 'status': 'new_database'}
    con = sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)
    try:
        count = con.execute("SELECT count(*) FROM search_performance WHERE project_id=? AND source=? AND normalizer_version='gsc-v1' AND is_current=1", (project, SOURCE)).fetchone()[0]
        return {'ok': count == 0, 'status': 'migration_required' if count else 'ready',
                'legacy_current': count, 'next_step': 'python -m seo_observer.gsc_migration; see references/gsc-migration.md'}
    finally:
        con.close()

if __name__ == '__main__':
    raise SystemExit(main())
